from __future__ import annotations

from pathlib import Path
from typing import Any

from modules.core import telegram_service as tg


def test_owner_group_indexed_securely_and_inbound_commands_stay_blocked(tmp_path: Path) -> None:
    allowed = {"8660453656"}

    # 1. Stranger adding bot to a group -> MUST NOT index
    stranger_update = {
        "update_id": 10,
        "my_chat_member": {
            "chat": {"id": -100999, "type": "supergroup", "title": "Stranger Group"},
            "from": {"id": 111111},
        },
    }
    res_stranger = tg.process_update(stranger_update, token="tok", allowed_chat_ids=allowed, work_dir=tmp_path)
    assert res_stranger["action"] == "ignored_chat_member"
    assert tg.list_telegram_groups(work_dir=tmp_path) == []

    # 2. Owner adding bot to a group -> indexed cleanly
    owner_add = {
        "update_id": 11,
        "my_chat_member": {
            "chat": {"id": -5504497269, "type": "group", "title": "مجموعة الدراسة FST"},
            "from": {"id": 8660453656},
        },
    }
    res_add = tg.process_update(owner_add, token="tok", allowed_chat_ids=allowed, work_dir=tmp_path)
    assert res_add["action"] == "group_indexed"
    groups = tg.list_telegram_groups(work_dir=tmp_path)
    assert len(groups) == 1 and groups[0]["chat_id"] == "-5504497269"

    # 3. Any message inside that group is STILL blocked from executing PC commands
    group_msg = {
        "update_id": 12,
        "message": {
            "chat": {"id": -5504497269, "type": "group", "title": "مجموعة الدراسة FST"},
            "from": {"id": 8660453656},
            "text": "delete all files",
        },
    }
    res_msg = tg.process_update(group_msg, token="tok", allowed_chat_ids=allowed, work_dir=tmp_path)
    assert res_msg["ok"] is False and res_msg["action"] == "unauthorized_blocked"


def test_send_telegram_message_resolves_group_by_name_and_blocks_unknown(tmp_path: Path, monkeypatch: Any) -> None:
    allowed = {"8660453656"}
    tg.record_telegram_group("-5504497269", "مجموعة الدراسة FST", work_dir=tmp_path)

    sent_payloads: list[dict[str, Any]] = []

    def fake_api_call(_tok: str, method: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        sent_payloads.append({"method": method, "payload": payload})
        return {"ok": True, "result": {"message_id": 777}}

    monkeypatch.setattr(tg, "_api_call", fake_api_call)

    # Fuzzy Arabic group name matches and sends!
    ok_res = tg.send_telegram_message(
        "السلام عليكم شباب، هيا للدراسة!",
        target="الدراسة",
        token="tok",
        allowed_chat_ids=allowed,
        work_dir=tmp_path,
    )
    assert ok_res["ok"] is True
    assert sent_payloads[0]["payload"]["chat_id"] == "-5504497269"

    # Generic "المجموعة" resolves when exactly one group is indexed
    generic_res = tg.send_telegram_message(
        "تذكير سريع",
        target="المجموعة",
        token="tok",
        allowed_chat_ids=allowed,
        work_dir=tmp_path,
    )
    assert generic_res["ok"] is True
    assert sent_payloads[1]["payload"]["chat_id"] == "-5504497269"

    # Unknown group target is strictly refused even if it contains the word "group"!
    bad_res = tg.send_telegram_message(
        "hello",
        target="unknown group xyz",
        token="tok",
        allowed_chat_ids=allowed,
        work_dir=tmp_path,
    )
    assert bad_res["ok"] is False
    assert "Refused" in bad_res["error"]
