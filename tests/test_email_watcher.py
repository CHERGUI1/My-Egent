import time

from modules.core import email_watcher as ew
from modules.core.background_log import read_recent_background_events
from modules.core.task_orchestrator import _is_read_only_tool, _selected_tool_declarations


def test_email_classifier_flags_microsoft_and_arabic_security_alerts_and_ignores_newsletters():
    # Real-life scenario: Microsoft unusual sign-in alert at night
    ms = ew.classify_email_priority(
        "Microsoft account team <account-security-noreply@accountprotection.microsoft.com>",
        "Microsoft account unusual sign-in activity",
    )
    assert ms["priority"] == "critical_security"

    ar = ew.classify_email_priority(
        "Google <no-reply@accounts.google.com>",
        "تنبيه أمان: تسجيل دخول جديد من جهاز غير معروف",
    )
    assert ar["priority"] == "critical_security"

    fr = ew.classify_email_priority(
        "FST Tangier <scolarite@fstt.ac.ma>",
        "Calendrier des examens S3 - Mécanique du Solide",
    )
    assert fr["priority"] == "high_priority"

    # Marketing newsletter with List-Unsubscribe is ignored even if it mentions "invoice" or promos
    promo = ew.classify_email_priority(
        "Deals <promo@shop.example>",
        "Big sale on Alibaba gadgets",
        list_unsubscribe="<mailto:unsub@shop.example>",
    )
    assert promo["priority"] == "normal"


def test_email_watcher_redacts_otp_codes_deduplicates_uids_and_alerts_once(tmp_path):
    assert ew.redact_codes_in_subject("Your Microsoft security code is 492817") == "Your Microsoft security code is [CODE]"
    assert ew.infer_imap_host("student@gmail.com") == "imap.gmail.com"
    assert ew.infer_imap_host("student@outlook.com") == "outlook.office365.com"

    now = time.time()
    telegram_sent = []
    voice_queued = []

    sample_batch = {
        "ok": True,
        "account": "student@gmail.com",
        "emails": [
            {
                "uid": "101",
                "from": "Microsoft account team <account-security-noreply@accountprotection.microsoft.com>",
                "subject": "Microsoft account unusual sign-in activity",
                "date": "Mon, 14 Dec 2026 04:11:00 +0000",
                "received_ts": now - 600,
                "priority": "critical_security",
                "reason": "security_keyword:unusual sign-in",
            },
            {
                "uid": "102",
                "from": "Old Promo <news@shop.example>",
                "subject": "Weekly digest",
                "date": "Mon, 14 Dec 2026 02:00:00 +0000",
                "received_ts": now - 7200,
                "priority": "normal",
                "reason": "standard",
            },
        ],
    }

    # First run: recent critical_security email alerts IMMEDIATELY, normal email stays silent
    r1 = ew.run_email_watcher_tick(
        fetch_fn=lambda: sample_batch,
        send_telegram_fn=lambda msg: telegram_sent.append(msg) or {"ok": True},
        enqueue_voice_fn=lambda msg: voice_queued.append(msg),
        now=now,
        work_dir=tmp_path,
    )
    assert r1["ok"] is True
    assert r1["alerts_sent"] == 1
    assert len(telegram_sent) == 1 and "تنبيه أمان عاجل" in telegram_sent[0]
    assert len(voice_queued) == 1

    # Second run with same UIDs: deduplicated -> 0 duplicate alerts!
    r2 = ew.run_email_watcher_tick(
        fetch_fn=lambda: sample_batch,
        send_telegram_fn=lambda msg: telegram_sent.append(msg) or {"ok": True},
        enqueue_voice_fn=lambda msg: voice_queued.append(msg),
        now=now + 180,
        work_dir=tmp_path,
    )
    assert r2["ok"] is True and r2["alerts_sent"] == 0
    assert len(telegram_sent) == 1

    # Third run: new high_priority university exam email arrives -> alerts cleanly
    batch3 = {
        "ok": True,
        "account": "student@gmail.com",
        "emails": [
            *sample_batch["emails"],
            {
                "uid": "103",
                "from": "FST <scolarite@fstt.ac.ma>",
                "subject": "Emploi du temps examen mécanique",
                "date": "Mon, 14 Dec 2026 08:00:00 +0000",
                "received_ts": now + 300,
                "priority": "high_priority",
                "reason": "priority_keyword:examen",
            },
        ],
    }
    r3 = ew.run_email_watcher_tick(
        fetch_fn=lambda: batch3,
        send_telegram_fn=lambda msg: telegram_sent.append(msg) or {"ok": True},
        enqueue_voice_fn=lambda msg: voice_queued.append(msg),
        now=now + 360,
        work_dir=tmp_path,
    )
    assert r3["ok"] is True and r3["alerts_sent"] == 1
    assert "إيميل مهم" in telegram_sent[-1]
    # Critical security alerts speak on PC voice (1), while high_priority exam/invoice stays quiet on Telegram only!
    assert len(voice_queued) == 1

    events = read_recent_background_events(component="email_watcher", work_dir=tmp_path)
    assert sum(1 for ev in events if ev["event"] == "urgent_email_alert") == 2


def test_email_watcher_module_is_strictly_read_only_no_delete_no_send():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "modules" / "core" / "email_watcher.py").read_text(encoding="utf-8")
    assert 'select("INBOX", readonly=True)' in src
    assert "BODY.PEEK" in src
    for forbidden in ("smtplib", ".expunge(", ".store(", "readonly=False", "\\Deleted"):
        assert forbidden not in src, f"Forbidden mutating/sending email operation found: {forbidden}"


def test_email_tools_are_read_only_and_selected_for_arabic_and_english_queries():
    assert _is_read_only_tool("check_recent_emails") is True
    assert _is_read_only_tool("get_email_watcher_status") is True
    for q in ("شوف الإيميل ديالي واش فيه شي رسالة مهمة", "check my recent emails"):
        _, allowed = _selected_tool_declarations(q)
        assert {"check_recent_emails", "get_email_watcher_status"} <= allowed
