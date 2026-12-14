import context_store as store
from modules.core.background_log import read_recent_background_events


def test_rule_lifecycle_promotion_secret_rejection_and_delete(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))

    # Rejects secrets and overly vague triggers
    assert store.learn_rule("general", "عند الدفع", "استخدم AIzaSyA12345678901234567890")["ok"] is False
    assert store.learn_rule("general", "في من على", "افعل كذا")["ok"] is False

    # Saves candidate, then promotes to verified on 3rd confirmation
    r1 = store.learn_rule("schedule", "دعوة يوم الأربعاء أو السبت", "اعتذر بلطف لأني مشغول في التزامي المعتاد", "تأكد من ذكر السبب باختصار")
    assert r1["ok"] is True and r1["status"] == "candidate" and r1["hits"] == 1

    r2 = store.learn_rule("schedule", "دعوة يوم الأربعاء أو السبت", "اعتذر بلطف لأني مشغول في التزامي المعتاد")
    assert r2["status"] == "candidate" and r2["hits"] == 2

    r3 = store.learn_rule("schedule", "دعوة يوم الأربعاء أو السبت", "اعتذر بلطف لأني مشغول في التزامي المعتاد")
    assert r3["status"] == "verified" and r3["hits"] == 3

    events = read_recent_background_events(component="learned_rules", work_dir=tmp_path)
    assert any(e["event"] == "rule_promoted" for e in events)

    deleted = store.delete_learned_rule(r1["rule_id"])
    assert deleted["ok"] is True
    assert store.list_learned_rules() == []


def test_strict_scope_gate_and_overlap_threshold_prevent_wrong_injections(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))

    store.learn_rule("discord", "سؤال تيكت أسعار الاشتراك", "رد بقائمة الأسعار الرسمية ورابط المتجر")
    store.learn_rule("files", "تعديل تقرير الميزانية الأسبوعي", "أضف السطر في الأسفل ولا تحذف الصفوف القديمة")
    store.learn_rule("general", "ملاحظة", "لا يجب أن تُحقن قاعدة بكلمة واحدة في general")

    # 1. Scope isolation: a files request mentioning "أسعار الاشتراك" must NOT pull the discord rule!
    files_match = store.match_learned_rules("اقرأ ملف أسعار الاشتراك من سطح المكتب", selected_tools={"read_text_file"})
    assert all(r["scope"] != "discord" for r in files_match)

    # 2. Single-token overlap on a 3-token trigger must NOT inject (prevents false positives)
    weak_match = store.match_learned_rules("افتح تيكت في ديسكورد", selected_tools={"send_discord_message"})
    assert weak_match == []

    # 3. Single-token general rule must NOT inject blindly
    assert store.match_learned_rules("أضف ملاحظة سريعة") == []

    # 4. Real match (right scope + >= 2 distinctive tokens) injects cleanly and logs to background_events.jsonl
    good_match = store.match_learned_rules("جاء سؤال تيكت عن أسعار الاشتراك في ديسكورد", selected_tools={"send_discord_message"})
    assert len(good_match) == 1
    assert good_match[0]["scope"] == "discord"
    prompt_block = store.format_rules_for_prompt(good_match)
    assert 'طبّق القاعدة فقط إذا انطبق شرط "متى"' in prompt_block
    assert "قائمة الأسعار الرسمية" in prompt_block

    events = read_recent_background_events(component="learned_rules", work_dir=tmp_path)
    assert any(e["event"] == "rule_injected" and good_match[0]["id"] in e["data"]["rule_ids"] for e in events)


def test_matcher_respects_max_3_rules_and_keeps_alias_compatibility(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))

    for i in range(6):
        store.learn_rule("discord", f"تيكت دعم تقني مشكلة رقم {i}", f"إجابة الدعم #{i}")

    matched = store.match_learned_rules("تيكت دعم تقني مشكلة في ديسكورد", selected_tools={"send_discord_message"})
    assert len(matched) <= 3

    # Backward compatibility: phonetic alias still works through learn_correction
    alias = store.learn_correction("app", "dust", "Rust")
    assert alias["ok"] is True
    assert store.resolve_learned_alias("app", "dust") == "Rust"

    # Rule via unified learn_correction works too
    rule = store.learn_correction("schedule", when_trigger="دعوة سبت مسائية", do_action="اعتذر لأني مرتبط")
    assert rule["ok"] is True and rule["scope"] == "schedule"


def test_rules_wire_into_tools_orchestrator_and_telegram_commands(monkeypatch, tmp_path):
    import tools
    from modules.core import telegram_service as tg

    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))

    saved = tools.execute_tool(
        "learn_correction",
        {
            "action": "save_rule",
            "domain": "discord",
            "when_trigger": "تيكت استفسار عن الباقات والأسعار",
            "do_action": "أرسل جدول الباقات المختصر فقط",
            "verify_check": "تأكد من عدم ذكر أسعار قديمة",
        },
    )
    assert saved["ok"] is True
    rid = saved["rule_id"]

    # Telegram /rules lists it without running orchestrator
    sent = []
    r_list = tg.process_update(
        {"update_id": 90, "message": {"chat": {"id": 8660453656}, "text": "/rules"}},
        token="123456789:AAH_abcdefghijklmnopqrstuvwxyz12345",
        allowed_chat_ids={"8660453656"},
        send_fn=lambda txt, cid, allow_pairing=False: sent.append(txt) or {"ok": True, "message_id": 1},
        work_dir=tmp_path,
    )
    assert r_list["action"] == "slash_command"
    assert f"#{rid}" in sent[-1] and "جدول الباقات" in sent[-1]

    # Telegram /delrule deletes it
    r_del = tg.process_update(
        {"update_id": 91, "message": {"chat": {"id": 8660453656}, "text": f"/delrule {rid}"}},
        token="123456789:AAH_abcdefghijklmnopqrstuvwxyz12345",
        allowed_chat_ids={"8660453656"},
        send_fn=lambda txt, cid, allow_pairing=False: sent.append(txt) or {"ok": True, "message_id": 2},
        work_dir=tmp_path,
    )
    assert r_del["ok"] is True and r_del["action"] == "rule_deleted"
    assert store.list_learned_rules() == []
