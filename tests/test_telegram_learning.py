import json
from datetime import datetime

import httpx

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


def test_markdown_to_telegram_html_escapes_and_separates_code_cleanly():
    raw = "📌 **الفكرة**: استعمل `kwargs` عندما يكون x < 5\n```python\ndef run(**kwargs):\n    print(kwargs)\n```"
    rendered = tg.markdown_to_telegram_html(raw)
    assert "<b>الفكرة</b>" in rendered
    assert "<code>kwargs</code>" in rendered
    assert "x &lt; 5" in rendered
    assert "<pre>def run(**kwargs):\n    print(kwargs)</pre>" in rendered


def test_simpler_button_and_lower_level_button(tmp_path):
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    allowed = {"8660453656"}
    http = _FakeClient()
    added = le.add_card("بايثون", "kwargs", "شرح تقني صعب", work_dir=tmp_path)
    le.adjust_domain_level("بايثون", level=3, work_dir=tmp_path)
    dom_id = le.find_domain("بايثون", work_dir=tmp_path)["id"]

    r_simpler = tg.process_update(
        {"update_id": 30, "callback_query": {"id": "cb_s", "message": {"chat": {"id": 8660453656}}, "data": f"lrn:simpler:{added['card_id']}"}},
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: "💡 تخيّل ورقة طلبات في مطعم...\n```python\ndef order(**items):\n    pass\n```",
    )
    assert r_simpler["ok"] is True and r_simpler["action"] == "learning_reexplained"
    sent_payload = [p for m, p in http.calls if m == "sendMessage"][-1]
    assert sent_payload.get("parse_mode") == "HTML"
    assert "<pre>" in sent_payload["text"]

    r_down = tg.process_update(
        {"update_id": 31, "callback_query": {"id": "cb_d", "message": {"chat": {"id": 8660453656}}, "data": f"lrn:down:{dom_id}"}},
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
    )
    assert r_down["ok"] is True and r_down["action"] == "learning_level_lowered" and r_down["level"] == 2


def test_quiz_session_expires_after_ttl_and_reply_to_old_quiz_restores_it(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conv.sqlite3")
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    allowed = {"8660453656"}
    http = _FakeClient()

    added = le.add_card("بايثون", "kwargs", "شرح مبسط", quiz_delay_hours=0.0, work_dir=tmp_path)
    r_quiz = tg.process_update(
        {"update_id": 40, "callback_query": {"id": "cb_q", "message": {"chat": {"id": 8660453656}}, "data": f"lrn:quiz:{added['card_id']}"}},
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({"question": "لماذا نستعمل kwargs؟", "options": [], "correct_answer": "لتمرير معاملات مسماة مرنة"}, ensure_ascii=False),
    )
    quiz_msg_id = r_quiz["sent"]["message_id"]

    # Force expiry (simulate 20 minutes passing without answering)
    with le._connect(tmp_path) as conn:
        conn.execute("UPDATE learning_sessions SET expires_at = 1.0 WHERE chat_id = '8660453656'")

    # 1. Normal message after expiry is NOT hijacked by the old quiz -> runs normal command!
    ran = []
    r_cmd = tg.process_update(
        {"update_id": 41, "message": {"chat": {"id": 8660453656}, "text": "افتح ديسكورد"}},
        token=token,
        allowed_chat_ids=allowed,
        run_task_fn=lambda t: ran.append(t) or {"ok": True, "message": "تم فتح ديسكورد."},
        client=http,
        work_dir=tmp_path,
    )
    assert r_cmd["action"] == "task_executed" and ran == ["افتح ديسكورد"]

    # 2. Swiping Reply on the old quiz message hours later restores & grades it!
    r_reply = tg.process_update(
        {
            "update_id": 42,
            "message": {
                "chat": {"id": 8660453656},
                "text": "لتمرير معاملات بأسمائها بدون عدد ثابت",
                "reply_to_message": {"message_id": quiz_msg_id},
            },
        },
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({"verdict": "mastered", "feedback": "ممتاز!", "followup_question": ""}, ensure_ascii=False),
    )
    assert r_reply["ok"] is True and r_reply["action"] == "learning_evaluated" and r_reply["verdict"] == "mastered"


def test_expired_quiz_snoozes_card_and_does_not_spam_every_15_minutes(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_LEARN_AUTOPILOT", "1")
    monkeypatch.setenv("JARVIS_LEARN_MORNING_HOUR", "23")
    monkeypatch.setenv("JARVIS_LEARN_EVENING_HOUR", "23")
    monkeypatch.setenv("JARVIS_LEARN_SNOOZE_HOURS", "4")
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    allowed = {"8660453656"}
    http = _FakeClient()

    base_ts = datetime(2026, 12, 14, 15, 0).timestamp()
    added = le.add_card("علي بابا", "DDP vs FOB", "في DDP يتحمل المورد الشحن والديوانة.", quiz_delay_hours=0.0, now=base_ts, work_dir=tmp_path)

    # First scheduler tick sends the quiz once
    tick1 = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=base_ts + 60,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({
            "question": "أي شرط يشمل الديوانة؟",
            "options": ["FOB", "DDP", "EXW", "CIF"],
            "correct_index": 1,
            "correct_answer": "DDP",
        }, ensure_ascii=False),
    )
    assert tick1["action"] == "scheduled_quiz_sent"
    assert tick1["card_id"] == added["card_id"]

    # 20 minutes later: active session expires -> card MUST be snoozed for 4 hours (NOT re-sent immediately!)
    tick2 = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=base_ts + 60 + 20 * 60,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: (_ for _ in ()).throw(AssertionError("Must not generate a duplicate quiz after TTL expiry!")),
    )
    assert tick2["action"] == "idle"

    # 3 hours later: still snoozed
    tick3 = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=base_ts + 60 + 3 * 3600,
        client=http,
        work_dir=tmp_path,
    )
    assert tick3["action"] == "idle"


