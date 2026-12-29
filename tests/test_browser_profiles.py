import json
from pathlib import Path

from modules.desktop import browser_profiles as bp


def _seed_fake_browsers(local_app_data: Path) -> None:
    chrome_ud = local_app_data / "Google" / "Chrome" / "User Data"
    edge_ud = local_app_data / "Microsoft" / "Edge" / "User Data"
    (chrome_ud / "Default").mkdir(parents=True, exist_ok=True)
    (chrome_ud / "Profile 2").mkdir(parents=True, exist_ok=True)
    (edge_ud / "Default").mkdir(parents=True, exist_ok=True)

    (chrome_ud / "Local State").write_text(
        json.dumps({
            "profile": {
                "info_cache": {
                    "Default": {"name": "Amjad Personal", "user_name": "amjad.rashid@outlook.com"},
                    "Profile 2": {"name": "JARVIS Web", "user_name": "jarvis.media@gmail.com"},
                }
            }
        }),
        encoding="utf-8",
    )
    (edge_ud / "Local State").write_text(
        json.dumps({
            "profile": {
                "info_cache": {
                    "Default": {"name": "Edge Main", "user_name": "amjad.rashid@outlook.com"},
                }
            }
        }),
        encoding="utf-8",
    )

    (chrome_ud / "Profile 2" / "Bookmarks").write_text(
        json.dumps({
            "roots": {
                "bookmark_bar": {
                    "type": "folder",
                    "name": "Bookmarks Bar",
                    "children": [
                        {"type": "url", "name": "Unsafe JS", "url": "javascript:alert(1)"},
                        {"type": "url", "name": "Password Manager", "url": "chrome://password-manager/passwords"},
                    ],
                }
            }
        }),
        encoding="utf-8",
    )
    # Modern signed-in Chrome stores account bookmarks in `AccountBookmarks`!
    (chrome_ud / "Profile 2" / "AccountBookmarks").write_text(
        json.dumps({
            "roots": {
                "bookmark_bar": {
                    "type": "folder",
                    "name": "Account Bar",
                    "children": [
                        {"type": "url", "name": "توب سينما - TopCinema", "url": "https://web6.topcinema.example.org/"},
                    ],
                }
            }
        }),
        encoding="utf-8",
    )
    (edge_ud / "Default" / "Bookmarks").write_text(
        json.dumps({
            "roots": {
                "bookmark_bar": {
                    "type": "folder",
                    "name": "Favorites",
                    "children": [
                        {"type": "url", "name": "UniShare Portal", "url": "https://unishare.example.edu/"},
                    ],
                }
            }
        }),
        encoding="utf-8",
    )


def test_brave_remnants_removed_from_browser_automation_and_tools_system():
    root = Path(__file__).resolve().parents[1]
    ba_src = (root / "modules" / "desktop" / "browser_automation.py").read_text(encoding="utf-8")
    ts_src = (root / "tools_system.py").read_text(encoding="utf-8")
    assert "search.brave.com" not in ba_src
    assert "https://www.google.com/search?q=" in ba_src
    assert "BRAVE_BROWSER_CANDIDATES" not in ts_src
    assert '"brave"' not in ts_src


def test_list_profiles_bind_dedicated_chrome_and_search_bookmarks(tmp_path):
    local_app = tmp_path / "LocalAppData"
    work_dir = tmp_path / "work"
    _seed_fake_browsers(local_app)

    listed = bp.list_browser_profiles("all", local_app_data=local_app, work_dir=work_dir)
    assert listed["ok"] is True and listed["count"] == 3
    browsers = {p["browser"] for p in listed["profiles"]}
    assert browsers == {"chrome", "edge"}

    # Bind dedicated JARVIS Chrome profile by email
    bound = bp.set_jarvis_chrome_profile("jarvis.media@gmail.com", local_app_data=local_app, work_dir=work_dir)
    assert bound["ok"] is True and bound["profile_dir"] == "Profile 2"
    assert bp.get_dedicated_chrome_profile(work_dir=work_dir) == "Profile 2"

    # Search bookmarks finds Chrome signed-in AccountBookmarks with spaceless/Arabic matching
    bm_top = bp.search_browser_bookmarks("Top Cinema", local_app_data=local_app, work_dir=work_dir)
    assert bm_top["ok"] is True and bm_top["count"] == 1
    assert bm_top["matches"][0]["url"] == "https://web6.topcinema.example.org/"
    assert bm_top["matches"][0]["source"] == "account"

    bm_ar = bp.search_browser_bookmarks("توب سينما", local_app_data=local_app, work_dir=work_dir)
    assert bm_ar["ok"] is True and bm_ar["count"] == 1

    # Empty query lists all safe bookmarks (never fails with 'Provide a keyword')
    bm_all = bp.search_browser_bookmarks("", browser="chrome", profile="JARVIS Web", local_app_data=local_app, work_dir=work_dir)
    assert bm_all["ok"] is True and bm_all["count"] == 1
    assert bm_all["matches"][0]["url"] == "https://web6.topcinema.example.org/"

    bm_unsafe = bp.search_browser_bookmarks("password", local_app_data=local_app, work_dir=work_dir)
    assert bm_unsafe["ok"] is True and bm_unsafe["count"] == 0


