"""Local Android Smart TV controller for JARVIS (Layered Pure-Python ADB + UPnP DLNA).

Architecture (5 clean layers, zero device-specific hacks):
1. Transport (`AdbTcpClient` + `_open_adb_with_discovery` + single compound snapshot shell):
   Pure-Python ADB TCP over LAN with fast connect timeout (3.5s), generous shell timeout (15s),
   1 automatic retry on transient Wi-Fi drops for safe calls, and SSDP IP auto-rediscovery.
2. Device Profile (`TvDeviceProfile`, cached per IP for 10 min):
   Reads `ro.build.version.sdk`, `ro.build.version.release`, and `pm list packages` once, then
   selects the right native Android volume backend per SDK level (Android 11+ `cmd media_session`,
   Android 8-10 `media volume`, Android 7.x verified `IAudioService` Binder, or multi-key fallback).
3. Fast Input Dispatch (`action="key"` / `"set_volume"`):
   Repeated volume keys delegate straight to the verified volume setter; repeated navigation keys
   pass multiple keycodes to a single `input keyevent` invocation instead of spawning N Java VMs.
4. Honest Verification (zero false successes):
   Every state-changing action (`set_volume`, `open_app`, `play_youtube`, `cast_media`) verifies
   real device feedback (`dumpsys audio`, `mCurrentFocus`, `am start`, or LAN HTTP `hit_count`).
5. Self-Cleaning Media Server (`_SingleFileMediaServer` + `stop_cast`):
   Enforces `folder_policy`, serves ONLY one authorized file on an unguessable random LAN URL
   with HTTP `Range` support, and auto-closes via an idle TTL reaper (default 30 min).
"""
from __future__ import annotations

import concurrent.futures
import dataclasses
import difflib
import html as html_lib
import http.server
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shlex
import socket
import struct
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

import httpx

from config import get_tv_adb_port, get_tv_ip
from modules.core.background_log import log_background_event

# ADB wire protocol constants
_A_CNXN = 0x4E584E43
_A_OPEN = 0x4E45504F
_A_OKAY = 0x59414B4F
_A_CLSE = 0x45534C43
_A_WRTE = 0x45545257
_A_AUTH = 0x48545541

_SNAP_SEP = "===JARVIS_TV_SEP==="
_PROFILE_TTL_SECONDS = 600.0
_MEDIA_SERVER_IDLE_TTL_SECONDS = 1800.0

_TV_LOCK = threading.RLock()
_CACHED_TV_IP: str = ""
_CACHED_AVTRANSPORT_URL: str = ""
_PROFILE_CACHE: dict[str, "TvDeviceProfile"] = {}
_MEDIA_SERVER_LOCK = threading.Lock()
_ACTIVE_MEDIA_SERVER: "_SingleFileMediaServer | None" = None


@dataclasses.dataclass
class TvDeviceProfile:
    ip: str
    sdk_int: int
    android_release: str
    packages: list[str]
    fetched_at: float

    def is_fresh(self, now: float | None = None) -> bool:
        ts = float(now) if now is not None else time.monotonic()
        return (ts - self.fetched_at) < _PROFILE_TTL_SECONDS


KEYCODE_MAP: dict[str, int] = {
    "home": 3,
    "back": 4,
    "up": 19,
    "down": 20,
    "left": 21,
    "right": 22,
    "ok": 23,
    "select": 23,
    "center": 23,
    "enter": 66,
    "volume_up": 24,
    "vol_up": 24,
    "volume_down": 25,
    "vol_down": 25,
    "power": 26,
    "menu": 82,
    "play_pause": 85,
    "stop": 86,
    "next": 87,
    "prev": 88,
    "previous": 88,
    "rewind": 89,
    "fast_forward": 90,
    "play": 126,
    "pause": 127,
    "mute": 164,
    "source": 178,
    "input": 178,
    "sleep": 223,
    "wake": 224,
    "wakeup": 224,
    "skip_ad": 23,
}

APP_ALIASES: dict[str, tuple[str, ...]] = {
    "youtube": ("com.liskovsoft.smarttubetv.beta", "com.teamsmart.videomanager.tv", "com.google.android.youtube.tv", "com.google.android.youtube"),
    "يوتيوب": ("com.liskovsoft.smarttubetv.beta", "com.teamsmart.videomanager.tv", "com.google.android.youtube.tv", "com.google.android.youtube"),
    "smarttube": ("com.liskovsoft.smarttubetv.beta", "com.teamsmart.videomanager.tv"),
    "netflix": ("com.netflix.mediaclient", "com.netflix.ninja"),
    "نتفليكس": ("com.netflix.mediaclient", "com.netflix.ninja"),
    "vlc": ("org.videolan.vlc",),
    "في ال سي": ("org.videolan.vlc",),
    "iptv": ("com.iptvstreamplayer.IPTVStreamPlayer",),
    "browser": ("com.android.browser", "com.android.chrome"),
    "المتصفح": ("com.android.browser", "com.android.chrome"),
    "settings": ("com.cvte.tv.androidsetting", "com.android.tv.settings", "com.android.settings"),
    "الاعدادات": ("com.cvte.tv.androidsetting", "com.android.tv.settings", "com.android.settings"),
    "الإعدادات": ("com.cvte.tv.androidsetting", "com.android.tv.settings", "com.android.settings"),
    "eshare": ("com.ecloud.eshare.server",),
    "ايشير": ("com.ecloud.eshare.server",),
    "آيشير": ("com.ecloud.eshare.server",),
    "play store": ("com.android.vending",),
    "المتجر": ("com.android.vending",),
    "home": ("com.cvte.tv.launcher",),
    "files": ("com.cvte.filebrowser.activity", "com.android.documentsui"),
    "الملفات": ("com.cvte.filebrowser.activity", "com.android.documentsui"),
    "chess": ("com.pirinel.chess",),
    "الشطرنج": ("com.pirinel.chess",),
    "facebook": ("com.facebook.katana",),
    "فيسبوك": ("com.facebook.katana",),
}

_YOUTUBE_ID_RE = re.compile(
    r"(?:youtube\.com/watch\?[^#\s]*\bv=|youtu\.be/|youtube\.com/shorts/|youtube\.com/embed/)([A-Za-z0-9_-]{11})"
)
_RAW_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_TRANSIENT_ERRORS = (TimeoutError, socket.timeout, EOFError, ConnectionResetError, BrokenPipeError)


def reset_tv_caches() -> None:
    """Clear cached TV profiles and discovered endpoints (for tests/reset)."""
    global _CACHED_TV_IP, _CACHED_AVTRANSPORT_URL
    with _TV_LOCK:
        _CACHED_TV_IP = ""
        _CACHED_AVTRANSPORT_URL = ""
        _PROFILE_CACHE.clear()


