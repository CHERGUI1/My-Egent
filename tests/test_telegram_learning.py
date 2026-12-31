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


def test_telegram_learn_single_button_and_voice_one_shot_grading(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conv.sqlite3")
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    allowed = {"8660453656"}
    http = _FakeClient()

    # 1. /learn creates a clean article with ONE button ('اختبرني الآن')
    r_learn = tg.process_update(
        {"update_id": 10, "message": {"chat": {"id": 8660453656}, "text": "/learn البورصة"}},
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({
            "title": "كيف تسعّر البورصة الشركات",
            "content": "السعر يعكس توقعات المستثمرين للأرباح المستقبلية.",
            "takeaway": "القيمة السوقية تتبع الأرباح المستقبلية المتوقعة.",
        }, ensure_ascii=False),
    )
    assert r_learn["ok"] is True and r_learn["action"] == "learning_lesson_sent"
    card_id = r_learn["card_id"]
    sent_lesson = [p for m, p in http.calls if m == "sendMessage"][-1]
    cb_buttons = [btn["callback_data"] for row in sent_lesson["reply_markup"]["inline_keyboard"] for btn in row]
    assert cb_buttons == [f"lrn:quiz:{card_id}"]

    # 2. Tapping 'اختبرني الآن' asks 1 open scenario question AND consumes the initial check (no 4h nag later!)
    r_quiz = tg.process_update(
        {
            "update_id": 11,
            "callback_query": {
                "id": "cb_1",
                "from": {"id": 8660453656},
                "message": {"chat": {"id": 8660453656}, "message_id": sent_lesson and 101},
                "data": f"lrn:quiz:{card_id}",
            },
        },
        token=token,
        allowed_chat_ids=allowed,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({
            "question": "إذا أعلنت شركة عن أرباح عالية اليوم لكنها حذّرت من تراجع المبيعات العام القادم، لماذا قد يهبط السهم؟",
            "correct_answer": "لأن السوق يسعّر التوقعات المستقبلية لا نتائج الماضي فقط.",
        }, ensure_ascii=False),
    )
    assert r_quiz["ok"] is True and r_quiz["action"] == "learning_quiz_started"
    assert le.select_due_initial_check(now=datetime(2099, 1, 1).timestamp(), work_dir=tmp_path) is None

    # 3. User answers by VOICE note -> 1-shot grading succeeds cleanly
    r_voice = tg.process_update(
        {
            "update_id": 12,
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
        transcribe_fn=lambda _b, _m: {"ok": True, "text": "لأن السوق ينظر للمستقبل وتراجع المبيعات القادمة", "model": "gemini-3.5-flash-lite"},
        learn_generate_fn=lambda _p: json.dumps({"understood": True, "feedback": "بالضبط! السوق يسبق الحدث."}, ensure_ascii=False),
    )
    assert r_voice["ok"] is True and r_voice["action"] == "learning_evaluated" and r_voice["finished"] is True
    last_msg = [p for m, p in http.calls if m == "sendMessage"][-1]["text"]
    assert "🎙️ «لأن السوق ينظر للمستقبل وتراجع المبيعات القادمة»" in last_msg


def test_hard_quiz_once_invariant_never_spams_on_ignore_or_skip_or_late_night(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_LEARN_AUTOPILOT", "1")
    monkeypatch.setenv("JARVIS_LEARN_MORNING_HOUR", "10")
    monkeypatch.setenv("JARVIS_LEARN_EVENING_HOUR", "20")
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    allowed = {"8660453656"}
    http = _FakeClient()

    morning = datetime(2026, 12, 14, 10, 30).timestamp()
    # 1. Morning article delivered
    tick1 = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=morning,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({
            "title": "مبدأ التشفير غير المتماثل",
            "content": "يستخدم مفتاحاً عاماً للتشفير ومفتاحاً خاصاً لفك التشفير.",
            "takeaway": "المفتاح العام متاح للجميع والخاص يبقى سرياً.",
        }, ensure_ascii=False),
    )
    assert tick1["action"] == "daily_lesson_sent"

    # 2. Same hour -> idle
    assert tg.run_learning_scheduler_tick(token=token, allowed_chat_ids=allowed, now=morning + 600, client=http, work_dir=tmp_path)["action"] == "idle"

    # 3. 4.5 hours later (15:00) -> ONE gentle delayed check sent
    tick3 = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=morning + 4.5 * 3600,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({
            "question": "إذا أردت إرسال رسالة سرية لصديقك، أي مفتاح تستخدم للتشفير؟",
            "correct_answer": "مفتاحه العام.",
        }, ensure_ascii=False),
    )
    assert tick3["action"] == "scheduled_quiz_sent"

    # 4. User IGNORES it -> 1h, 5h, and evening later it MUST NEVER re-quiz today's article!
    for offset_h in (5.5, 9.5, 10.5):
        res = tg.run_learning_scheduler_tick(
            token=token,
            allowed_chat_ids=allowed,
            now=morning + offset_h * 3600,
            client=http,
            work_dir=tmp_path,
            learn_generate_fn=lambda _p: (_ for _ in ()).throw(AssertionError("Must NEVER nag/re-quiz an ignored article!")),
        )
        assert res["action"] == "idle"

    # 5. Late-night check (>= 22:00) skips silently to 2-day review instead of pinging at midnight
    late_ts = datetime(2026, 12, 15, 22, 30).timestamp()
    late_card = le.add_card("الأمن", "مقال متأخر", "محتوى", quiz_delay_hours=0.0, now=late_ts - 60, work_dir=tmp_path)
    tick_late = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=late_ts,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: (_ for _ in ()).throw(AssertionError("Must not ping at 22:30!")),
    )
    assert tick_late["action"] == "idle"
    refreshed = le.get_card(late_card["card_id"], work_dir=tmp_path)
    assert refreshed is not None and refreshed["initial_quiz_sent"] == 1


