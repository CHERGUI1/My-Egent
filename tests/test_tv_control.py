"""Tests for layered pure-Python Android Smart TV control (ADB over LAN + YouTube + DLNA)."""
from __future__ import annotations

import socket
import struct
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

import folder_policy
from modules.desktop import tv_control as tv


class FakeAdbClient:
    """In-memory fake ADB client simulating Android TV responses across Android 7 / 9 / 12."""

    def __init__(
        self,
        *,
        sdk: int = 24,
        release: str = "7.0",
        volume: int = 10,
        sleeping: bool = False,
        fail_volume: bool = False,
        fail_launch: bool = False,
        fail_first_shell: bool = False,
    ) -> None:
        self.banner = "device::ro.product.name=cvt_mt5863_eu;ro.product.model=SMART_TV;ro.product.device=cvt_mt5863_eu"
        self.commands: list[str] = []
        self.sdk = sdk
        self.release = release
        self.volume = volume
        self.muted = False
        self.sleeping = sleeping
        self.fail_volume = fail_volume
        self.fail_launch = fail_launch
        self.fail_first_shell = fail_first_shell
        self.active_app = "com.cvte.tv.launcher"
        self.packages = [
            "com.google.android.youtube.tv",
            "com.netflix.mediaclient",
            "org.videolan.vlc",
            "com.android.browser",
            "com.cvte.tv.launcher",
            "com.ecloud.eshare.server",
        ]
        self.closed = False

    def connect(self) -> str:
        return self.banner

    def close(self) -> None:
        self.closed = True

    def _audio_dump(self) -> str:
        return (
            "- STREAM_MUSIC:\n"
            f"   Muted: {'true' if self.muted else 'false'}\n"
            "   Min: 0\n"
            "   Max: 100\n"
            f"   Current: 2 (speaker): {self.volume}, 40000000 (default): 75\n"
            "   Devices: speaker\n"
        )

    def _power_dump(self) -> str:
        state = "OFF" if self.sleeping else "ON"
        wake = "Asleep" if self.sleeping else "Awake"
        return f"mWakefulness={wake}\nDisplay Power: state={state}"

    def shell(self, command: str) -> str:
        self.commands.append(command)
        if self.fail_first_shell:
            self.fail_first_shell = False
            raise TimeoutError("simulated transient Wi-Fi drop")

        # Support compound snapshot/property commands cleanly
        if tv._SNAP_SEP in command:
            if "dumpsys window" in command:
                return f"\n{tv._SNAP_SEP}\n".join([
                    self.release,
                    str(self.sdk),
                    f"mCurrentFocus=Window{{abc u0 {self.active_app}/MainActivity}}",
                    self._power_dump(),
                    self._audio_dump(),
                ])
            return f"{self.sdk}\n{tv._SNAP_SEP}\n{self.release}"

        if command.startswith("getprop ro.build.version.release"):
            return self.release
        if command.startswith("getprop ro.build.version.sdk"):
            return str(self.sdk)
        if command.startswith("pm list packages"):
            return "\n".join(f"package:{p}" for p in self.packages)
        if command.startswith("dumpsys power"):
            return self._power_dump()
        if command.startswith("dumpsys window"):
            return f"mCurrentFocus=Window{{abc u0 {self.active_app}/MainActivity}}"
        if command.startswith("dumpsys audio"):
            return self._audio_dump()
        if command.startswith("service call audio 3 i32 3 i32 "):
            if not self.fail_volume:
                self.volume = max(0, min(100, int(command.split()[7])))
            return "Result: Parcel(00000000    '....')"
        if command.startswith("media volume --stream 3 --set "):
            if not self.fail_volume:
                self.volume = max(0, min(100, int(command.split()[-1])))
            return ""
        if command.startswith("cmd media_session volume --stream 3 --set "):
            if not self.fail_volume:
                self.volume = max(0, min(100, int(command.split()[-1])))
            return ""
        if command.startswith("input keyevent "):
            codes = [int(tok) for tok in command.split()[2:] if tok.isdigit()]
            for c in codes:
                if c == 224:
                    self.sleeping = False
                elif c == 24 and not self.fail_volume:
                    self.volume = min(100, self.volume + 1)
                elif c == 25 and not self.fail_volume:
                    self.volume = max(0, self.volume - 1)
                elif c == 164:
                    self.muted = not self.muted
            return ""
        if command.startswith("am start") or command.startswith("monkey "):
            if self.fail_launch:
                return "Error: Activity not started, unable to resolve Intent"
            if "com.google.android.youtube.tv" in command:
                self.active_app = "com.google.android.youtube.tv"
                return "Starting: Intent { act=android.intent.action.VIEW }"
            if "com.netflix.mediaclient" in command:
                self.active_app = "com.netflix.mediaclient"
                return "Events injected: 1"
            return "Starting: Intent"
        return ""


@pytest.fixture(autouse=True)
def _clean_tv_state() -> None:
    tv.reset_tv_caches()
    yield
    tv.stop_active_cast_server()
    tv.reset_tv_caches()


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