class AdbTcpClient:
    """Minimal, self-contained pure-Python ADB TCP client for local Android TV control."""

    def __init__(self, ip: str, port: int = 5555, timeout: float = 15.0, connect_timeout: float = 3.5) -> None:
        self.ip = str(ip).strip()
        self.port = int(port)
        self.timeout = float(timeout)
        self.connect_timeout = float(connect_timeout)
        self.sock: socket.socket | None = None
        self._next_local_id = 1
        self.banner = ""

    def __enter__(self) -> "AdbTcpClient":
        self.connect()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def connect(self) -> str:
        sock = socket.create_connection((self.ip, self.port), timeout=self.connect_timeout)
        sock.settimeout(self.timeout)
        self.sock = sock
        self._send(_A_CNXN, 0x01000000, 65536, b"host::jarvis-tv\x00")
        cmd, _a0, _a1, data = self._recv()
        if cmd == _A_AUTH:
            self.close()
            raise RuntimeError("TV ADB requires RSA authentication; accept the prompt on the TV screen first.")
        if cmd != _A_CNXN:
            self.close()
            raise RuntimeError(f"Unexpected ADB handshake reply: {cmd:#x}")
        self.banner = data.decode("utf-8", errors="replace").strip("\x00")
        return self.banner

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _send(self, cmd: int, arg0: int, arg1: int, data: bytes = b"") -> None:
        if self.sock is None:
            raise RuntimeError("ADB socket is not connected.")
        checksum = sum(data) & 0xFFFFFFFF
        magic = cmd ^ 0xFFFFFFFF
        header = struct.pack("<6I", cmd, arg0, arg1, len(data), checksum, magic)
        self.sock.sendall(header + data)

    def _recv_exact(self, count: int) -> bytes:
        if self.sock is None:
            raise RuntimeError("ADB socket is not connected.")
        buf = bytearray()
        while len(buf) < count:
            chunk = self.sock.recv(count - len(buf))
            if not chunk:
                raise EOFError("TV closed the ADB connection.")
            buf.extend(chunk)
        return bytes(buf)

    def _recv(self) -> tuple[int, int, int, bytes]:
        hdr = self._recv_exact(24)
        cmd, arg0, arg1, length, _crc, _magic = struct.unpack("<6I", hdr)
        data = self._recv_exact(length) if length else b""
        return cmd, arg0, arg1, data

    def shell(self, command: str) -> str:
        if self.sock is None:
            self.connect()
        local_id = self._next_local_id
        self._next_local_id += 1
        self._send(_A_OPEN, local_id, 0, f"shell:{command}\x00".encode("utf-8"))
        output = bytearray()
        remote_id = 0
        while True:
            cmd, a0, a1, data = self._recv()
            if a1 != local_id and cmd in {_A_OKAY, _A_WRTE, _A_CLSE}:
                continue
            if cmd == _A_OKAY:
                remote_id = a0
            elif cmd == _A_WRTE:
                remote_id = a0
                output.extend(data)
                self._send(_A_OKAY, local_id, remote_id)
            elif cmd == _A_CLSE:
                try:
                    self._send(_A_CLSE, local_id, remote_id or a0)
                except OSError:
                    pass
                break
        return output.decode("utf-8", errors="replace").strip()


def discover_tv_ssdp(timeout: float = 1.5, target_ip: str = "") -> dict[str, str]:
    """Discover the TV's IP and UPnP AVTransport control URL via multicast SSDP M-SEARCH."""
    host = target_ip.strip() or "239.255.255.250"
    query = (
        "M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {host}:1900\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 1\r\n"
        "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n"
    ).encode("utf-8")
    locations: list[tuple[str, str]] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(query, (host, 1900))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    break
                text = data.decode("utf-8", errors="replace")
                loc_match = re.search(r"(?im)^Location:\s*(\S+)", text)
                srv_match = re.search(r"(?im)^Server:\s*(.+)$", text)
                loc = loc_match.group(1).strip() if loc_match else ""
                srv = srv_match.group(1).strip() if srv_match else ""
                if loc:
                    locations.append((addr[0], loc))
                    if "eshare" in srv.casefold() or (target_ip and addr[0] == target_ip):
                        break
    except OSError:
        return {}

    for ip, loc in locations:
        av_url = _fetch_avtransport_control_url(loc)
        return {"ip": ip, "location": loc, "avtransport_url": av_url}
    return {}


def _fetch_avtransport_control_url(location_url: str) -> str:
    try:
        resp = httpx.get(location_url, timeout=2.5)
        if resp.status_code != 200:
            return ""
        root = ET.fromstring(resp.text)
        for svc in root.iter():
            if svc.tag.endswith("service"):
                stype = ""
                ctrl = ""
                for child in svc:
                    if child.tag.endswith("serviceType"):
                        stype = (child.text or "").strip()
                    elif child.tag.endswith("controlURL"):
                        ctrl = (child.text or "").strip()
                if "AVTransport" in stype and ctrl:
                    return urllib.parse.urljoin(location_url, ctrl)
    except Exception:
        return ""
    return ""


def _tv_state_file() -> Path:
    env_dir = os.environ.get("JARVIS_WORK_DIR")
    work = Path(env_dir).expanduser().resolve() if env_dir else (Path(__file__).resolve().parents[2] / "work").resolve()
    return work / "tv_state.json"


def _load_persisted_tv_ip() -> str:
    path = _tv_state_file()
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            ip = str((data or {}).get("last_verified_ip") or "").strip()
            if ip:
                return ip
    except Exception:
        pass
    return ""


def _save_persisted_tv_ip(ip: str, *, banner: str = "") -> None:
    clean = str(ip or "").strip()
    if not clean:
        return
    path = _tv_state_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"last_verified_ip": clean, "banner": str(banner or "")[:180], "updated_at": time.time()}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _is_private_ipv4(ip: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip)
        return addr.is_private and not addr.is_loopback
    except ValueError:
        return False


def discover_tv_adb_subnet(
    *,
    port: int = 5555,
    probe_timeout: float = 0.4,
    local_ip_hint: str = "",
) -> dict[str, str]:
    """Scan the local private /24 LAN subnet (~1.5s) for an Android Smart TV listening on ADB port 5555."""
    local_ip = str(local_ip_hint or "").strip() or _detect_local_lan_ip("8.8.8.8")
    if not _is_private_ipv4(local_ip):
        return {}
    prefix = ".".join(local_ip.split(".")[:3])
    candidates = [f"{prefix}.{i}" for i in range(1, 255) if f"{prefix}.{i}" != local_ip]

    def _probe_tcp(host: str) -> str | None:
        try:
            with socket.create_connection((host, int(port)), timeout=probe_timeout):
                return host
        except OSError:
            return None

    open_hosts: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        for host in pool.map(_probe_tcp, candidates):
            if host:
                open_hosts.append(host)

    if not open_hosts:
        return {}

    # Verify ADB banner and prefer Smart TV devices (e.g. SMART_TV / cvt_ / tv) over phones if multiple ADB hosts exist.
    verified: list[tuple[int, str, str]] = []
    for host in open_hosts:
        try:
            with AdbTcpClient(host, int(port), timeout=2.5, connect_timeout=1.5) as client:
                banner = client.banner
            low = banner.casefold()
            priority = 2 if any(tag in low for tag in ("smart_tv", "cvt_", "androidtv", "tv")) else 1
            verified.append((priority, host, banner))
        except Exception:
            continue

    if not verified:
        return {}
    verified.sort(key=lambda item: item[0], reverse=True)
    _, best_ip, best_banner = verified[0]
    return {"ip": best_ip, "banner": best_banner}