def test_evening_memory_refresh_only_picks_older_articles(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_LEARN_AUTOPILOT", "1")
    monkeypatch.setenv("JARVIS_LEARN_MORNING_HOUR", "10")
    monkeypatch.setenv("JARVIS_LEARN_EVENING_HOUR", "20")
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    allowed = {"8660453656"}
    http = _FakeClient()

    evening = datetime(2026, 12, 18, 20, 30).timestamp()
    le.set_meta("last_daily_lesson_date", "2026-12-18", work_dir=tmp_path)

    # An older article from 3 days ago that is now due for memory refresh
    old_card = le.add_card(
        "الذكاء الاصطناعي",
        "آلية الانتباه Attention",
        "تسمح للنموذج بالتركيز على الكلمات الأكثر ارتباطاً في الجملة.",
        state="review",
        initial_quiz_sent=1,
        quiz_delay_hours=0.0,
        now=evening - 3 * 86400,
        work_dir=tmp_path,
    )
    tick = tg.run_learning_scheduler_tick(
        token=token,
        allowed_chat_ids=allowed,
        now=evening,
        client=http,
        work_dir=tmp_path,
        learn_generate_fn=lambda _p: json.dumps({
            "question": "كيف تساعد آلية Attention النموذج في فهم جملة طويلة؟",
            "correct_answer": "بربط الكلمات المهمة ببعضها مباشرة بغض النظر عن المسافة.",
        }, ensure_ascii=False),
    )
    assert tick["ok"] is True and tick["action"] == "evening_review_sent" and tick["card_id"] == old_card["card_id"]
    sent_text = [p for m, p in http.calls if m == "sendMessage"][-1]["text"]
    assert "إنعاش ذاكرة" in sent_text


def test_dedicated_learning_bot_and_assistant_bot_stay_strictly_isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conv.sqlite3")
    main_tok = "111111111:AAH_main_bot_token_placeholder_1234"
    learn_tok = "222222222:AAH_learn_bot_token_placeholder_567"
    allowed = {"8660453656"}
    http = _FakeClient()

    tg.save_offset(100, work_dir=tmp_path, role="assistant")
    tg.save_offset(999, work_dir=tmp_path, role="learning")
    assert tg.load_offset(work_dir=tmp_path, role="assistant") == 100
    assert tg.load_offset(work_dir=tmp_path, role="learning") == 999

    added = le.add_card("الشبكات", "TCP vs UDP", "TCP يضمن الترتيب والوصول.", work_dir=tmp_path)
    quiz = le.create_quiz_for_card(
        added["card_id"],
        chat_id="8660453656",
        generate=lambda _p: json.dumps({"question": "لماذا تفضل الألعاب UDP؟", "correct_answer": "أسرع وأقل تأخيراً."}, ensure_ascii=False),
        work_dir=tmp_path,
    )
    le.register_quiz_message("8660453656", 777, quiz, work_dir=tmp_path)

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
        {"update_id": 61, "message": {"chat": {"id": 8660453656}, "text": "/learn الشبكات"}},
        token=main_tok,
        allowed_chat_ids=allowed,
        role="assistant",
        client=http,
        work_dir=tmp_path,
    )
    assert r_main_learn["action"] == "redirected_to_learning_bot"

    # 2. Learning bot grades the pending question cleanly
    r_learn_ans = tg.process_update(
        {"update_id": 62, "message": {"chat": {"id": 8660453656}, "text": "لأنه أسرع بدون انتظار إعادة الإرسال"}},
        token=learn_tok,
        allowed_chat_ids=allowed,
        role="learning",
        run_task_fn=lambda _t: (_ for _ in ()).throw(AssertionError("Learning bot must never execute PC tasks!")),
        learn_generate_fn=lambda _p: json.dumps({"understood": True, "feedback": "ممتاز!"}, ensure_ascii=False),
        client=http,
        work_dir=tmp_path,
    )
    assert r_learn_ans["ok"] is True and r_learn_ans["action"] == "learning_evaluated" and r_learn_ans["finished"] is True

    # 3. Idle PC command in learning bot NEVER runs PC commands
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

    # 4. Follow-up deep-dive question in learning bot extends the current topic cleanly (multi-turn!)
    captured_prompts: list[str] = []

    def _fake_tutor(prompt: str) -> str:
        captured_prompts.append(prompt)
        return "يحدث **BGP Hijacking** عندما يعلن `AS` خبيث عن مسار أقصر لشبكة لا يملكها مثل <test>."

    r_followup = tg.process_update(
        {"update_id": 64, "message": {"chat": {"id": 8660453656}, "text": "كيف يحدث BGP Hijacking بالتفصيل؟"}},
        token=learn_tok,
        allowed_chat_ids=allowed,
        role="learning",
        run_task_fn=lambda _t: (_ for _ in ()).throw(AssertionError("Follow-up tutor must not run PC tasks!")),
        learn_generate_fn=_fake_tutor,
        client=http,
        work_dir=tmp_path,
    )
    assert r_followup["ok"] is True and r_followup["action"] == "learning_followup_answered"
    assert captured_prompts and "UDP" in captured_prompts[0]
    last_sent_text = [payload["text"] for method, payload in http.calls if method == "sendMessage"][-1]
    assert "<b>BGP Hijacking</b>" in last_sent_text
    assert "<code>AS</code>" in last_sent_text
    assert "&lt;test&gt;" in last_sent_text

    # Second turn remembers the previous Q&A in the rolling thread!
    r_followup2 = tg.process_update(
        {"update_id": 65, "message": {"chat": {"id": 8660453656}, "text": "وكيف نمنعه بـ RPKI؟"}},
        token=learn_tok,
        allowed_chat_ids=allowed,
        role="learning",
        run_task_fn=lambda _t: (_ for _ in ()).throw(AssertionError("Follow-up tutor must not run PC tasks!")),
        learn_generate_fn=_fake_tutor,
        client=http,
        work_dir=tmp_path,
    )
    assert r_followup2["ok"] is True and r_followup2["action"] == "learning_followup_answered"
    assert len(captured_prompts) == 2 and "BGP Hijacking" in captured_prompts[1]