@pytest.mark.parametrize(
    ("sdk", "release", "expected_method"),
    [
        (24, "7.0", "binder_audio_api24"),
        (28, "9", "media_volume"),
        (31, "12", "cmd_media_session"),
    ],
)
def test_sdk_driven_volume_strategy_across_android_versions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sdk: int,
    release: str,
    expected_method: str,
) -> None:
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))
    fake = FakeAdbClient(sdk=sdk, release=release, volume=10)

    vol = tv.control_tv("set_volume", value="50", tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
    assert vol["ok"] is True
    assert vol["volume"] == 50
    assert vol["method"] == expected_method


def test_honest_failure_when_volume_or_app_launch_does_not_take_effect(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))

    stuck_vol = FakeAdbClient(sdk=24, volume=10, fail_volume=True)
    res_vol = tv.control_tv("set_volume", value="40", tv_ip="192.168.11.103", adb_factory=lambda ip, p: stuck_vol)
    assert res_vol["ok"] is False
    assert res_vol["volume"] == 10

    bad_launch = FakeAdbClient(sdk=24, fail_launch=True)
    res_app = tv.control_tv("open_app", target="netflix", tv_ip="192.168.11.103", adb_factory=lambda ip, p: bad_launch)
    assert res_app["ok"] is False

    res_yt = tv.control_tv(
        "play_youtube",
        target="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        tv_ip="192.168.11.103",
        adb_factory=lambda ip, p: bad_launch,
    )
    assert res_yt["ok"] is False


def test_fast_repeated_keys_and_single_roundtrip_status_with_transient_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))

    # Status uses ONE compound shell call and retries automatically on transient TimeoutError
    calls = {"count": 0}

    def factory(_ip: str, _port: int) -> FakeAdbClient:
        calls["count"] += 1
        return FakeAdbClient(sdk=24, volume=12, fail_first_shell=(calls["count"] == 1))

    st = tv.control_tv("status", tv_ip="192.168.11.103", adb_factory=factory)
    assert st["ok"] is True
    assert st["sdk_int"] == 24
    assert st["volume"] == 12
    assert calls["count"] == 2  # automatically retried once after transient drop!

    # Repeated volume_up uses instant volume setter (not 8 separate input keyevents)
    fake = FakeAdbClient(sdk=24, volume=10)
    up = tv.control_tv("key", key="volume_up", repeat=8, tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
    assert up["ok"] is True
    assert up["volume"] == 18
    assert up["method"] == "binder_audio_api24"

    # Repeated navigation key ("down" x 6) sends ONE batched `input keyevent 20 20 20 20 20 20`
    fake_nav = FakeAdbClient(sdk=24)
    nav = tv.control_tv("key", key="down", repeat=6, tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake_nav)
    assert nav["ok"] is True
    key_cmds = [c for c in fake_nav.commands if c.startswith("input keyevent ")]
    assert key_cmds == ["input keyevent 20 20 20 20 20 20"]


def test_open_app_and_play_youtube_cache_device_profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))
    fake = FakeAdbClient(sleeping=True)

    opened = tv.control_tv("open_app", target="نتفليكس", tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
    assert opened["ok"] is True
    assert opened["package"] == "com.netflix.mediaclient"
    assert any("input keyevent 224" in c for c in fake.commands)

    # Second call reuses cached TvDeviceProfile (zero extra `pm list packages`!)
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


def test_cast_media_folder_policy_range_stop_cast_and_idle_reaper(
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
        res = tv.control_tv("cast_media", target=str(video), tv_ip="192.168.11.103", adb_factory=lambda ip, p: fake)
        assert res["ok"] is True
        assert res["via"] == "adb_vlc"

        srv = tv._ACTIVE_MEDIA_SERVER
        assert srv is not None
        r = httpx.get(srv.url, headers={"Range": "bytes=2-5"}, timeout=3.0)
        assert r.status_code == 206
        assert r.content == b"CDEF"
        assert srv.hit_count == 1
        bad = httpx.get(f"http://127.0.0.1:{srv.port}/wrong/demo.mp4", timeout=3.0)
        assert bad.status_code == 404

        stopped = tv.control_tv("stop_cast")
        assert stopped["ok"] is True
        assert stopped["stopped"] is True
        assert srv.is_stopped is True

        # Verify idle TTL reaper closes an unused server automatically
        short_srv = tv._SingleFileMediaServer(video, "127.0.0.1", idle_ttl_seconds=1.0)
        try:
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and not short_srv.is_stopped:
                time.sleep(0.05)
            assert short_srv.is_stopped is True
        finally:
            short_srv.stop()


def test_tv_control_tool_registered_and_selected_for_arabic_and_english_prompts() -> None:
    import config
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

    assert isinstance(config.get_tv_adb_port(), int)


def test_dhcp_ip_drift_auto_rediscovers_tv_over_lan_and_persists(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("JARVIS_TV_IP", "192.168.11.103")
    tv.reset_tv_caches()

    # Old IP .103 times out; SSDP is silent; LAN ADB scan finds new DHCP IP .107!
    monkeypatch.setattr(tv, "discover_tv_ssdp", lambda **_kw: {})
    monkeypatch.setattr(
        tv,
        "discover_tv_adb_subnet",
        lambda **_kw: {"ip": "192.168.11.107", "banner": "device::ro.product.model=SMART_TV"},
    )
    fake_new = FakeAdbClient(sdk=24, volume=11)

    def fake_open(ip: str, port: int, *, adb_factory=None):
        if ip == "192.168.11.103":
            raise TimeoutError("old DHCP IP dead")
        if ip == "192.168.11.107":
            return fake_new
        raise AssertionError(f"unexpected ip {ip}")

    monkeypatch.setattr(tv, "_open_adb", fake_open)

    res = tv.control_tv("status")
    assert res["ok"] is True
    assert res["ip"] == "192.168.11.107"
    # Persisted to work/tv_state.json so subsequent restarts immediately use .107!
    tv.reset_tv_caches()
    assert tv.resolve_tv_ip() == "192.168.11.107"