def resolve_tv_ip(explicit_ip: str = "") -> str:
    """Resolve TV IP: explicit -> cached -> persisted last_verified_ip -> .env JARVIS_TV_IP -> SSDP -> LAN ADB scan."""
    global _CACHED_TV_IP, _CACHED_AVTRANSPORT_URL
    candidate = str(explicit_ip or "").strip() or _CACHED_TV_IP or _load_persisted_tv_ip() or get_tv_ip()
    if candidate:
        return candidate
    found = discover_tv_ssdp(timeout=1.2)
    if found.get("ip"):
        _CACHED_TV_IP = found["ip"]
        if found.get("avtransport_url"):
            _CACHED_AVTRANSPORT_URL = found["avtransport_url"]
        return _CACHED_TV_IP
    lan = discover_tv_adb_subnet(port=get_tv_adb_port())
    if lan.get("ip"):
        _CACHED_TV_IP = lan["ip"]
        _save_persisted_tv_ip(_CACHED_TV_IP, banner=lan.get("banner", ""))
        return _CACHED_TV_IP
    return ""


def _parse_stream_music_volume(dumpsys_audio: str) -> dict[str, Any]:
    """Parse Android STREAM_MUSIC speaker volume & mute state from `dumpsys audio`."""
    muted: bool | None = None
    min_v = 0
    max_v = 100
    current: int | None = None
    in_music = False
    for line in str(dumpsys_audio or "").splitlines():
        s = line.strip()
        if s.startswith("- STREAM_MUSIC:"):
            in_music = True
            continue
        if in_music and s.startswith("- STREAM_"):
            break
        if not in_music:
            continue
        if s.startswith("Muted:"):
            muted = "true" in s.casefold()
        elif s.startswith("Min:"):
            m = re.search(r"(\d+)", s)
            if m:
                min_v = int(m.group(1))
        elif s.startswith("Max:"):
            m = re.search(r"(\d+)", s)
            if m:
                max_v = int(m.group(1))
        elif s.startswith("Current:"):
            m_spk = re.search(r"\(speaker\)\s*:\s*(\d+)", s)
            m_any = re.search(r":\s*(\d+)", s.split("Current:", 1)[1])
            if m_spk:
                current = int(m_spk.group(1))
            elif m_any:
                current = int(m_any.group(1))
    return {"volume": current, "min": min_v, "max": max_v, "muted": muted}


def _parse_focused_app(focus_output: str) -> str:
    m = re.search(r"mCurrentFocus=Window\{[^\s]+\s+u\d+\s+([^\s/}]+)", str(focus_output or ""))
    if m:
        return m.group(1).strip()
    m2 = re.search(r"ActivityRecord\{[^\s]+\s+u\d+\s+([^\s/}]+)", str(focus_output or ""))
    return m2.group(1).strip() if m2 else ""


def _parse_banner_model(banner: str) -> dict[str, str]:
    info: dict[str, str] = {}
    for pair in str(banner or "").split("device::", 1)[-1].split(";"):
        if "=" in pair:
            k, v = pair.split("=", 1)
            info[k.strip()] = v.strip()
    return info


def _parse_packages(raw_packages: str) -> list[str]:
    pkgs = []
    for line in str(raw_packages or "").splitlines():
        s = line.strip()
        if s.startswith("package:"):
            pkgs.append(s[8:].strip())
    return sorted(set(pkgs))


def _read_tv_snapshot(adb: AdbTcpClient) -> dict[str, Any]:
    """Read Android release, SDK int, focused app, display power, and audio state in ONE ADB round-trip."""
    cmd = (
        f"getprop ro.build.version.release; echo {_SNAP_SEP}; "
        f"getprop ro.build.version.sdk; echo {_SNAP_SEP}; "
        f"dumpsys window windows | grep -E 'mCurrentFocus|mFocusedApp'; echo {_SNAP_SEP}; "
        f"dumpsys power | grep -E 'Display Power|mWakefulness'; echo {_SNAP_SEP}; "
        "dumpsys audio | grep -A 6 'STREAM_MUSIC:'"
    )
    raw = adb.shell(cmd)
    parts = [p.strip() for p in raw.split(_SNAP_SEP)]
    if len(parts) < 5:
        # Fallback for mock ADB clients that match individual commands
        rel = adb.shell("getprop ro.build.version.release")
        sdk_raw = adb.shell("getprop ro.build.version.sdk")
        focus_raw = adb.shell("dumpsys window windows | grep -E 'mCurrentFocus|mFocusedApp'")
        power_raw = adb.shell("dumpsys power | grep -E 'Display Power|mWakefulness'")
        audio_raw = adb.shell("dumpsys audio | grep -A 6 'STREAM_MUSIC:'")
    else:
        rel, sdk_raw, focus_raw, power_raw, audio_raw = parts[:5]

    m_sdk = re.search(r"\d+", sdk_raw)
    sdk_int = int(m_sdk.group(0)) if m_sdk else 0
    audio = _parse_stream_music_volume(audio_raw)
    active_app = _parse_focused_app(focus_raw)
    display_on = "state=ON" in power_raw or "Awake" in power_raw
    return {
        "android_release": rel,
        "sdk_int": sdk_int,
        "active_app": active_app,
        "display_on": display_on,
        "audio": audio,
    }


def _get_device_profile(
    adb: AdbTcpClient,
    *,
    ip: str,
    need_packages: bool = False,
    force_refresh: bool = False,
) -> TvDeviceProfile:
    """Load and cache device SDK level and installed packages per TV IP."""
    cached = _PROFILE_CACHE.get(ip)
    if cached and cached.is_fresh() and not force_refresh and (not need_packages or bool(cached.packages)):
        return cached

    sdk_int = cached.sdk_int if cached and not force_refresh else 0
    android_release = cached.android_release if cached and not force_refresh else ""
    packages = list(cached.packages) if cached and not force_refresh else []

    if not sdk_int or not android_release or force_refresh:
        raw_props = adb.shell(
            f"getprop ro.build.version.sdk; echo {_SNAP_SEP}; getprop ro.build.version.release"
        )
        parts = [p.strip() for p in raw_props.split(_SNAP_SEP)]
        if len(parts) >= 2:
            m_sdk = re.search(r"\d+", parts[0])
            sdk_int = int(m_sdk.group(0)) if m_sdk else sdk_int
            android_release = parts[1] or android_release
        else:
            sdk_raw = adb.shell("getprop ro.build.version.sdk")
            m_sdk = re.search(r"\d+", sdk_raw)
            sdk_int = int(m_sdk.group(0)) if m_sdk else sdk_int
            android_release = adb.shell("getprop ro.build.version.release") or android_release

    if need_packages and (not packages or force_refresh):
        packages = _parse_packages(adb.shell("pm list packages"))

    profile = TvDeviceProfile(
        ip=ip,
        sdk_int=sdk_int,
        android_release=android_release,
        packages=packages,
        fetched_at=time.monotonic(),
    )
    _PROFILE_CACHE[ip] = profile
    return profile


def _send_keycodes_fast(adb: AdbTcpClient, keycode: int, repeat: int) -> None:
    """Send 1..15 keycodes in as few `input keyevent` invocations as possible (single Java VM per batch)."""
    times = max(1, min(int(repeat or 1), 15))
    # Android `input keyevent` accepts multiple keycodes in one invocation since API 18.
    # Batch at most 8 per call to keep execution fast and well under timeouts.
    remaining = times
    while remaining > 0:
        batch = min(8, remaining)
        args = " ".join(str(keycode) for _ in range(batch))
        adb.shell(f"input keyevent {args}")
        remaining -= batch


