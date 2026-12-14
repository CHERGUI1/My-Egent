import json
from datetime import datetime

import conversation_history as history
from modules.core import learning_engine as le
from modules.core import telegram_service as tg


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self):
        self.calls = []
        self._mid = 100

    def post(self, url, json=None, timeout=None):
        self.calls.append((url.rsplit("/", 1)[-1], json))
        if url.endswith("/sendMessage"):
            self._mid += 1
            return _FakeResp({"ok": True, "result": {"message_id": self._mid}})
        return _FakeResp({"ok": True, "result": True})


def test_telegram_learn_button_mcq_and_voice_followup_flow(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conv.sqlite3")
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    allowed = {"8660453656"}
    http = _FakeClient()

    # 1. /learn generates a focused lesson with inline buttons
    r_learn = tg.process_update(
        {"update_id": 10, "message": {"chat": {"id": 8660453656}, "text": "/learn علي بابا"}},
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({"title": "الفرق بين DDP وFOB", "content": "في DDP يتحمل المورد الشحن والديوانة حتى بابك في المغرب."}, ensure_ascii=False),
    )
    assert r_learn["ok"] is True and r_learn["action"] == "learning_lesson_sent"
    card_id = r_learn["card_id"]
    sent_lesson = [p for m, p in http.calls if m == "sendMessage"][-1]
    assert "reply_markup" in sent_lesson
    cb_buttons = [btn["callback_data"] for row in sent_lesson["reply_markup"]["inline_keyboard"] for btn in row]
    assert f"lrn:quiz:{card_id}" in cb_buttons

    # 2. User taps 'اختبرني الآن' button -> MCQ buttons appear
    r_quiz = tg.process_update(
        {
            "update_id": 11,
            "callback_query": {
                "id": "cb_1",
                "from": {"id": 8660453656},
                "message": {"chat": {"id": 8660453656}},
                "data": f"lrn:quiz:{card_id}",
            },
        },
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({
            "question": "في أي شرط شحن يتحمل المورد الديوانة حتى بابك؟",
            "options": ["DDP", "EXW", "FOB", "CIF"],
            "correct_index": 0,
            "correct_answer": "DDP",
        }, ensure_ascii=False),
    )
    assert r_quiz["ok"] is True and r_quiz["action"] == "learning_quiz_started"
    assert any(m == "answerCallbackQuery" for m, _ in http.calls)

    # 3. User taps wrong option B (index 1) -> explanation + follow-up question
    r_wrong = tg.process_update(
        {
            "update_id": 12,
            "callback_query": {
                "id": "cb_2",
                "from": {"id": 8660453656},
                "message": {"chat": {"id": 8660453656}},
                "data": "lrn:opt:1",
            },
        },
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({
            "verdict": "wrong",
            "feedback": "EXW يعني أنت تتحمل كل شيء من باب المصنع، أما DDP فيشمل الديوانة.",
            "followup_question": "إذا عرض عليك مورد سعر EXW، من يدفع الشحن من المصنع للميناء؟",
        }, ensure_ascii=False),
    )
    assert r_wrong["ok"] is True and r_wrong["finished"] is False

    # 4. User answers the follow-up via a VOICE note on Telegram!
    r_voice = tg.process_update(
        {
            "update_id": 13,
            "message": {
                "chat": {"id": 8660453656},
                "voice": {"file_id": "v_123", "mime_type": "audio/ogg"},
            },
        },
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        download_fn=lambda _t, _f: (b"OggSfake", "audio/ogg", ""),
        transcribe_fn=lambda _b, _m: {"ok": True, "text": "أنا كمشتري أدفع الشحن من باب المصنع", "model": "gemini-3.5-flash-lite"},
        learn_generate_fn=lambda _p: json.dumps({
            "verdict": "mastered",
            "feedback": "بالضبط! في EXW المشتري يتحمل النقل من باب المصنع.",
            "followup_question": "",
        }, ensure_ascii=False),
    )
    assert r_voice["ok"] is True and r_voice["action"] == "learning_evaluated"
    assert r_voice["verdict"] == "mastered" and r_voice["finished"] is True
    last_msg = [p for m, p in http.calls if m == "sendMessage"][-1]["text"]
    assert "🎙️ «أنا كمشتري أدفع الشحن من باب المصنع»" in last_msg


def test_unauthorized_callback_and_level_up_button(tmp_path):
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    http = _FakeClient()
    domains = le.list_domains(work_dir=tmp_path)
    dom_id = domains[0]["id"]
    old_level = domains[0]["level"]

    # Stranger blocked
    blocked = tg.process_update(
        {"update_id": 20, "callback_query": {"id": "c0", "message": {"chat": {"id": 999}}, "data": f"lrn:up:{dom_id}"}},
        token=token,
        allowed_chat_ids={"8660453656"},
        client=http,
        work_dir=tmp_path,
    )
    assert blocked["ok"] is False and blocked["action"] == "unauthorized_blocked"

    # Owner raises level
    raised = tg.process_update(
        {"update_id": 21, "callback_query": {"id": "c1", "message": {"chat": {"id": 8660453656}}, "data": f"lrn:up:{dom_id}"}},
        token=token,
        allowed_chat_ids={"8660453656"},
        client=http,
        work_dir=tmp_path,
    )
    assert raised["ok"] is True and raised["level"] == old_level + 1


def test_learning_scheduler_sends_daily_lesson_then_delayed_quiz(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_LEARN_AUTOPILOT", "1")
    monkeypatch.setenv("JARVIS_LEARN_MORNING_HOUR", "10")
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    allowed = {"8660453656"}
    http = _FakeClient()

    morning = datetime(2026, 12, 14, 11, 0).timestamp()
    tick1 = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=morning,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({"title": "Asyncio في main.py", "content": "asyncio.create_task يشغّل المهام بالتوازي دون حجب الحلقة."}, ensure_ascii=False),
    )
    assert tick1["action"] == "daily_lesson_sent"

    # Same hour again -> idle (won't double-send!)
    tick2 = tg.run_learning_scheduler_tick(token=token, allowed_chat_ids=allowed, now=morning + 600, client=http, work_dir=tmp_path)
    assert tick2["action"] == "idle"

    # 5 hours later -> delayed quiz triggers automatically!
    tick3 = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=morning + 5 * 3600,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({"question": "ماذا يفعل asyncio.create_task؟", "options": [], "correct_answer": "يشغّل مهمة في الخلفية"}, ensure_ascii=False),
    )
    assert tick3["action"] == "scheduled_quiz_sent"