def test_multiday_unexpired_quizzes_and_isolated_per_card_reply_threads(monkeypatch, tmp_path):
    """Returning after 3+ days with 3 old articles/quizzes: Reply binds permanently by message_id with zero expiry."""
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "conv.sqlite3")
    learn_tok = "222222222:AAH_learn_bot_token_placeholder_567"
    allowed = {"8660453656"}
    http = _FakeClient()

    now = 1_800_000_000.0
    c1 = le.add_card("AI", "Quantization", "ضغط الأوزان من FP16 إلى INT4.", work_dir=tmp_path)
    c2 = le.add_card("Networks", "BGP Protocol", "بروتوكول توجيه بين الأنظمة المستقلة AS.", work_dir=tmp_path)
    c3 = le.add_card("Security", "TLS Handshake", "تشفير الاتصال عبر تبادل المفاتيح.", work_dir=tmp_path)

    le.register_lesson_message("8660453656", 501, c1["card_id"], now=now - 5 * 86400, work_dir=tmp_path)
    le.register_lesson_message("8660453656", 502, c2["card_id"], now=now - 3 * 86400, work_dir=tmp_path)
    le.register_lesson_message("8660453656", 503, c3["card_id"], now=now - 1 * 86400, work_dir=tmp_path)

    q1 = le.create_quiz_for_card(c1["card_id"], chat_id="8660453656", generate=lambda _p: json.dumps({"question": "ما فائدة INT4؟", "correct_answer": "تقليل VRAM."}), work_dir=tmp_path)
    q2 = le.create_quiz_for_card(c2["card_id"], chat_id="8660453656", generate=lambda _p: json.dumps({"question": "ما دور AS في BGP؟", "correct_answer": "تحديد الشبكة المستقلة."}), work_dir=tmp_path)
    q3 = le.create_quiz_for_card(c3["card_id"], chat_id="8660453656", generate=lambda _p: json.dumps({"question": "ما دور TLS؟", "correct_answer": "التشفير."}), work_dir=tmp_path)

    # All 3 quizzes are 1 to 5 days old (past the old 24h expiry!)
    le.register_quiz_message("8660453656", 601, q1, now=now - 5 * 86400, work_dir=tmp_path)
    le.register_quiz_message("8660453656", 602, q2, now=now - 3 * 86400, work_dir=tmp_path)
    le.register_quiz_message("8660453656", 603, q3, now=now - 1 * 86400, work_dir=tmp_path)

    # 1. Reply to 5-day-old Question #1 (msg 601) -> grades Quantization cleanly!
    r1 = tg.process_update(
        {"update_id": 70, "message": {"chat": {"id": 8660453656}, "text": "يقلل حجم الرام 4 مرات", "reply_to_message": {"message_id": 601}}},
        token=learn_tok,
        allowed_chat_ids=allowed,
        role="learning",
        learn_generate_fn=lambda _p: json.dumps({"understood": True, "feedback": "ممتاز حول Quantization!"}),
        client=http,
        work_dir=tmp_path,
    )
    assert r1["ok"] is True and r1["action"] == "learning_evaluated"
    q1_feedback_mid = r1["sent"]["message_id"]

    # 2. Even while Q2 (602) and Q3 (603) are STILL unanswered, replying to Q1's feedback (or lesson 501)
    #    MUST open Quantization deep-dive and NOT hijack Q2/Q3!
    seen_prompts: list[str] = []

    def _tutor(prompt: str) -> str:
        seen_prompts.append(prompt)
        return "تفصيل إضافي مفيد."

    r_q1_deep = tg.process_update(
        {"update_id": 71, "message": {"chat": {"id": 8660453656}, "text": "هل Q4_K_M أفضل من INT8؟", "reply_to_message": {"message_id": q1_feedback_mid}}},
        token=learn_tok,
        allowed_chat_ids=allowed,
        role="learning",
        learn_generate_fn=_tutor,
        client=http,
        work_dir=tmp_path,
    )
    assert r_q1_deep["ok"] is True and r_q1_deep["action"] == "learning_followup_answered"
    assert r_q1_deep["card_id"] == c1["card_id"]
    assert "Quantization" in seen_prompts[-1] and "يقلل حجم الرام" in seen_prompts[-1]
    q1_tutor_mid = r_q1_deep["sent"]["message_id"]

    # 3. Switch to Day 2's BGP lesson (msg 502) via Reply -> isolated BGP thread!
    r_bgp = tg.process_update(
        {"update_id": 72, "message": {"chat": {"id": 8660453656}, "text": "اشرح لي BGP Hijacking", "reply_to_message": {"message_id": 502}}},
        token=learn_tok,
        allowed_chat_ids=allowed,
        role="learning",
        learn_generate_fn=_tutor,
        client=http,
        work_dir=tmp_path,
    )
    assert r_bgp["ok"] is True and r_bgp["card_id"] == c2["card_id"]
    assert "BGP Protocol" in seen_prompts[-1] and "Q4_K_M" not in seen_prompts[-1]

    # 4. Jump BACK to Day 1's Quantization reply (q1_tutor_mid) -> Quantization history STILL 100% intact!
    r_q1_again = tg.process_update(
        {"update_id": 73, "message": {"chat": {"id": 8660453656}, "text": "وماذا عن GGUF؟", "reply_to_message": {"message_id": q1_tutor_mid}}},
        token=learn_tok,
        allowed_chat_ids=allowed,
        role="learning",
        learn_generate_fn=_tutor,
        client=http,
        work_dir=tmp_path,
    )
    assert r_q1_again["ok"] is True and r_q1_again["card_id"] == c1["card_id"]
    assert "Q4_K_M" in seen_prompts[-1] and "BGP Hijacking" not in seen_prompts[-1]

    # 5. Now reply to 3-day-old unanswered BGP quiz (msg 602) -> STILL grades BGP quiz!
    r_q2 = tg.process_update(
        {"update_id": 74, "message": {"chat": {"id": 8660453656}, "text": "يحدد كل شبكة مستقلة برقم فريد", "reply_to_message": {"message_id": 602}}},
        token=learn_tok,
        allowed_chat_ids=allowed,
        role="learning",
        learn_generate_fn=lambda _p: json.dumps({"understood": True, "feedback": "إجابة دقيقة عن AS!"}),
        client=http,
        work_dir=tmp_path,
    )
    assert r_q2["ok"] is True and r_q2["action"] == "learning_evaluated"


