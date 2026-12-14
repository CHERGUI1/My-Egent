import json

import conversation_history as history
from modules.core import telegram_service as tg
from modules.core.background_log import background_log_path, read_recent_background_events


class _FakeResponse:
    def __init__(self, payload, status_code=200, content=b""):
        self._payload = payload
        self.status_code = status_code
        self.content = content

    def json(self):
        return self._payload


class _FakeHttpClient:
    def __init__(self, responses=None, fail_exc=None):
        self.responses = list(responses or [])
        self.fail_exc = fail_exc
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append(("POST", url, json))
        if self.fail_exc is not None:
            raise self.fail_exc
        if self.responses:
            return self.responses.pop(0)
        return _FakeResponse({"ok": True, "result": {"message_id": 101}})


def test_pairing_mode_refuses_command_execution_and_replies_with_chat_id(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conv.sqlite3")
    sent = []
    ran = []

    res = tg.process_update(
        {"update_id": 1, "message": {"chat": {"id": 987654}, "text": "delete everything"}},
        token="123456789:AAH_abcdefghijklmnopqrstuvwxyz12345",
        allowed_chat_ids=set(),
        run_task_fn=lambda t: ran.append(t) or {"ok": True},
        send_fn=lambda txt, cid, allow_pairing=False: sent.append((txt, cid, allow_pairing)) or {"ok": True, "message_id": 1},
        work_dir=tmp_path,
    )

    assert res["action"] == "pairing_hint"
    assert ran == []
    assert len(sent) == 1
    assert "987654" in sent[0][0]
    assert sent[0][2] is True
    events = read_recent_background_events(component="telegram", work_dir=tmp_path)
    assert any(ev["event"] == "pairing_hint" for ev in events)


def test_unauthorized_chat_id_is_blocked_and_logged(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conv.sqlite3")
    ran = []
    sent = []

    res = tg.process_update(
        {"update_id": 2, "message": {"chat": {"id": 111111}, "text": "open notepad"}},
        token="123456789:AAH_abcdefghijklmnopqrstuvwxyz12345",
        allowed_chat_ids={"987654"},
        run_task_fn=lambda t: ran.append(t) or {"ok": True},
        send_fn=lambda txt, cid, allow_pairing=False: sent.append((txt, cid)) or {"ok": True},
        work_dir=tmp_path,
    )

    assert res["ok"] is False
    assert res["action"] == "unauthorized_blocked"
    assert ran == [] and sent == []
    events = read_recent_background_events(component="telegram", work_dir=tmp_path)
    assert any(ev["event"] == "unauthorized_chat_blocked" and ev["ok"] is False for ev in events)


def test_authorized_text_runs_via_single_orchestrator_and_saves_shared_history(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conv.sqlite3")
    fake_http = _FakeHttpClient([
        _FakeResponse({"ok": True, "result": True}),  # sendChatAction
        _FakeResponse({"ok": True, "result": {"message_id": 555}}),  # sendMessage
    ])
    received_tasks = []

    def fake_run(task):
        received_tasks.append(task)
        return {"ok": True, "message": "تم فتح الملف بنجاح.", "provider": "Gemini", "model": "gemini-3.8-flash"}

    res = tg.process_update(
        {"update_id": 3, "message": {"chat": {"id": 987654}, "text": "اقرأ ملف الملاحظات"}},
        token="123456789:AAH_abcdefghijklmnopqrstuvwxyz12345",
        allowed_chat_ids={"987654"},
        run_task_fn=fake_run,
        client=fake_http,
        work_dir=tmp_path,
    )

    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["sent"]["message_id"] == 555
    assert received_tasks == ["اقرأ ملف الملاحظات"]

    turns = history.list_turns(limit=10)["turns"]
    assert len(turns) == 1
    assert turns[0]["channel"] == "telegram"
    assert turns[0]["user_text"] == "اقرأ ملف الملاحظات"
    assert "تم فتح الملف بنجاح." in turns[0]["assistant_text"]

    events = read_recent_background_events(component="telegram", work_dir=tmp_path)
    event_names = [ev["event"] for ev in events]
    assert "message_received" in event_names
    assert "task_completed" in event_names
    assert "message_sent" in event_names


def test_authorized_voice_note_is_transcribed_and_executed(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conv.sqlite3")
    fake_http = _FakeHttpClient([
        _FakeResponse({"ok": True, "result": True}),  # sendChatAction (voice)
        _FakeResponse({"ok": True, "result": True}),  # sendChatAction (task)
        _FakeResponse({"ok": True, "result": {"message_id": 777}}),  # sendMessage
    ])
    ran = []

    res = tg.process_update(
        {
            "update_id": 4,
            "message": {
                "chat": {"id": 987654},
                "voice": {"file_id": "file_abc", "mime_type": "audio/ogg"},
            },
        },
        token="123456789:AAH_abcdefghijklmnopqrstuvwxyz12345",
        allowed_chat_ids={"987654"},
        download_fn=lambda _tok, _fid: (b"OggSfake", "audio/ogg", ""),
        transcribe_fn=lambda _raw, _mime: {"ok": True, "text": "شنو الطقس في طنجة؟", "model": "gemini-3.5-flash-lite"},
        run_task_fn=lambda task: ran.append(task) or {"ok": True, "message": "21 درجة ومشمس."},
        client=fake_http,
        work_dir=tmp_path,
    )

    assert res["ok"] is True
    assert ran == ["شنو الطقس في طنجة؟"]
    send_call = [c for c in fake_http.calls if c[1].endswith("/sendMessage")][0]
    assert "🎙️ «شنو الطقس في طنجة؟»" in send_call[2]["text"]
    assert "21 درجة ومشمس." in send_call[2]["text"]


def test_awaiting_confirmation_and_slash_commands(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conv.sqlite3")
    sent = []

    res = tg.process_update(
        {"update_id": 5, "message": {"chat": {"id": 987654}, "text": "احذف الملف"}},
        token="123456789:AAH_abcdefghijklmnopqrstuvwxyz12345",
        allowed_chat_ids={"987654"},
        run_task_fn=lambda _t: {"ok": False, "awaiting_confirmation": True, "message": "بانتظار موافقة اللوحة"},
        send_fn=lambda txt, cid, allow_pairing=False: sent.append(txt) or {"ok": True, "message_id": 10},
        work_dir=tmp_path,
    )
    assert res["status"] == "awaiting_confirmation"
    assert "بانتظار موافقتك" in sent[-1]

    # /logs works without invoking run_task
    called = []
    res_logs = tg.process_update(
        {"update_id": 6, "message": {"chat": {"id": 987654}, "text": "/logs"}},
        token="123456789:AAH_abcdefghijklmnopqrstuvwxyz12345",
        allowed_chat_ids={"987654"},
        run_task_fn=lambda t: called.append(t) or {"ok": True},
        send_fn=lambda txt, cid, allow_pairing=False: sent.append(txt) or {"ok": True, "message_id": 11},
        work_dir=tmp_path,
    )
    assert res_logs["action"] == "slash_command"
    assert called == []
    assert "آخر أحداث الخلفية" in sent[-1]


def test_outbound_blocks_stranger_chunks_long_text_and_never_leaks_token(tmp_path):
    secret_token = "999888777:AAH_superSecretBotTokenValue123456"
    blocked = tg.send_telegram_message(
        "hello",
        chat_id="555",
        token=secret_token,
        allowed_chat_ids={"987654"},
        work_dir=tmp_path,
    )
    assert blocked["ok"] is False

    # Long text splits into multiple messages and returns verified IDs
    fake_http = _FakeHttpClient([
        _FakeResponse({"ok": True, "result": {"message_id": 201}}),
        _FakeResponse({"ok": True, "result": {"message_id": 202}}),
    ])
    long_text = ("سطر مهم جداً " * 300) + "\n" + ("نهاية التقرير " * 200)
    sent = tg.send_telegram_message(
        long_text,
        chat_id="987654",
        token=secret_token,
        allowed_chat_ids={"987654"},
        client=fake_http,
        work_dir=tmp_path,
    )
    assert sent["ok"] is True
    assert sent["message_ids"] == [201, 202]
    assert sent["message_id"] == 202

    # Network exception must never leak the bot token into return value or background log
    failing_http = _FakeHttpClient(fail_exc=RuntimeError(f"POST https://api.telegram.org/bot{secret_token}/sendMessage failed"))
    failed = tg.send_telegram_message(
        "ping",
        chat_id="987654",
        token=secret_token,
        allowed_chat_ids={"987654"},
        client=failing_http,
        work_dir=tmp_path,
    )
    assert failed["ok"] is False
    assert secret_token not in failed["error"]
    raw_log = background_log_path(tmp_path).read_text(encoding="utf-8")
    assert secret_token not in raw_log


def test_offset_persistence_round_trip(tmp_path):
    assert tg.load_offset(tmp_path) == 0
    tg.save_offset(4242, tmp_path)
    assert tg.load_offset(tmp_path) == 4242
    raw = json.loads((tmp_path / "telegram_state.json").read_text(encoding="utf-8"))
    assert raw["last_update_id"] == 4242


def test_telegram_wired_into_main_and_voice_tools():
    from pathlib import Path
    import tools

    main_src = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert "telegram_service.start_telegram_service()" in main_src
    assert "telegram_service.stop_telegram_service()" in main_src

    voice_names = {d["name"] for group in tools.VOICE_TOOL_DECLARATIONS for d in group["function_declarations"]}
    assert "send_telegram_message" in voice_names
