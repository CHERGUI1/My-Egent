from __future__ import annotations

import pytest

from dashboard import ai_handler
from modules.core import task_orchestrator as orchestrator
from modules.core import tool_router


def test_general_questions_return_zero_tools() -> None:
    for q in ("What is the capital of Morocco?", "اشرح لي قانون نيوتن الثاني", "hello jarvis"):
        decls, allowed = orchestrator._selected_tool_declarations(q)
        assert decls == [] and allowed == set(), f"Expected 0 tools for {q!r}, got {allowed}"


def test_discord_and_whatsapp_are_strictly_isolated() -> None:
    _, discord_allowed = orchestrator._selected_tool_declarations("أرسل رسالة في روم study-chat على ديسكورد")
    assert "send_discord_message" in discord_allowed
    assert "send_whatsapp_message" not in discord_allowed
    assert "send_phone_chat_message" not in discord_allowed

    _, wa_allowed = orchestrator._selected_tool_declarations("تحقق من رسائل واتساب الأخيرة")
    assert "check_whatsapp_notifications" in wa_allowed
    assert "send_discord_message" not in wa_allowed

    # Generic "message" without naming Discord or WhatsApp stays lean (not a 42-tool dump!)
    _, generic_allowed = orchestrator._selected_tool_declarations("أرسل رسالة لصديقي")
    assert len(generic_allowed) <= 14
    assert "create_discord_role" not in generic_allowed
    assert "send_phone_chat_message" not in generic_allowed


def test_fts5_automatically_discovers_brand_new_unregistered_tools() -> None:
    """Any future tool (e.g. ESP32 or background removal) is discovered by FTS5 with zero hard-coded rules."""
    custom_catalog = [
        {
            "name": "esp32_desk_display",
            "description": "Control the ESP32-S3 desk screen widget, LED ring color, and status icon over Wi-Fi.",
            "parameters": {"type": "OBJECT", "properties": {"color": {"type": "STRING"}, "text": {"type": "STRING"}}},
        },
        {
            "name": "remove_image_background",
            "description": "Remove background from a photo locally using rembg high-definition cutout model.",
            "parameters": {"type": "OBJECT", "properties": {"input_path": {"type": "STRING"}}},
        },
        {
            "name": "unrelated_weather",
            "description": "Check rainfall radar.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
    ]
    res1 = tool_router.route_tools("set the ESP32 desk screen LED ring color to violet", custom_catalog)
    assert res1.method == "fts5"
    assert "esp32_desk_display" in res1.allowed
    assert "unrelated_weather" not in res1.allowed

    res2 = tool_router.route_tools("remove background cutout from portrait photo using rembg", custom_catalog)
    assert res2.method == "fts5"
    assert "remove_image_background" in res2.allowed


def test_phone_progress_does_not_create_phantom_approval_cards_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JARVIS_PHONE_COMPANION_ENABLED", raising=False)
    called: list[str] = []
    monkeypatch.setattr(ai_handler, "execute_tool", lambda name, _args: called.append(name))
    ai_handler._phone_progress("Working on your task...")
    assert called == []
