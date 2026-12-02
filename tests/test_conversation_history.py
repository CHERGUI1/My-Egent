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
