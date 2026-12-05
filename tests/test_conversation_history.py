import sqlite3
import time

import conversation_history as history


def _row(turn_id):
    rows = history.list_turns(limit=300)["turns"]
    return next(row for row in rows if row["id"] == turn_id)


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