def test_legacy_buttons_cleared_gracefully_and_unauthorized_blocked(tmp_path):
    token = "123456789:AAH_abcdefghijklmnopqrstuvwxyz12345"
    http = _FakeClient()

    blocked = tg.process_update(
        {"update_id": 20, "callback_query": {"id": "c0", "message": {"chat": {"id": 999}}, "data": "lrn:quiz:1"}},
        token=token,
        allowed_chat_ids={"8660453656"},
        client=http,
        work_dir=tmp_path,
    )
    assert blocked["ok"] is False and blocked["action"] == "unauthorized_blocked"

    legacy = tg.process_update(
        {"update_id": 21, "callback_query": {"id": "c1", "message": {"chat": {"id": 8660453656}, "message_id": 88}, "data": "lrn:up:1"}},
        token=token,
        allowed_chat_ids={"8660453656"},
        client=http,
        work_dir=tmp_path,
    )
    assert legacy["ok"] is True and legacy["action"] == "learning_legacy_button"
    assert any(m == "editMessageReplyMarkup" and p.get("message_id") == 88 for m, p in http.calls)


def test_daily_lesson_outbox_retries_and_abandons_poison_pill(monkeypatch, tmp_path):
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
            "title": "فهم التضخم المالي",
            "content": "التضخم يقيس تراجع القوة الشرائية للنقود بمرور الوقت.",
            "takeaway": "ارتفاع الأسعار العام يقلل ما يشتريه نفس المبلغ.",
        }, ensure_ascii=False)

    t0 = datetime(2026, 12, 16, 10, 5).timestamp()

    # 1. Network down -> queued in outbox, 0 extra LLM calls on retries
    r1 = tg.run_learning_scheduler_tick(token=token, allowed_chat_ids=allowed, now=t0, client=http, work_dir=tmp_path, learn_generate_fn=gen_lesson)
    assert r1["ok"] is False and r1["action"] == "daily_lesson_queued_for_retry"
    card_id = r1["card_id"]
    assert len(gen_calls) == 1

    # 2. Network returns -> outbox delivers exact same card with 0 extra LLM calls
    http.fail = False
    t_deliver = t0 + 3600
    r2 = tg.run_learning_scheduler_tick(token=token, allowed_chat_ids=allowed, now=t_deliver, client=http, work_dir=tmp_path, learn_generate_fn=gen_lesson)
    assert r2["ok"] is True and r2["action"] == "daily_lesson_sent" and r2.get("retried") is True
    assert r2["card_id"] == card_id and len(gen_calls) == 1

    # 3. Poison-pill guard: if outbox has 6 failed attempts, it abandons cleanly so future days never deadlock
    le.set_meta("pending_daily_lesson_card_id", str(card_id), work_dir=tmp_path)
    le.set_meta("pending_daily_lesson_attempts", "6", work_dir=tmp_path)
    r3 = tg.run_learning_scheduler_tick(token=token, allowed_chat_ids=allowed, now=t_deliver + 60, client=http, work_dir=tmp_path, learn_generate_fn=gen_lesson)
    assert r3["action"] == "idle"
    assert le.get_meta("pending_daily_lesson_card_id", work_dir=tmp_path) == ""


def test_markdown_to_telegram_html_escapes_and_separates_code_cleanly():
    raw = "**الفكرة**: استعمل `kwargs` عندما يكون x < 5\n```python\ndef run(**kwargs):\n    print(kwargs)\n```"
    rendered = tg.markdown_to_telegram_html(raw)
    assert "<b>الفكرة</b>" in rendered
    assert "<code>kwargs</code>" in rendered
    assert "x &lt; 5" in rendered
    assert "<pre>def run(**kwargs):\n    print(kwargs)</pre>" in rendered
