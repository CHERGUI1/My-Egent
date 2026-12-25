from __future__ import annotations

from pathlib import Path

from modules.core import learning_engine as le
from modules.core import tool_router
from modules.desktop import hud_cards as hc
from modules.desktop import hud_renderer as hr
import tools


def test_push_list_and_dismiss_hud_cards(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    res = hc.push_card(
        "ملخص الترموديناميك",
        "القانون الأول: حفظ الطاقة ΔU = Q - W",
        card_type="summary",
        work_dir=tmp_path,
        now=now,
    )
    assert res["ok"] is True
    cid = res["card"]["id"]

    cards = hc.list_cards(work_dir=tmp_path, now=now + 5)
    assert len(cards) == 1 and cards[0]["id"] == cid

    # Auto-expiring card vanishes after deadline
    hc.push_card(
        "تنبيه سريع",
        "ينتهي بعد 10 ثوان",
        auto_close_seconds=10,
        work_dir=tmp_path,
        now=now,
    )
    assert len(hc.list_cards(work_dir=tmp_path, now=now + 5)) == 2
    assert len(hc.list_cards(work_dir=tmp_path, now=now + 15)) == 1

    # Dismiss single card
    dis = hc.dismiss_card(cid, work_dir=tmp_path)
    assert dis["ok"] is True and dis["removed"] == 1
    assert hc.list_cards(work_dir=tmp_path, now=now + 20) == []


def test_pomodoro_and_checklist_interactive_controls(tmp_path: Path) -> None:
    t0 = 1_700_000_000.0
    pomo = hc.push_card("جلسة بومودورو", card_type="pomodoro", work_dir=tmp_path, now=t0)
    assert pomo["ok"] is True
    pid = pomo["card"]["id"]
    assert pomo["card"]["duration_seconds"] == 25 * 60
    assert pomo["card"]["paused"] is False

    # Pause after 100s -> 1400s remaining
    paused = hc.control_timer_card(pid, "toggle_pause", work_dir=tmp_path, now=t0 + 100)
    assert paused["ok"] is True
    assert paused["card"]["paused"] is True
    assert paused["card"]["remaining_seconds"] == 1400

    # Extend by +5 min while paused
    ext = hc.control_timer_card(pid, "extend", add_seconds=300, work_dir=tmp_path, now=t0 + 120)
    assert ext["ok"] is True
    assert ext["card"]["remaining_seconds"] == 1700

    # Resume -> ends_at = now + 1700
    resumed = hc.control_timer_card(pid, "toggle_pause", work_dir=tmp_path, now=t0 + 200)
    assert resumed["ok"] is True
    assert resumed["card"]["paused"] is False
    assert resumed["card"]["ends_at"] == t0 + 200 + 1700

    # Checklist auto-splits newline content and toggles cleanly
    chk = hc.push_card(
        "مهام الدراسة",
        "- مراجعة الفصل 1\n- حل تمرين 3\n- [x] طباعة الملخص",
        card_type="checklist",
        work_dir=tmp_path,
        now=t0,
    )
    assert chk["ok"] is True
    cid = chk["card"]["id"]
    items = chk["card"]["items"]
    assert len(items) == 3
    assert items[0]["done"] is False and items[2]["done"] is True

    toggled = hc.toggle_checklist_item(cid, 0, work_dir=tmp_path)
    assert toggled["ok"] is True
    assert toggled["card"]["items"][0]["done"] is True


def test_save_hud_card_to_sm2_learning(tmp_path: Path) -> None:
    res = hc.push_card(
        "معادلة برنولي",
        "P + 1/2 * rho * v^2 + rho * g * h = const",
        card_type="note",
        work_dir=tmp_path,
    )
    cid = res["card"]["id"]
    saved = hc.save_card_to_learning(cid, work_dir=tmp_path)
    assert saved["ok"] is True
    stored = le.get_card(int(saved["card_id"]), work_dir=tmp_path)
    assert stored is not None
    assert "برنولي" in stored["title"]


def test_tool_router_and_voice_exposure_for_desktop_cards() -> None:
    assert "show_desktop_card" in tools._VOICE_TOOL_NAMES
    assert "dismiss_desktop_card" in tools._VOICE_TOOL_NAMES

    all_decls = tools.TOOL_DECLARATIONS[0]["function_declarations"]
    pomo_route = tool_router.route_tools("يا جارفيس شغّل بومودورو في البطاقة من فضلك", all_decls)
    assert "show_desktop_card" in pomo_route.allowed

    card_route = tool_router.route_tools("يا جارفيس أعطني بطاقة فيها ملخص سريع", all_decls)
    assert "show_desktop_card" in card_route.allowed

    # Plain greeting stays 0-tool chat (no unprompted cards!)
    chat_route = tool_router.route_tools("مرحبا كيف حالك اليوم؟", all_decls)
    assert chat_route.allowed == set()


def test_hud_renderer_draft_and_rtl_helpers() -> None:
    assert hr._is_arabic_dominant("مرحباً بكم في جلسة الدراسة") is True
    assert hr._is_arabic_dominant("Hello world from Python") is False

    field, val = hr._extract_editable_draft_field(
        {"tool": "send_discord_message", "arguments": {"channel": "study-chat", "message": "هيا للدراسة!"}}
    )
    assert field == "message" and val == "هيا للدراسة!"
    assert "study-chat" in hr._approval_recipient_label({"arguments": {"channel": "study-chat"}})


def test_stopwatch_code_links_and_flashcard_cards(tmp_path: Path) -> None:
    t0 = 1_700_000_000.0

    # Stopwatch count-up, pause, resume, reset
    sw = hc.push_card("كرونو الدراسة", card_type="stopwatch", work_dir=tmp_path, now=t0)
    assert sw["ok"] is True
    sid = sw["card"]["id"]
    p = hc.control_timer_card(sid, "toggle_pause", work_dir=tmp_path, now=t0 + 95)
    assert p["ok"] is True and p["card"]["paused"] is True and p["card"]["elapsed_seconds"] == 95
    r = hc.control_timer_card(sid, "reset", work_dir=tmp_path, now=t0 + 120)
    assert r["ok"] is True and r["card"]["paused"] is False and r["card"]["elapsed_seconds"] == 0

    # Code card
    code_res = hc.push_card("أمر Git", "git status -sb", card_type="code", language="bash", work_dir=tmp_path, now=t0)
    assert code_res["ok"] is True and code_res["card"]["language"] == "bash"

    # Links card (auto-parses URLs + labels)
    lnk_res = hc.push_card(
        "مراجع ميكانيك",
        links=["MIT OCW | https://ocw.mit.edu", "Khan Academy - https://khanacademy.org"],
        card_type="links",
        work_dir=tmp_path,
        now=t0,
    )
    assert lnk_res["ok"] is True and len(lnk_res["card"]["links"]) == 2

    # Flashcard + save directly to SM-2
    fc_res = hc.push_card(
        "قانون نيوتن الثاني",
        "ما هي العلاقة بين القوة والتسارع؟",
        card_type="flashcard",
        answer="F = m * a",
        work_dir=tmp_path,
        now=t0,
    )
    assert fc_res["ok"] is True and fc_res["card"]["answer"] == "F = m * a"
    saved = hc.save_card_to_learning(fc_res["card"]["id"], work_dir=tmp_path)
    assert saved["ok"] is True
    stored = le.get_card(int(saved["card_id"]), work_dir=tmp_path)
    assert stored is not None and "F = m * a" in stored["content"]


def test_floating_card_window_renders_all_types_without_tcl_errors() -> None:
    import tkinter as tk

    root = tk.Tk()
    root.withdraw()
    try:
        samples = [
            {"id": "t1", "type": "pomodoro", "title": "بومودورو", "duration_seconds": 1500, "remaining_seconds": 1500, "ends_at": 9e9, "paused": False},
            {"id": "t2", "type": "stopwatch", "title": "كرونو", "started_at": 100.0, "elapsed_seconds": 0, "paused": False},
            {"id": "t3", "type": "checklist", "title": "قائمة", "items": [{"text": "مراجعة", "done": False}, {"text": "تمرين", "done": True}]},
            {"id": "t4", "type": "flashcard", "title": "نيوتن", "question": "القانون الثاني؟", "answer": "F = ma"},
            {"id": "t5", "type": "code", "title": "كود", "language": "python", "content": "print('hi')"},
            {"id": "t6", "type": "links", "title": "روابط", "links": [{"label": "MIT", "url": "https://ocw.mit.edu"}]},
            {"id": "t7", "type": "summary", "title": "ملخص", "content": "خلاصة سريعة للمادة."},
            {
                "id": "t8",
                "type": "quiz",
                "title": "اختبار ميكانيك (5 أسئلة)",
                "current_index": 0,
                "questions": [
                    {
                        "question": "ما وحدة القوة في النظام الدولي؟",
                        "options": ["نيوتن", "جول", "واط", "باسكال"],
                        "correct_index": 0,
                        "explanation": "القوة تُقاس بالنيوتن (kg·m/s²).",
                        "selected_index": 0,
                    },
                    {
                        "question": "ما وحدة الطاقة؟",
                        "options": ["نيوتن", "جول", "فولت"],
                        "correct_index": 1,
                        "explanation": "الطاقة تُقاس بالجول.",
                        "selected_index": None,
                    },
                ],
            },
            {
                "id": "t9",
                "type": "unishare_plan",
                "title": "خطة UniShare (60 من 120 ملف)",
                "publishing": False,
                "plan_summary": {
                    "total_in_folder": 120,
                    "total_in_plan": 60,
                    "remaining_in_folder": 60,
                    "counts": {"ready": 1, "needs_review": 1, "rejected": 10, "published": 48, "failed": 1},
                    "selected_count": 1,
                    "page": 2,
                    "page_size": 15,
                    "total_pages": 4,
                    "showing_from": 16,
                    "showing_to": 30,
                },
                "plan_items": [
                    {
                        "num": 1,
                        "title": "Contrôle Continu - Analyse 3 (2024-2025)",
                        "file_name": "cc_an3.pdf",
                        "status": "ready",
                        "selected": True,
                        "specialization_id": "gmsi",
                        "semester_id": "S3",
                        "subject_id": "analyse-3",
                        "shared_group": "s3-analyse-3",
                        "category": "exams",
                        "reason": "",
                        "last_error": "TimeoutError: Drive upload timed out",
                        "external_url": "",
                    },
                    {
                        "num": 2,
                        "title": "TD 4 - Mécanique des Solides",
                        "file_name": "td4.pdf",
                        "status": "needs_review",
                        "selected": False,
                        "specialization_id": "",
                        "semester_id": "",
                        "subject_id": "",
                        "category": "td",
                        "reason": "يحتاج تأكيد الشعبة والسداسي والمادة.",
                        "last_error": "",
                        "external_url": "",
                    },
                    {
                        "num": 3,
                        "title": "dup.pdf",
                        "file_name": "dup.pdf",
                        "status": "rejected",
                        "selected": False,
                        "specialization_id": "",
                        "semester_id": "",
                        "subject_id": "",
                        "category": "courses",
                        "reason": "مكرر بالفعل في المنصة.",
                        "last_error": "",
                        "external_url": "",
                    },
                ],
            },
        ]
        for sample in samples:
            w = hr._FloatingCardWindow(
                root,
                f"card:{sample['id']}",
                on_action=lambda _p: None,
                on_decision=lambda _t, _ok, _ed: None,
                on_local_close=lambda _k: None,
            )
            w.hide()
            w.update_from_card(sample)
            w.win.update_idletasks()
            assert len(w.outer.winfo_children()) >= 2, f"Empty body for {sample['type']}"
            assert w.outer.winfo_reqheight() >= 80, f"Collapsed height for {sample['type']}"
            w.destroy()

        # Also test editable draft approval card rendering
        wa = hr._FloatingCardWindow(
            root,
            "approval:tok1",
            on_action=lambda _p: None,
            on_decision=lambda _t, _ok, _ed: None,
            on_local_close=lambda _k: None,
        )
        wa.hide()
        wa.update_from_approval({
            "token": "tok1",
            "tool": "send_discord_message",
            "summary": "إرسال رسالة للدراسة",
            "arguments": {"channel": "study-chat", "message": "هيا نبدأ!"},
        })
        wa.win.update_idletasks()
        assert len(wa.outer.winfo_children()) == 2
        assert len(wa._content_parent.winfo_children()) >= 3
        assert wa.outer.winfo_reqheight() >= 120
        wa.destroy()

        # Also verify minimize/expand pill toggles cleanly within the same Tk root
        wm = hr._FloatingCardWindow(
            root,
            "card:mini_test",
            on_action=lambda _p: None,
            on_decision=lambda _t, _ok, _ed: None,
            on_local_close=lambda _k: None,
        )
        wm.hide()
        wm.update_from_card({
            "id": "mini_test",
            "type": "pomodoro",
            "title": "بومودورو",
            "phase": "break",
            "duration_seconds": 300,
            "remaining_seconds": 300,
            "ends_at": 9e9,
            "paused": False,
        })
        wm.win.update_idletasks()
        full_h = wm.outer.winfo_reqheight()
        wm._toggle_minimize()
        assert wm._minimized is True
        wm.win.update_idletasks()
        assert wm.outer.winfo_reqheight() < full_h
        wm._toggle_minimize()
        assert wm._minimized is False
        wm.destroy()
    finally:
        root.destroy()


def test_active_pomodoro_is_never_evicted_by_new_cards(tmp_path: Path) -> None:
    pomo = hc.push_card("بومودورو الدراسة", card_type="pomodoro", duration_minutes=25, work_dir=tmp_path)
    pid = pomo["card"]["id"]
    for i in range(7):
        hc.push_card(f"ملاحظة {i}", f"محتوى {i}", card_type="note", work_dir=tmp_path)
    active = hc.list_cards(work_dir=tmp_path)
    assert len(active) == hc.MAX_ACTIVE_CARDS
    assert any(c["id"] == pid for c in active), "Active Pomodoro must never be evicted!"


def test_mcq_quiz_deck_flow_and_sm2_save(tmp_path: Path) -> None:
    qs = [
        {"question": f"سؤال {i}", "options": ["أ", "ب", "ج", "د"], "correct_index": 1, "explanation": f"شرح {i}"}
        for i in range(1, 6)
    ]
    res = hc.push_card("اختبار 5 أسئلة", card_type="quiz", questions=qs, work_dir=tmp_path)
    assert res["ok"] is True
    qid = res["card"]["id"]
    assert len(res["card"]["questions"]) == 5

    sel = hc.answer_quiz_card(qid, "select", option_index=1, work_dir=tmp_path)
    assert sel["ok"] is True and sel["card"]["questions"][0]["selected_index"] == 1

    nxt = hc.answer_quiz_card(qid, "next", work_dir=tmp_path)
    assert nxt["ok"] is True and nxt["card"]["current_index"] == 1

    rst = hc.answer_quiz_card(qid, "restart", work_dir=tmp_path)
    assert rst["ok"] is True and rst["card"]["current_index"] == 0
    assert rst["card"]["questions"][0]["selected_index"] is None

    saved = hc.save_card_to_learning(qid, work_dir=tmp_path)
    assert saved["ok"] is True


def test_list_desktop_cards_reflects_live_close_and_progress(tmp_path: Path) -> None:
    assert "list_desktop_cards" in tools._VOICE_TOOL_NAMES
    all_decls = tools.TOOL_DECLARATIONS[0]["function_declarations"]
    r = tool_router.route_tools("هل هناك بطاقة مفتوحة الآن؟", all_decls)
    assert "list_desktop_cards" in r.allowed

    # Empty initially
    empty = hc.summarize_active_cards(work_dir=tmp_path)
    assert empty["ok"] is True and empty["count"] == 0

    # Push checklist + tick 1 item -> summary reports exact remaining item
    chk = hc.push_card("مهامي", items=["مهمة 1", "مهمة 2"], card_type="checklist", work_dir=tmp_path)
    cid = chk["card"]["id"]
    hc.toggle_checklist_item(cid, 0, work_dir=tmp_path)
    live = hc.summarize_active_cards(work_dir=tmp_path)
    assert live["count"] == 1
    assert live["cards"][0]["done_count"] == 1
    assert live["cards"][0]["remaining_items"] == ["مهمة 2"]

    # User clicks X (dismiss) -> summary immediately reports 0 open cards
    hc.dismiss_card(cid, work_dir=tmp_path)
    after = hc.summarize_active_cards(work_dir=tmp_path)
    assert after["count"] == 0


def test_pomodoro_break_cycle_and_update_card(tmp_path: Path) -> None:
    assert "update_desktop_card" in tools._VOICE_TOOL_NAMES
    t0 = 1_700_000_000.0
    pomo = hc.push_card("بومودورو", card_type="pomodoro", duration_minutes=25, work_dir=tmp_path, now=t0)
    pid = pomo["card"]["id"]
    assert pomo["card"]["phase"] == "focus" and pomo["card"]["sessions_completed"] == 0

    # Switch to 5-minute break via update_card
    brk = hc.update_card(timer_action="start_break", add_minutes=5, work_dir=tmp_path, now=t0 + 1500)
    assert brk["ok"] is True
    assert brk["card"]["phase"] == "break"
    assert brk["card"]["sessions_completed"] == 1
    assert brk["card"]["duration_seconds"] == 300

    # Start next 25-minute focus session
    foc = hc.update_card(pid, timer_action="start_focus", add_minutes=25, work_dir=tmp_path, now=t0 + 1800)
    assert foc["ok"] is True and foc["card"]["phase"] == "focus" and foc["card"]["duration_seconds"] == 1500

    # Add & remove checklist items in place via update_card
    hc.push_card("مهامي", items=["مراجعة"], card_type="checklist", work_dir=tmp_path, now=t0)
    upd = hc.update_card(add_items=["حل التمرين 4"], work_dir=tmp_path, now=t0)
    assert upd["ok"] is True and len(upd["card"]["items"]) == 2
    rem = hc.update_card(remove_item="مراجعة", work_dir=tmp_path, now=t0)
    assert rem["ok"] is True and len(rem["card"]["items"]) == 1


def test_voice_check_uncheck_by_ordinal_and_archive_restore_preserves_ticks(tmp_path: Path) -> None:
    t0 = 1_700_000_000.0
    chk = hc.push_card(
        "قائمة الدراسة",
        items=["مراجعة الفصل 1", "حل التمرين 2", "قراءة الملخص", "مراجعة القوانين"],
        card_type="checklist",
        work_dir=tmp_path,
        now=t0,
    )
    cid = chk["card"]["id"]

    # Check by Arabic ordinal ("المهمة الثالثة") and by number ("1")
    r1 = hc.update_card(check_item="المهمة الثالثة", work_dir=tmp_path, now=t0 + 5)
    assert r1["ok"] is True and r1["card"]["items"][2]["done"] is True
    r2 = hc.update_card(check_item="1", work_dir=tmp_path, now=t0 + 10)
    assert r2["ok"] is True and r2["card"]["items"][0]["done"] is True

    # Uncheck by text substring
    r3 = hc.update_card(uncheck_item="الفصل 1", work_dir=tmp_path, now=t0 + 12)
    assert r3["ok"] is True and r3["card"]["items"][0]["done"] is False

    # Tick item 2 too -> items 2 & 3 are checked (2/4 done)
    hc.update_card(check_item="2", work_dir=tmp_path, now=t0 + 15)

    # Dismiss card (user clicks X or closes it) -> moves to archive with both ticks preserved!
    hc.dismiss_card(cid, work_dir=tmp_path)
    assert hc.summarize_active_cards(work_dir=tmp_path)["count"] == 0
    with_arch = hc.summarize_active_cards(include_archived=True, work_dir=tmp_path)
    assert len(with_arch["archived_cards"]) == 1
    assert with_arch["archived_cards"][0]["done_count"] == 2

    # Next day: Sir asks "افتح قائمة الدراسة التي كنا نعمل عليها البارحة"
    restored = hc.update_card(restore_query="قائمة الدراسة", work_dir=tmp_path, now=t0 + 86_400)
    assert restored["ok"] is True
    items = restored["card"]["items"]
    assert items[1]["done"] is True and items[2]["done"] is True
    assert items[0]["done"] is False and items[3]["done"] is False
    assert hc.summarize_active_cards(work_dir=tmp_path)["count"] == 1


def test_push_and_list_warn_when_gaming_mode_hides_cards(tmp_path: Path, monkeypatch: object) -> None:
    from modules.core import gaming_mode

    monkeypatch.setattr(gaming_mode, "is_enabled", lambda: True)
    res = hc.push_card("كرونو", card_type="stopwatch", work_dir=tmp_path)
    assert res["ok"] is True
    assert res["gaming_mode_hidden"] is True
    assert "Gaming Mode" in res["message"]

    listed = hc.summarize_active_cards(work_dir=tmp_path)
    assert listed["gaming_mode_hidden"] is True
    assert "Gaming Mode" in listed["message"]
