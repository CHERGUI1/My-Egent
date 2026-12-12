import sqlite3
import time

import conversation_history as history
import context_store


def _row(turn_id):
    rows = history.list_turns(limit=300)["turns"]
    return next(row for row in rows if row["id"] == turn_id)


def test_existing_conversation_table_migrates_tool_summary_column(monkeypatch, tmp_path):
    db = tmp_path / "conversation.sqlite3"
    monkeypatch.setattr(history, "DB_PATH", db)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE conversation_turns (id INTEGER PRIMARY KEY, user_text TEXT NOT NULL, assistant_text TEXT NOT NULL DEFAULT '', channel TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'in_progress', created_at REAL NOT NULL, updated_at REAL NOT NULL, legacy_task_id TEXT UNIQUE)")

    with history._connect() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversation_turns)")}

    assert "source" in columns
    assert "tool_summaries" in columns


def test_event_decision_and_timer_speech_are_saved_with_sources(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conversation.sqlite3")
    for source, event_text, spoken in [
        ("event", "Routine fired", "Routine complete."),
        ("timer", "[TIMER_DUE] break", "Your timer is done."),
        ("decision", "[CODE_RESULT ok=true]", "The approved code finished."),
    ]:
        turn_id = history.begin_event_turn(event_text)
        history.save_partial_response(turn_id, spoken)
        history.finish_turn(turn_id, spoken, "completed")
        row = _row(turn_id)
        assert row["source"] == source
        assert row["assistant_text"] == spoken
        assert row["status"] == "completed"


def test_interrupted_turn_keeps_partial_spoken_text(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conversation.sqlite3")
    turn_id = history.begin_turn("Question", "voice", "user")
    history.save_partial_response(turn_id, "Partial spoken answer")
    history.finish_turn(turn_id, "Partial spoken answer", "interrupted")
    row = _row(turn_id)
    assert row["assistant_text"] == "Partial spoken answer"
    assert row["status"] == "interrupted"
    assert row["source"] == "user"


def test_interrupted_dialogue_retains_suggestion_and_redacted_tool_outcome(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conversation.sqlite3")
    turn_id = history.begin_turn("احجز لي موعداً", "voice", "user")
    history.save_partial_response(turn_id, "أقترح الساعة الثالثة، وسأتحقق من التقويم.")
    history.append_tool_summary(
        turn_id,
        "check_calendar",
        {"ok": True, "message": "الساعة الثالثة متاحة", "api_key": "AIza123456789012345678901234567890"},
    )
    history.finish_turn(turn_id, "أقترح الساعة الثالثة، وسأتحقق من التقويم.", "interrupted")

    row = _row(turn_id)
    context = history.recent_dialogue_context(limit=10, max_chars=12_000)

    assert row["status"] == "interrupted"
    assert "أقترح الساعة الثالثة" in row["assistant_text"]
    assert "check_calendar" in row["tool_summaries"]
    assert "الساعة الثالثة متاحة" in context
    assert "AIza123456789012345678901234567890" not in context
    assert len(row["tool_summaries"].splitlines()[0]) <= history.TOOL_SUMMARY_MAX_CHARS


def test_new_session_context_combines_saved_fact_correction_and_dialogue(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conversation.sqlite3")
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    context_store.remember("preferred_study_language", "French", kind="preference", importance=95)
    assert context_store.learn_correction("app", "dust", "Rust")["ok"]
    turn_id = history.begin_turn("Open the app we discussed", "voice", "user")
    history.save_partial_response(turn_id, "I remember we chose this app.")
    history.finish_turn(turn_id, "I remember we chose this app.")

    combined = history.combine_contexts(
        context_store.recent_context(),
        history.recent_dialogue_context(),
        max_chars=12_000,
    )

    assert "preferred_study_language: French" in combined
    assert "learned_correction: [app] 'dust' -> 'Rust'" in combined
    assert "Open the app we discussed" in combined
    assert "I remember we chose this app." in combined


def test_combined_context_respects_total_cap_and_keeps_both_sections():
    combined = history.combine_contexts("PERSISTENT_CORRECTION\n" + "p" * 5_000, "Old turn\n" + "d" * 5_000 + "\nNewest dialogue", max_chars=1_200)

    assert len(combined) <= 1_200
    assert combined.startswith("PERSISTENT_CORRECTION")
    assert combined.endswith("Newest dialogue")


def test_recent_dialogue_context_has_a_hard_size_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conversation.sqlite3")
    for index in range(10):
        turn_id = history.begin_turn(f"request-{index}-" + "x" * 1_500, "voice", "user")
        history.save_partial_response(turn_id, f"response-{index}-" + "y" * 1_500)
        history.finish_turn(turn_id, f"response-{index}-" + "y" * 1_500)

    context = history.recent_dialogue_context(limit=10, max_chars=2_000)

    assert len(context) <= 2_000
    assert "request-9-" in context
    assert "response-9-" in context


def test_tool_summary_places_message_first_before_the_length_cut(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conversation.sqlite3")
    turn_id = history.begin_turn("Check the result", "voice", "user")

    history.append_tool_summary(turn_id, "lookup", {"data": "x" * 1_000, "message": "The useful result", "error": "A short warning"})

    summary = _row(turn_id)["tool_summaries"].splitlines()[0]
    assert len(summary) <= history.TOOL_SUMMARY_MAX_CHARS
    assert summary.startswith('lookup: {"message":"The useful result","error":"A short warning"')


def test_stale_in_progress_turn_is_closed_with_clear_error(monkeypatch, tmp_path):
    db = tmp_path / "conversation.sqlite3"
    monkeypatch.setattr(history, "DB_PATH", db)
    turn_id = history.begin_turn("Request", "desktop", "user")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE conversation_turns SET created_at=? WHERE id=?", (time.time() - 61, turn_id))
    assert history.reap_stale_turns(timeout_seconds=60) == 1
    row = _row(turn_id)
    assert row["status"] == "failed"
    assert "not completed within 60 seconds" in row["assistant_text"]
    assert history.reap_stale_turns(timeout_seconds=60) == 0


def test_interruption_replaces_reaper_failure_but_keeps_spoken_text(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conversation.sqlite3")
    turn_id = history.begin_turn("Still speaking", "voice", "user")
    with sqlite3.connect(history.DB_PATH) as conn:
        conn.execute("UPDATE conversation_turns SET status='failed', assistant_text=? WHERE id=?", ("Partial speech\n\nJARVIS response was not completed within 60 seconds.", turn_id))

    history.finish_turn(turn_id, "Partial speech", "interrupted")

    row = _row(turn_id)
    assert row["status"] == "interrupted"
    assert row["assistant_text"] == "Partial speech"


def test_active_tool_turn_and_post_tool_grace_are_not_reaped_prematurely(monkeypatch, tmp_path):
    from pathlib import Path

    db = tmp_path / "conversation.sqlite3"
    monkeypatch.setattr(history, "DB_PATH", db)
    now = time.time()
    turn_id = history.begin_turn("Create rules room and embed", "voice", "user")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE conversation_turns SET created_at=? WHERE id=?", (now - 98, turn_id))

    # Protected while delegate_task is running (even at 98s > 60s)
    history.mark_turn_tool_active(turn_id, True, now=now - 97)
    assert history.reap_stale_turns(now=now, timeout_seconds=60) == 0
    assert _row(turn_id)["status"] == "in_progress"

    # Protected during post-tool speech grace window so Jarvis can speak the final summary
    history.mark_turn_tool_active(turn_id, False, now=now, post_tool_grace_seconds=60)
    assert history.reap_stale_turns(now=now + 10, timeout_seconds=60) == 0
    assert _row(turn_id)["status"] == "in_progress"

    # Reaped if still unfinished after grace expires
    assert history.reap_stale_turns(now=now + 65, timeout_seconds=60) == 1
    assert _row(turn_id)["status"] == "failed"

    # Verify main.py dispatches tool_call via create_task instead of blocking session.receive()
    main_src = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert 'handle_tool_call(session, response.tool_call, sound_fx, mcp_bridge, audio=audio)' in main_src
    assert 'name="live-tool-call"' in main_src
    assert "if _ACTIVE_TOOL_CALL_COUNT > 0:" in main_src