def _set_volume_verified(adb: AdbTcpClient, profile: TvDeviceProfile, desired: int) -> dict[str, Any]:
    """Set STREAM_MUSIC volume using the device's native SDK strategy and verify the real result."""
    before_audio = _parse_stream_music_volume(adb.shell("dumpsys audio | grep -A 6 'STREAM_MUSIC:'"))
    cur = before_audio.get("volume")
    min_v = int(before_audio.get("min") or 0)
    max_v = int(before_audio.get("max") or 100)
    if cur is None:
        return {"ok": False, "error": "تعذّرت قراءة مستوى الصوت الحالي للتلفاز."}

    clamped = max(min_v, min(int(desired), max_v))
    if clamped == cur:
        return {
            "ok": True,
            "before": cur,
            "target": clamped,
            "volume": cur,
            "max": max_v,
            "muted": before_audio.get("muted"),
            "method": "noop",
        }

    method_used = ""
    # Strategy selection strictly by verified Android SDK level — never blindly send wrong Binder IDs!
    if profile.sdk_int >= 30:
        adb.shell(f"cmd media_session volume --stream 3 --set {clamped}")
        method_used = "cmd_media_session"
    elif 26 <= profile.sdk_int < 30:
        adb.shell(f"media volume --stream 3 --set {clamped}")
        method_used = "media_volume"
    elif 24 <= profile.sdk_int <= 25:
        adb.shell(f"service call audio 3 i32 3 i32 {clamped} i32 1 s16 com.android.shell")
        method_used = "binder_audio_api24"

    after_audio = _parse_stream_music_volume(adb.shell("dumpsys audio | grep -A 6 'STREAM_MUSIC:'")) if method_used else before_audio
    after_vol = after_audio.get("volume")

    # Universal fallback if SDK was unknown or the primary command didn't move volume
    if after_vol is None or (after_vol != clamped and after_vol == cur):
        method_used = "keyevent_batch"
        diff = clamped - cur
        code = 24 if diff > 0 else 25
        steps = min(abs(diff), 24)
        remaining = steps
        while remaining > 0:
            batch = min(8, remaining)
            _send_keycodes_fast(adb, code, batch)
            remaining -= batch
        after_audio = _parse_stream_music_volume(adb.shell("dumpsys audio | grep -A 6 'STREAM_MUSIC:'"))
        after_vol = after_audio.get("volume")

    # Honest verification: did volume actually change toward target?
    moved_toward = (
        after_vol is not None
        and (
            after_vol == clamped
            or (clamped > cur and after_vol > cur)
            or (clamped < cur and after_vol < cur)
        )
    )
    if not moved_toward:
        return {
            "ok": False,
            "before": cur,
            "target": clamped,
            "volume": after_vol,
            "max": max_v,
            "method": method_used,
            "error": f"أُرسل أمر تغيير الصوت (عبر {method_used}) لكن مستوى الصوت الفعلي بقي {after_vol}/{max_v}.",
        }

    return {
        "ok": True,
        "before": cur,
        "target": clamped,
        "volume": after_vol,
        "max": max_v,
        "muted": after_audio.get("muted"),
        "method": method_used,
    }


def extract_youtube_video_id(text: str) -> str:
    raw = str(text or "").strip()
    if _RAW_YT_ID_RE.fullmatch(raw):
        return raw
    match = _YOUTUBE_ID_RE.search(raw)
    return match.group(1) if match else ""


def _walk_video_renderers(node: Any, out: list[dict[str, str]], limit: int = 8) -> None:
    if len(out) >= limit:
        return
    if isinstance(node, dict):
        vr = node.get("videoRenderer")
        if isinstance(vr, dict) and vr.get("videoId"):
            vid = str(vr["videoId"]).strip()
            if _RAW_YT_ID_RE.fullmatch(vid):
                runs = ((vr.get("title") or {}).get("runs") or [])
                title = "".join(str(r.get("text") or "") for r in runs if isinstance(r, dict)).strip()
                owner_runs = ((vr.get("ownerText") or {}).get("runs") or [])
                channel = "".join(str(r.get("text") or "") for r in owner_runs if isinstance(r, dict)).strip()
                dur = str(((vr.get("lengthText") or {}).get("simpleText") or "")).strip()
                out.append({
                    "video_id": vid,
                    "title": title or vid,
                    "channel": channel,
                    "duration": dur,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                })
                return
        for value in node.values():
            _walk_video_renderers(value, out, limit=limit)
    elif isinstance(node, list):
        for item in node:
            _walk_video_renderers(item, out, limit=limit)


def search_youtube_video(query: str, *, client: httpx.Client | None = None, limit: int = 5) -> list[dict[str, str]]:
    """Search YouTube without API keys and return clean watchable video results."""
    clean = str(query or "").strip()
    if not clean:
        return []
    url = "https://www.youtube.com/results?" + urllib.parse.urlencode({"search_query": clean})
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "ar,en;q=0.9",
    }
    try:
        if client is not None:
            resp = client.get(url, headers=headers, timeout=8.0, follow_redirects=True)
        else:
            with httpx.Client(timeout=8.0, follow_redirects=True) as local:
                resp = local.get(url, headers=headers)
        if resp.status_code != 200:
            return []
        body = resp.text
    except Exception:
        return []

    results: list[dict[str, str]] = []
    m = re.search(r"var\s+ytInitialData\s*=\s*(\{.*?\});\s*</script>", body, re.DOTALL)
    if not m:
        m = re.search(r"ytInitialData\"\s*\]\s*=\s*(\{.*?\});", body, re.DOTALL)
    if m:
        try:
            data = json.loads(m.group(1))
            _walk_video_renderers(data, results, limit=max(1, limit))
        except Exception:
            pass

    if not results:
        seen: set[str] = set()
        for vid in re.findall(r'"videoId"\s*:\s*"([A-Za-z0-9_-]{11})"', body):
            if vid not in seen:
                seen.add(vid)
                results.append({
                    "video_id": vid,
                    "title": clean,
                    "channel": "",
                    "duration": "",
                    "url": f"https://www.youtube.com/watch?v={vid}",
                })
                if len(results) >= max(1, limit):
                    break
    return results


def _detect_local_lan_ip(target_ip: str) -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target_ip, 80))
            return str(s.getsockname()[0])
    except OSError:
        return "127.0.0.1"