def test_mcq_button_binds_to_message_id_clears_keyboard_and_blocks_double_click(tmp_path):
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    allowed = {"8660453656"}
    http = _FakeClient()

    added = le.add_card("علي بابا", "DDP vs FOB", "DDP يشمل الشحن والديوانة.", quiz_delay_hours=0.0, work_dir=tmp_path)
    # 1. Start an MCQ quiz and record its Telegram message_id
    r_mcq = tg.process_update(
        {"update_id": 50, "callback_query": {"id": "cb_m1", "message": {"chat": {"id": 8660453656}, "message_id": 500}, "data": f"lrn:quiz:{added['card_id']}"}},
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({
            "question": "أي مصطلح يعني التسليم مع الديوانة؟",
            "options": ["FOB", "DDP", "EXW", "CIF"],
            "correct_index": 1,
            "correct_answer": "DDP",
        }, ensure_ascii=False),
    )
    mcq_msg_id = r_mcq["sent"]["message_id"]

    # 2. Even if another fill_blank session overwrote active session, clicking B) DDP on mcq_msg_id grades mcq_msg_id deterministically (0 LLM calls!)
    le.create_quiz_for_card(
        added["card_id"],
        chat_id="8660453656",
        mode="fill_blank",
        generate=lambda _p: json.dumps({"question": "أكمل الفراغ: ___", "options": [], "correct_answer": "DDP"}, ensure_ascii=False),
        work_dir=tmp_path,
    )
    r_click = tg.process_update(
        {
            "update_id": 51,
            "callback_query": {
                "id": "cb_opt1",
                "from": {"id": 8660453656},
                "message": {"chat": {"id": 8660453656}, "message_id": mcq_msg_id},
                "data": "lrn:opt:1",
            },
        },
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: (_ for _ in ()).throw(AssertionError("Deterministic MCQ match must not call LLM!")),
    )
    assert r_click["ok"] is True and r_click["verdict"] == "mastered" and r_click["finished"] is True
    assert any(m == "editMessageReplyMarkup" and p.get("message_id") == mcq_msg_id for m, p in http.calls)

    # 3. Clicking that same button a second time is rejected cleanly without calling LLM
    r_double = tg.process_update(
        {
            "update_id": 52,
            "callback_query": {
                "id": "cb_opt2",
                "from": {"id": 8660453656},
                "message": {"chat": {"id": 8660453656}, "message_id": mcq_msg_id},
                "data": "lrn:opt:1",
            },
        },
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: (_ for _ in ()).throw(AssertionError("Already-answered button must not call LLM!")),
    )
    assert r_double["ok"] is False and r_double["action"] == "learning_already_answered"


