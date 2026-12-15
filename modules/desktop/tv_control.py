"""Local Android Smart TV controller for JARVIS (Pure-Python ADB over LAN + UPnP DLNA casting).

Design invariants:
- Zero external binary dependencies: speaks native Android ADB TCP protocol directly over port 5555.
- Zero cloud APIs and zero extra token cost: runs 100% on the local Wi-Fi/LAN.
- Automatic SSDP fallback discovery (EShare / DLNA MediaRenderer) if the router reassigns the TV's IP.
- Every state-changing action verifies outcome where possible and logs to `work/background_events.jsonl`.
- Local PC-to-TV media casting enforces `folder_policy` read authorization and serves only one
  explicitly approved file over an unguessable random LAN URL token.
"""
from __future__ import annotations

import difflib
import html as html_lib
import http.server
import json
import mimetypes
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

_TV_LOCK = threading.RLock()
_CACHED_TV_IP: str = ""
_CACHED_AVTRANSPORT_URL: str = ""
_CACHED_PACKAGES: dict[str, tuple[float, list[str]]] = {}
_PACKAGE_CACHE_TTL_SECONDS = 600.0
_MEDIA_SERVER_LOCK = threading.Lock()
_ACTIVE_MEDIA_SERVER: "_SingleFileMediaServer | None" = None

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
    """Discover the TV's IP and UPnP AVTransport control URL via SSDP M-SEARCH."""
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


def resolve_tv_ip(explicit_ip: str = "") -> str:
    """Resolve TV IP: explicit arg -> configured JARVIS_TV_IP -> cached -> SSDP discovery."""
    global _CACHED_TV_IP, _CACHED_AVTRANSPORT_URL
    candidate = str(explicit_ip or "").strip() or get_tv_ip() or _CACHED_TV_IP
    if candidate:
        return candidate
    found = discover_tv_ssdp(timeout=1.6)
    if found.get("ip"):
        _CACHED_TV_IP = found["ip"]
        if found.get("avtransport_url"):
            _CACHED_AVTRANSPORT_URL = found["avtransport_url"]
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
    """Ephemeral LAN HTTP server serving ONE authorized file with Range support for DLNA/VLC casting."""

    def __init__(self, file_path: Path, bind_ip: str) -> None:
        self.file_path = file_path.resolve()
        self.token = secrets.token_urlsafe(18)
        self.mime_type = mimetypes.guess_type(self.file_path.name)[0] or "application/octet-stream"
        self.bind_ip = bind_ip
        self.hit_count = 0
        self.bytes_served = 0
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

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass


def _start_single_file_server(file_path: Path, tv_ip: str) -> _SingleFileMediaServer:
    global _ACTIVE_MEDIA_SERVER
    lan_ip = _detect_local_lan_ip(tv_ip)
    with _MEDIA_SERVER_LOCK:
        if _ACTIVE_MEDIA_SERVER is not None:
            _ACTIVE_MEDIA_SERVER.stop()
        srv = _SingleFileMediaServer(file_path, lan_ip)
        _ACTIVE_MEDIA_SERVER = srv
        return srv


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
            timeout=4.0,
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
    # Substring match on package names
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


def _get_installed_packages(adb: AdbTcpClient, *, ip: str = "", force_refresh: bool = False) -> list[str]:
    cache_key = str(ip or getattr(adb, "ip", "") or "").strip()
    now_ts = time.monotonic()
    if cache_key and not force_refresh:
        cached = _CACHED_PACKAGES.get(cache_key)
        if cached and (now_ts - cached[0]) < _PACKAGE_CACHE_TTL_SECONDS:
            return list(cached[1])
    raw = adb.shell("pm list packages")
    pkgs = []
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("package:"):
            pkgs.append(s[8:].strip())
    result = sorted(set(pkgs))
    if cache_key and result:
        _CACHED_PACKAGES[cache_key] = (now_ts, result)
    return result


