from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import context_store
import tools


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    monkeypatch.setenv("JARVIS_WORK_DIR", str(work))
    monkeypatch.setattr(context_store, "DB_PATH", work / "jarvis-context.sqlite3")
    return work


def test_memory_lock_and_rule_approve_review_helpers(isolated_env: Path) -> None:
    context_store.remember_guarded("study_goal", "امتحان الميكانيك", kind="fact", importance=70, source="extractor")
    mems = {m["key"]: m for m in context_store.list_memories()}
    assert mems["study_goal"]["locked"] == 0

    lock_res = context_store.set_memory_locked("study_goal", "fact", True)
    assert lock_res["ok"] is True and lock_res["locked"] is True
    mems = {m["key"]: m for m in context_store.list_memories()}
    assert mems["study_goal"]["locked"] == 1

    rule = context_store.learn_rule("apps", "عند تشغيل لعبة عبر لانشر", "تحقق من العملية الفعلية")
    assert rule["ok"] is True and rule["status"] == "candidate"
    prom = context_store.promote_learned_rule(rule["rule_id"])
    assert prom["ok"] is True and prom["status"] == "verified"
    rules = context_store.list_learned_rules()
    assert rules[0]["status"] == "verified" and rules[0]["hits"] >= 3


def test_editable_draft_approval_only_allows_whitelisted_message_fields(isolated_env: Path) -> None:
    pending_file = isolated_env / "pending_confirmations.json"
    token = "draft_test_token_123"
    record = {
        "token": token,
        "name": "send_discord_message",
        "arguments": {"channel": "study-chat", "message": "رسالة أولية فيها خطأ"},
        "created_at": time.time(),
        "expires_at": time.time() + 300,
        "decision_state": "pending",
    }
    pending_file.write_text(json.dumps({token: record}, ensure_ascii=False), encoding="utf-8")

    # User edits message body AND tries to tamper with channel -> ONLY message changes, channel stays immutable!
    res = tools.resolve_decision(
        token,
        True,
        edited_arguments={"message": "رسالة مصححة قبل الإرسال", "channel": "hacked-channel"},
    )
    assert res["ok"] is True and res["decision"] == "approve"
    saved = json.loads(pending_file.read_text(encoding="utf-8"))[token]
    assert saved["arguments"]["message"] == "رسالة مصححة قبل الإرسال"
    assert saved["arguments"]["channel"] == "study-chat"
    assert saved.get("draft_edited_by_user") is True


def test_confirm_discord_send_toggle_gates_discord_send(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVIS_CONFIRM_DISCORD_SEND", "1")
    res = tools.execute_tool("send_discord_message", {"target": "Study Chat", "message": "هيا للدراسة"})
    assert res.get("confirmation_required") is True
    assert res.get("confirmation_token")

