"""Tests for screen capture vs screen analysis permission cards (Choice 2)."""
from __future__ import annotations

from pathlib import Path

import tools
from modules.core.task_orchestrator import _selected_tool_declarations


def test_take_screenshot_executes_directly_without_card_or_vision_scope(monkeypatch):
    tools.clear_screen_approval_scope()
    monkeypatch.setenv("JARVIS_PERMISSION_PROFILE", "normal")
    monkeypatch.setattr("dashboard.settings._load_settings", lambda: {"permission_mode": "normal"})

    calls: list[bool] = []

    def fake_take_screenshot(reuse_last_capture: bool = False):
        calls.append(reuse_last_capture)
        return {"ok": True, "path": "C:/temp/shot.jpg", "message": "Screenshot captured successfully."}

    monkeypatch.setattr(tools, "take_screenshot", fake_take_screenshot)

    res = tools.execute_tool("take_screenshot", {})
    assert res["ok"] is True
    assert res.get("confirmation_required") is not True
    assert calls == [False]
    # Local screenshot alone must NOT open the AI vision approval scope
    assert tools._screen_approval_scope_active() is False


def test_analyze_screen_stages_panel_card_and_executes_on_approve_with_turn_reuse(monkeypatch):
    tools.clear_screen_approval_scope()
    monkeypatch.setenv("JARVIS_PERMISSION_PROFILE", "normal")
    monkeypatch.setattr("dashboard.settings._load_settings", lambda: {"permission_mode": "normal"})

    vision_calls: list[tuple[str, bool]] = []
    queued_events: list[str] = []

    def fake_analyze_screen(request: str, region: str = "", translate_to: str = "", copy_to_clipboard: bool = False, copy_mode: str = "", reuse_last_capture: bool = False):
        vision_calls.append((request, reuse_last_capture))
        return {"ok": True, "analysis": f"Visible content for: {request}", "reused_approved_capture": reuse_last_capture}

    monkeypatch.setattr(tools, "analyze_screen", fake_analyze_screen)
    monkeypatch.setattr("proactive_engine.enqueue_suggestion", lambda msg: queued_events.append(msg) or True)

    # Step 1: Unconfirmed call creates a panel card and does NOT capture/send yet
    staged = tools.execute_tool("analyze_screen", {"request": "اقرأ النص على الشاشة"})
    assert staged["ok"] is False
    assert staged["confirmation_required"] is True
    token = staged["confirmation_token"]
    assert vision_calls == []

    # Step 2: Panel saves user Approve click, then worker executes once
    saved = tools.resolve_decision(token, True, execute=False)
    assert saved["ok"] is True
    executed = tools.resolve_decision(token, True, execute=True)
    assert executed["ok"] is True
    assert executed["analysis"] == "Visible content for: اقرأ النص على الشاشة"
    assert vision_calls == [("اقرأ النص على الشاشة", False)]
    assert any(ev.startswith("[PENDING_RESULT ") for ev in queued_events)
    assert tools._screen_approval_scope_active() is True

    # Step 3: Follow-up visual question in the same turn reuses approved frame without a second card
    followup = tools.execute_tool("analyze_screen", {"request": "ترجم السطر الثاني"})
    assert followup["ok"] is True
    assert vision_calls == [
        ("اقرأ النص على الشاشة", False),
        ("ترجم السطر الثاني", True),
    ]

    # Step 4: Ending the turn clears the vision scope so a later turn asks again
    tools.clear_screen_approval_scope()
    later = tools.execute_tool("analyze_screen", {"request": "سؤال جديد لاحقاً"})
    assert later["ok"] is False
    assert later["confirmation_required"] is True


def test_rejecting_analyze_screen_card_does_not_execute_vision(monkeypatch):
    tools.clear_screen_approval_scope()
    monkeypatch.setenv("JARVIS_PERMISSION_PROFILE", "normal")
    monkeypatch.setattr("dashboard.settings._load_settings", lambda: {"permission_mode": "normal"})

    called = False

    def fake_inspect(**_kwargs):
        nonlocal called
        called = True
        return {"ok": True, "explanation": "should not run"}

    monkeypatch.setattr(tools, "inspect_screen_selection_or_cursor", fake_inspect)

    staged = tools.execute_tool("inspect_screen_selection_or_cursor", {"action": "explain"})
    assert staged["confirmation_required"] is True
    token = staged["confirmation_token"]

    assert tools.resolve_decision(token, False, execute=False)["ok"] is True
    rejected = tools.resolve_decision(token, False, execute=True)
    assert rejected["ok"] is False
    assert rejected["decision"] == "rejected"
    assert called is False
    assert tools._screen_approval_scope_active() is False


def test_orchestrator_and_prompts_route_arabic_and_english_screen_requests():
    for phrase in ("التقط لقطة شاشة", "صور الشاشة", "اقرأ الشاشة", "take a screenshot", "read my screen"):
        _, allowed = _selected_tool_declarations(phrase)
        assert {"take_screenshot", "analyze_screen", "inspect_screen_selection_or_cursor"}.issubset(allowed)

    root = Path(__file__).resolve().parents[1]
    main_src = (root / "main.py").read_text(encoding="utf-8")
    assert 'NEVER say "I don\'t have permission"' in main_src
    assert "Capabilities reachable via `delegate_task`" in main_src
