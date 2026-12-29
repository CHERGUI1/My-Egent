import json
import sqlite3
import time

from agent_core import TaskLedger
from modules.core import learning_engine as le
from modules.core.background_log import read_recent_background_events


def test_fresh_db_has_zero_hardcoded_domains_and_discovery_works(tmp_path):
    # No legacy hardcoded Python/Mécanique/Alibaba seeds on fresh install
    assert le.list_domains(work_dir=tmp_path) == []

    # Generating an article with 0 active tracks cleanly enters Discovery mode (never crashes)
    prompts_seen: list[str] = []
    article = le.generate_new_lesson(
        "",
        generate=lambda p: prompts_seen.append(p) or json.dumps({
            "title": "كيف تسعّر الأسواق المالية توقعات الفائدة",
            "content": "مقال سلس وعميق يشرح كيف تتحرك الأسعار قبل إعلان البنك المركزي.",
            "takeaway": "الأسواق تسعّر التوقعات لا الأخبار بعد وقوعها.",
        }, ensure_ascii=False),
        work_dir=tmp_path,
    )
    assert article["ok"] is True
    assert article["mode"] == "discovery"
    assert article["takeaway"] == "الأسواق تسعّر التوقعات لا الأخبار بعد وقوعها."
    assert len(prompts_seen) == 1


def test_progressive_track_builds_on_prior_titles_and_takeaways(tmp_path):
    prompts: list[str] = []
    # Step 1: auto-creates any arbitrary topic as a progressive track
    s1 = le.generate_new_lesson(
        "البورصة والأسواق المالية",
        generate=lambda p: prompts.append(p) or json.dumps({
            "title": "ما هي البورصة فعلياً؟",
            "content": "البورصة سوق منظم لتبادل حصص الشركات.",
            "takeaway": "السهم يمثل حصة ملكية حقيقية في شركة.",
        }, ensure_ascii=False),
        work_dir=tmp_path,
    )
    assert s1["ok"] is True and s1["step_number"] == 1
    assert "الحلقة الأولى" in prompts[-1]

    # Step 2: receives Step 1's title & takeaway to build forward logically
    s2 = le.generate_new_lesson(
        "البورصة",
        generate=lambda p: prompts.append(p) or json.dumps({
            "title": "الفرق بين أمر السوق وأمر الحد",
            "content": "أمر السوق ينفذ فوراً بالسعر المتاح، بينما أمر الحد يضبط السقف.",
            "takeaway": "أمر الحد يحميك من الانزلاق السعري.",
        }, ensure_ascii=False),
        work_dir=tmp_path,
    )
    assert s2["ok"] is True and s2["step_number"] == 2
    assert "الحلقة رقم 2" in prompts[-1]
    assert "ما هي البورصة فعلياً؟" in prompts[-1]
    assert "السهم يمثل حصة ملكية حقيقية في شركة." in prompts[-1]

    # Archiving hides the track from active list while preserving cards
    arch = le.archive_domain("البورصة", work_dir=tmp_path)
    assert arch["ok"] is True
    assert le.list_domains(work_dir=tmp_path) == []
    assert len(le.list_domains(include_inactive=True, work_dir=tmp_path)) == 1


def test_leitner_ladder_and_one_shot_recall_grading(tmp_path):
    t0 = 1_750_000_000.0
    s1 = le.next_leitner_schedule(box=0, understood=True, now=t0)
    assert s1["box"] == 1 and s1["interval_days"] == 5.0

    s2 = le.next_leitner_schedule(box=4, understood=True, now=t0)
    assert s2["box"] == 4 and s2["interval_days"] == 60.0

    lapse = le.next_leitner_schedule(box=3, understood=False, now=t0)
    assert lapse["box"] == 0 and lapse["interval_days"] == 2.0

    card = le.add_card("الشبكات", "كيف يعمل DNS", "يحوّل أسماء النطاقات إلى عناوين IP.", now=t0, work_dir=tmp_path)
    quiz = le.create_quiz_for_card(
        card["card_id"],
        chat_id="8660453656",
        generate=lambda _p: json.dumps({
            "question": "إذا توقف خادم DNS لكن الإنترنت يعمل، ماذا سيحدث عند فتح موقع بالاسم مقابل فتحه بالـ IP؟",
            "correct_answer": "الاسم سيفشل بينما الـ IP المباشر سيعمل.",
        }, ensure_ascii=False),
        now=t0,
        work_dir=tmp_path,
    )
    assert quiz["ok"] is True and quiz["quiz_mode"] == "open"
    le.register_quiz_message("8660453656", 555, quiz, now=t0, work_dir=tmp_path)

    ev = le.evaluate_answer(
        "8660453656",
        "الاسم لن يفتح لأن لا أحد يترجمه، لكن الـ IP يفتح مباشرة",
        generate=lambda _p: json.dumps({"understood": True, "feedback": "إجابة دقيقة وممتازة!"}, ensure_ascii=False),
        now=t0 + 120,
        work_dir=tmp_path,
    )
    assert ev["ok"] is True and ev["understood"] is True and ev["finished"] is True
    assert ev["next_interval_days"] == 5.0
    updated = le.get_card(card["card_id"], work_dir=tmp_path)
    assert updated is not None and updated["box"] == 1 and updated["initial_quiz_sent"] == 1
    assert le.find_pending_question("8660453656", now=t0 + 180, work_dir=tmp_path) is None

    events = read_recent_background_events(component="learning", work_dir=tmp_path)
    names = [e["event"] for e in events]
    assert "card_added" in names and "quiz_started" in names and "review_recorded" in names


