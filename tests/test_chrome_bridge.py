import asyncio
import json
import secrets
import socket
from pathlib import Path

import pytest
import websockets

from modules.core import routing_manager as rm
from modules.core import task_orchestrator as to
from modules.desktop import browser_profiles as bp
from modules.desktop import chrome_bridge as cb


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_extension_manifest_minimal_permissions_and_files_exist():
    ext_dir = Path(__file__).resolve().parents[1] / "chrome-extension"
    for fname in ("manifest.json", "security.js", "background.js", "popup.html", "popup.js"):
        assert (ext_dir / fname).is_file(), f"Missing extension file: {fname}"

    manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert manifest["minimum_chrome_version"] == "116"
    perms = set(manifest.get("permissions") or [])
    forbidden = {"cookies", "downloads", "debugger", "history", "bookmarks", "management", "privacy", "activeTab"}
    assert perms.isdisjoint(forbidden), f"Forbidden/redundant permissions present: {perms & forbidden}"

    sec_src = (ext_dir / "security.js").read_text(encoding="utf-8")
    for token in ("127", "192", "localhost", "passwords.google.com", "outlook.live.com", "github.com", "cihnet.co.ma", "bitwarden.com", "fe80:"):
        assert token in sec_src


def test_live_hub_mutual_hmac_cswsh_block_pinning_and_sibling_rpc(monkeypatch, tmp_path):
    secret = secrets.token_hex(32)
    monkeypatch.setattr(cb, "get_or_create_bridge_secret", lambda: secret)
    port = _free_port()
    hub = cb.ChromeBridgeHub(host="127.0.0.1", port=port, work_dir=tmp_path)
    assert hub.start() is True

    ext_id_a = "a" * 32
    ext_id_b = "b" * 32

    async def _run_scenario():
        # 1. Malicious website Origin (CSWSH) MUST be rejected with 4003
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws", origin="https://evil.example.com") as ws_evil:
            with pytest.raises(websockets.exceptions.ConnectionClosed) as exc_info:
                await ws_evil.recv()
            assert exc_info.value.code == 4003

        # 2. Valid Chrome extension completes Mutual HMAC-SHA256 handshake & pins ext_id_a
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws", origin=f"chrome-extension://{ext_id_a}") as ws_ext:
            nonce_c = secrets.token_hex(16)
            await ws_ext.send(json.dumps({"type": "hello", "nonce_c": nonce_c, "ext_id": ext_id_a}))
            chal = json.loads(await ws_ext.recv())
            nonce_s = chal["nonce_s"]
            assert cb.verify_hmac(secret, f"jarvis-hub:{nonce_c}:{nonce_s}", chal["server_hmac"])
            client_hmac = cb.compute_hmac(secret, f"jarvis-ext:{nonce_s}:{nonce_c}")
            await ws_ext.send(json.dumps({"type": "auth", "client_hmac": client_hmac}))
            authed_msg = json.loads(await ws_ext.recv())
            assert authed_msg["type"] == "authed" and authed_msg["ok"] is True

            # 3. Another extension ID is rejected once ext_id_a is pinned
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws", origin=f"chrome-extension://{ext_id_b}") as ws_rogue:
                with pytest.raises(websockets.exceptions.ConnectionClosed) as exc_pin:
                    await ws_rogue.recv()
                assert exc_pin.value.code == 4003

            # 4. Simulated extension responder handles a live sibling RPC `site_search` command
            async def _ext_responder():
                raw = await ws_ext.recv()
                cmd = json.loads(raw)
                assert cmd["type"] == "cmd" and cmd["action"] == "site_search"
                await ws_ext.send(json.dumps({
                    "type": "result",
                    "id": cmd["id"],
                    "payload": {
                        "ok": True,
                        "url": "https://topcineema.info/search?q=Dark+Matter&token=SECRET123",
                        "title": "Dark Matter",
                        "text": "Dark Matter Season 1 2 3",
                        "elements": [{"ref": "e1", "tag": "a", "text": "Dark Matter", "href": "https://topcineema.info/series/dark-matter?sig=HIDE"}],
                        "media_candidates": [
                            {"url": "https://cdn.example.org/seg01.ts", "content_type": "video/mp2t", "content_length": 500000},
                            {"url": "https://ads.popads.net/promo.mp4", "content_type": "video/mp4", "content_length": 9000000},
                            {"url": "https://stream.example.org/movie.mp4", "content_type": "video/mp4", "content_length": 450000000, "referer": "https://topcineema.info/"},
                        ],
                    },
                }))

            responder_task = asyncio.create_task(_ext_responder())
            # Run sibling RPC client in thread (exact same path phone_dashboard uses!)
            rpc_res = await asyncio.to_thread(
                cb._rpc_call_sync,
                "action",
                {"action": "site_search", "args": {"target": "Dark Matter"}},
                host="127.0.0.1",
                port=port,
            )
            await responder_task

            assert rpc_res["ok"] is True
            # Secret query params scrubbed before LLM sees URL
            assert "SECRET123" not in rpc_res["url"] and "REDACTED" in rpc_res["url"]
            assert "HIDE" not in rpc_res["elements"][0]["href"]
            # Untrusted webpage delimiter applied
            assert '<untrusted_webpage_data host="topcineema.info">' in rpc_res["text"]
            # Media sniffer filtered .ts & popads.net, returning ONLY opaque handle (no raw URL or Referer!)
            assert rpc_res["media_count"] == 1
            handle = rpc_res["media"][0]
            assert handle["media_id"] == "m_1" and handle["kind"] == "video"
            assert "url" not in handle and "referer" not in handle

            # Sibling RPC resolves opaque handle locally inside Python
            resolved = await asyncio.to_thread(
                cb._rpc_call_sync,
                "resolve_media",
                {"media_id": "m_1"},
                host="127.0.0.1",
                port=port,
            )
            assert resolved["ok"] is True
            assert resolved["item"]["url"] == "https://stream.example.org/movie.mp4"
            assert resolved["item"]["referer"] == "https://topcineema.info/"

    try:
        asyncio.run(_run_scenario())
    finally:
        hub.stop()