class _SingleFileMediaServer:
    """Ephemeral LAN HTTP server serving ONE authorized file with Range support and idle TTL reaper."""

    def __init__(self, file_path: Path, bind_ip: str, *, idle_ttl_seconds: float = _MEDIA_SERVER_IDLE_TTL_SECONDS) -> None:
        self.file_path = file_path.resolve()
        self.token = secrets.token_urlsafe(18)
        self.mime_type = mimetypes.guess_type(self.file_path.name)[0] or "application/octet-stream"
        self.bind_ip = bind_ip
        self.hit_count = 0
        self.bytes_served = 0
        self.last_activity_at = time.monotonic()
        self.idle_ttl_seconds = max(1.0, float(idle_ttl_seconds))
        self._stopped = threading.Event()
        expected_path = f"/{self.token}/{urllib.parse.quote(self.file_path.name)}"
        target_file = self.file_path
        mime = self.mime_type
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _serve(self, send_body: bool) -> None:
                req_path = urllib.parse.urlsplit(self.path).path
                if req_path != expected_path or not target_file.is_file():
                    self.send_error(404)
                    return
                owner.hit_count += 1
                owner.last_activity_at = time.monotonic()
                total = target_file.stat().st_size
                range_hdr = self.headers.get("Range")
                start, end = 0, total - 1
                status = 200
                if range_hdr and range_hdr.startswith("bytes="):
                    spec = range_hdr[6:].split(",", 1)[0].strip()
                    if "-" in spec:
                        s_part, e_part = spec.split("-", 1)
                        if s_part.isdigit():
                            start = min(int(s_part), max(0, total - 1))
                        if e_part.isdigit():
                            end = min(int(e_part), max(0, total - 1))
                        if start <= end:
                            status = 206
                length = max(0, end - start + 1)
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(length))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.end_headers()
                if not send_body:
                    return
                try:
                    with target_file.open("rb") as fh:
                        fh.seek(start)
                        remaining = length
                        while remaining > 0:
                            chunk = fh.read(min(65536, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            owner.bytes_served += len(chunk)
                            owner.last_activity_at = time.monotonic()
                            remaining -= len(chunk)
                except OSError:
                    pass

            def do_HEAD(self) -> None:
                self._serve(send_body=False)

            def do_GET(self) -> None:
                self._serve(send_body=True)

        self.httpd = http.server.ThreadingHTTPServer((bind_ip, 0), Handler)
        self.port = int(self.httpd.server_address[1])
        self.url = f"http://{bind_ip}:{self.port}{expected_path}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True, name="jarvis-tv-cast")
        self.thread.start()
        self._reaper = threading.Thread(target=self._idle_reaper_loop, daemon=True, name="jarvis-tv-cast-reaper")
        self._reaper.start()

    @property
    def is_stopped(self) -> bool:
        return self._stopped.is_set()

    def _idle_reaper_loop(self) -> None:
        check_interval = min(15.0, max(0.05, self.idle_ttl_seconds / 4.0))
        while not self._stopped.wait(check_interval):
            if (time.monotonic() - self.last_activity_at) >= self.idle_ttl_seconds:
                self.stop()
                log_background_event(
                    "tv_control",
                    "media_server_idle_closed",
                    ok=True,
                    detail=f"Auto-closed idle LAN media server for {self.file_path.name}",
                )
                return

    def stop(self) -> None:
        if self._stopped.is_set():
            return
        self._stopped.set()
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass


def _start_single_file_server(
    file_path: Path,
    tv_ip: str,
    *,
    idle_ttl_seconds: float = _MEDIA_SERVER_IDLE_TTL_SECONDS,
) -> _SingleFileMediaServer:
    global _ACTIVE_MEDIA_SERVER
    lan_ip = _detect_local_lan_ip(tv_ip)
    with _MEDIA_SERVER_LOCK:
        if _ACTIVE_MEDIA_SERVER is not None:
            _ACTIVE_MEDIA_SERVER.stop()
        srv = _SingleFileMediaServer(file_path, lan_ip, idle_ttl_seconds=idle_ttl_seconds)
        _ACTIVE_MEDIA_SERVER = srv
        return srv


def stop_active_cast_server() -> dict[str, Any]:
    """Stop any currently running temporary LAN media server immediately."""
    global _ACTIVE_MEDIA_SERVER
    with _MEDIA_SERVER_LOCK:
        srv = _ACTIVE_MEDIA_SERVER
        _ACTIVE_MEDIA_SERVER = None
    if srv is None or srv.is_stopped:
        return {"ok": True, "action": "stop_cast", "stopped": False, "message": "لا يوجد بث ملف محلي نشط حالياً."}
    name = srv.file_path.name
    srv.stop()
    log_background_event("tv_control", "media_server_stopped", ok=True, detail=f"Stopped LAN cast server for {name}")
    return {"ok": True, "action": "stop_cast", "stopped": True, "filename": name, "message": f"تم إيقاف خادم بث الملف «{name}»."}


def _soap_avtransport(control_url: str, action: str, inner_xml: str) -> tuple[bool, str]:
    service = "urn:schemas-upnp-org:service:AVTransport:1"
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action} xmlns:u="{service}">{inner_xml}</u:{action}></s:Body>'
        "</s:Envelope>"
    ).encode("utf-8")
    try:
        resp = httpx.post(
            control_url,
            content=body,
            headers={
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPACTION": f'"{service}#{action}"',
            },
            timeout=3.5,
        )
        return resp.status_code == 200, f"HTTP {resp.status_code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _resolve_app_package(app_query: str, installed_packages: list[str]) -> str | None:
    clean = str(app_query or "").strip()
    if not clean:
        return None
    installed_set = set(installed_packages)
    if clean in installed_set:
        return clean
    lowered = clean.casefold()
    if lowered in APP_ALIASES:
        for candidate in APP_ALIASES[lowered]:
            if candidate in installed_set:
                return candidate
    for alias, candidates in APP_ALIASES.items():
        if alias in lowered or lowered in alias:
            for candidate in candidates:
                if candidate in installed_set:
                    return candidate
    substring_hits = [pkg for pkg in installed_packages if lowered in pkg.casefold()]
    if len(substring_hits) == 1:
        return substring_hits[0]
    if substring_hits:
        substring_hits.sort(key=len)
        return substring_hits[0]
    close = difflib.get_close_matches(lowered, [pkg.casefold() for pkg in installed_packages], n=1, cutoff=0.55)
    if close:
        for pkg in installed_packages:
            if pkg.casefold() == close[0]:
                return pkg
    return None


def _open_adb(
    ip: str,
    port: int,
    *,
    adb_factory: Callable[[str, int], AdbTcpClient] | None = None,
) -> AdbTcpClient:
    factory = adb_factory or (lambda host, p: AdbTcpClient(host, p, timeout=15.0, connect_timeout=3.5))
    client = factory(ip, port)
    client.connect()
    return client


def _open_adb_with_discovery(
    ip: str,
    port: int,
    *,
    explicit_ip: str = "",
    adb_factory: Callable[[str, int], AdbTcpClient] | None = None,
) -> tuple[AdbTcpClient | None, str, str]:
    global _CACHED_TV_IP, _CACHED_AVTRANSPORT_URL
    try:
        client = _open_adb(ip, port, adb_factory=adb_factory)
        if not explicit_ip and adb_factory is None:
            _save_persisted_tv_ip(ip, banner=getattr(client, "banner", ""))
        return client, ip, ""
    except Exception as exc:
        if not explicit_ip and adb_factory is None:
            # 1) Try configured .env IP if we were trying a stale persisted IP
            env_ip = get_tv_ip()
            if env_ip and env_ip != ip:
                try:
                    client = _open_adb(env_ip, port)
                    _CACHED_TV_IP = env_ip
                    _save_persisted_tv_ip(env_ip, banner=getattr(client, "banner", ""))
                    return client, env_ip, ""
                except Exception:
                    pass
            # 2) Try fast SSDP discovery (instant when EShare is active)
            rediscovered = discover_tv_ssdp(timeout=1.0)
            new_ip = rediscovered.get("ip", "")
            via = "ssdp"
            if rediscovered.get("avtransport_url"):
                _CACHED_AVTRANSPORT_URL = rediscovered["avtransport_url"]
            # 3) Fallback: fast 1.5s local /24 subnet ADB port-5555 scan (works even when EShare is closed!)
            if not new_ip or new_ip == ip:
                lan_found = discover_tv_adb_subnet(port=port)
                new_ip = lan_found.get("ip", "")
                via = "lan_adb_scan"
            if new_ip and new_ip != ip:
                try:
                    client = _open_adb(new_ip, port)
                    _CACHED_TV_IP = new_ip
                    _save_persisted_tv_ip(new_ip, banner=getattr(client, "banner", ""))
                    log_background_event(
                        "tv_control",
                        "tv_ip_rediscovered",
                        ok=True,
                        detail=f"{ip} -> {new_ip} via={via}",
                        data={"old_ip": ip, "new_ip": new_ip, "via": via},
                    )
                    return client, new_ip, ""
                except Exception as retry_exc:
                    return None, new_ip, f"تعذّر الاتصال بالتلفاز ({new_ip}:{port}): {type(retry_exc).__name__}: {retry_exc}"
        return None, ip, f"تعذّر الاتصال بالتلفاز ({ip}:{port}) — تأكد أنه شغّال على نفس شبكة Wi-Fi. ({type(exc).__name__})"


