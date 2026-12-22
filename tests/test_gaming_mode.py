from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from modules.core import gaming_mode

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolated_work_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    gaming_mode._CACHE.update(mtime=None, path=None, enabled=False)
    gaming_mode._SKIPPING.clear()
    yield


def test_default_is_off_and_status_clean():
    assert gaming_mode.is_enabled() is False
    status = gaming_mode.get_status()
    assert status["gaming_mode"] is False and status["paused"] == []


def test_set_enabled_persists_and_logs(tmp_path):
    result = gaming_mode.set_enabled(True, source="test")
    assert result["ok"] and result["gaming_mode"] is True and result["source"] == "test"
    assert json.loads((tmp_path / "gaming_mode.json").read_text(encoding="utf-8"))["enabled"] is True
    assert gaming_mode.is_enabled() is True
    gaming_mode.set_enabled(False, source="test")
    assert gaming_mode.is_enabled() is False
    log_text = "\n".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("*.jsonl"))
    assert '"component": "gaming_mode"' in log_text
    assert '"event": "enabled"' in log_text and '"event": "disabled"' in log_text


def test_state_is_shared_across_processes_via_file(tmp_path):
    (tmp_path / "gaming_mode.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    assert gaming_mode.is_enabled() is True


def test_corrupt_state_file_means_off(tmp_path):
    (tmp_path / "gaming_mode.json").write_text("{not json", encoding="utf-8")
    assert gaming_mode.is_enabled() is False


def test_skip_if_enabled_logs_transitions_once(tmp_path):
    gaming_mode.set_enabled(True, source="test")
    assert gaming_mode.skip_if_enabled("interest_radar") is True
    assert gaming_mode.skip_if_enabled("interest_radar") is True
    gaming_mode.set_enabled(False, source="test")
    assert gaming_mode.skip_if_enabled("interest_radar") is False
    log_text = "\n".join(p.read_text(encoding="utf-8") for p in tmp_path.rglob("*.jsonl"))
    assert log_text.count("interest_radar_paused") == 1
    assert log_text.count("interest_radar_resumed") == 1


def test_tool_handler_actions():
    import tools

    assert tools._set_gaming_mode_tool("on")["gaming_mode"] is True
    assert tools._set_gaming_mode_tool("status")["gaming_mode"] is True
    assert tools._set_gaming_mode_tool("off")["gaming_mode"] is False
    assert tools._set_gaming_mode_tool("banana")["ok"] is False


def test_tool_is_declared_for_voice():
    import tools

    names = {d["name"] for g in tools.VOICE_TOOL_DECLARATIONS for d in g["function_declarations"]}
    assert "set_gaming_mode" in names


def test_every_heavy_loop_is_gated():
    # main is not imported (it rewraps stdout and breaks pytest capture); inspect sources.
    main_src = (ROOT / "main.py").read_text(encoding="utf-8")
    for component in ("daily_health_report", "phone_inbox_watcher", "conversation_digest"):
        assert f'skip_gaming("{component}")' in main_src
    assert 'skip_if_enabled("interest_radar")' in (ROOT / "interest_radar.py").read_text(encoding="utf-8")
    assert 'skip_if_enabled("proactive_watcher")' in (ROOT / "proactive_engine.py").read_text(encoding="utf-8")


def test_paused_proactive_watcher_does_not_freeze_game_detection():
    src = (ROOT / "proactive_engine.py").read_text(encoding="utf-8")
    gate = src.split('skip_if_enabled("proactive_watcher")', 1)[1].split("continue", 1)[0]
    assert '_active_app_cache = ""' in gate


def test_protected_services_are_not_gated():
    for rel in ("modules/core/telegram_service.py", "modules/core/email_watcher.py", "modules/desktop/tv_control.py"):
        assert "gaming_mode" not in (ROOT / rel).read_text(encoding="utf-8")


def test_panel_has_single_topbar_toggle_and_route():
    html = (ROOT / 'desktop_pc_next.html').read_text(encoding='utf-8')
    assert 'id="gamingButton"' in html and 'toggleGamingMode' in html
    assert 'renderGamingMode(!!(overview.companion||{}).gaming_mode)' in html
    assert 'data-gaming=' not in html  # no second toggle path
    assert '/api/companion/gaming' in (ROOT / 'dashboard' / 'routes.py').read_text(encoding='utf-8')