def test_open_in_browser_profile_uses_dedicated_chrome_and_blocks_internal_urls(tmp_path):
    local_app = tmp_path / "LocalAppData"
    work_dir = tmp_path / "work"
    _seed_fake_browsers(local_app)
    bp.set_jarvis_chrome_profile("JARVIS Web", local_app_data=local_app, work_dir=work_dir)

    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_text("stub", encoding="utf-8")
    launched_cmds: list[list[str]] = []

    class _FakeProc:
        pid = 4242

    # 1. Default Chrome open uses the saved dedicated profile automatically
    res = bp.open_in_browser_profile(
        url="https://topcinema.example.org/",
        browser="chrome",
        local_app_data=local_app,
        work_dir=work_dir,
        exe_override=fake_chrome,
        popen_fn=lambda cmd, shell=False: launched_cmds.append(cmd) or _FakeProc(),
    )
    assert res["ok"] is True and res["profile_dir"] == "Profile 2"
    assert launched_cmds[-1] == [str(fake_chrome), "--profile-directory=Profile 2", "https://topcinema.example.org/"]

    # 2. Internal browser pages and file:// URLs are strictly blocked
    for bad_url in ("chrome://password-manager/passwords", "edge://settings/passwords", "file:///C:/Windows/win.ini", "javascript:alert(1)"):
        blocked = bp.open_in_browser_profile(
            url=bad_url,
            browser="chrome",
            local_app_data=local_app,
            work_dir=work_dir,
            exe_override=fake_chrome,
        )
        assert blocked["ok"] is False


def test_idm_download_cli_builds_safe_command_and_rejects_bad_urls(tmp_path):
    fake_idm = tmp_path / "IDMan.exe"
    fake_idm.write_text("stub", encoding="utf-8")
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    cmds: list[list[str]] = []

    class _FakeProc:
        pid = 999

    res = bp.download_with_idm(
        "https://cdn.example.org/video.mp4",
        filename="episode 01.mp4",
        folder=str(dl_dir),
        start_now=False,
        idm_override=fake_idm,
        popen_fn=lambda cmd, shell=False: cmds.append(cmd) or _FakeProc(),
    )
    assert res["ok"] is True
    assert cmds[-1] == [str(fake_idm), "/d", "https://cdn.example.org/video.mp4", "/p", str(dl_dir.resolve()), "/f", "episode 01.mp4"]
    assert "/n" not in cmds[-1]

    res_now = bp.download_with_idm(
        "https://cdn.example.org/video.mp4",
        start_now=True,
        idm_override=fake_idm,
        popen_fn=lambda cmd, shell=False: cmds.append(cmd) or _FakeProc(),
    )
    assert res_now["ok"] is True and "/n" in cmds[-1]

    bad = bp.download_with_idm("file:///C:/secret.txt", idm_override=fake_idm)
    assert bad["ok"] is False


def test_phase_a_tools_registered_in_voice_and_tool_router():
    import tools
    from modules.core import tool_router

    all_decls = [d for group in tools.TOOL_DECLARATIONS for d in group["function_declarations"]]
    voice_names = {d["name"] for group in tools.VOICE_TOOL_DECLARATIONS for d in group["function_declarations"]}
    assert "browser_profiles_tool" in voice_names
    assert "idm_download" in voice_names

    routed = tool_router.route_tools("افتح كروم بحساب أمجد وابحث في المفضلة", all_decls)
    routed_names = {d["name"] for d in routed.declarations}
    assert "browser_profiles_tool" in routed_names
    assert "idm_download" in routed_names


def test_ffmpeg_hls_flags_and_403_abort_detector(tmp_path):
    log_ok = tmp_path / "ok.log"
    log_ok.write_text("[jarvis-dl] host=cdn.example.org\n", encoding="utf-8")
    assert bp._log_has_fatal_segment_errors(log_ok)[0] is False

    log_403 = tmp_path / "err403.log"
    log_403.write_text(
        "\n".join(
            [
                "[https @ 0x1] HTTP error 403 Forbidden",
                "[in#0] Failed to open segment 1 of playlist 2",
            ]
            * 5
        ),
        encoding="utf-8",
    )
    fatal, reason = bp._log_has_fatal_segment_errors(log_403)
    assert fatal is True and "403" in reason

    cmds: list[list[str]] = []

    class _FakeProc:
        pid = 1234

    res = bp._download_via_ffmpeg(
        "https://cdn.example.org/hls/master.m3u8",
        referer="https://embed.example.org/",
        origin="https://embed.example.org",
        filename="Dark Matter S02E08",
        folder=str(tmp_path),
        popen_fn=lambda cmd, shell=False: cmds.append(cmd) or _FakeProc(),
    )
    assert res["ok"] is True
    assert res["filename"] == "Dark_Matter_S02E08.mp4"
    cmd = cmds[-1]
    assert "-icy" in cmd and cmd[cmd.index("-icy") + 1] == "0"
    assert "-http_seekable" in cmd and cmd[cmd.index("-http_seekable") + 1] == "0"
    assert "-http_persistent" in cmd and cmd[cmd.index("-http_persistent") + 1] == "0"
    assert "-allowed_extensions" in cmd and cmd[cmd.index("-allowed_extensions") + 1] == "ALL"
    assert "-extension_picky" in cmd and cmd[cmd.index("-extension_picky") + 1] == "0"
    assert "-user_agent" in cmd and "Mozilla/5.0" in cmd[cmd.index("-user_agent") + 1]