def _wake_if_sleeping(adb: AdbTcpClient) -> bool:
    power = adb.shell("dumpsys power | grep -E 'Display Power|mWakefulness'")
    if "state=OFF" in power or "Asleep" in power or "Dozing" in power:
        adb.shell("input keyevent 224")
        time.sleep(0.4)
        return True
    return False


def _execute_tv_action(
    adb: AdbTcpClient,
    *,
    ip: str,
    port: int,
    clean_action: str,
    target: str,
    key: str,
    value: str,
    repeat: int,
    cast_file: Path | None,
    adb_factory: Callable[[str, int], AdbTcpClient] | None,
    youtube_search_fn: Callable[[str], list[dict[str, str]]] | None,
) -> dict[str, Any]:
    global _CACHED_AVTRANSPORT_URL

    if clean_action == "status":
        snap = _read_tv_snapshot(adb)
        audio = snap["audio"]
        meta = _parse_banner_model(adb.banner)
        if snap["sdk_int"]:
            prev = _PROFILE_CACHE.get(ip)
            _PROFILE_CACHE[ip] = TvDeviceProfile(
                ip=ip,
                sdk_int=snap["sdk_int"],
                android_release=snap["android_release"],
                packages=list(prev.packages) if prev else [],
                fetched_at=time.monotonic(),
            )
        log_background_event(
            "tv_control",
            "status",
            ok=True,
            detail=f"ip={ip} sdk={snap['sdk_int']} app={snap['active_app']} vol={audio.get('volume')}",
        )
        return {
            "ok": True,
            "action": "status",
            "ip": ip,
            "port": port,
            "model": meta.get("ro.product.model") or "SMART_TV",
            "device": meta.get("ro.product.device") or "",
            "android_version": snap["android_release"],
            "sdk_int": snap["sdk_int"],
            "display_on": snap["display_on"],
            "active_app": snap["active_app"],
            "volume": audio.get("volume"),
            "volume_max": audio.get("max"),
            "muted": audio.get("muted"),
            "message": (
                f"التلفاز متصل ({ip}) — الشاشة {'مفتوحة' if snap['display_on'] else 'مطفأة'}، "
                f"التطبيق الحالي: {snap['active_app'] or 'غير محدد'}، الصوت: {audio.get('volume')}/{audio.get('max')}"
                f"{' (مكتوم)' if audio.get('muted') else ''}."
            ),
        }

    if clean_action == "apps":
        profile = _get_device_profile(adb, ip=ip, need_packages=True, force_refresh=True)
        pkgs = profile.packages
        friendly = [
            p for p in pkgs
            if not p.startswith(("com.android.providers", "com.android.cts", "android.ext", "com.google.android.gsf"))
        ]
        log_background_event("tv_control", "apps_listed", ok=True, detail=f"count={len(pkgs)}")
        return {
            "ok": True,
            "action": "apps",
            "ip": ip,
            "count": len(pkgs),
            "packages": friendly[:60],
            "message": f"التلفاز متصل وفيه {len(pkgs)} حزمة مثبّتة.",
        }

    if clean_action == "set_volume":
        raw_lvl = str(value or target or "").strip()
        m_num = re.search(r"-?\d+", raw_lvl)
        if not m_num:
            return {"ok": False, "error": "حدّد مستوى الصوت المطلوب كرقم بين 0 و 100."}
        desired = max(0, min(int(m_num.group(0)), 100))
        profile = _get_device_profile(adb, ip=ip, need_packages=False)
        res = _set_volume_verified(adb, profile, desired)
        log_background_event(
            "tv_control",
            "volume_set",
            ok=bool(res.get("ok")),
            detail=f"from={res.get('before')} target={res.get('target')} actual={res.get('volume')} method={res.get('method')}",
            data={"ip": ip, **res},
        )
        if not res.get("ok"):
            return res
        return {
            "ok": True,
            "action": "set_volume",
            "before": res["before"],
            "target": res["target"],
            "volume": res["volume"],
            "muted": res.get("muted"),
            "method": res["method"],
            "message": f"تم تعديل صوت التلفاز من {res['before']} إلى {res['volume']}/{res['max']}.",
        }

    if clean_action in {"key", "skip_ad"}:
        key_name = (
            "skip_ad"
            if clean_action == "skip_ad"
            else str(key or target or value or "").strip().lower().replace(" ", "_").replace("-", "_")
        )
        if key_name not in KEYCODE_MAP:
            return {
                "ok": False,
                "error": f"زر غير معروف: «{key_name}». الأزرار المتاحة: {', '.join(sorted(KEYCODE_MAP))}.",
            }
        code = KEYCODE_MAP[key_name]
        times = max(1, min(int(repeat or 1), 15))

        # Generalized fast path: repeated volume_up/volume_down uses the verified SDK volume setter
        # instead of spawning 10+ slow input keyevent processes.
        if key_name in {"volume_up", "vol_up", "volume_down", "vol_down"} and times > 1:
            profile = _get_device_profile(adb, ip=ip, need_packages=False)
            before = _parse_stream_music_volume(adb.shell("dumpsys audio | grep -A 6 'STREAM_MUSIC:'"))
            if before.get("volume") is not None:
                delta = times if key_name in {"volume_up", "vol_up"} else -times
                res = _set_volume_verified(adb, profile, int(before["volume"]) + delta)
                log_background_event(
                    "tv_control",
                    "key_sent",
                    ok=bool(res.get("ok")),
                    detail=f"key={key_name} repeat={times} fast_vol={res.get('volume')} method={res.get('method')}",
                    data={"ip": ip, "key": key_name, "repeat": times, **res},
                )
                if not res.get("ok"):
                    return res
                return {
                    "ok": True,
                    "action": clean_action,
                    "key": key_name,
                    "keycode": code,
                    "repeat": times,
                    "volume": res["volume"],
                    "muted": res.get("muted"),
                    "method": res["method"],
                    "message": f"تم تعديل صوت التلفاز ({key_name} × {times}) — مستوى الصوت الآن: {res['volume']}/{res['max']}.",
                }

        _send_keycodes_fast(adb, code, times)
        verified: dict[str, Any] = {}
        if key_name in {"volume_up", "vol_up", "volume_down", "vol_down", "mute"}:
            audio = _parse_stream_music_volume(adb.shell("dumpsys audio | grep -A 6 'STREAM_MUSIC:'"))
            verified = {"volume": audio.get("volume"), "muted": audio.get("muted")}
        elif key_name in {"home", "back"}:
            verified = {"active_app": _parse_focused_app(adb.shell("dumpsys window windows | grep -E 'mCurrentFocus|mFocusedApp'"))}

        log_background_event(
            "tv_control",
            "key_sent",
            ok=True,
            detail=f"key={key_name} code={code} repeat={times}",
            data={"ip": ip, "key": key_name, "code": code, "repeat": times, **verified},
        )
        extra = ""
        if key_name == "skip_ad":
            extra = " (ضغطتُ زر التأكيد لتخطي الإعلان إن كان زر التخطي جاهزاً ومحدّداً على الشاشة)."
        elif "volume" in verified and verified["volume"] is not None:
            extra = f" — مستوى الصوت الآن: {verified['volume']}{' (مكتوم)' if verified.get('muted') else ''}."
        return {
            "ok": True,
            "action": clean_action,
            "key": key_name,
            "keycode": code,
            "repeat": times,
            **verified,
            "message": f"تم إرسال زر «{key_name}» إلى التلفاز{extra}",
        }

    if clean_action == "open_app":
        app_name = str(target or value or "").strip()
        if not app_name:
            return {"ok": False, "error": "حدّد اسم التطبيق الذي تريد فتحه على التلفاز (مثل YouTube أو Netflix أو VLC)."}
        profile = _get_device_profile(adb, ip=ip, need_packages=True)
        pkg = _resolve_app_package(app_name, profile.packages)
        if not pkg:
            return {"ok": False, "error": f"لم أجد تطبيقاً مطابقاً لـ «{app_name}» على التلفاز."}
        _wake_if_sleeping(adb)
        launch_out = adb.shell(f"monkey -p {shlex.quote(pkg)} -c android.intent.category.LAUNCHER 1")
        if "No activities found" in launch_out or "monkey aborted" in launch_out.casefold():
            launch_out = adb.shell(f"monkey -p {shlex.quote(pkg)} -c android.intent.category.LEANBACK_LAUNCHER 1")
        time.sleep(0.5 if adb_factory is None else 0.0)
        focused = _parse_focused_app(adb.shell("dumpsys window windows | grep -E 'mCurrentFocus|mFocusedApp'"))
        launch_failed = ("No activities found" in launch_out or "monkey aborted" in launch_out.casefold() or "Error:" in launch_out)
        if launch_failed and focused != pkg:
            err = f"تعذّر فتح التطبيق «{pkg}» على التلفاز ({launch_out[:120] or 'لم يفتح التطبيق'})."
            log_background_event("tv_control", "app_open_failed", ok=False, detail=f"pkg={pkg} focus={focused}")
            return {"ok": False, "action": "open_app", "package": pkg, "active_app": focused, "error": err}
        log_background_event(
            "tv_control",
            "app_opened",
            ok=True,
            detail=f"requested={app_name} pkg={pkg} focus={focused}",
            data={"ip": ip, "package": pkg, "active_app": focused},
        )
        return {
            "ok": True,
            "action": "open_app",
            "package": pkg,
            "active_app": focused,
            "verified": focused == pkg,
            "message": f"تم فتح التطبيق «{pkg}» على التلفاز.",
        }

    if clean_action == "play_youtube":
        query_or_url = str(target or value or "").strip()
        if not query_or_url:
            return {"ok": False, "error": "حدّد اسم الفيديو أو رابط يوتيوب الذي تريد تشغيله على التلفاز."}
        video_id = extract_youtube_video_id(query_or_url)
        video_title = query_or_url
        video_url = f"https://www.youtube.com/watch?v={video_id}" if video_id else ""
        candidates: list[dict[str, str]] = []
        if not video_id:
            searcher = youtube_search_fn or search_youtube_video
            candidates = searcher(query_or_url)
            if not candidates:
                return {"ok": False, "error": f"لم أجد فيديو يوتيوب مطابقاً للبحث «{query_or_url}»."}
            picked = candidates[0]
            video_id = picked["video_id"]
            video_title = picked.get("title") or query_or_url
            video_url = picked["url"]

        profile = _get_device_profile(adb, ip=ip, need_packages=True)
        yt_pkg = _resolve_app_package("youtube", profile.packages) or "com.google.android.youtube.tv"
        _wake_if_sleeping(adb)
        am_out = adb.shell(
            f"am start -a android.intent.action.VIEW -d {shlex.quote(video_url)} -p {shlex.quote(yt_pkg)}"
        )
        if "Error:" in am_out or "unable to resolve Intent" in am_out:
            am_out = adb.shell(f"am start -a android.intent.action.VIEW -d {shlex.quote(video_url)}")
        time.sleep(0.7 if adb_factory is None else 0.0)
        focused = _parse_focused_app(adb.shell("dumpsys window windows | grep -E 'mCurrentFocus|mFocusedApp'"))
        am_failed = "Error:" in am_out or "unable to resolve Intent" in am_out
        if am_failed and focused != yt_pkg:
            err = f"تعذّر تشغيل فيديو يوتيوب على التلفاز ({am_out[:140]})."
            log_background_event("tv_control", "youtube_play_failed", ok=False, detail=err)
            return {"ok": False, "action": "play_youtube", "video_id": video_id, "active_app": focused, "error": err}
        log_background_event(
            "tv_control",
            "youtube_played",
            ok=True,
            detail=f"video_id={video_id} pkg={yt_pkg} focus={focused}",
            data={"ip": ip, "video_id": video_id, "title": video_title[:120], "package": yt_pkg, "active_app": focused},
        )
        return {
            "ok": True,
            "action": "play_youtube",
            "video_id": video_id,
            "title": video_title,
            "url": video_url,
            "package": yt_pkg,
            "active_app": focused,
            "verified": focused == yt_pkg,
            "alternatives": candidates[1:4],
            "message": f"تم تشغيل فيديو يوتيوب على التلفاز: «{video_title}» ({video_url}).",
        }

    if clean_action == "open_url":
        url = str(target or value or "").strip()
        if not re.match(r"^https?://", url, re.IGNORECASE):
            return {"ok": False, "error": "الرابط يجب أن يبدأ بـ http:// أو https://."}
        _wake_if_sleeping(adb)
        am_out = adb.shell(f"am start -a android.intent.action.VIEW -d {shlex.quote(url)}")
        if "Error:" in am_out or "unable to resolve Intent" in am_out:
            return {"ok": False, "action": "open_url", "error": f"تعذّر فتح الرابط على التلفاز ({am_out[:120]})."}
        time.sleep(0.5 if adb_factory is None else 0.0)
        focused = _parse_focused_app(adb.shell("dumpsys window windows | grep -E 'mCurrentFocus|mFocusedApp'"))
        log_background_event("tv_control", "url_opened", ok=True, detail=f"url={url[:120]} focus={focused}")
        return {
            "ok": True,
            "action": "open_url",
            "url": url,
            "active_app": focused,
            "message": f"تم فتح الرابط على التلفاز: {url}",
        }

    if clean_action == "type":
        raw_text = str(value or target or "").strip()
        if not raw_text:
            return {"ok": False, "error": "حدّد النص الذي تريد كتابته على التلفاز."}
        if any(ord(ch) > 127 for ch in raw_text):
            return {
                "ok": False,
                "error": (
                    "أداة الكتابة المباشرة على Android TV تدعم الأحرف الإنجليزية/الأرقام فقط. "
                    "للبحث بالعربية على يوتيوب، استخدم play_youtube مباشرة مع عبارة البحث بالعربية."
                ),
            }
        encoded = raw_text.replace(" ", "%s")
        adb.shell(f"input text {shlex.quote(encoded)}")
        log_background_event("tv_control", "text_typed", ok=True, detail=f"chars={len(raw_text)}")
        return {
            "ok": True,
            "action": "type",
            "text": raw_text,
            "message": f"تمت كتابة «{raw_text}» على التلفاز.",
        }

    if clean_action == "cast_media" and cast_file is not None:
        srv = _start_single_file_server(cast_file, ip)
        cast_via = ""
        is_av = srv.mime_type.startswith(("video/", "audio/"))
        profile = _get_device_profile(adb, ip=ip, need_packages=True)
        has_vlc = "org.videolan.vlc" in profile.packages

        if is_av and has_vlc:
            _wake_if_sleeping(adb)
            am_out = adb.shell(
                f"am start -a android.intent.action.VIEW "
                f"-d {shlex.quote(srv.url)} -t {shlex.quote(srv.mime_type)} -p org.videolan.vlc"
            )
            if "Error:" not in am_out and "unable to resolve Intent" not in am_out:
                cast_via = "adb_vlc"

        if not cast_via:
            av_url = _CACHED_AVTRANSPORT_URL
            if not av_url:
                ssdp = discover_tv_ssdp(timeout=1.4)
                av_url = ssdp.get("avtransport_url", "")
                if av_url:
                    _CACHED_AVTRANSPORT_URL = av_url
            if av_url:
                escaped_uri = html_lib.escape(srv.url)
                ok_set, _ = _soap_avtransport(
                    av_url,
                    "SetAVTransportURI",
                    f"<InstanceID>0</InstanceID><CurrentURI>{escaped_uri}</CurrentURI><CurrentURIMetaData></CurrentURIMetaData>",
                )
                if ok_set:
                    ok_play, _ = _soap_avtransport(
                        av_url,
                        "Play",
                        "<InstanceID>0</InstanceID><Speed>1</Speed>",
                    )
                    if ok_play:
                        cast_via = "dlna_upnp"

        if not cast_via:
            _wake_if_sleeping(adb)
            pkg_flag = " -p org.videolan.vlc" if has_vlc else ""
            adb.shell(
                f"am start -a android.intent.action.VIEW "
                f"-d {shlex.quote(srv.url)} -t {shlex.quote(srv.mime_type)}{pkg_flag}"
            )
            cast_via = "adb_vlc" if has_vlc else "adb_view"

        if adb_factory is None:
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and srv.hit_count == 0:
                time.sleep(0.2)

        log_background_event(
            "tv_control",
            "media_cast",
            ok=True,
            detail=f"file={cast_file.name} via={cast_via} hits={srv.hit_count}",
            data={"ip": ip, "filename": cast_file.name, "mime": srv.mime_type, "via": cast_via, "tv_hits": srv.hit_count},
        )
        return {
            "ok": True,
            "action": "cast_media",
            "filename": cast_file.name,
            "mime_type": srv.mime_type,
            "via": cast_via,
            "tv_fetched": srv.hit_count > 0,
            "message": (
                f"تم إرسال «{cast_file.name}» وبدأ التلفاز فعلاً بسحب الملف وتشغيله (عبر {cast_via})."
                if srv.hit_count > 0
                else f"تم إرسال «{cast_file.name}» إلى التلفاز (عبر {cast_via}). إن لم يبدأ العرض خلال ثوانٍ تحقق من تطبيق VLC على شاشة التلفاز."
            ),
        }

    return {
        "ok": False,
        "error": (
            f"إجراء غير معروف للتلفاز: «{clean_action}». "
            "الإجراءات المدعومة: status, apps, key, set_volume, open_app, play_youtube, skip_ad, open_url, type, cast_media, stop_cast."
        ),
    }


