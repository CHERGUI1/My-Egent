import json
from pathlib import Path
from types import SimpleNamespace

import tools_system
from modules.core.background_log import read_recent_background_events


def test_discover_start_apps_launches_store_telegram_english_and_arabic(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    monkeypatch.setattr(tools_system, "_start_apps_index", {})
    monkeypatch.setattr(tools_system, "_start_apps_built_at", 0.0)
    monkeypatch.setattr(tools_system, "_build_application_index", lambda: {})
    monkeypatch.setattr(tools_system, "_steam_games", lambda: {})

    payload = [
        {"Name": "Telegram", "AppID": "38833FF26BA1D.UnigramPreview_g9c9v27vpyspw!App"},
        {"Name": "Spotify", "AppID": "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify"},
    ]
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    launched = []
    monkeypatch.setattr(tools_system.subprocess, "run", fake_run)
    monkeypatch.setattr(tools_system.subprocess, "Popen", lambda args, **_kw: launched.append(args))

    # Search finds Telegram from Windows Store StartApps
    search_res = tools_system.search_installed_apps("telegram")
    assert search_res["ok"] is True
    assert any(m["name"].casefold() == "telegram" for m in search_res["matches"])

    # Launch works in English and Arabic phonetic query, and uses cached StartApps (only 1 PowerShell call)
    res_en = tools_system.launch_application("Telegram")
    assert res_en["ok"] is True
    assert launched[-1] == ["explorer.exe", r"shell:AppsFolder\38833FF26BA1D.UnigramPreview_g9c9v27vpyspw!App"]

    res_ar = tools_system.launch_application("تيليجرام")
    assert res_ar["ok"] is True
    assert launched[-1] == ["explorer.exe", r"shell:AppsFolder\38833FF26BA1D.UnigramPreview_g9c9v27vpyspw!App"]
    assert len(calls) == 1

    events = read_recent_background_events(component="tools_system", work_dir=tmp_path)
    assert any(ev["event"] == "start_apps_indexed" and ev["ok"] is True for ev in events)


def test_discover_start_apps_handles_single_dict_and_powershell_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    monkeypatch.setattr(tools_system, "_start_apps_index", {})
    monkeypatch.setattr(tools_system, "_start_apps_built_at", 0.0)

    monkeypatch.setattr(
        tools_system.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"Name": "Telegram", "AppID": "Telegram.App!Main"}),
            stderr="",
        ),
    )
    found = tools_system._discover_start_apps()
    assert found == {"telegram": "Telegram.App!Main"}

    # Failure does not raise and logs background failure event
    monkeypatch.setattr(tools_system, "_start_apps_built_at", 0.0)
    monkeypatch.setattr(
        tools_system.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("powershell timed out")),
    )
    fallback = tools_system._discover_start_apps()
    assert isinstance(fallback, dict)
    events = read_recent_background_events(component="tools_system", work_dir=tmp_path)
    assert any(ev["event"] == "start_apps_index_failed" for ev in events)


def test_scan_user_exe_candidates_finds_user_apps_and_skips_uninstallers(monkeypatch, tmp_path):
    appdata = tmp_path / "Roaming"
    local = tmp_path / "Local"
    tg = appdata / "Telegram Desktop" / "Telegram.exe"
    tg.parent.mkdir(parents=True)
    tg.write_bytes(b"MZ")

    custom = local / "Programs" / "Obsidian" / "Obsidian.exe"
    uninstaller = local / "Programs" / "Obsidian" / "Uninstall Obsidian.exe"
    custom.parent.mkdir(parents=True)
    custom.write_bytes(b"MZ")
    uninstaller.write_bytes(b"MZ")

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(local))

    found = tools_system._scan_user_exe_candidates()
    assert "telegram" in found and found["telegram"] == tg.resolve()
    assert "obsidian" in found and found["obsidian"] == custom.resolve()
    assert not any("uninstall" in key for key in found)


def test_start_menu_roots_survives_permission_error(monkeypatch):
    def raising_is_dir(_self):
        raise PermissionError("Access is denied")

    monkeypatch.setattr(Path, "is_dir", raising_is_dir)
    assert tools_system._start_menu_roots() == []
