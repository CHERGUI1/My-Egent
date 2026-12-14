import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import context_store
from dashboard import routes as dash_routes
from dashboard import settings as dash_settings
from modules.core import learning_engine as le
from modules.core import routing_manager as rm
from modules.core.background_log import read_recent_background_events


def _start_test_dashboard(monkeypatch, tmp_path, token: str = "test-panel-token"):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    monkeypatch.setattr(dash_settings, "SETTINGS_FILE", tmp_path / "jarvis-settings.bin")
    monkeypatch.setattr(dash_routes, "SETTINGS_FILE", tmp_path / "jarvis-settings.bin")
    monkeypatch.setattr(dash_routes, "_update_env_file", lambda _k, _v: None)

    state = dash_settings._load_settings()
    dash_routes.set_runtime_state(
        jarvis_settings=state,
        allowed_tool_names=set(),
        task_ledger=None,
        start_stream=lambda: None,
        stop_stream=lambda: None,
        self_tests=lambda *_a, **_kw: {},
        ffmpeg_nvenc_available=lambda: False,
        tools=None,
        jarvis_settings_ref=[state],
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), dash_routes.make_handler(token, None, "", None))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}", token


def _req(url: str, token: str, method: str = "GET", payload: dict | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"X-Jarvis-Token": token}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=8) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_settings_post_no_unbound_local_error_and_persists_customizations(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "modules.desktop.screen_capture.list_monitors",
        lambda: [
            {"index": 1, "left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True, "label": "Monitor 1 · 1920×1080 (Primary)"},
            {"index": 2, "left": 1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False, "label": "Monitor 2 · 1920×1080 (Secondary)"},
        ],
    )
    orig_order = rm.TASK_PROVIDER_ORDER
    server, base, token = _start_test_dashboard(monkeypatch, tmp_path)
    try:
        # 1. POST /api/settings with Voice + Extended Customizations (used to crash with UnboundLocalError!)
        status, data = _req(
            f"{base}/api/settings",
            token,
            method="POST",
            payload={
                "input_mode": "ptt",
                "ptt_key": "ctrl",
                "permission_mode": "normal",
                "proactive_mode": "quiet",
                "screenshot_monitor": "2",
                "task_provider_order": "gemini,groq",
                "browser_channel": "msedge",
                "speech_rms_threshold": 525,
                "input_gain": 3.5,
                "live_keepalive_seconds": 60,
                "digest_enabled": False,
                "learn_autopilot": True,
                "learn_morning_hour": 9,
                "learn_evening_hour": 21,
                "learn_snooze_hours": 6.0,
                "hud_accent": "cyan",
                "hud_density": "compact",
            },
        )
        assert status == 200 and data["ok"] is True
        assert data["proactive_mode"] == "quiet"
        assert data["screenshot_monitor"] == "2"
        assert data["browser_channel"] == "msedge"
        assert data["hud_accent"] == "cyan"
        assert data["hud_density"] == "compact"
        assert data["learn_snooze_hours"] == 6.0
        assert rm.TASK_PROVIDER_ORDER == ("gemini", "groq")

        # 2. GET /api/settings reflects saved customizations + detected monitors
        st_get, got = _req(f"{base}/api/settings", token)
        assert st_get == 200 and got["ok"] is True
        assert got["screenshot_monitor"] == "2"
        assert len(got["available_monitors"]) == 2
        assert got["hud_accent"] == "cyan"

        # 3. GET /api/monitors returns monitor list + selected value
        st_mon, mon = _req(f"{base}/api/monitors", token)
        assert st_mon == 200 and mon["selected"] == "2" and len(mon["monitors"]) == 2
    finally:
        rm.TASK_PROVIDER_ORDER = orig_order
        server.shutdown()
        server.server_close()


def test_panel_test_screenshot_reject_all_rules_and_learning_endpoints(monkeypatch, tmp_path):
    server, base, token = _start_test_dashboard(monkeypatch, tmp_path)
    try:
        # 1. Test screenshot endpoint forwards chosen monitor cleanly
        captured_calls = []
        monkeypatch.setattr(
            dash_routes,
            "take_screenshot",
            lambda **kw: captured_calls.append(kw) or {
                "ok": True,
                "filename": "jarvis-test.jpg",
                "width": 1920,
                "height": 1080,
                "monitor_index": 2,
                "capture_backend": "MSS · Monitor 2",
            },
        )
        st, shot = _req(f"{base}/api/screenshot/test", token, method="POST", payload={"monitor": "2"})
        assert st == 200 and shot["ok"] is True and shot["monitor_index"] == 2
        assert captured_calls[-1]["monitor"] == "2"

        # 2. Reject All Pending endpoint clears all pending decisions and logs background event
        import tools
        rejected_tokens = []
        monkeypatch.setattr(tools, "list_pending_confirmations", lambda: [{"token": "tok_a"}, {"token": "tok_b"}])
        monkeypatch.setattr(tools, "resolve_decision", lambda t, approved: rejected_tokens.append((t, approved)) or {"ok": True})
        st_rej, rej = _req(f"{base}/api/permissions/reject-all", token, method="POST", payload={})
        assert st_rej == 200 and rej["rejected"] == 2
        assert rejected_tokens == [("tok_a", False), ("tok_b", False)]
        events = read_recent_background_events(component="dashboard", work_dir=tmp_path)
        assert any(ev["event"] == "permissions_rejected_all" for ev in events)

        # 3. Customization overview + learning level adjust + rule deletion
        saved_rule = context_store.learn_rule(
            scope="files",
            when_trigger="عند إضافة عنوان لملف",
            do_action="استعمل prepend_text",
        )
        assert saved_rule["ok"] is True
        le.ensure_default_domains(tmp_path)

        st_ov, ov = _req(f"{base}/api/customization/overview", token)
        assert st_ov == 200 and ov["ok"] is True
        assert any(r["id"] == saved_rule["rule_id"] for r in ov["learned_rules"])
        assert len(ov["learning_domains"]) >= 3

        dom_name = ov["learning_domains"][0]["name"]
        old_lvl = ov["learning_domains"][0]["level"]
        st_lvl, lvl = _req(f"{base}/api/learning/domain/level", token, method="POST", payload={"domain": dom_name, "delta": 1})
        assert st_lvl == 200 and lvl["ok"] is True and lvl["level"] == old_lvl + 1

        st_del, deleted = _req(f"{base}/api/rules/delete", token, method="POST", payload={"id": saved_rule["rule_id"]})
        assert st_del == 200 and deleted["ok"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_desktop_pc_next_html_has_no_duplicate_setstate_and_exposes_customizations():
    html = Path(__file__).resolve().parents[1].joinpath("desktop_pc_next.html").read_text(encoding="utf-8")
    assert html.count("function setState(") == 1
    assert 'id="customScreenshotMonitor"' in html
    assert 'id="testScreenshotCaptureBtn"' in html
    assert 'id="saveCustomSettingsBtn"' in html
    assert 'id="rejectAllPending"' in html
    assert 'data-sub="customization"' in html