def test_v1_to_v2_migration_archives_legacy_seeds_and_stops_taught_spam(tmp_path):
    # Create a legacy v1 SQLite database manually
    db = tmp_path / "jarvis-learning.sqlite3"
    now = time.time()
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE learning_domains (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                level INTEGER NOT NULL DEFAULT 2,
                notes TEXT NOT NULL DEFAULT '',
                source_path TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE learning_cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                source_ref TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'taught',
                interval_days REAL NOT NULL DEFAULT 0.0,
                ease REAL NOT NULL DEFAULT 2.5,
                repetitions INTEGER NOT NULL DEFAULT 0,
                lapses INTEGER NOT NULL DEFAULT 0,
                last_quiz_mode TEXT NOT NULL DEFAULT '',
                next_review_at REAL NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE learning_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """
        )
        conn.execute(
            "INSERT INTO learning_domains(name, level, notes, source_path, active, created_at, updated_at) VALUES(?, 2, '', '', 1, ?, ?)",
            ("الاستيراد والتجارة من علي بابا", now - 86400, now - 86400),
        )
        conn.execute(
            "INSERT INTO learning_domains(name, level, notes, source_path, active, created_at, updated_at) VALUES(?, 2, '', '', 1, ?, ?)",
            ("موضوع مخصص للمستخدم", now - 86400, now - 86400),
        )
        conn.execute(
            "INSERT INTO learning_cards(domain_id, title, content, state, next_review_at, created_at, updated_at) VALUES(2, 'بطاقة قديمة', 'محتوى', 'taught', ?, ?, ?)",
            (now - 3600, now - 86400, now - 86400),
        )

    # Opening via v2 migrates safely: legacy seed archived, custom topic kept, stale taught card converted to review
    active_domains = le.list_domains(work_dir=tmp_path)
    assert [d["name"] for d in active_domains] == ["موضوع مخصص للمستخدم"]
    assert le.select_due_initial_check(now=now, work_dir=tmp_path) is None
    card = le.get_card(1, work_dir=tmp_path)
    assert card is not None and card["state"] == "review" and card["initial_quiz_sent"] == 1


def test_manage_learning_tool_is_registered_for_voice_and_dispatches(monkeypatch, tmp_path):
    import tools

    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    voice_names = {d["name"] for group in tools.VOICE_TOOL_DECLARATIONS for d in group["function_declarations"]}
    assert "manage_learning" in voice_names

    added = tools.execute_tool("manage_learning", {"action": "add_domain", "domain": "الأمن السيبراني"})
    assert added["ok"] is True

    listed = tools.execute_tool("manage_learning", {"action": "list_domains"})
    assert listed["ok"] is True and "الأمن السيبراني" in listed["message"]

    archived = tools.execute_tool("manage_learning", {"action": "archive_domain", "domain": "الأمن السيبراني"})
    assert archived["ok"] is True


def test_task_ledger_reaps_stale_running_tasks_without_killing_fresh_or_approvals(tmp_path):
    ledger = TaskLedger(tmp_path / "jarvis-tasks.json")
    t_stale = ledger.create("stale voice request", channel="voice")
    ledger.update(t_stale.id, "running", "Started long ago")
    t_fresh = ledger.create("active long tool", channel="voice")
    ledger.update(t_fresh.id, "running", "Still working")
    t_wait = ledger.create("waiting approval", channel="voice")
    ledger.update(t_wait.id, "awaiting_confirmation", "Waiting for user button")

    # Age t_stale by 20 minutes while keeping t_fresh fresh via touch()
    raw = json.loads((tmp_path / "jarvis-tasks.json").read_text(encoding="utf-8"))
    old_iso = "2020-01-01T00:00:00+00:00"
    for item in raw:
        if item["id"] == t_stale.id:
            item["updated_at"] = old_iso
            item["created_at"] = old_iso
    (tmp_path / "jarvis-tasks.json").write_text(json.dumps(raw), encoding="utf-8")
    ledger.touch(t_fresh.id)

    active_ids = {t["id"] for t in ledger.active()}
    assert t_stale.id not in active_ids
    assert t_fresh.id in active_ids
    assert t_wait.id in active_ids
