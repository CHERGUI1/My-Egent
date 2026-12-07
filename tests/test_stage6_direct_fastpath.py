from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import config
import tools
import tools_system
from modules.core.routing_manager import ErrorKind, classify_api_error


def test_direct_voice_fastpath_includes_chained_daily_tools():
    declared_names = {
        d["name"]
        for group in tools.VOICE_TOOL_DECLARATIONS
        for d in group.get("function_declarations", [])
    }
    expected_direct = {
        "launch_application",
        "close_application",
        "adjust_system_volume",
        "mute_system_volume",
        "media_control",
        "take_screenshot",
        "analyze_screen",
        "manage_file",
        "manage_file_batch",
        "read_text_file",
        "list_files",
        "search_files",
        "read_pdf_document",
        "open_file",
        "search_web",
        "open_url",
        "check_whatsapp_notifications",
        "read_whatsapp_chat",
        "send_whatsapp_message",
        "send_whatsapp_voice_note",
        "play_whatsapp_voice_note",
        "transcribe_whatsapp_voice_note",
        "get_whatsapp_group_digest",
        "inspect_whatsapp_study_image",
        "send_discord_message",
        "check_discord_messages",
        "discord_control",
        "local_timer_reminder",
        "acknowledge_reminder",
        "save_commitment",
        "delegate_task",
    }
    assert expected_direct <= tools._VOICE_TOOL_NAMES
    assert expected_direct <= declared_names


def test_close_application_resolves_arabic_riot_games_variants(monkeypatch, tmp_path):
    import context_store

    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    terminated = []

    class FakeProc:
        def __init__(self, pid: int, name: str, exe: str = ""):
            self.info = {"pid": pid, "name": name, "exe": exe}
            self.pid = pid

        def terminate(self):
            terminated.append((self.pid, self.info["name"]))

    fake_procs = [
        FakeProc(410, "RiotClientServices.exe", r"C:\Riot Games\Riot Client\RiotClientServices.exe"),
        FakeProc(411, "RiotClientUx.exe", r"C:\Riot Games\Riot Client\UX\RiotClientUx.exe"),
        FakeProc(999, "explorer.exe", r"C:\Windows\explorer.exe"),
    ]
    monkeypatch.setattr("modules.desktop.app_resolver.get_visible_window_titles_by_pid", lambda: {})
    monkeypatch.setattr(tools_system.psutil, "process_iter", lambda attrs: fake_procs)
    monkeypatch.setattr(
        tools_system.psutil,
        "Process",
        lambda pid: next(p for p in fake_procs if p.pid == pid),
    )

    res = tools_system.close_application("تطبيق Riot Games")
    assert res["ok"] is True
    assert res["closed"] is True
    assert {name for _, name in terminated} == {"RiotClientServices.exe", "RiotClientUx.exe"}

    terminated.clear()
    res_typo = tools_system.close_application("تطبيق Rio Game")
    assert res_typo["ok"] is False
    assert res_typo["needs_disambiguation"] is True
    assert "Riot" in res_typo["suggested_app"]

    context_store.learn_correction("app", "Rio Game", res_typo["suggested_app"])
    res_learned = tools_system.close_application("تطبيق Rio Game")
    assert res_learned["ok"] is True
    assert res_learned["used_learned_alias"] is True
    assert len(terminated) == 2


def test_main_instructions_enable_direct_chaining_and_question_vs_action_rule():
    main_source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert "Direct Chained Fast-Path" in main_source
    assert "Question vs Action Rule" in main_source
    assert "(1) call a direct local tool" in main_source
    assert "(2) use sandbox code" in main_source
    assert "(3) use the screen as a last resort" in main_source
    assert "Never use generated code to perform user-file operations." in main_source


def test_deadline_exceeded_504_classified_as_model_unavailable_and_2026_models_configured():
    err = "ServerError: 504 DEADLINE_EXCEEDED. {'error': {'code': 504, 'message': 'Deadline expired before operation could complete.'}}"
    assert classify_api_error(err) == ErrorKind.MODEL_UNAVAILABLE
    assert classify_api_error("404 NOT_FOUND", status_code=404) == ErrorKind.MODEL_UNAVAILABLE
    assert "gemini-2.5-flash" not in config.MODEL_ROLE_FAST_TOOLS_FALLBACKS
    assert "gemini-2.5-flash" not in config.MODEL_ROLE_TASK_FALLBACKS
