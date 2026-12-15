"""Tests for pure-Python Android Smart TV control (ADB over LAN + YouTube + DLNA casting)."""
from __future__ import annotations

import socket
import struct
import tempfile
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

import folder_policy
from modules.desktop import tv_control as tv


class FakeAdbClient:
    """In-memory fake ADB client simulating Android 7.0 SMART_TV responses."""

    def __init__(self, responses: dict[str, str] | None = None, *, volume: int = 12, sleeping: bool = False) -> None:
        self.banner = "device::ro.product.name=cvt_mt5863_eu;ro.product.model=SMART_TV;ro.product.device=cvt_mt5863_eu"
        self.commands: list[str] = []
        self.volume = volume
        self.muted = False
        self.sleeping = sleeping
        self.active_app = "com.cvte.tv.launcher"
        self.packages = [
            "com.google.android.youtube.tv",
            "com.netflix.mediaclient",
            "org.videolan.vlc",
            "com.android.browser",
            "com.cvte.tv.launcher",
            "com.ecloud.eshare.server",
        ]
        self._responses = responses or {}
        self.closed = False

    def connect(self) -> str:
        return self.banner

    def close(self) -> None:
        self.closed = True

    def shell(self, command: str) -> str:
        self.commands.append(command)
        if command in self._responses:
            return self._responses[command]
        if command.startswith("getprop ro.build.version.release"):
            return "7.0"
        if command.startswith("pm list packages"):
            return "\n".join(f"package:{p}" for p in self.packages)
        if command.startswith("dumpsys power"):
            state = "OFF" if self.sleeping else "ON"
            wake = "Asleep" if self.sleeping else "Awake"
            return f"mWakefulness={wake}\nDisplay Power: state={state}"
        if command.startswith("dumpsys window"):
            return f"mCurrentFocus=Window{{abc u0 {self.active_app}/MainActivity}}"
        if command.startswith("dumpsys audio"):
            return (
                "- STREAM_MUSIC:\n"
                f"   Muted: {'true' if self.muted else 'false'}\n"
                "   Min: 0\n"
                "   Max: 100\n"
                f"   Current: 2 (speaker): {self.volume}, 40000000 (default): 75\n"
                "   Devices: speaker\n"
            )
        if "input keyevent 224" in command:
            self.sleeping = False
            return ""
        if command.startswith("service call audio 3 i32 3 i32 "):
            parts = command.split()
            self.volume = max(0, min(100, int(parts[7])))
            return "Result: Parcel(00000000    '....')"
        if "input keyevent 24" in command:
            self.volume = min(100, self.volume + command.count("input keyevent 24"))
            return ""
        if "input keyevent 25" in command:
            self.volume = max(0, self.volume - command.count("input keyevent 25"))
            return ""
        if "input keyevent 164" in command:
            self.muted = not self.muted
            return ""
        if "com.google.android.youtube.tv" in command:
            self.active_app = "com.google.android.youtube.tv"
            return "Starting: Intent { act=android.intent.action.VIEW }"
        if "com.netflix.mediaclient" in command:
            self.active_app = "com.netflix.mediaclient"
            return "Events injected: 1"
        return ""