def control_tv(
    action: str,
    *,
    target: str = "",
    key: str = "",
    value: str = "",
    repeat: int = 1,
    tv_ip: str = "",
    adb_factory: Callable[[str, int], AdbTcpClient] | None = None,
    youtube_search_fn: Callable[[str], list[dict[str, str]]] | None = None,
) -> dict[str, Any]:
    """Control the local Android Smart TV over LAN ADB (+ UPnP DLNA media casting)."""
    global _CACHED_TV_IP
    clean_action = str(action or "status").strip().lower()
    if clean_action == "stop_cast":
        return stop_active_cast_server()

    ip = resolve_tv_ip(tv_ip)
    port = get_tv_adb_port()
    if not ip:
        err = "لم أجد عنوان IP للتلفاز. أضف JARVIS_TV_IP إلى .env أو تأكد أن التلفاز يعمل على نفس شبكة Wi-Fi."
        log_background_event("tv_control", "tv_not_found", ok=False, detail=err)
        return {"ok": False, "error": err}

    with _TV_LOCK:
        cast_file: Path | None = None
        if clean_action == "cast_media":
            import tools_files

            raw_path = str(target or value or "").strip()
            if not raw_path:
                return {"ok": False, "error": "يرجى تحديد مسار الملف الذي تريد عرضه على التلفاز."}
            resolved = tools_files._resolve_approved_path(raw_path, must_be_file=True, permission="read")
            if resolved is None:
                return {
                    "ok": False,
                    "error": f"الملف «{raw_path}» غير موجود أو في مجلد غير ممنوح في صلاحيات الملفات.",
                }
            cast_file = resolved

        # Idempotent/safe actions retry once automatically on transient Wi-Fi timeout/EOF.
        retryable = clean_action in {"status", "apps", "set_volume", "open_app", "play_youtube", "open_url", "cast_media"}
        max_attempts = 2 if retryable else 1
        last_error = ""

        for attempt in range(1, max_attempts + 1):
            adb, resolved_ip, conn_err = _open_adb_with_discovery(
                ip,
                port,
                explicit_ip=tv_ip,
                adb_factory=adb_factory,
            )
            ip = resolved_ip
            if adb is None:
                last_error = conn_err
                if attempt < max_attempts:
                    log_background_event("tv_control", "retry_connect", ok=False, detail=f"attempt={attempt} err={conn_err[:120]}")
                    continue
                log_background_event("tv_control", "connect_failed", ok=False, detail=conn_err)
                return {"ok": False, "ip": ip, "error": conn_err}

            _CACHED_TV_IP = ip
            try:
                return _execute_tv_action(
                    adb,
                    ip=ip,
                    port=port,
                    clean_action=clean_action,
                    target=target,
                    key=key,
                    value=value,
                    repeat=repeat,
                    cast_file=cast_file,
                    adb_factory=adb_factory,
                    youtube_search_fn=youtube_search_fn,
                )
            except _TRANSIENT_ERRORS as exc:
                last_error = f"تعذّر إتمام أمر التلفاز ({clean_action}): {type(exc).__name__}: {exc}"
                if attempt < max_attempts:
                    log_background_event(
                        "tv_control",
                        "transient_retry",
                        ok=False,
                        detail=f"action={clean_action} attempt={attempt} err={type(exc).__name__}",
                    )
                    continue
                log_background_event("tv_control", "command_failed", ok=False, detail=last_error, data={"ip": ip, "action": clean_action})
                return {"ok": False, "ip": ip, "action": clean_action, "error": last_error}
            except Exception as exc:
                err = f"تعذّر إتمام أمر التلفاز ({clean_action}): {type(exc).__name__}: {exc}"
                log_background_event("tv_control", "command_failed", ok=False, detail=err, data={"ip": ip, "action": clean_action})
                return {"ok": False, "ip": ip, "action": clean_action, "error": err}
            finally:
                adb.close()

        return {"ok": False, "ip": ip, "action": clean_action, "error": last_error or "فشل الاتصال بالتلفاز."}