def _wake_if_sleeping(adb: AdbTcpClient) -> bool:
    power = adb.shell("dumpsys power | grep -E 'Display Power|mWakefulness'")
    if "state=OFF" in power or "Asleep" in power or "Dozing" in power:
        adb.shell("input keyevent 224")
        time.sleep(0.4)
        return True
    return False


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
    """Control the local Android Smart TV over LAN ADB (+ UPnP DLNA media casting).

    Supported actions:
      - status: connectivity, model, Android version, power state, active app, volume/mute.
      - apps: list user/media apps installed on the TV.
      - key: press a remote button (power, sleep, wake, home, back, up, down, left, right, ok,
             volume_up, volume_down, mute, play_pause, play, pause, stop, next, prev, menu, source, skip_ad).
      - set_volume: adjust TV speaker volume to target integer (0-100).
      - open_app: launch an installed TV app by Arabic/English name or package ID.
      - play_youtube: play a specific YouTube video URL/ID or search query directly on TV YouTube.
      - skip_ad: press OK/DPAD_CENTER to click the focused 'Skip Ad' button on YouTube TV.
      - open_url: open any http(s) URL on the TV.
      - type: type ASCII text into the focused search/input field on the TV.
      - cast_media: cast an authorized local PC video/audio/image file to the TV via UPnP DLNA (with VLC fallback).
    """
    global _CACHED_TV_IP, _CACHED_AVTRANSPORT_URL
    clean_action = str(action or "status").strip().lower()
    ip = resolve_tv_ip(tv_ip)
    port = get_tv_adb_port()
    if not ip:
        err = "لم أجد عنوان IP للتلفاز. أضف JARVIS_TV_IP إلى .env أو تأكد أن التلفاز يعمل على نفس شبكة Wi-Fi."
        log_background_event("tv_control", "tv_not_found", ok=False, detail=err)
        return {"ok": False, "error": err}

    with _TV_LOCK:
        # Handle cast_media file authorization BEFORE opening TV sockets.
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

        try:
            adb = _open_adb(ip, port, adb_factory=adb_factory)
        except Exception as exc:
            # If configured IP failed and no explicit IP was passed, try SSDP auto-rediscovery once.
            if not tv_ip and adb_factory is None:
                rediscovered = discover_tv_ssdp(timeout=1.6)
                new_ip = rediscovered.get("ip", "")
                if new_ip and new_ip != ip:
                    ip = new_ip
                    _CACHED_TV_IP = new_ip
                    if rediscovered.get("avtransport_url"):
                        _CACHED_AVTRANSPORT_URL = rediscovered["avtransport_url"]
                    try:
                        adb = _open_adb(ip, port)
                    except Exception as retry_exc:
                        err = f"تعذّر الاتصال بالتلفاز ({ip}:{port}): {type(retry_exc).__name__}: {retry_exc}"
                        log_background_event("tv_control", "connect_failed", ok=False, detail=err)
                        return {"ok": False, "ip": ip, "error": err}
                else:
                    err = f"تعذّر الاتصال بالتلفاز ({ip}:{port}) — تأكد أنه شغّال على نفس شبكة Wi-Fi. ({type(exc).__name__})"
                    log_background_event("tv_control", "connect_failed", ok=False, detail=err)
                    return {"ok": False, "ip": ip, "error": err}
            else:
                err = f"تعذّر الاتصال بالتلفاز ({ip}:{port}): {type(exc).__name__}: {exc}"
                log_background_event("tv_control", "connect_failed", ok=False, detail=err)
                return {"ok": False, "ip": ip, "error": err}

        _CACHED_TV_IP = ip
        try:
            if clean_action == "status":
                android_ver = adb.shell("getprop ro.build.version.release")
                focus_raw = adb.shell("dumpsys window windows | grep -E 'mCurrentFocus|mFocusedApp'")
                power_raw = adb.shell("dumpsys power | grep -E 'Display Power|mWakefulness'")
                audio_raw = adb.shell("dumpsys audio | grep -A 6 'STREAM_MUSIC:'")
                audio = _parse_stream_music_volume(audio_raw)
                active_app = _parse_focused_app(focus_raw)
                display_on = "state=ON" in power_raw or "Awake" in power_raw
                meta = _parse_banner_model(adb.banner)
                result = {
                    "ok": True,
                    "action": "status",
                    "ip": ip,
                    "port": port,
                    "model": meta.get("ro.product.model") or "SMART_TV",
                    "device": meta.get("ro.product.device") or "",
                    "android_version": android_ver,
                    "display_on": display_on,
                    "active_app": active_app,
                    "volume": audio.get("volume"),
                    "volume_max": audio.get("max"),
                    "muted": audio.get("muted"),
                    "message": (
                        f"التلفاز متصل ({ip}) — الشاشة {'مفتوحة' if display_on else 'مطفأة'}، "
                        f"التطبيق الحالي: {active_app or 'غير محدد'}، الصوت: {audio.get('volume')}/{audio.get('max')}"
                        f"{' (مكتوم)' if audio.get('muted') else ''}."
                    ),
                }
                log_background_event("tv_control", "status", ok=True, detail=f"ip={ip} app={active_app} vol={audio.get('volume')}")
                return result

            if clean_action == "apps":
                pkgs = _get_installed_packages(adb, ip=ip, force_refresh=True)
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
                    "message": f"التلفاز متصل وفيه {len(pkgs)} حزمة مثبّتة (منها YouTube وNetflix وVLC وIPTV والمتصفح).",
                }

            if clean_action in {"key", "skip_ad"}:
                key_name = "skip_ad" if clean_action == "skip_ad" else str(key or target or value or "").strip().lower().replace(" ", "_").replace("-", "_")
                if key_name not in KEYCODE_MAP:
                    return {
                        "ok": False,
                        "error": f"زر غير معروف: «{key_name}». الأزرار المتاحة: {', '.join(sorted(KEYCODE_MAP))}.",
                    }
                code = KEYCODE_MAP[key_name]
                times = max(1, min(int(repeat or 1), 15))
                if times == 1:
                    adb.shell(f"input keyevent {code}")
                else:
                    cmd = " && ".join(f"input keyevent {code}" for _ in range(times))
                    adb.shell(cmd)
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

            if clean_action == "set_volume":
                raw_lvl = str(value or target or "").strip()
                m_num = re.search(r"-?\d+", raw_lvl)
                if not m_num:
                    return {"ok": False, "error": "حدّد مستوى الصوت المطلوب كرقم بين 0 و 100."}
                desired = max(0, min(int(m_num.group(0)), 100))
                before = _parse_stream_music_volume(adb.shell("dumpsys audio | grep -A 6 'STREAM_MUSIC:'"))
                cur = before.get("volume")
                max_v = int(before.get("max") or 100)
                desired = min(desired, max_v)
                if cur is None:
                    return {"ok": False, "error": "تعذّرت قراءة مستوى الصوت الحالي للتلفاز."}
                method_used = "noop"
                if desired != cur:
                    # Fast path (0.15s): direct Android 7.0 IAudioService.setStreamVolume Binder call
                    # streamType=3 (STREAM_MUSIC), index=desired, flags=1 (FLAG_SHOW_UI), callingPackage=com.android.shell
                    binder_out = adb.shell(f"service call audio 3 i32 3 i32 {desired} i32 1 s16 com.android.shell")
                    after = _parse_stream_music_volume(adb.shell("dumpsys audio | grep -A 6 'STREAM_MUSIC:'"))
                    if after.get("volume") == desired or ("Parcel(00000000" in binder_out and after.get("volume") != cur):
                        method_used = "binder_audio"
                    else:
                        # Safe fallback for non-Android-7 devices: small stepped keyevent batches
                        method_used = "keyevent_fallback"
                        cur_now = after.get("volume") if after.get("volume") is not None else cur
                        diff = desired - cur_now
                        code = 24 if diff > 0 else 25
                        steps = min(abs(diff), 25)
                        done = 0
                        while done < steps:
                            chunk = min(4, steps - done)
                            adb.shell(" && ".join(f"input keyevent {code}" for _ in range(chunk)))
                            done += chunk
                        after = _parse_stream_music_volume(adb.shell("dumpsys audio | grep -A 6 'STREAM_MUSIC:'"))
                else:
                    after = before
                log_background_event(
                    "tv_control",
                    "volume_set",
                    ok=True,
                    detail=f"from={cur} target={desired} actual={after.get('volume')} method={method_used}",
                    data={"ip": ip, "before": cur, "target": desired, "after": after.get("volume"), "method": method_used},
                )
                return {
                    "ok": True,
                    "action": "set_volume",
                    "before": cur,
                    "target": desired,
                    "volume": after.get("volume"),
                    "muted": after.get("muted"),
                    "method": method_used,
                    "message": f"تم تعديل صوت التلفاز من {cur} إلى {after.get('volume')}/{max_v}.",
                }

            if clean_action == "open_app":
                app_name = str(target or value or "").strip()
                if not app_name:
                    return {"ok": False, "error": "حدّد اسم التطبيق الذي تريد فتحه على التلفاز (مثل YouTube أو Netflix أو VLC)."}
                pkgs = _get_installed_packages(adb, ip=ip)
                pkg = _resolve_app_package(app_name, pkgs)
                if not pkg:
                    return {
                        "ok": False,
                        "error": f"لم أجد تطبيقاً مطابقاً لـ «{app_name}» على التلفاز.",
                    }
                _wake_if_sleeping(adb)
                launch_out = adb.shell(f"monkey -p {shlex.quote(pkg)} -c android.intent.category.LAUNCHER 1")
                if "No activities found" in launch_out:
                    adb.shell(f"monkey -p {shlex.quote(pkg)} -c android.intent.category.LEANBACK_LAUNCHER 1")
                time.sleep(0.6)
                focused = _parse_focused_app(adb.shell("dumpsys window windows | grep -E 'mCurrentFocus|mFocusedApp'"))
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
                        return {
                            "ok": False,
                            "error": f"لم أجد فيديو يوتيوب مطابقاً للبحث «{query_or_url}».",
                        }
                    picked = candidates[0]
                    video_id = picked["video_id"]
                    video_title = picked.get("title") or query_or_url
                    video_url = picked["url"]

                pkgs = _get_installed_packages(adb, ip=ip)
                yt_pkg = _resolve_app_package("youtube", pkgs) or "com.google.android.youtube.tv"
                _wake_if_sleeping(adb)
                am_cmd = (
                    f"am start -a android.intent.action.VIEW "
                    f"-d {shlex.quote(video_url)} -p {shlex.quote(yt_pkg)}"
                )
                am_out = adb.shell(am_cmd)
                if "Error:" in am_out or "unable to resolve Intent" in am_out:
                    am_out = adb.shell(f"am start -a android.intent.action.VIEW -d {shlex.quote(video_url)}")
                time.sleep(0.8)
                focused = _parse_focused_app(adb.shell("dumpsys window windows | grep -E 'mCurrentFocus|mFocusedApp'"))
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
                    "alternatives": candidates[1:4],
                    "message": f"تم تشغيل فيديو يوتيوب على التلفاز: «{video_title}» ({video_url}).",
                }

            if clean_action == "open_url":
                url = str(target or value or "").strip()
                if not re.match(r"^https?://", url, re.IGNORECASE):
                    return {"ok": False, "error": "الرابط يجب أن يبدأ بـ http:// أو https://."}
                _wake_if_sleeping(adb)
                adb.shell(f"am start -a android.intent.action.VIEW -d {shlex.quote(url)}")
                time.sleep(0.5)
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
                            "أداة الكتابة المباشرة على Android 7.0 تدعم الأحرف الإنجليزية/الأرقام فقط. "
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

                # For video/audio, prefer VLC directly over ADB when installed (supports HTTP Range seeking
                # reliably without depending on EShare's ephemeral UPnP port); for images or if VLC is absent,
                # try multicast SSDP UPnP AVTransport first then fall back to Android VIEW intent.
                pkgs = _get_installed_packages(adb, ip=ip)
                has_vlc = "org.videolan.vlc" in pkgs

                if is_av and has_vlc:
                    _wake_if_sleeping(adb)
                    adb.shell(
                        f"am start -a android.intent.action.VIEW "
                        f"-d {shlex.quote(srv.url)} -t {shlex.quote(srv.mime_type)} -p org.videolan.vlc"
                    )
                    cast_via = "adb_vlc"
                else:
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

                # Wait briefly (up to 2.0s in real runs) to check if the TV actually fetched bytes from our LAN server.
                if adb_factory is None:
                    deadline = time.monotonic() + 2.0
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
                    "الإجراءات المدعومة: status, apps, key, set_volume, open_app, play_youtube, skip_ad, open_url, type, cast_media."
                ),
            }
        except Exception as exc:
            err = f"تعذّر إتمام أمر التلفاز ({clean_action}): {type(exc).__name__}: {exc}"
            log_background_event("tv_control", "command_failed", ok=False, detail=err, data={"ip": ip, "action": clean_action})
            return {"ok": False, "ip": ip, "action": clean_action, "error": err}
        finally:
            adb.close()
