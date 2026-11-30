"""Fast offline smoke tests for Jarvis's local safety and diagnostics paths."""
from __future__ import annotations

import py_compile
from pathlib import Path

from tools import execute_tool, get_jarvis_diagnostics, search_web


ROOT = Path(__file__).resolve().parent


def test_python_modules_compile() -> None:
    for name in ("main.py", "tools.py", "mcp_bridge.py", "phone_dashboard.py", "phone_live_bridge.py", "whatsapp_manager.py", "discord_service.py"):
        py_compile.compile(str(ROOT / name), doraise=True)


def test_whatsapp_tools_registered() -> None:
    result = execute_tool("check_whatsapp_notifications", {})
    assert "ok" in result
    assert "count" in result


def test_discord_tools_registered() -> None:
    res_discord = execute_tool("get_discord_status", {})
    assert res_discord.get("ok") is True

    res_vip = execute_tool("manage_whatsapp_vip", {"contact": "TestVIP", "action": "add"})
    assert res_vip.get("ok") is True


def test_read_only_diagnostics() -> None:
    result = get_jarvis_diagnostics()
    assert result["ok"] is True
    assert "recent_tool_activity" in result


def test_confirmation_gate() -> None:
    result = execute_tool("manage_file", {"operation": "delete", "path": "does-not-exist.txt"})
    assert result.get("confirmation_required") is True


def test_search_cache() -> None:
    first = search_web("Jarvis smoke test")
    second = search_web("Jarvis smoke test")
    assert first.get("ok") is True
    assert second.get("cached") is True
