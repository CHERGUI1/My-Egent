import json
import time
from pathlib import Path

import tools


def test_expired_and_old_resolved_confirmations_are_cleaned_without_touching_work(tmp_path):
    production_store = Path(tools.PROJECT_ROOT) / "work" / "pending_confirmations.json"
    original_bytes = production_store.read_bytes() if production_store.exists() else None
    test_store = tools.PENDING_CONFIRMATIONS_FILE
    assert test_store != production_store
    assert tmp_path in test_store.parents

    now = time.time()
    ttl = tools._PENDING_CONFIRMATION_TTL_SECONDS
    resolved_ttl = tools._RESOLVED_CONFIRMATION_TTL_SECONDS
    rows = {
        "expired-pending": {
            "name": "send_whatsapp_message",
            "arguments": {"message": "old"},
            "created_at": now - ttl - 1,
            "expires_at": now - 1,
            "decision_state": "pending",
        },
        "fresh-pending": {
            "name": "send_whatsapp_message",
            "arguments": {"message": "fresh"},
            "created_at": now,
            "expires_at": now + ttl,
            "decision_state": "pending",
        },
        "old-resolved": {
            "name": "send_whatsapp_message",
            "arguments": {"message": "resolved long ago"},
            "created_at": now - 60,
            "expires_at": now - 1,
            "decision_state": "completed",
            "decided_at": now - resolved_ttl - 1,
        },
        "recent-resolved": {
            "name": "send_whatsapp_message",
            "arguments": {"message": "recently resolved"},
            "created_at": now - 60,
            "expires_at": now - 1,
            "decision_state": "completed",
            "decided_at": now - 30,
        },
    }
    tools._write_pending_confirmation_rows(rows)

    loaded_rows = tools._load_pending_confirmations()
    listed = tools.list_pending_confirmations()
    expired_decision = tools.resolve_decision("expired-pending", True)

    assert set(loaded_rows) == {"fresh-pending", "recent-resolved"}
    assert [item["token"] for item in listed] == ["fresh-pending"]
    assert expired_decision["ok"] is False
    assert "missing, expired" in expired_decision["error"]
    stored = json.loads(test_store.read_text(encoding="utf-8"))
    assert set(stored) == {"fresh-pending", "recent-resolved"}
    if original_bytes is None:
        assert not production_store.exists()
    else:
        assert production_store.read_bytes() == original_bytes
