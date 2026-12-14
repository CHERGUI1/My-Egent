import json

from modules.core.background_log import (
    background_log_path,
    log_background_event,
    read_recent_background_events,
)


def test_background_log_writes_structured_jsonl_and_redacts_secrets(tmp_path):
    log_background_event(
        "telegram",
        "poll_error",
        ok=False,
        detail="Token 123456789:AAH_abcdefghijklmnopqrstuvwxyz12345 failed with AIzaSyA12345678901234567890",
        data={"header": "Bearer secret_bearer_token_12345", "chat_id": 42},
        work_dir=tmp_path,
    )
    log_background_event("manage_file", "overwrite_blocked", ok=False, detail="kept ping.txt", work_dir=tmp_path)

    log_file = background_log_path(tmp_path)
    assert log_file.is_file()
    raw = log_file.read_text(encoding="utf-8")
    assert "123456789:AAH" not in raw
    assert "AIzaSyA" not in raw
    assert "secret_bearer_token_12345" not in raw
    assert "[REDACTED]" in raw

    rows = [json.loads(line) for line in raw.splitlines()]
    assert len(rows) == 2
    assert rows[0]["component"] == "telegram"
    assert rows[0]["data"]["chat_id"] == 42

    filtered = read_recent_background_events(component="manage_file", work_dir=tmp_path)
    assert len(filtered) == 1
    assert filtered[0]["event"] == "overwrite_blocked"


def test_background_log_respects_jarvis_work_dir_env(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    log_background_event("digest", "updated", ok=True, data={"chars": 900})

    events = read_recent_background_events(component="digest")
    assert len(events) == 1
    assert events[0]["data"]["chars"] == 900
