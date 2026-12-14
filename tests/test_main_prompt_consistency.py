from pathlib import Path


def test_main_delegate_section_does_not_duplicate_direct_voice_tools():
    source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    start = source.index("Capabilities reachable via `delegate_task`")
    end = source.index("Direct Video Production Studio")
    delegate_block = source[start:end]

    # These tools are direct in _VOICE_TOOL_NAMES and must not be advertised as delegate_task tools.
    for direct_tool in (
        "discord_control",
        "launch_application",
        "take_screenshot",
        "analyze_screen",
        "search_web",
        "get_weather",
        "media_control",
        "adjust_system_volume",
        "check_whatsapp_notifications",
        "send_whatsapp_message",
        "render_neon_video",
        "read_text_file",
    ):
        assert direct_tool not in delegate_block, f"{direct_tool} should not be under delegate_task"

    assert "ONE request = ONE path" in source
    assert "log_background_event(" in source


def test_main_does_not_bypass_execute_tool_for_mcp():
    source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert "await mcp_bridge.call(" not in source
    assert "When active `mcp_memory_*` Knowledge Graph tools are available" not in source

