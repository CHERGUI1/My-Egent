"""Tests for two-wall PIN-gated Telegram remote file delivery."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import httpx
import pytest

import folder_policy
import tools
from modules.core import task_orchestrator
from modules.core import telegram_service as tg


def _mock_telegram_client(recorded: list[dict[str, Any]]) -> httpx.Client:
    """In-memory Telegram Bot API mock handling sendMessage, sendDocument, deleteMessage, etc."""
    seq = {"msg_id": 100}

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        entry: dict[str, Any] = {"method": method, "url": str(request.url)}
        if request.headers.get("content-type", "").startswith("application/json"):
            entry["json"] = json.loads(request.content.decode("utf-8"))
        else:
            entry["content_bytes"] = request.content
            entry["content_type"] = request.headers.get("content-type", "")
        recorded.append(entry)

        if method in {"sendMessage", "sendDocument"}:
            seq["msg_id"] += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": seq["msg_id"]}})
        return httpx.Response(200, json={"ok": True, "result": True})

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    # Place granted/ungranted test folders outside AppData so EXCLUDED_DIRECTORIES ("appdata") does not block them.
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as sandbox_dir:
        sandbox = Path(sandbox_dir)
        granted_dir = sandbox / "granted_desktop"
        granted_dir.mkdir(parents=True, exist_ok=True)
        ungranted_dir = sandbox / "private_ungranted"
        ungranted_dir.mkdir(parents=True, exist_ok=True)

        monkeypatch.setenv("JARVIS_WORK_DIR", str(work_dir))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: tmp_path / "local" / "JARVIS" / "folder-permissions.json")
        monkeypatch.setattr("tools_files.WORK_DIR", work_dir)
        monkeypatch.setattr("tools_files.get_desktop_path", lambda: granted_dir)
        monkeypatch.setattr("tools_files._approved_roots", lambda: [granted_dir])
        monkeypatch.setenv("JARVIS_FILE_SEND_PIN", "482913")
        folder_policy.add_grant(str(granted_dir), "read_write")
        tg.reset_pin_gate_state()

        yield {
            "work_dir": work_dir,
            "granted": granted_dir,
            "ungranted": ungranted_dir,
            "tmp": tmp_path,
        }
        tg.reset_pin_gate_state()


def test_fail_closed_when_pin_not_configured(isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVIS_FILE_SEND_PIN", "")
    monkeypatch.setattr("config.get_secret", lambda name, default="": "")
    sample = isolated_env["granted"] / "دعاء.txt"
    sample.write_text("اللهم بارك", encoding="utf-8")

    recorded: list[dict[str, Any]] = []
    with _mock_telegram_client(recorded) as client:
        res = tg.request_telegram_file_send(
            str(sample),
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            client=client,
            work_dir=isolated_env["work_dir"],
        )

    assert res["ok"] is False
    assert res.get("pin_not_configured") is True
    assert recorded == []


def test_wall1_refuses_ungranted_and_protected_without_panel_card(isolated_env: dict[str, Path]) -> None:
    secret_file = isolated_env["ungranted"] / "notes.txt"
    secret_file.write_text("private notes", encoding="utf-8")
    env_file = isolated_env["granted"] / ".env"
    env_file.write_text("SECRET=1", encoding="utf-8")

    recorded: list[dict[str, Any]] = []
    with _mock_telegram_client(recorded) as client:
        res_ungranted = tg.request_telegram_file_send(
            str(secret_file),
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            client=client,
            work_dir=isolated_env["work_dir"],
        )
        res_protected = tg.request_telegram_file_send(
            str(env_file),
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            client=client,
            work_dir=isolated_env["work_dir"],
        )

    assert res_ungranted["ok"] is False
    assert res_ungranted.get("folder_not_granted") is True
    assert res_protected["ok"] is False
    assert res_protected.get("protected_path") is True
    assert folder_policy.list_access_requests() == []
    assert recorded == []


def test_stem_match_and_correct_pin_deletes_pin_message_and_uploads_document(isolated_env: dict[str, Path]) -> None:
    sample = isolated_env["granted"] / "دعاء.txt"
    sample.write_text("بسم الله الرحمن الرحيم", encoding="utf-8")

    recorded: list[dict[str, Any]] = []
    task_called: list[str] = []

    with _mock_telegram_client(recorded) as client:
        req = tg.request_telegram_file_send(
            "دعاء",
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            client=client,
            now=1_000.0,
            work_dir=isolated_env["work_dir"],
        )
        assert req["ok"] is True
        assert req["awaiting_pin"] is True
        assert req["filename"] == "دعاء.txt"
        assert recorded[-1]["method"] == "sendMessage"
        markup = recorded[-1]["json"]["reply_markup"]
        assert markup["inline_keyboard"][0][0]["callback_data"] == "pin:cancel"

        reply_update = {
            "update_id": 501,
            "message": {
                "message_id": 777,
                "chat": {"id": 8660453656},
                "text": "482913",
            },
        }
        out = tg.process_update(
            reply_update,
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            role="assistant",
            run_task_fn=lambda q: (task_called.append(q) or {"ok": True}),
            client=client,
            work_dir=isolated_env["work_dir"],
            now=1_030.0,
        )

    assert out["ok"] is True
    assert out["action"] == "pin_approved_file_sent"
    assert out["pin_message_deleted"] is True
    assert task_called == []

    methods = [item["method"] for item in recorded]
    assert "deleteMessage" in methods
    assert "sendDocument" in methods
    del_call = next(item for item in recorded if item["method"] == "deleteMessage")
    assert del_call["json"] == {"chat_id": "8660453656", "message_id": 777}
    doc_call = next(item for item in recorded if item["method"] == "sendDocument")
    assert "بسم الله الرحمن الرحيم".encode("utf-8") in doc_call["content_bytes"]

    # Security invariant: PIN must NEVER appear anywhere in background_events.jsonl.
    log_text = (isolated_env["work_dir"] / "background_events.jsonl").read_text(encoding="utf-8")
    assert "482913" not in log_text
    assert "file_sent_via_pin" in log_text
    assert "document_sent" in log_text


def test_wrong_pin_three_times_triggers_15_min_lockout_and_toast(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = isolated_env["granted"] / "report.txt"
    sample.write_text("hello world", encoding="utf-8")

    toasts: list[tuple[str, str]] = []
    monkeypatch.setattr("notifier.notify", lambda title, msg: toasts.append((title, msg)))

    recorded: list[dict[str, Any]] = []
    with _mock_telegram_client(recorded) as client:
        req = tg.request_telegram_file_send(
            str(sample),
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            client=client,
            now=2_000.0,
            work_dir=isolated_env["work_dir"],
        )
        assert req["ok"] is True

        for idx, wrong in enumerate(("111111", "222222", "333333"), start=1):
            res = tg.process_update(
                {
                    "update_id": 600 + idx,
                    "message": {"message_id": 800 + idx, "chat": {"id": 8660453656}, "text": wrong},
                },
                token="123:TEST",
                allowed_chat_ids={"8660453656"},
                role="assistant",
                client=client,
                work_dir=isolated_env["work_dir"],
                now=2_010.0 + idx,
            )
            assert res["ok"] is False
            assert res["pin_message_deleted"] is True
            if idx < 3:
                assert res["action"] == "pin_wrong_attempt"
                assert res["remaining"] == 3 - idx
            else:
                assert res["action"] == "pin_lockout_triggered"

        # New request during 15-minute lockout must be blocked.
        blocked = tg.request_telegram_file_send(
            str(sample),
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            client=client,
            now=2_500.0,
            work_dir=isolated_env["work_dir"],
        )
        assert blocked["ok"] is False
        assert blocked.get("pin_locked") is True

        # After 15 minutes (900s), requests work again.
        unblocked = tg.request_telegram_file_send(
            str(sample),
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            client=client,
            now=3_000.0,
            work_dir=isolated_env["work_dir"],
        )
        assert unblocked["ok"] is True

    assert len(toasts) == 1
    assert not any(item["method"] == "sendDocument" for item in recorded)


def test_cancel_button_and_expiry_do_not_hijack_chat(isolated_env: dict[str, Path]) -> None:
    sample = isolated_env["granted"] / "note.txt"
    sample.write_text("data", encoding="utf-8")

    recorded: list[dict[str, Any]] = []
    with _mock_telegram_client(recorded) as client:
        tg.request_telegram_file_send(
            str(sample),
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            client=client,
            now=5_000.0,
            work_dir=isolated_env["work_dir"],
        )
        cancel_res = tg.process_update(
            {
                "update_id": 701,
                "callback_query": {
                    "id": "cb-1",
                    "data": "pin:cancel",
                    "message": {"message_id": 101, "chat": {"id": 8660453656}},
                },
            },
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            role="assistant",
            client=client,
            work_dir=isolated_env["work_dir"],
            now=5_005.0,
        )
        assert cancel_res["ok"] is True
        assert cancel_res["action"] == "pin_cancelled"

        # Stage another challenge, let it expire (> 120s), then send normal text -> reaches run_task!
        tg.request_telegram_file_send(
            str(sample),
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            client=client,
            now=6_000.0,
            work_dir=isolated_env["work_dir"],
        )
        seen_tasks: list[str] = []
        normal_res = tg.process_update(
            {
                "update_id": 702,
                "message": {"message_id": 900, "chat": {"id": 8660453656}, "text": "مرحباً جارفيس"},
            },
            token="123:TEST",
            allowed_chat_ids={"8660453656"},
            role="assistant",
            run_task_fn=lambda q: (seen_tasks.append(q) or {"ok": True, "message": "أهلاً!"}),
            client=client,
            work_dir=isolated_env["work_dir"],
            now=6_200.0,
        )
        assert normal_res["ok"] is True
        assert seen_tasks == ["مرحباً جارفيس"]


def test_tool_registered_and_selected_for_arabic_file_send_prompts() -> None:
    decl_names = {
        decl["name"]
        for group in tools.TOOL_DECLARATIONS
        for decl in group.get("function_declarations", [])
    }
    assert "send_telegram_file" in decl_names
    assert "send_telegram_file" in tools._VOICE_TOOL_NAMES
    assert "send_telegram_file" in task_orchestrator.TOOL_CATEGORIES["telegram"]
    assert "send_telegram_file" in task_orchestrator.TOOL_CATEGORIES["files"]

    _, allowed_explicit = task_orchestrator._selected_tool_declarations("أرسل لي ملف دعاء")
    _, allowed_followup = task_orchestrator._selected_tool_declarations("أرسله لي")
    assert "send_telegram_file" in allowed_explicit
    assert "send_telegram_file" in allowed_followup
