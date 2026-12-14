import json
import time

from modules.core import learning_engine as le
from modules.core.background_log import read_recent_background_events


def test_default_domains_and_adaptive_level_updates(tmp_path):
    domains = le.list_domains(work_dir=tmp_path)
    names = [d["name"] for d in domains]
    assert len(domains) == 3
    assert any("بايثون" in n for n in names)
    assert any("ميكانيك" in n for n in names)
    assert any("علي بابا" in n for n in names)

    raised = le.adjust_domain_level("علي بابا", delta=1, note_append="يعرف أساسيات Incoterms", work_dir=tmp_path)
    assert raised["ok"] is True
    assert raised["level"] == 3

    added = le.manage_learning_action("add_domain", domain="التحليل العددي", level=3, work_dir=tmp_path)
    assert added["ok"] is True
    assert len(le.list_domains(work_dir=tmp_path)) == 4


def test_sm2_schedule_grows_on_mastery_and_resets_on_lapse():
    t0 = 1_700_000_000.0
    s1 = le.sm2_next_schedule(quality=5, interval_days=0, ease=2.5, repetitions=0, lapses=0, now=t0)
    assert s1["interval_days"] == 1.0 and s1["repetitions"] == 1

    s2 = le.sm2_next_schedule(quality=5, interval_days=s1["interval_days"], ease=s1["ease"], repetitions=s1["repetitions"], lapses=0, now=t0)
    assert s2["interval_days"] == 3.0 and s2["repetitions"] == 2

    s3 = le.sm2_next_schedule(quality=5, interval_days=s2["interval_days"], ease=s2["ease"], repetitions=s2["repetitions"], lapses=0, now=t0)
    assert s3["interval_days"] > 7.0 and s3["repetitions"] == 3

    lapse = le.sm2_next_schedule(quality=1, interval_days=s3["interval_days"], ease=s3["ease"], repetitions=s3["repetitions"], lapses=0, now=t0)
    assert lapse["interval_days"] == 1.0 and lapse["repetitions"] == 0 and lapse["lapses"] == 1
    assert lapse["ease"] < s3["ease"]


def test_1000_cards_across_50_domains_selects_fast_and_interleaves(tmp_path):
    now = 1_800_000_000.0
    with le._connect(tmp_path) as conn:
        for d in range(50):
            cur = conn.execute(
                "INSERT INTO learning_domains(name, level, notes, source_path, active, created_at, updated_at) VALUES(?, 2, '', '', 1, ?, ?)",
                (f"Domain-{d}", now, now),
            )
            dom_id = int(cur.lastrowid)
            for c in range(20):  # 50 * 20 = 1,000 cards
                # Make half of them due, with Domain-0 having multiple high-lapse cards
                due_offset = -((c + 1) * 86_400) if c < 10 else ((c + 1) * 86_400)
                lapses = 5 if d == 0 else (c % 3)
                conn.execute(
                    """
                    INSERT INTO learning_cards(
                        domain_id, title, content, source_ref, state, interval_days, ease,
                        repetitions, lapses, last_quiz_mode, next_review_at, created_at, updated_at
                    ) VALUES(?, ?, 'body', '', 'review', 3.0, 2.3, 1, ?, '', ?, ?, ?)
                    """,
                    (dom_id, f"Card-{d}-{c}", lapses, now + due_offset, now, now),
                )

    t_start = time.perf_counter()
    picked = le.select_due_cards(limit=3, now=now, work_dir=tmp_path)
    elapsed_ms = (time.perf_counter() - t_start) * 1000.0

    assert len(picked) == 3
    # Interleaving: all 3 picked cards must come from 3 DISTINCT domains even though Domain-0 has 10 high-lapse cards!
    assert len({card["domain_id"] for card in picked}) == 3
    assert elapsed_ms < 250.0


def test_lesson_quiz_dynamic_followup_and_mastery_lifecycle(tmp_path):
    # 1. Generate lesson from fake model
    lesson = le.generate_new_lesson(
        "ميكانيك",
        generate=lambda _p: json.dumps({"title": "مشتقة متجه في معلم متحرك", "content": "صيغة Bour تربط المشتقة في المعلم الثابت بالمتحرك عبر الجداء المتجهي مع أوميغا."}, ensure_ascii=False),
        quiz_delay_hours=4.0,
        work_dir=tmp_path,
    )
    assert lesson["ok"] is True
    card_id = lesson["card_id"]

    # 2. Create MCQ quiz
    quiz = le.create_quiz_for_card(
        card_id,
        chat_id="8660453656",
        mode="mcq",
        generate=lambda _p: json.dumps({
            "question": "ماذا يضاف عند اشتقاق متجه في معلم متحرك؟",
            "options": ["الجداء المتجهي ω ∧ u", "الجداء السلمي ω · u", "التكامل الزمني", "لا شيء"],
            "correct_index": 0,
            "correct_answer": "الجداء المتجهي ω ∧ u",
        }, ensure_ascii=False),
        work_dir=tmp_path,
    )
    assert quiz["ok"] is True and quiz["quiz_mode"] == "mcq" and len(quiz["options"]) == 4

    # 3. Wrong choice on attempt 1 -> simpler explanation + follow-up question (session stays open!)
    ev1 = le.evaluate_answer(
        "8660453656",
        "",
        selected_option_index=1,
        generate=lambda _p: json.dumps({
            "verdict": "wrong",
            "feedback": "الجداء السلمي يعطي عدداً لا متجهاً؛ الدوران يغيّر اتجاه المتجه عبر الجداء المتجهي ω ∧ u.",
            "followup_question": "إذا كان المعلم لا يدور (ω = 0)، فماذا يبقى من صيغة Bour؟",
        }, ensure_ascii=False),
        work_dir=tmp_path,
    )
    assert ev1["ok"] is True and ev1["finished"] is False
    assert "ω = 0" in ev1["reply"]
    active = le.get_active_session("8660453656", work_dir=tmp_path)
    assert active is not None and active["attempt"] == 2

    # 4. Correct voice/text answer on attempt 2 -> mastered, SM-2 updated, session cleared!
    ev2 = le.evaluate_answer(
        "8660453656",
        "تبقى فقط المشتقة النسبية لأن الحد الدوراني يصير صفراً",
        generate=lambda _p: json.dumps({
            "verdict": "mastered",
            "feedback": "أصبت بدقة! غياب الدوران يلغي الحد ω ∧ u.",
            "followup_question": "",
        }, ensure_ascii=False),
        work_dir=tmp_path,
    )
    assert ev2["ok"] is True and ev2["finished"] is True and ev2["verdict"] == "mastered"
    assert le.get_active_session("8660453656", work_dir=tmp_path) is None
    card = le.get_card(card_id, work_dir=tmp_path)
    assert card["repetitions"] == 1 and card["interval_days"] == 1.0

    events = read_recent_background_events(component="learning", work_dir=tmp_path)
    names = [e["event"] for e in events]
    assert "card_added" in names and "quiz_started" in names and "review_recorded" in names


def test_manage_learning_tool_is_registered_for_voice_and_dispatches(monkeypatch, tmp_path):
    import tools

    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    voice_names = {d["name"] for group in tools.VOICE_TOOL_DECLARATIONS for d in group["function_declarations"]}
    assert "manage_learning" in voice_names

    added = tools.execute_tool("manage_learning", {"action": "add_domain", "domain": "مقاومة المواد", "level": 3})
    assert added["ok"] is True and added["level"] == 3

    listed = tools.execute_tool("manage_learning", {"action": "list_domains"})
    assert listed["ok"] is True and "مقاومة المواد" in listed["message"]