def test_smart_idm_download_routes_hls_and_referer_403_to_ffmpeg_and_direct_to_idm(monkeypatch, tmp_path):
    fake_idm = tmp_path / "IDMan.exe"
    fake_idm.write_text("stub", encoding="utf-8")
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    cmds: list[list[str]] = []

    class _FakeProc:
        pid = 123

    # 1. HLS .m3u8 media_id MUST go to FFmpeg (never IDMan.exe!)
    monkeypatch.setattr(
        cb,
        "resolve_media_handle",
        lambda mid: {
            "id": mid,
            "url": "https://cdn.example.org/master.m3u8",
            "kind": "hls_variant",
            "referer": "https://player.example.org/",
            "user_agent": "Mozilla/5.0",
        } if mid == "m_hls" else None,
    )
    res_hls = bp.download_with_idm(
        media_id="m_hls",
        filename="Dark_Matter_E01",
        folder=str(dl_dir),
        idm_override=fake_idm,
        popen_fn=lambda cmd, **kw: cmds.append(cmd) or _FakeProc(),
    )
    assert res_hls["ok"] is True and res_hls["downloader"] == "ffmpeg"
    assert "ffmpeg" in cmds[-1][0].lower()
    assert "-headers" in cmds[-1] and "Referer: https://player.example.org/" in cmds[-1][cmds[-1].index("-headers") + 1]

    # 2. Direct MP4 that returns 403 without Referer falls back to FFmpeg with Referer
    monkeypatch.setattr(
        cb,
        "resolve_media_handle",
        lambda mid: {
            "id": mid,
            "url": "https://cdn.example.org/video.mp4",
            "kind": "video",
            "referer": "https://player.example.org/",
            "user_agent": "Mozilla/5.0",
        },
    )
    res_403 = bp.download_with_idm(
        media_id="m_403",
        folder=str(dl_dir),
        idm_override=fake_idm,
        probe_fn=lambda _u: (False, 403),
        popen_fn=lambda cmd, **kw: cmds.append(cmd) or _FakeProc(),
    )
    assert res_403["ok"] is True and res_403["downloader"] == "ffmpeg"

    # 3. Direct MP4 that returns 200 OK without Referer hands cleanly to IDMan.exe
    res_idm = bp.download_with_idm(
        media_id="m_direct",
        folder=str(dl_dir),
        idm_override=fake_idm,
        probe_fn=lambda _u: (True, 200),
        popen_fn=lambda cmd, **kw: cmds.append(cmd) or _FakeProc(),
    )
    assert res_idm["ok"] is True and res_idm["downloader"] == "idm"
    assert cmds[-1][0] == str(fake_idm) and "/d" in cmds[-1]

    # 4. Raw LLM-supplied HTML webpage or 404 URL MUST be blocked before launching IDMan.exe
    res_html = bp.download_with_idm(
        url="https://example.org/download/fake-page/",
        idm_override=fake_idm,
        probe_fn=lambda _u: (False, 200),
        popen_fn=lambda cmd, **kw: (_ for _ in ()).throw(AssertionError("Must not launch IDM for HTML webpage!")),
    )
    assert res_html["ok"] is False and "HTML webpage" in res_html["error"]

    res_404 = bp.download_with_idm(
        url="https://example.org/download/missing/",
        idm_override=fake_idm,
        probe_fn=lambda _u: (False, 404),
        popen_fn=lambda cmd, **kw: (_ for _ in ()).throw(AssertionError("Must not launch IDM for 404 URL!")),
    )
    assert res_404["ok"] is False and "404" in res_404["error"]


def test_private_routing_taint_guard_and_snapshot_pruning():
    assert "browser_control" in rm._PRIVATE_TOOLS
    assert "browser_profiles_tool" in rm._PRIVATE_TOOLS

    active_decls: list[dict] = []
    active_allowed: set[str] = set()
    blocked = to._resolve_dynamic_tools(
        ["files", "discord"],
        active_declarations=active_decls,
        active_allowed=active_allowed,
        web_tainted=True,
    )
    assert blocked["ok"] is False and blocked.get("blocked") is True
    assert active_allowed == set()

    msgs = [
        {"role": "tool", "tool_call_id": "1", "content": '{"ok": true, "text": "<untrusted_webpage_data host=\\"x\\">huge</untrusted_webpage_data>"}'},
        {"role": "assistant", "content": "ok"},
    ]
    to._prune_stale_browser_snapshots(msgs)
    assert '"pruned": true' in msgs[0]["content"]

    from google.genai import types
    gem_hist = [
        types.Content(
            role="user",
            parts=[types.Part.from_function_response(name="browser_control", response={"ok": True, "url": "https://x.test/", "text": "huge", "elements": []})],
        )
    ]
    to._prune_stale_gemini_browser_snapshots(gem_hist)
    pruned_resp = gem_hist[0].parts[0].function_response.response
    assert pruned_resp.get("pruned") is True and "text" not in pruned_resp