def test_dedicated_learning_bot_and_assistant_bot_stay_strictly_isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conv.sqlite3")
    main_tok = "111111111:AAH_main_bot_token_placeholder_1234"
    learn_tok = "222222222:AAH_learn_bot_token_placeholder_567"
    allowed = {"8660453656"}
    http = _FakeClient()

    # Separate offset files per role
    tg.save_offset(100, work_dir=tmp_path, role="assistant")
    tg.save_offset(999, work_dir=tmp_path, role="learning")
    assert tg.load_offset(work_dir=tmp_path, role="assistant") == 100
    assert tg.load_offset(work_dir=tmp_path, role="learning") == 999

    # Active quiz exists in learning DB
    added = le.add_card("علي بابا", "DDP", "شرح DDP", quiz_delay_hours=0.0, work_dir=tmp_path)
    le.create_quiz_for_card(
        added["card_id"],
        chat_id="8660453656",
        mode="fill_blank",
        generate=lambda _p: json.dumps({"question": "أكمل: ___", "options": [], "correct_answer": "DDP"}, ensure_ascii=False),
        work_dir=tmp_path,
    )

    # 1. Main bot (role="assistant") NEVER hijacks user commands for quizzes & redirects /learn
    ran = []
    r_main_cmd = tg.process_update(
        {"update_id": 60, "message": {"chat": {"id": 8660453656}, "text": "افتح ديسكورد"}},
        token=main_tok,
        allowed_chat_ids=allowed,
        role="assistant",
        run_task_fn=lambda t: ran.append(t) or {"ok": True, "message": "تم فتح ديسكورد."},
        client=http,
        work_dir=tmp_path,
    )
    assert r_main_cmd["action"] == "task_executed" and ran == ["افتح ديسكورد"]

    r_main_learn = tg.process_update(
        {"update_id": 61, "message": {"chat": {"id": 8660453656}, "text": "/learn علي بابا"}},
        token=main_tok,
        allowed_chat_ids=allowed,
        role="assistant",
        client=http,
        work_dir=tmp_path,
    )
    assert r_main_learn["action"] == "redirected_to_learning_bot"

    # 2. Learning bot (role="learning") grades the active quiz cleanly...
    r_learn_ans = tg.process_update(
        {"update_id": 62, "message": {"chat": {"id": 8660453656}, "text": "DDP"}},
        token=learn_tok,
        allowed_chat_ids=allowed,
        role="learning",
        run_task_fn=lambda _t: (_ for _ in ()).throw(AssertionError("Learning bot must never execute PC tasks!")),
        learn_generate_fn=lambda _p: json.dumps({"verdict": "mastered", "feedback": "ممتاز!", "followup_question": ""}, ensure_ascii=False),
        client=http,
        work_dir=tmp_path,
    )
    assert r_learn_ans["ok"] is True and r_learn_ans["action"] == "learning_evaluated" and r_learn_ans["finished"] is True

    # 3. ...and idle chat in the learning bot NEVER runs PC commands!
    r_learn_idle = tg.process_update(
        {"update_id": 63, "message": {"chat": {"id": 8660453656}, "text": "أغلق النوتباد"}},
        token=learn_tok,
        allowed_chat_ids=allowed,
        role="learning",
        run_task_fn=lambda _t: (_ for _ in ()).throw(AssertionError("Learning bot must never execute PC tasks!")),
        client=http,
        work_dir=tmp_path,
    )
    assert r_learn_idle["ok"] is True and r_learn_idle["action"] == "learning_idle_hint"

    # 4. Outbound lesson helper automatically chooses TELEGRAM_LEARN_BOT_TOKEN when configured
    monkeypatch.setattr(tg, "get_telegram_bot_token", lambda: main_tok)
    monkeypatch.setattr(tg, "get_telegram_learn_bot_token", lambda: learn_tok)
    seen_urls = []

    class _UrlCaptureClient(_FakeClient):
        def post(self, url, json=None, timeout=None):
            seen_urls.append(url)
            return super().post(url, json=json, timeout=timeout)

    tg.send_lesson_card_to_telegram(
        {"card_id": added["card_id"], "domain": "علي بابا", "level": 1, "title": "DDP", "content": "شرح"},
        "8660453656",
        allowed_chat_ids=allowed,
        client=_UrlCaptureClient(),
        work_dir=tmp_path,
    )
    assert seen_urls and f"/bot{learn_tok}/sendMessage" in seen_urls[-1]