def test_adb_tcp_wire_protocol_roundtrip_over_loopback() -> None:
    """Verify AdbTcpClient speaks exact ADB CNXN/OPEN/OKAY/WRTE/CLSE binary framing."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    def _recv_exact(conn: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return bytes(buf)

    def _send(conn: socket.socket, cmd: int, a0: int, a1: int, data: bytes = b"") -> None:
        conn.sendall(struct.pack("<6I", cmd, a0, a1, len(data), sum(data) & 0xFFFFFFFF, cmd ^ 0xFFFFFFFF) + data)

    def server_worker() -> None:
        conn, _ = srv.accept()
        with conn:
            cmd, _a0, _a1, ln, _, _ = struct.unpack("<6I", _recv_exact(conn, 24))
            _recv_exact(conn, ln)
            assert cmd == tv._A_CNXN
            _send(conn, tv._A_CNXN, 0x01000000, 4096, b"device::ro.product.model=SMART_TV\x00")

            cmd, lid, _a1, ln, _, _ = struct.unpack("<6I", _recv_exact(conn, 24))
            open_payload = _recv_exact(conn, ln)
            assert cmd == tv._A_OPEN
            assert open_payload == b"shell:getprop ro.build.version.release\x00"
            _send(conn, tv._A_OKAY, 99, lid)
            _send(conn, tv._A_WRTE, 99, lid, b"7.0\r\n")
            ack_cmd, _, _, ack_ln, _, _ = struct.unpack("<6I", _recv_exact(conn, 24))
            if ack_ln:
                _recv_exact(conn, ack_ln)
            assert ack_cmd == tv._A_OKAY
            _send(conn, tv._A_CLSE, 99, lid)
        srv.close()

    t = threading.Thread(target=server_worker, daemon=True)
    t.start()
    try:
        with tv.AdbTcpClient("127.0.0.1", port, timeout=3.0) as client:
            assert "SMART_TV" in client.banner
            out = client.shell("getprop ro.build.version.release")
            assert out == "7.0"
    finally:
        t.join(timeout=2.0)


def test_status_key_and_set_volume_verify_actual_tv_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))
    tv._CACHED_PACKAGES.clear()
    fake = FakeAdbClient(volume=10)

    st = tv.control_tv("status", tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
    assert st["ok"] is True
    assert st["android_version"] == "7.0"
    assert st["volume"] == 10
    assert st["display_on"] is True
    assert fake.closed is True

    vol = tv.control_tv("set_volume", value="50", tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
    assert vol["ok"] is True
    assert vol["before"] == 10
    assert vol["volume"] == 50
    assert vol["method"] == "binder_audio"

    skip = tv.control_tv("skip_ad", tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
    assert skip["ok"] is True
    assert skip["keycode"] == 23

    bad_key = tv.control_tv("key", key="nonexistent_btn", tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
    assert bad_key["ok"] is False


def test_open_app_and_play_youtube_search_wakes_tv_and_launches_video(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))
    tv._CACHED_PACKAGES.clear()
    fake = FakeAdbClient(sleeping=True)

    opened = tv.control_tv("open_app", target="نتفليكس", tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
    assert opened["ok"] is True
    assert opened["package"] == "com.netflix.mediaclient"
    assert any("input keyevent 224" in c for c in fake.commands)

    # Play YouTube by Arabic query (e.g. kids video for little brother) — uses cached package list!
    fake2 = FakeAdbClient(sleeping=True)
    yt = tv.control_tv(
        "play_youtube",
        target="كرتون أطفال سبايدر مان",
        tv_ip="192.168.11.103",
        adb_factory=lambda ip, p: fake2,
        youtube_search_fn=lambda q: [
            {
                "video_id": "dQw4w9WgXcQ",
                "title": "سبايدر مان كرتون للأطفال",
                "channel": "Kids TV",
                "duration": "10:12",
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            }
        ],
    )
    assert yt["ok"] is True
    assert yt["video_id"] == "dQw4w9WgXcQ"
    assert yt["active_app"] == "com.google.android.youtube.tv"
    assert any("https://www.youtube.com/watch?v=dQw4w9WgXcQ" in c for c in fake2.commands)
    assert any("com.google.android.youtube.tv" in c for c in fake2.commands)
    assert not any("pm list packages" in c for c in fake2.commands)


def test_type_rejects_arabic_honestly_and_escapes_ascii_spaces(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))
    fake = FakeAdbClient()

    ar = tv.control_tv("type", value="أغاني أطفال", tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
    assert ar["ok"] is False
    assert "play_youtube" in ar["error"]

    en = tv.control_tv("type", value="spider man", tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
    assert en["ok"] is True
    assert any("input text spider%sman" in c or "input text 'spider%sman'" in c for c in fake.commands)


def test_cast_media_enforces_folder_policy_and_serves_single_file_with_range(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as sandbox_dir:
        sandbox = Path(sandbox_dir)
        granted = sandbox / "granted"
        ungranted = sandbox / "ungranted"
        granted.mkdir()
        ungranted.mkdir()
        monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: tmp_path / "local" / "JARVIS" / "folder-permissions.json")
        folder_policy.add_grant(str(granted), "read")

        secret = ungranted / "private.mp4"
        secret.write_bytes(b"0123456789")
        fake = FakeAdbClient()
        refused = tv.control_tv("cast_media", target=str(secret), tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
        assert refused["ok"] is False

        video = granted / "demo.mp4"
        video.write_bytes(b"ABCDEFGHIJ")
        monkeypatch.setattr(tv, "_detect_local_lan_ip", lambda _ip: "127.0.0.1")
        monkeypatch.setattr(tv, "discover_tv_ssdp", lambda **_kw: {})
        monkeypatch.setattr(tv, "_CACHED_AVTRANSPORT_URL", "")
        res = tv.control_tv("cast_media", target=str(video), tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
        assert res["ok"] is True
        assert res["via"] == "adb_vlc"

        srv = tv._ACTIVE_MEDIA_SERVER
        assert srv is not None
        try:
            # Exact tokenized URL supports Range requests
            r = httpx.get(srv.url, headers={"Range": "bytes=2-5"}, timeout=3.0)
            assert r.status_code == 206
            assert r.content == b"CDEF"
            # Wrong path returns 404 (cannot browse other PC files!)
            bad = httpx.get(f"http://127.0.0.1:{srv.port}/wrong/demo.mp4", timeout=3.0)
            assert bad.status_code == 404
        finally:
            srv.stop()


def test_tv_control_tool_registered_and_selected_for_arabic_and_english_prompts() -> None:
    import tools
    from modules.core import task_orchestrator

    decl_names = {
        decl["name"]
        for group in tools.TOOL_DECLARATIONS
        for decl in group.get("function_declarations", [])
    }
    assert "tv_control" in decl_names
    assert "tv_control" in tools._VOICE_TOOL_NAMES
    assert "tv_control" in task_orchestrator.TOOL_CATEGORIES["tv"]

    for prompt in (
        "شغّل فيديو أطفال على التلفاز",
        "أخفض صوت التلفزة",
        "skip ad on tv",
        "اعرض الفيديو على التلفزيون",
    ):
        _, allowed = task_orchestrator._selected_tool_declarations(prompt)
        assert "tv_control" in allowed


def test_get_tv_ip_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import config

    monkeypatch.setenv("JARVIS_TV_IP", "192.168.11.103")
    assert config.get_tv_ip() == "192.168.11.103"
    monkeypatch.setenv("JARVIS_TV_IP", "auto")
    assert config.get_tv_ip() == ""