def test_daily_lesson_outbox_retries_after_network_failure_without_double_llm_or_premature_quiz(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_LEARN_AUTOPILOT", "1")
    monkeypatch.setenv("JARVIS_LEARN_MORNING_HOUR", "10")
    monkeypatch.setenv("JARVIS_LEARN_EVENING_HOUR", "20")
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    allowed = {"8660453656"}

    class _FlakyClient(_FakeClient):
        def __init__(self):
            super().__init__()
            self.fail = True

        def post(self, url, json=None, timeout=None):
            if self.fail and url.endswith("/sendMessage"):
                raise httpx.ConnectError("simulated Wi-Fi blink")
            return super().post(url, json=json, timeout=timeout)

    http = _FlakyClient()
    gen_calls = []

    def gen_lesson(_prompt: str) -> str:
        gen_calls.append(1)
        return json.dumps({
            "title": "عزم القصور الذاتي",
            "content": "شرح واضح ومباشر لمفهوم عزم القصور الذاتي في ميكانيك الأجسام الصلبة.",
        }, ensure_ascii=False)

    t0 = datetime(2026, 12, 16, 10, 5).timestamp()

    # 1. Network down during morning lesson -> queued in outbox, last_daily_lesson_date NOT stamped!
    r1 = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=t0,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=gen_lesson,
    )
    assert r1["ok"] is False
    assert r1["action"] == "daily_lesson_queued_for_retry"
    card_id = r1["card_id"]
    assert le.get_meta("last_daily_lesson_date", work_dir=tmp_path) == ""
    assert le.get_meta("pending_daily_lesson_card_id", work_dir=tmp_path) == str(card_id)
    assert len(gen_calls) == 1

    # 2. Even 5 hours later while network is STILL down, NEVER quizzes the undelivered card!
    r2 = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=t0 + 5 * 3600,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=gen_lesson,
    )
    assert r2["ok"] is False
    assert r2["action"] == "daily_lesson_delivery_failed"
    assert len(gen_calls) == 1  # zero extra LLM calls!

    # 3. Network returns -> outbox delivers the exact same card, stamps date, and resets 4h quiz delay from NOW!
    http.fail = False
    t_deliver = t0 + 5 * 3600 + 60
    r3 = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=t_deliver,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=gen_lesson,
    )
    assert r3["ok"] is True
    assert r3["action"] == "daily_lesson_sent"
    assert r3.get("retried") is True
    assert r3["card_id"] == card_id
    assert len(gen_calls) == 1  # still 0 extra LLM calls!
    assert le.get_meta("pending_daily_lesson_card_id", work_dir=tmp_path) == ""
    assert le.get_meta("last_daily_lesson_date", work_dir=tmp_path) == "2026-12-16"
    card_after = le.get_card(card_id, work_dir=tmp_path)
    assert card_after is not None and card_after["next_review_at"] >= t_deliver + 3.9 * 3600


