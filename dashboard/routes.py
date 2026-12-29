"""HTTP route handlers for the phone dashboard (make_handler factory)."""
from __future__ import annotations

import base64
import datetime as dt
from datetime import datetime, timezone, timedelta
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse, urlencode

import pyperclip
from cryptography.fernet import InvalidToken

import discord_service
import whatsapp_manager

from notifier import notify
from agent_core import TaskLedger
from modules.desktop.paths import get_desktop_path

from tools import (
    APPLICATIONS, execute_tool, get_system_status, get_jarvis_diagnostics,
    close_application, launch_application, take_screenshot, list_files, _resolve_approved_path,
    RESEARCH_REPORTS_DIR,
)

from dashboard.gemini_pool import ClientPool, RequestLimiter
from dashboard.settings import (
    DEFAULT_PROFILE, DEFAULT_TOOL_STATE, SETTINGS_FILE,
    PERMISSION_MODES, PROFILE_NAMES, PROFILE_PRESETS, INPUT_MODES, AVAILABLE_PTT_KEYS,
    BROWSER_CHANNELS, PROVIDER_ORDERS, HUD_ACCENTS, HUD_DENSITIES,
    _customization_defaults, _save_settings, _settings_cipher,
)
from modules.core.background_log import log_background_event, read_recent_background_events
from dashboard.devices import (
    _device_registry, _save_device_registry, _token_hash,
)
from dashboard.tts import generate_neural_tts
from dashboard.ai_handler import run_phone_turn, _phone_progress

ROOT = Path(__file__).resolve().parent.parent
WORK = Path(os.environ.get("JARVIS_WORK_DIR") or ROOT / "work").expanduser().resolve()
MIC_MUTE_FILE = WORK / "microphone-muted.flag"


def _pick_windows_folder() -> str:
    """Open the shell's native folder picker without Tk's main-thread dependency."""
    if os.name != "nt":
        raise RuntimeError("The Windows folder picker is only available on Windows.")
    import ctypes
    import ctypes.wintypes

    class BrowseInfo(ctypes.Structure):
        _fields_ = [
            ("hwndOwner", ctypes.wintypes.HWND),
            ("pidlRoot", ctypes.c_void_p),
            ("pszDisplayName", ctypes.wintypes.LPWSTR),
            ("lpszTitle", ctypes.wintypes.LPCWSTR),
            ("ulFlags", ctypes.wintypes.UINT),
            ("lpfn", ctypes.c_void_p),
            ("lParam", ctypes.wintypes.LPARAM),
            ("iImage", ctypes.c_int),
        ]

    display_name = ctypes.create_unicode_buffer(32768)
    info = BrowseInfo(
        None,
        None,
        ctypes.cast(display_name, ctypes.wintypes.LPWSTR),
        "Choose a folder to grant to JARVIS",
        0x0001 | 0x0010 | 0x0040,  # RETURNONLYFSDIRS | EDITBOX | NEWDIALOGSTYLE
        None,
        0,
        0,
    )
    ole = ctypes.windll.ole32
    com_status = ole.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    if com_status < 0 and com_status != -2147417850:  # RPC_E_CHANGED_MODE
        raise OSError(f"Could not initialize Windows dialog services (0x{com_status & 0xFFFFFFFF:08X}).")
    shell = ctypes.windll.shell32
    try:
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = ctypes.wintypes.HWND
        info.hwndOwner = user32.GetForegroundWindow()
        shell.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BrowseInfo)]
        shell.SHBrowseForFolderW.restype = ctypes.c_void_p
        shell.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        shell.SHGetPathFromIDListW.restype = ctypes.wintypes.BOOL
        ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        pidl = shell.SHBrowseForFolderW(ctypes.byref(info))
        if not pidl:
            return ""
        try:
            selected = ctypes.create_unicode_buffer(32768)
            if not shell.SHGetPathFromIDListW(pidl, selected):
                raise RuntimeError("Windows could not resolve the selected folder.")
            return selected.value
        finally:
            ole.CoTaskMemFree(pidl)
    finally:
        if com_status >= 0:
            ole.CoUninitialize()

# ── Shared mutable stream state (referenced by make_handler closure) ─────────
# These are intentionally module-level so the Handler closure can mutate them.
import threading

_stream_lock = threading.Lock()
_stream_frame: bytes = b""
_stream_started_at: float = 0.0
_stream_fps: int = 60
_stream_quality: int = 72
_stream_width: int = 1920
_stream_encoder: str = "cpu-jpeg"
_stream_hls_dir = WORK / "jarvis-stream"
_stream_ffmpeg = None
_stream_thread = None

_phone_stream_lock = threading.Lock()
_phone_stream_frame: bytes = b""
_phone_stream_started_at: float = 0.0

_JARVIS_SETTINGS: dict = {}
PHONE_ALLOWED_TOOL_NAMES: set[str] = set()
TASK_LEDGER: "TaskLedger | None" = None

# Stream helpers imported from phone_dashboard via late binding
# (phone_dashboard will call routes.set_stream_helpers() on startup)
_start_stream = None
_stop_stream = None
_self_tests = None
_ffmpeg_nvenc_available = None
_tools = None


def set_runtime_state(
    *,
    jarvis_settings: dict,
    allowed_tool_names: set,
    task_ledger,
    start_stream,
    stop_stream,
    self_tests,
    ffmpeg_nvenc_available,
    tools,
    jarvis_settings_ref: list,  # mutable container so routes can write back
) -> None:
    """Called once by phone_dashboard.main() to inject shared mutable state."""
    global _JARVIS_SETTINGS, PHONE_ALLOWED_TOOL_NAMES, TASK_LEDGER
    global _start_stream, _stop_stream, _self_tests, _ffmpeg_nvenc_available, _tools
    _JARVIS_SETTINGS = jarvis_settings
    PHONE_ALLOWED_TOOL_NAMES = allowed_tool_names
    TASK_LEDGER = task_ledger
    _start_stream = start_stream
    _stop_stream = stop_stream
    _self_tests = self_tests
    _ffmpeg_nvenc_available = ffmpeg_nvenc_available
    _tools = tools



def _update_env_file(key: str, value: str) -> None:
    env_path = ROOT / ".env"
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
        found = False
        new_lines = []
        for line in lines:
            if line.strip().startswith(f"{key}="):
                new_lines.append(f"{key}={value}")
                found = True
            else:
                new_lines.append(line)
        if not found:
            new_lines.append(f"{key}={value}")
        env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    except Exception as exc:
        print(f"[routes] warning updating .env: {exc}")


def _get_dashboard_html() -> str:
    """Load index.html template and substitute dynamic values."""
    tpl = Path(__file__).parent / "templates" / "index.html"
    cloud_relay_url = os.getenv("JARVIS_CLOUD_RELAY_URL", "https://jarvis-cloud-relay.vercel.app")
    return tpl.read_text(encoding="utf-8").replace("{cloud_relay_url}", cloud_relay_url)


def make_handler(token: str, client_pool: ClientPool, model: str, limiter: RequestLimiter):

    class Handler(BaseHTTPRequestHandler):

        protocol_version = "HTTP/1.1"



        def log_message(self, _format: str, *_args: object) -> None:

            return



        def _respond(self, status: HTTPStatus, payload: dict[str, Any], *, content_type: str = "application/json") -> None:

            if getattr(self, "command", "") == "POST" and not getattr(self, "_post_body_consumed", False):
                try:
                    rem = int(self.headers.get("Content-Length", "0"))
                    if 0 < rem <= 65536:
                        self.rfile.read(rem)
                        self._post_body_consumed = True
                    elif rem > 65536:
                        self.close_connection = True
                except (OSError, ValueError):
                    self.close_connection = True

            data = json.dumps(payload).encode("utf-8")

            self.send_response(status)

            self.send_header("Content-Type", f"{content_type}; charset=utf-8")

            self.send_header("Content-Length", str(len(data)))

            if getattr(self, "close_connection", False):
                self.send_header("Connection", "close")
            else:
                self.send_header("Connection", "keep-alive")
                self.send_header("Keep-Alive", "timeout=30, max=100")

            self.send_header("Cache-Control", "no-store")

            self.send_header("X-Content-Type-Options", "nosniff")

            self.send_header("Referrer-Policy", "no-referrer")

            self.end_headers()

            self.wfile.write(data)

            self.wfile.flush()



        def _authorized(self) -> bool:

            supplied = self.headers.get("X-Jarvis-Token", "")

            if not supplied and "?" in self.path:

                query = parse_qs(urlparse(self.path).query)

                supplied = query.get("token", [""])[0]

            self.device_id = ""

            if secrets.compare_digest(supplied, token):

                return True

            supplied_hash = _token_hash(supplied) if supplied else ""

            for device in _device_registry():

                if device.get("token_hash") == supplied_hash and not device.get("revoked", False):

                    self.device_id = str(device.get("device_id", ""))

                    return True

            self._respond(HTTPStatus.UNAUTHORIZED, {"error": "Private access token required."})

            return False

        def _folder_policy_panel_authorized(self, *, require_origin: bool = True) -> bool:
            import ipaddress
            host = self.headers.get("Host", "").split(":", 1)[0].strip().lower()
            origin = urlparse(self.headers.get("Origin", ""))
            try:
                peer_local = ipaddress.ip_address(self.client_address[0]).is_loopback
            except ValueError:
                peer_local = False
            if not peer_local or host not in {"127.0.0.1", "localhost", "::1"}:
                return False
            if origin.geturl() and (origin.scheme != "http" or origin.hostname not in {"127.0.0.1", "localhost", "::1"}):
                return False
            if require_origin and not origin.geturl():
                return False
            from approval_endpoint import get_session_token
            supplied = self.headers.get("X-Jarvis-Session-Token", "")
            return bool(supplied) and secrets.compare_digest(supplied, get_session_token())

        def _handle_folder_policy_post(self, clean_path: str) -> None:
            if not self._folder_policy_panel_authorized():
                self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Folder permissions can only be changed from the local panel session."})
                return
            body = self._body()
            if body is None:
                return
            import folder_policy
            try:
                if clean_path == "/api/folder-policy/pick":
                    selected = _pick_windows_folder()
                    self._respond(HTTPStatus.OK, {"ok": True, "path": str(Path(selected).resolve()) if selected else ""})
                elif clean_path.endswith("/add"):
                    duration = body.get("duration_minutes")
                    grant = folder_policy.add_grant(str(body.get("path", "")), str(body.get("level", "")), int(duration) if duration not in {None, ""} else None)
                    self._respond(HTTPStatus.OK, {"ok": True, "grant": grant, "grants": folder_policy.list_grants(include_expired=True)})
                elif clean_path == "/api/folder-policy/requests/decision":
                    decision = str(body.get("decision", ""))
                    if decision not in {"allow_once", "add_folder", "reject"}:
                        self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Choose allow_once, add_folder, or reject."})
                        return
                    request_id = str(body.get("request_id", ""))
                    from tools import resolve_decision
                    result = resolve_decision(request_id, decision)
                    if not result.get("ok"):
                        self._respond(HTTPStatus.CONFLICT, result)
                        return
                    self._respond(HTTPStatus.ACCEPTED, {**result, "message": "Decision saved. JARVIS will execute the prepared action and report its result."})
                else:
                    removed = folder_policy.remove_grant(str(body.get("path", "")))
                    self._respond(HTTPStatus.OK, {"ok": True, "removed": removed, "grants": folder_policy.list_grants(include_expired=True)})
            except (OSError, ValueError, ImportError, RuntimeError, subprocess.SubprocessError) as exc:
                self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})



        def _body(self, max_size: int = 8_000) -> dict[str, Any] | None:

            try:

                size = int(self.headers.get("Content-Length", "0"))

                if not 0 < size <= max_size:

                    raise ValueError

                raw = self.rfile.read(size)
                self._post_body_consumed = True
                return json.loads(raw)

            except (ValueError, json.JSONDecodeError):

                self._respond(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON body or size exceeds {max_size} bytes."})

                return None



        def do_GET(self) -> None:  # noqa: N802

            clean_path = self.path.partition("?")[0]

            if clean_path == "/":

                # Bootstrap the private browser session when the bare Serve URL

                # is opened.  The token remains scoped to this tailnet service.

                query = parse_qs(urlparse(self.path).query)

                if query.get("token", [""])[0] != token:

                    self.send_response(HTTPStatus.FOUND)

                    self.send_header("Location", "/?" + urlencode({"token": token, "cb": str(time.time_ns())}))

                    self.send_header("Cache-Control", "no-store")

                    self.end_headers()

                    return

                page = _get_dashboard_html().encode("utf-8")

                self.send_response(HTTPStatus.OK)

                self.send_header("Content-Type", "text/html; charset=utf-8")

                self.send_header("Content-Length", str(len(page)))

                self.send_header("Connection", "keep-alive")

                self.send_header("Cache-Control", "no-store")

                self.send_header("Referrer-Policy", "no-referrer")

                self.end_headers()

                self.wfile.write(page)

                self.wfile.flush()

                return

            if clean_path == "/desktop":

                query = parse_qs(urlparse(self.path).query)

                if query.get("token", [""])[0] != token:

                    self.send_response(HTTPStatus.FOUND)

                    self.send_header("Location", "/desktop?" + urlencode({"token": token, "cb": str(time.time_ns())}))

                    self.send_header("Cache-Control", "no-store")

                    self.end_headers()

                    return

                try:

                    page = (ROOT / "desktop_pc.html").read_bytes()

                except OSError:

                    self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Desktop companion UI is unavailable."})

                    return

                self.send_response(HTTPStatus.OK)

                self.send_header("Content-Type", "text/html; charset=utf-8")

                self.send_header("Content-Length", str(len(page)))

                self.send_header("Cache-Control", "no-store")

                self.end_headers()

                self.wfile.write(page)

                self.wfile.flush()

                return

            if clean_path == "/desktop-next":
                query = parse_qs(urlparse(self.path).query)
                if query.get("token", [""])[0] != token:
                    self.send_response(HTTPStatus.FOUND)
                    self.send_header("Location", "/desktop-next?" + urlencode({"token": token, "cb": str(time.time_ns())}))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                try:
                    page = (ROOT / "desktop_pc_next.html").read_bytes()
                except OSError:
                    self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "New desktop companion UI is unavailable."})
                    return
                try:
                    import ipaddress
                    if ipaddress.ip_address(self.client_address[0]).is_loopback:
                        from approval_endpoint import get_session_token
                        page = page.replace(b"window.JARVIS_FOLDER_POLICY_SESSION_TOKEN=null;", ("window.JARVIS_FOLDER_POLICY_SESSION_TOKEN=" + json.dumps(get_session_token()) + ";").encode("utf-8"))
                except ValueError:
                    pass
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(page)
                self.wfile.flush()
                return

            if clean_path == "/manifest.json":

                manifest_data = {

                    "name": "J.A.R.V.I.S. Mobile Hub",

                    "short_name": "JARVIS",

                    "description": "Tony Stark's J.A.R.V.I.S. Artificial Intelligence Remote Console",

                    "start_url": f"/?token={token}",

                    "display": "standalone",

                    "background_color": "#070d19",

                    "theme_color": "#00d2ff",

                    "icons": [

                        {

                            "src": "/favicon.ico",

                            "sizes": "64x64 32x32 24x24 16x16",

                            "type": "image/x-icon"

                        },

                        {

                            "src": "/icon-192.png",

                            "sizes": "192x192",

                            "type": "image/png",

                            "purpose": "any maskable"

                        },

                        {

                            "src": "/icon-512.png",

                            "sizes": "512x512",

                            "type": "image/png",

                            "purpose": "any maskable"

                        }

                    ]

                }

                data = json.dumps(manifest_data).encode("utf-8")

                self.send_response(HTTPStatus.OK)

                self.send_header("Content-Type", "application/manifest+json")

                self.send_header("Content-Length", str(len(data)))

                self.send_header("Cache-Control", "public, max-age=3600")

                self.end_headers()

                self.wfile.write(data)

                self.wfile.flush()

                return

            if clean_path in ("/icon-192.png", "/icon-512.png"):

                icon_name = clean_path.lstrip("/")

                icon_file = WORK / icon_name

                if icon_file.is_file():

                    data = icon_file.read_bytes()

                    self.send_response(HTTPStatus.OK)

                    self.send_header("Content-Type", "image/png")

                    self.send_header("Content-Length", str(len(data)))

                    self.send_header("Cache-Control", "public, max-age=86400")

                    self.end_headers()

                    self.wfile.write(data)

                    self.wfile.flush()

                    return

            if clean_path == "/favicon.ico":

                ico_path = ROOT / "jarvis.ico"

                if ico_path.is_file():

                    data = ico_path.read_bytes()

                    self.send_response(HTTPStatus.OK)

                    self.send_header("Content-Type", "image/x-icon")

                    self.send_header("Content-Length", str(len(data)))

                    self.send_header("Cache-Control", "public, max-age=86400")

                    self.end_headers()

                    self.wfile.write(data)

                    self.wfile.flush()

                    return

            if clean_path == "/api/status" and self._authorized():

                self._respond(HTTPStatus.OK, {"status": get_system_status(), "diagnostics": get_jarvis_diagnostics(), "agent": TASK_LEDGER.summary() if TASK_LEDGER else {}})

                return

            if clean_path == "/api/mic/status" and self._authorized():

                self._respond(HTTPStatus.OK, {"ok": True, "muted": MIC_MUTE_FILE.is_file()})

                return

            if clean_path == "/api/mobile/status" and self._authorized():

                # Small, stable payload for the native companion. Never return

                # environment values, paths, prompts, or provider credentials.
                discord_stat = False
                try:
                    ds = discord_service.get_discord_status()
                    discord_stat = ds.get("connected", False)
                except Exception:
                    pass

                # Valorant running flag (from background watcher in tools.py)
                val_running = False
                try:
                    import tools as _tools
                    val_running = _tools._VALORANT_WATCHER.running
                except Exception:
                    pass

                # WhatsApp bridge status
                wa_connected = False
                try:
                    wa_stat = whatsapp_manager.get_status()
                    wa_connected = wa_stat.get("connected", False)
                except Exception:
                    pass

                self._respond(HTTPStatus.OK, {

                    "ok": True,

                    "service": "jarvis-phone-bridge",

                    "gemini": "Online" if bool(client_pool.clients) else "Unavailable",

                    "discord": "Online" if discord_stat else "Offline",

                    "whatsapp": "connected" if wa_connected else "disconnected",

                    "valorant_running": val_running,

                    "live_audio": True,

                    "server_time": int(time.time()),

                })

                return

            if clean_path == "/api/overview" and self._authorized():
                import psutil
                from config import get_openrouter_api_keys, get_secret
                from model_activity import get_active_model
                runtime_path = WORK / "jarvis-runtime.json"
                runtime = {}
                try:
                    runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
                    if not isinstance(runtime, dict):
                        runtime = {}
                except (OSError, ValueError):
                    runtime = {}
                try:
                    runtime_pid = int(runtime.get("pid", 0) or 0)
                    if not runtime_pid or not psutil.pid_exists(runtime_pid):
                        runtime["state"] = "stopped"
                except (TypeError, ValueError):
                    runtime["state"] = "stopped"

                discord_state = "unavailable"
                whatsapp_state = "unavailable"
                try:
                    discord_state = "connected" if discord_service.get_discord_status().get("connected") else "disconnected"
                except Exception:
                    discord_state = "unavailable"
                try:
                    whatsapp_state = "connected" if whatsapp_manager.get_status().get("connected") else "disconnected"
                except Exception:
                    whatsapp_state = "unavailable"

                phone_companion_on = os.getenv("JARVIS_PHONE_COMPANION_ENABLED", "0").strip().lower() in {"1", "true", "yes"}
                android_state = None
                if phone_companion_on:
                    try:
                        active_devices = [d for d in _device_registry() if not d.get("revoked")]
                        android_state = "paired" if active_devices else "not_paired"
                    except Exception:
                        android_state = "unavailable"
                try:
                    from modules.core.model_router import DEFAULT_MODELS
                    models = {category.value: name for category, name in DEFAULT_MODELS.items()}
                except Exception:
                    models = {}

                try:
                    from api_usage_tracker import get_api_usage
                    api_usage = get_api_usage()
                except Exception:
                    api_usage = {}
                try:
                    from modules.core.routing_manager import get_quota_manager
                    quota_health = get_quota_manager().get_quota_snapshot()
                except Exception:
                    quota_health = []
                try:
                    from modules.core.local_reminder import list_local_reminders
                    timers = list_local_reminders()
                except Exception:
                    timers = []
                companion = {"commitments": [], "checkpoints": [], "proactive_mode": "balanced", "gaming_mode": False}
                try:
                    from modules.core.gaming_mode import is_enabled as _gaming_enabled
                    companion["gaming_mode"] = _gaming_enabled()
                except Exception:
                    pass
                try:
                    from modules.core.companion_notebook import get_latest_checkpoints, list_commitments
                    from proactive_engine import get_proactive_mode
                    companion.update({
                        "commitments": list_commitments("open", 10),
                        "checkpoints": get_latest_checkpoints(5),
                        "proactive_mode": get_proactive_mode(),
                    })
                except Exception as exc:
                    print(f"[dashboard] companion overview failed: {type(exc).__name__}: {exc}")

                # Lightweight non-blocking PC metrics (never calls psutil.process_iter, which
                # opens handles to every process and causes anti-cheat/FPS stutters in games).
                now_mono = time.monotonic()
                pc_cache = getattr(self.__class__, "_pc_metrics_cache", None)
                ttl = 15.0 if companion.get("gaming_mode") else 3.0
                if not isinstance(pc_cache, tuple) or (now_mono - pc_cache[0]) >= ttl:
                    try:
                        mem_pct = psutil.virtual_memory().percent
                        disk_free = round(psutil.disk_usage(str(Path.cwd().anchor)).free / 1024**3, 1)
                        cpu_pct = psutil.cpu_percent(interval=None)
                        pc_metrics = {
                            "cpu_percent": round(cpu_pct, 1),
                            "memory_percent": round(mem_pct, 1),
                            "disk_free_gib": disk_free,
                        }
                    except Exception:
                        pc_metrics = {"cpu_percent": None, "memory_percent": None, "disk_free_gib": None}
                    self.__class__._pc_metrics_cache = (now_mono, pc_metrics)
                else:
                    pc_metrics = pc_cache[1]
                # Lightweight mtime-cached outbound sent-message receipts (exact text sent by tools)
                sent_messages: list[dict[str, Any]] = []
                try:
                    audit_path = WORK / "jarvis-audit.jsonl"
                    if audit_path.is_file():
                        audit_mtime = audit_path.stat().st_mtime_ns
                        sm_cache = getattr(self.__class__, "_sent_msg_cache", None)
                        if isinstance(sm_cache, tuple) and sm_cache[0] == audit_mtime:
                            sent_messages = sm_cache[1]
                        else:
                            outbound_tools = {"send_discord_message", "send_whatsapp_message", "send_telegram_message"}
                            raw_lines = audit_path.read_text(encoding="utf-8", errors="replace").splitlines()
                            for ln in reversed(raw_lines[-250:]):
                                if not any(t in ln for t in outbound_tools):
                                    continue
                                try:
                                    rec = json.loads(ln)
                                except Exception:
                                    continue
                                tname = str(rec.get("tool") or "")
                                if tname not in outbound_tools:
                                    continue
                                cargs = rec.get("call_args") or {}
                                target_val = str(cargs.get("target") or cargs.get("channel") or cargs.get("recipient") or cargs.get("contact") or cargs.get("chat_id") or "")
                                text_val = str(cargs.get("message") or cargs.get("text") or cargs.get("content") or "")
                                attach_val = str(cargs.get("attachment_path") or cargs.get("path") or "")
                                sent_messages.append({
                                    "timestamp": str(rec.get("timestamp") or ""),
                                    "platform": "Discord" if "discord" in tname else ("WhatsApp" if "whatsapp" in tname else "Telegram"),
                                    "target": target_val[:100],
                                    "message": text_val[:400],
                                    "attachment": Path(attach_val).name if attach_val else "",
                                    "ok": bool(rec.get("ok")),
                                    "error": str(rec.get("error") or "")[:140],
                                })
                                if len(sent_messages) >= 8:
                                    break
                            self.__class__._sent_msg_cache = (audit_mtime, sent_messages)
                except Exception:
                    sent_messages = []
                self._respond(HTTPStatus.OK, {
                    "ok": True,
                    "service": {
                        "state": runtime.get("state", "stopped"),
                        "active_model": runtime.get("model", ""),
                        "task_model": get_active_model(),
                        "configured_live_model": models.get("live", ""),
                    },
                    "models": models,
                    "microphone_muted": MIC_MUTE_FILE.is_file(),
                    "connections": {
                        "gemini": "ready" if client_pool.keys else "not_configured",
                        "openrouter": "ready" if get_openrouter_api_keys() else "not_configured",
                        "discord": discord_state,
                        "whatsapp": whatsapp_state,
                        **({"android": android_state} if android_state is not None else {}),
                    },
                    "pc": pc_metrics,
                    "api_usage": api_usage,
                    "quota_health": quota_health,
                    "timers": timers,
                    "companion": companion,
                    "sent_messages": sent_messages,
                })
                return

            if clean_path == "/api/api-usage" and self._authorized():
                from api_usage_tracker import get_api_usage
                self._respond(HTTPStatus.OK, {"ok": True, **get_api_usage()})
                return

            if clean_path == "/api/whatsapp/status":
                if not self._folder_policy_panel_authorized(require_origin=False):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Local WhatsApp panel access required."})
                    return
                status = whatsapp_manager.get_status()
                from modules.whatsapp.companion import get_study_inbox_path, get_watched_groups

                status.update({
                    "vip_contacts": whatsapp_manager.get_vip_contacts(),
                    "watched_groups": get_watched_groups(),
                    "study_inbox_path": str(get_study_inbox_path()),
                })
                self._respond(HTTPStatus.OK, status)
                return

            if clean_path == "/api/whatsapp/groups":
                if not self._folder_policy_panel_authorized(require_origin=False):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Local WhatsApp panel access required."})
                    return
                from modules.whatsapp.companion import get_groups

                self._respond(HTTPStatus.OK, get_groups())
                return

            if clean_path == "/api/key-health" and self._authorized():

                self._respond(HTTPStatus.OK, {"ok": True, **client_pool.health()})

                return

            if clean_path == "/api/self-test" and self._authorized():

                self._respond(HTTPStatus.OK, _self_tests(client_pool))

                return

            if clean_path == "/api/settings" and self._authorized():
                from modules.desktop.screen_capture import list_monitors

                defaults = _customization_defaults()
                in_mode = _JARVIS_SETTINGS.get("input_mode", os.getenv("JARVIS_INPUT_MODE", "both"))
                pk = _JARVIS_SETTINGS.get("ptt_key", os.getenv("JARVIS_PTT_KEY", "capslock"))
                payload = {
                    "ok": True,
                    "profile": _JARVIS_SETTINGS.get("profile", DEFAULT_PROFILE),
                    "permission_mode": _JARVIS_SETTINGS.get("permission_mode", "normal"),
                    "tools": _JARVIS_SETTINGS.get("tools", DEFAULT_TOOL_STATE),
                    "input_mode": in_mode,
                    "ptt_key": pk,
                    "proactive_mode": _JARVIS_SETTINGS.get("proactive_mode", "balanced"),
                    "ptt_enabled": in_mode in {"ptt", "both"},
                    "available_profiles": sorted(list(PROFILE_NAMES)),
                    "available_permission_modes": sorted(list(PERMISSION_MODES)),
                    "available_ptt_keys": AVAILABLE_PTT_KEYS,
                    "available_input_modes": sorted(list(INPUT_MODES)),
                    "available_monitors": list_monitors(),
                    "available_browser_channels": sorted(list(BROWSER_CHANNELS)),
                    "available_provider_orders": ["gemini,groq", "groq,gemini", "auto"],
                    "available_hud_accents": ["violet", "cyan", "emerald", "amber", "crimson"],
                    "available_hud_densities": ["comfortable", "compact"],
                    "encrypted": SETTINGS_FILE.is_file(),
                }
                for k, v in defaults.items():
                    payload[k] = _JARVIS_SETTINGS.get(k, v)
                self._respond(HTTPStatus.OK, payload)

                return

            if clean_path == "/api/monitors" and self._authorized():
                from modules.desktop.screen_capture import configured_screenshot_monitor, list_monitors

                self._respond(HTTPStatus.OK, {
                    "ok": True,
                    "monitors": list_monitors(),
                    "selected": _JARVIS_SETTINGS.get("screenshot_monitor") or configured_screenshot_monitor(),
                })
                return

            if clean_path == "/api/memory/review" and self._authorized():
                import context_store as _cstore

                try:
                    from interest_radar import get_radar as _get_radar

                    radar_interests = _get_radar().list_all(active_only=True)
                except Exception:
                    radar_interests = []
                self._respond(HTTPStatus.OK, {
                    "ok": True,
                    "memories": _cstore.list_memories(limit=50),
                    "rules": _cstore.list_learned_rules(limit=30),
                    "relations": _cstore.list_relations(limit=30),
                    "interests": radar_interests,
                })
                return

            if clean_path == "/api/customization/overview" and self._authorized():
                from modules.desktop.screen_capture import list_monitors
                import context_store as _cstore
                from modules.core import learning_engine as _le
                from modules.core import telegram_service as _tg

                try:
                    tg_status = _tg.get_telegram_status()
                except Exception:
                    tg_status = {"ok": False}
                try:
                    from modules.core import email_watcher as _ew
                    ew_status = _ew.get_email_watcher_status()
                except Exception:
                    ew_status = {"ok": False, "configured": False, "running": False}
                try:
                    rules = _cstore.list_learned_rules(limit=30)
                except Exception:
                    rules = []
                try:
                    domains = _le.list_domains()
                except Exception:
                    domains = []
                events = read_recent_background_events(limit=25)
                self._respond(HTTPStatus.OK, {
                    "ok": True,
                    "monitors": list_monitors(),
                    "telegram": tg_status,
                    "email_watcher": ew_status,
                    "learned_rules": rules,
                    "learning_domains": domains,
                    "background_events": list(reversed(events)),
                    "code_version": _tg._current_code_version(),
                })
                return

            if clean_path == "/api/chrome-bridge/status" and self._authorized():
                from modules.desktop import chrome_bridge as _cb
                self._respond(HTTPStatus.OK, _cb.get_bridge_status())
                return

            if clean_path == "/api/backup/export" and self._authorized():

                payload = {"version": 1, "profile": _JARVIS_SETTINGS.get("profile", DEFAULT_PROFILE), "permission_mode": _JARVIS_SETTINGS.get("permission_mode", "normal"), "tools": _JARVIS_SETTINGS.get("tools", DEFAULT_TOOL_STATE), "created_at": int(time.time())}

                self._respond(HTTPStatus.OK, {"ok": True, "backup": _settings_cipher().encrypt(json.dumps(payload).encode()).decode(), "encrypted": True})

                return

            if clean_path == "/api/mobile/stream/status" and self._authorized():

                with _stream_lock:

                    active = bool((_stream_thread and _stream_thread.is_alive()) or (_stream_ffmpeg and _stream_ffmpeg.poll() is None))

                    age = int(time.time() - _stream_started_at) if active and _stream_started_at else 0

                self._respond(HTTPStatus.OK, {"ok": True, "active": active, "seconds": age, "fps": 60 if _stream_encoder == "h264_nvenc" else _stream_fps, "resolution": "1920x1080" if _stream_encoder == "h264_nvenc" else f"up to {_stream_width}x{int(_stream_width * 9 / 16)}", "encoder": _stream_encoder, "gpu_encoder_available": _ffmpeg_nvenc_available(), "transport": "hls" if _stream_encoder == "h264_nvenc" else "jpeg"})

                return

            if clean_path == "/api/mobile/phone-stream/status" and self._authorized():

                with _phone_stream_lock:

                    active = bool(_phone_stream_frame and time.time() - _phone_stream_started_at < 5)

                    age = int(time.time() - _phone_stream_started_at) if _phone_stream_started_at else 0

                self._respond(HTTPStatus.OK, {"ok": True, "active": active, "seconds": age, "fps": 30, "resolution": "FHD phone-native", "transport": "jpeg"})

                return

            if clean_path == "/api/clipboard" and self._authorized():

                try:

                    text = str(pyperclip.paste() or "")[:50_000]

                    self._respond(HTTPStatus.OK, {"ok": True, "text": text, "length": len(text)})

                except Exception as exc:

                    self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

                return

            if clean_path == "/api/mobile/phone-stream/frame" and self._authorized():

                with _phone_stream_lock:

                    frame = _phone_stream_frame

                if not frame:

                    self._respond(HTTPStatus.NO_CONTENT, {"ok": False, "error": "phone stream has no frame"})

                    return

                self.send_response(HTTPStatus.OK)

                self.send_header("Content-Type", "image/jpeg")

                self.send_header("Content-Length", str(len(frame)))

                self.send_header("Cache-Control", "no-store")

                self.end_headers()

                self.wfile.write(frame)

                return

            if clean_path == "/api/mobile/stream/index.m3u8" or (clean_path.startswith("/api/mobile/stream/seg_") and clean_path.endswith(".ts")):

                if not self._authorized():

                    return

                name = clean_path.rsplit("/", 1)[-1]

                if name != "index.m3u8" and not re.fullmatch(r"seg_[0-9]{5}\.ts", name):

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid stream segment"})

                    return

                path = (_stream_hls_dir / name).resolve()

                try:

                    path.relative_to(_stream_hls_dir.resolve())

                    data = path.read_bytes()

                    if name == "index.m3u8":

                        # Relative HLS segments must carry the same device token;

                        # Media3 and browser HLS clients do not copy query strings.

                        supplied = parse_qs(urlparse(self.path).query).get("token", [""])[0]

                        playlist = data.decode("utf-8", errors="replace")

                        if supplied:

                            playlist = re.sub(r"(?m)^(seg_[0-9]{5}\.ts)$", lambda match: f"{match.group(1)}?token={quote(supplied)}", playlist)

                        data = playlist.encode("utf-8")

                except (OSError, ValueError):

                    self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": "stream segment not ready"})

                    return

                content_type = "application/vnd.apple.mpegurl" if name.endswith(".m3u8") else "video/mp2t"

                self.send_response(HTTPStatus.OK)

                self.send_header("Content-Type", content_type)

                self.send_header("Content-Length", str(len(data)))

                self.send_header("Cache-Control", "no-store")

                self.end_headers()

                self.wfile.write(data)

                self.wfile.flush()

                return

            if clean_path == "/api/mobile/stream/frame" and self._authorized():

                with _stream_lock:

                    frame = _stream_frame

                if not frame:

                    self._respond(HTTPStatus.NO_CONTENT, {"ok": False, "error": "stream has no frame yet"})

                    return

                self.send_response(HTTPStatus.OK)

                self.send_header("Content-Type", "image/jpeg")

                self.send_header("Content-Length", str(len(frame)))

                self.send_header("Cache-Control", "no-store")

                self.end_headers()

                self.wfile.write(frame)

                return

            if clean_path == "/api/mobile/devices" and self._authorized():

                devices = []

                for device in _device_registry():

                    devices.append({

                        "device_id": str(device.get("device_id", "")),

                        "name": str(device.get("name", "Android phone")),

                        "revoked": bool(device.get("revoked", False)),

                        "last_seen": int(device.get("last_seen", 0) or 0),

                        "created_at": int(device.get("created_at", 0) or 0),

                        "current": str(device.get("device_id", "")) == self.device_id,

                    })

                self._respond(HTTPStatus.OK, {"ok": True, "devices": devices})

                return

            if clean_path in ("/api/mobile/tasks", "/api/tasks") and self._authorized():
                if not TASK_LEDGER:
                    self._respond(HTTPStatus.OK, {"ok": True, "live": False, "tasks": [], "active_tasks": [], "all_tasks": [], "summary": {}})
                    return
                active_tasks = TASK_LEDGER.active()
                all_tasks = TASK_LEDGER.all() if hasattr(TASK_LEDGER, "all") else TASK_LEDGER.recent(50)
                self._respond(HTTPStatus.OK, {
                    "ok": True,
                    "live": True,
                    "tasks": active_tasks,
                    "active_tasks": active_tasks,
                    "all_tasks": all_tasks,
                    "summary": TASK_LEDGER.summary()
                })
                return

            if clean_path == "/api/hud/state" and self._authorized():
                from modules.desktop import hud_cards as _hud
                from tools import list_pending_confirmations as _list_pending
                try:
                    from modules.core.gaming_mode import is_enabled as _hud_gaming_enabled
                    is_gaming = bool(_hud_gaming_enabled())
                except Exception:
                    is_gaming = False
                hud_enabled = os.getenv("JARVIS_HUD_CARDS_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
                active_task = ""
                if TASK_LEDGER:
                    try:
                        active_list = TASK_LEDGER.active()
                        first_act = next(
                            (t for t in active_list if t.get("state") in {"queued", "running", "awaiting_confirmation"}),
                            None,
                        )
                        if first_act:
                            active_task = str(first_act.get("request") or "")[:40]
                    except Exception:
                        active_task = ""
                pending_list: list[dict[str, Any]] = []
                if hud_enabled and not is_gaming:
                    try:
                        pending_list = _list_pending()
                    except Exception:
                        pending_list = []
                cards_list = _hud.list_cards(work_dir=WORK) if (hud_enabled and not is_gaming) else []
                self._respond(HTTPStatus.OK, {
                    "ok": True,
                    "gaming_mode": is_gaming,
                    "hud_enabled": hud_enabled,
                    "active_task": active_task,
                    "cards": cards_list,
                    "pending_approvals": pending_list,
                    "server_time": time.time(),
                })
                return

            if clean_path == "/api/conversation" and self._authorized():
                import conversation_history
                if TASK_LEDGER and hasattr(TASK_LEDGER, "all"):
                    conversation_history.import_legacy_tasks(TASK_LEDGER.all(100))
                query = parse_qs(urlparse(self.path).query)
                try:
                    limit = max(1, min(int(query.get("limit", [100])[0]), 300))
                    before_id = int(query["before"][0]) if query.get("before") else None
                except (TypeError, ValueError):
                    limit, before_id = 100, None
                self._respond(HTTPStatus.OK, conversation_history.list_turns(limit, before_id))
                return

            if clean_path == "/api/permissions/pending" and self._authorized():
                from tools import list_pending_confirmations
                self._respond(HTTPStatus.OK, {"ok": True, "pending": list_pending_confirmations()})
                return

            if clean_path == "/api/permissions/history" and self._authorized():
                from tools import get_permission_history
                events = list(get_permission_history())
                import folder_policy
                known_folder_events = {
                    (str(event.get("token", "")), str(event.get("decision", "")))
                    for event in events if event.get("source") == "folder_access"
                }
                events.extend(
                    event for event in folder_policy.list_access_history()
                    if (str(event.get("token", "")), str(event.get("decision", ""))) not in known_folder_events
                )
                history_tokens = {str(event.get("token", "")) for event in events}
                events.extend({
                    "token": item["request_id"],
                    "tool": item.get("tool", "folder_access"),
                    "arguments": {"path": item["path"], "operation": item["operation"]},
                    "timestamp": item.get("created_at", item.get("expires_at", "")),
                    "decision": "requested",
                    "result": None,
                    "source": "folder_access",
                } for item in folder_policy.list_access_requests() if item["request_id"] not in history_tokens)
                self._respond(HTTPStatus.OK, {"ok": True, "events": events})
                return

            if clean_path == "/api/folder-policy" and self._authorized():
                import folder_policy
                grants = folder_policy.list_grants(include_expired=True)
                summary = {"granted_count": sum(grant.get("status") == "active" for grant in grants), "last_rejection": folder_policy.last_rejection()}
                self._respond(HTTPStatus.OK, {"ok": True, "grants": grants, "summary": summary})
                return

            if clean_path == "/api/key-pool":
                if not self._folder_policy_panel_authorized(require_origin=False):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "API key pools are available only in the local panel session."})
                    return
                from modules.core.key_pool_manager import list_key_pool_status
                self._respond(HTTPStatus.OK, list_key_pool_status())
                return

            if clean_path == "/api/mcp":
                if not self._folder_policy_panel_authorized(require_origin=False):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "MCP configuration is available only in the local panel session."})
                    return
                from mcp_bridge import get_global_status
                try:
                    result = get_global_status()
                except (OSError, RuntimeError, ValueError) as exc:
                    self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                    return
                self._respond(HTTPStatus.OK, result)
                return

            if clean_path == "/api/folder-policy/requests":
                if not self._folder_policy_panel_authorized(require_origin=False):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Folder requests are available only in the local panel session."})
                    return
                import folder_policy
                self._respond(HTTPStatus.OK, {"ok": True, "requests": folder_policy.list_access_requests()})
                return

            if clean_path == "/api/mobile/research" and self._authorized():

                reports = []

                try:

                    for report in sorted(RESEARCH_REPORTS_DIR.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)[:20]:

                        reports.append({"name": report.name, "updated_at": int(report.stat().st_mtime), "size": report.stat().st_size})

                except OSError:

                    reports = []

                self._respond(HTTPStatus.OK, {"ok": True, "reports": reports})

                return

            if clean_path == "/api/mobile/research/file" and self._authorized():

                name = parse_qs(urlparse(self.path).query).get("name", [""])[0]

                if not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", name):

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid report name"})

                    return

                report = (RESEARCH_REPORTS_DIR / name).resolve()

                try:

                    report.relative_to(RESEARCH_REPORTS_DIR.resolve())

                    data = report.read_bytes()

                except (OSError, ValueError):

                    self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": "report not found"})

                    return

                self.send_response(HTTPStatus.OK)

                self.send_header("Content-Type", "text/markdown; charset=utf-8")

                self.send_header("Content-Disposition", f'attachment; filename="{name}"')

                self.send_header("Content-Length", str(len(data)))

                self.end_headers()

                self.wfile.write(data)

                return

            if clean_path.startswith("/api/mobile/transfer/") and clean_path.endswith("/progress") and self._authorized():

                transfer_id = clean_path.split("/")[4]

                if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", transfer_id):

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid transfer id"})

                    return

                inbox = Path(os.getenv("JARVIS_PHONE_INBOX", str(get_desktop_path() / "from phone"))).expanduser().resolve()

                part = (inbox / ".jarvis-transfers" / f"{transfer_id}.part").resolve()

                try:

                    part.relative_to(inbox / ".jarvis-transfers")

                    offset = part.stat().st_size if part.is_file() else 0

                except (OSError, ValueError):

                    offset = 0

                self._respond(HTTPStatus.OK, {"ok": True, "offset": offset})

                return

            if clean_path == "/api/alerts" and self._authorized():

                alerts_file = WORK / "phone_alerts.json"

                unread = []

                if alerts_file.is_file() and alerts_file.stat().st_size > 2:

                    try:

                        data = json.loads(alerts_file.read_text(encoding="utf-8"))

                        modified = False

                        for item in data:

                            if not item.get("read"):

                                unread.append(item)

                                item["read"] = True

                                modified = True

                        if modified:

                            alerts_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

                    except Exception:

                        pass

                self._respond(HTTPStatus.OK, {"alerts": unread})

                return

            if clean_path == "/api/mobile/alerts" and self._authorized():

                # Native companion delivery has its own cursor.  The browser

                # dashboard must not be able to consume a call before the

                # installed app sees it (and vice versa).

                alerts_file = WORK / "phone_alerts.json"

                unread = []

                if alerts_file.is_file():

                    try:

                        data = json.loads(alerts_file.read_text(encoding="utf-8"))

                        for item in data if isinstance(data, list) else []:

                            if not isinstance(item, dict) or item.get("mobile_read", {}).get(self.device_id):

                                continue

                            unread.append(item)

                    except Exception:

                        unread = []

                self._respond(HTTPStatus.OK, {"alerts": unread})

                return

            if clean_path == "/api/mobile/chat/messages" and self._authorized():
                chat_file = WORK / "phone_chat_messages.json"
                try:
                    data = json.loads(chat_file.read_text(encoding="utf-8")) if chat_file.is_file() else []
                    if not isinstance(data, list):
                        data = []
                except Exception:
                    data = []
                self._respond(HTTPStatus.OK, {"messages": data[-100:]})
                return

            if clean_path == "/api/mobile/chat/attachment" and self._authorized():
                attachment_id = parse_qs(urlparse(self.path).query).get("id", [""])[0]
                if not re.fullmatch(r"att_[A-Za-z0-9_-]{12,100}", attachment_id):
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid attachment id"})
                    return
                chat_file = WORK / "phone_chat_messages.json"
                try:
                    rows = json.loads(chat_file.read_text(encoding="utf-8")) if chat_file.is_file() else []
                    item = next((row for row in rows if isinstance(row, dict) and row.get("attachment_id") == attachment_id), None)
                    if not item:
                        raise FileNotFoundError
                    attachment_dir = (WORK / "phone_chat_attachments").resolve()
                    matches = list(attachment_dir.glob(f"{attachment_id}_*"))
                    if len(matches) != 1:
                        raise FileNotFoundError
                    file_path = matches[0].resolve()
                    file_path.relative_to(attachment_dir)
                    data = file_path.read_bytes()
                except (OSError, ValueError, json.JSONDecodeError):
                    self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": "attachment not found"})
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", str(item.get("mime") or "application/octet-stream"))
                self.send_header("Content-Disposition", f'attachment; filename="{re.sub(r"[^A-Za-z0-9._ -]", "_", str(item.get("filename") or "attachment"))}"')
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()
                return

            if clean_path == "/api/screenshot-history" and self._authorized():
                from tools_vision import list_screenshot_history
                query = parse_qs(urlparse(self.path).query)
                try:
                    limit = max(1, min(int(query.get("limit", ["50"])[0]), 150))
                except (TypeError, ValueError):
                    limit = 50
                self._respond(HTTPStatus.OK, {"ok": True, "screenshots": list_screenshot_history(limit)})
                return

            if clean_path == "/api/screenshot-history/image" and self._authorized():
                from tools_vision import resolve_screenshot_history_file
                query = parse_qs(urlparse(self.path).query)
                filename = query.get("filename", [""])[0]
                image_path = resolve_screenshot_history_file(filename)
                if image_path is None or image_path.stat().st_size > 25_000_000:
                    self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Screenshot not found or too large."})
                    return
                if query.get("thumb", ["0"])[0] == "1":
                    from PIL import Image
                    import io
                    with Image.open(image_path) as source:
                        preview = source.copy()
                    preview.thumbnail((1000, 700))
                    buffer = io.BytesIO()
                    preview.save(buffer, format="JPEG", quality=76, optimize=True)
                    data = buffer.getvalue()
                else:
                    data = image_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()
                return

            if clean_path == "/api/screenshot" and self._authorized():

                captured = take_screenshot(capture_source="Mobile dashboard", active_window_only=False)

                if not captured.get("ok"):

                    self._respond(HTTPStatus.BAD_REQUEST, captured)

                    return

                image_path = Path(str(captured.get("path", ""))).resolve()

                screenshot_root = (ROOT / "outputs" / "screenshots").resolve()

                try:

                    image_path.relative_to(screenshot_root)

                except ValueError:

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Screenshot path was outside the approved screenshot folder."})

                    return

                if not image_path.is_file() or image_path.stat().st_size > 12_000_000:

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Screenshot is unavailable or too large to transfer."})

                    return

                encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")

                self._respond(HTTPStatus.OK, {"ok": True, "filename": image_path.name, "data_url": "data:image/jpeg;base64," + encoded})

                return

            if clean_path == "/api/file" and self._authorized():

                query = parse_qs(urlparse(self.path).query)

                requested = query.get("path", [""])[0]

                file_path = _resolve_approved_path(requested, must_be_file=True)

                if file_path is None or not file_path.is_file() or file_path.stat().st_size > 50_000_000:

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "File is unavailable, protected, too large, or outside approved folders."})

                    return

                data = file_path.read_bytes()

                self.send_response(HTTPStatus.OK)

                self.send_header("Content-Type", mimetypes.guess_type(file_path.name)[0] or "application/octet-stream")

                self.send_header("Content-Length", str(len(data)))

                self.send_header("Content-Disposition", f'attachment; filename="{file_path.name}"')

                self.send_header("Cache-Control", "no-store")

                self.end_headers()

                self.wfile.write(data)

                self.wfile.flush()

                return

            if clean_path == "/api/file-search" and self._authorized():

                params = parse_qs(urlparse(self.path).query)
                query = params.get("q", [""])[0].strip()
                file_type = params.get("type", [""])[0].strip().lower().lstrip(".")

                if not query or len(query) > 120:

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Provide a filename search up to 120 characters."})

                    return

                pattern = "*" + query + "*"

                result = list_files(".", pattern)
                if result.get("ok") and file_type:
                    type_aliases = {"word": {"doc", "docx"}, "excel": {"xls", "xlsx", "csv"}, "spreadsheet": {"xls", "xlsx", "csv"}, "notepad": {"txt", "log", "ini"}, "text": {"txt", "log", "md"}, "image": {"png", "jpg", "jpeg", "gif", "webp", "bmp"}, "video": {"mp4", "mkv", "mov", "avi"}, "pdf": {"pdf"}}
                    allowed_types = type_aliases.get(file_type, {file_type})
                    result["files"] = [item for item in result.get("files", []) if Path(str(item.get("path", ""))).suffix.lower().lstrip(".") in allowed_types]

                self._respond(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)

                return

            # ── AI Studio GET Endpoints ──
            if clean_path == "/api/ai-studio/scripts" and self._authorized():
                from modules.content.script_studio import SCRIPTS_DIR
                scripts = []
                try:
                    if SCRIPTS_DIR.exists():
                        for sf in sorted(SCRIPTS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:30]:
                            try:
                                data = json.loads(sf.read_text(encoding="utf-8"))
                                scripts.append({
                                    "id": sf.stem,
                                    "title": data.get("title", sf.stem),
                                    "duration": data.get("estimated_duration_sec", 60),
                                    "created_at": sf.stat().st_mtime,
                                    "has_md": (SCRIPTS_DIR / f"{sf.stem}.md").exists()
                                })
                            except Exception:
                                pass
                except Exception:
                    pass
                self._respond(HTTPStatus.OK, {"ok": True, "scripts": scripts})
                return

            if clean_path == "/api/ai-studio/script" and self._authorized():
                from modules.content.script_studio import SCRIPTS_DIR
                query = parse_qs(urlparse(self.path).query)
                script_id = query.get("id", [""])[0].strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", script_id):
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid script ID."})
                    return
                json_path = (SCRIPTS_DIR / f"{script_id}.json").resolve()
                if not json_path.exists() or not json_path.is_file():
                    self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Script not found."})
                    return
                try:
                    data = json.loads(json_path.read_text(encoding="utf-8"))
                    self._respond(HTTPStatus.OK, {"ok": True, "script": data, "id": script_id})
                except Exception as exc:
                    self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if clean_path == "/api/ai-studio/audio" and self._authorized():
                query = parse_qs(urlparse(self.path).query)
                audio_file = query.get("file", [""])[0].strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]+\.mp3", audio_file):
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid audio file format."})
                    return
                audio_dir = (WORK / "audio").resolve()
                target_path = (audio_dir / audio_file).resolve()
                if not target_path.exists() or not target_path.is_file() or not target_path.is_relative_to(audio_dir):
                    self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Audio file not found."})
                    return
                try:
                    data = target_path.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "audio/mpeg")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Cache-Control", "public, max-age=3600")
                    self.end_headers()
                    self.wfile.write(data)
                    self.wfile.flush()
                except Exception as exc:
                    self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            # ── Jarvis Live Feed (voice actions reflected in panel) ──
            if clean_path == "/api/audio/level-stream" and self._authorized():
                from modules.core import audio_level
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                idle_since = time.monotonic()
                try:
                    while True:
                        audio_level.request()
                        mic, speaker = audio_level.read_levels()
                        if mic > 0.02 or speaker > 0.02:
                            idle_since = time.monotonic()
                        self.wfile.write(('data: {"m":%.3f,"s":%.3f}\n\n' % (mic, speaker)).encode("ascii"))
                        self.wfile.flush()
                        # 20 Hz while sound is present, 4 Hz after 2 s of silence.
                        time.sleep(0.05 if time.monotonic() - idle_since < 2.0 else 0.25)
                except (BrokenPipeError, ConnectionError, OSError):
                    pass
                self.close_connection = True
                return

            if clean_path == "/api/jarvis/live-feed" and self._authorized():
                feed = {"ok": True, "scripts": [], "audit": [], "discord": {}, "tasks_summary": {}}
                try:
                    # Recent scripts (created by voice or panel)
                    from modules.content.script_studio import SCRIPTS_DIR
                    if SCRIPTS_DIR.exists():
                        for sf in sorted(SCRIPTS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:5]:
                            try:
                                d = json.loads(sf.read_text(encoding="utf-8"))
                                feed["scripts"].append({
                                    "id": sf.stem,
                                    "title": d.get("title", sf.stem),
                                    "duration": d.get("estimated_duration_sec", 60),
                                    "created_at": sf.stat().st_mtime,
                                })
                            except Exception:
                                pass
                except Exception:
                    pass
                try:
                    # Recent tool calls from audit log (last 20 entries)
                    audit_file = WORK / "jarvis-audit.jsonl"
                    if audit_file.exists():
                        lines = audit_file.read_text(encoding="utf-8", errors="replace").splitlines()
                        for line in reversed(lines[-40:]):
                            try:
                                entry = json.loads(line)
                                feed["audit"].append({
                                    "tool": entry.get("tool", ""),
                                    "ok": entry.get("ok", True),
                                    "ts": entry.get("timestamp", ""),
                                    "ms": entry.get("duration_ms", 0),
                                })
                                if len(feed["audit"]) >= 20:
                                    break
                            except Exception:
                                pass
                except Exception:
                    pass
                try:
                    # Discord status
                    feed["discord"] = discord_service.get_discord_status()
                except Exception:
                    pass
                try:
                    # Task summary
                    feed["tasks_summary"] = TASK_LEDGER.summary() if TASK_LEDGER else {}
                except Exception:
                    pass
                self._respond(HTTPStatus.OK, feed)
                return

            # ── Unishaire GET Endpoints ──
            if clean_path == "/api/unishaire/status" and self._authorized():
                from modules.workspace.project_assistant import get_project_path, inspect_project_structure
                root = get_project_path()
                if not root or not root.exists():
                    self._respond(HTTPStatus.OK, {
                        "ok": True,
                        "linked": False,
                        "path": "",
                        "name": "unishaire",
                        "message": "No workspace linked. Set project path to connect."
                    })
                else:
                    info = inspect_project_structure(max_depth=2)
                    self._respond(HTTPStatus.OK, {
                        "ok": True,
                        "linked": True,
                        "path": str(root),
                        "name": root.name,
                        "info": info
                    })
                return

            if clean_path == "/api/unishaire/files" and self._authorized():
                from modules.workspace.project_assistant import get_project_path, _is_safe_file
                root = get_project_path()
                if not root or not root.exists():
                    self._respond(HTTPStatus.OK, {"ok": True, "files": []})
                    return
                files = []
                ignored = {".git", "node_modules", ".venv", "__pycache__", "dist", "build"}
                try:
                    for p in root.rglob("*"):
                        if any(ign in p.parts for ign in ignored) or not p.is_file():
                            continue
                        is_safe, _ = _is_safe_file(p, root)
                        if is_safe:
                            files.append({
                                "path": str(p.relative_to(root)).replace("\\", "/"),
                                "size": p.stat().st_size,
                                "name": p.name,
                                "ext": p.suffix.lower()
                            })
                            if len(files) >= 50:
                                break
                except Exception:
                    pass
                self._respond(HTTPStatus.OK, {"ok": True, "files": files})
                return

            # ── Discord Manager GET Endpoints ──
            if clean_path == "/api/discord/guild" and self._authorized():
                from modules.discord.admin import get_guild_overview
                overview = get_guild_overview()
                self._respond(HTTPStatus.OK, overview)
                return

            if clean_path == "/api/discord/reminders" and self._authorized():
                from modules.discord.voice_reminder import list_reminders
                self._respond(HTTPStatus.OK, list_reminders())
                return

            if clean_path == "/api/discord/notifications" and self._authorized():
                # do_GET also has local imports named discord_service in other
                # branches, which shadow the module-level import for this method.
                import discord_service as _discord_service
                self._respond(HTTPStatus.OK, _discord_service.get_discord_notifications(limit=12))
                return

            # ── Model Router & Key Pool GET Endpoints ──
            if clean_path == "/api/provider-keys/status":
                if not self._folder_policy_panel_authorized(require_origin=False):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Provider key status is available only in the local panel session."})
                    return
                from config import get_openrouter_api_keys
                self._respond(HTTPStatus.OK, {"ok": True, "providers": {
                    "openrouter": bool(get_openrouter_api_keys()),
                }})
                return

            if clean_path == "/api/model-router/status":
                if not self._folder_policy_panel_authorized(require_origin=False):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Provider key status is available only in the local panel session."})
                    return
                from modules.core.model_router import ModelRouter, DEFAULT_MODELS
                router = ModelRouter.get_instance()
                keys = router.get_keys_status()
                models = {k.value: v for k, v in DEFAULT_MODELS.items()}
                self._respond(HTTPStatus.OK, {
                    "ok": True,
                    "keys": keys,
                    "total_keys": len(keys),
                    "active_keys": len([k for k in keys if k.get("active")]),
                    "models": models
                })
                return

            # ── Video Studio GET Endpoints ──
            if clean_path == "/api/video/audio-files" and self._authorized():
                from video_engine.api_handler import list_audio_files
                self._respond(HTTPStatus.OK, {"ok": True, "files": list_audio_files()})
                return

            if clean_path == "/api/video/status" and self._authorized():
                from video_engine.api_handler import get_job_status
                self._respond(HTTPStatus.OK, {"ok": True, "status": get_job_status()})
                return

            if clean_path == "/api/video/stream" and self._authorized():
                from video_engine.api_handler import get_job_status
                st = get_job_status()
                out_p = st.get("output_path")
                if not out_p or not os.path.isfile(out_p):
                    default_p = ROOT / "video_engine" / "engines" / "neon_stickman" / "out" / "neon_stickman_final.mp4"
                    if default_p.is_file():
                        out_p = str(default_p)
                if out_p and os.path.isfile(out_p):
                    fsize = os.path.getsize(out_p)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(fsize))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    with open(out_p, "rb") as vf:
                        while chunk := vf.read(65536):
                            self.wfile.write(chunk)
                    return
                self._respond(HTTPStatus.NOT_FOUND, {"error": "No rendered video available."})
                return

            self._respond(HTTPStatus.NOT_FOUND, {"error": "Not found."})



        def do_POST(self) -> None:  # noqa: N802

            self._post_body_consumed = False
            clean_path = self.path.partition("?")[0]

            if clean_path in {
                "/api/whatsapp/bridge/start",
                "/api/whatsapp/logout",
                "/api/whatsapp/watch",
                "/api/whatsapp/vip",
            }:
                if not self._folder_policy_panel_authorized(require_origin=True):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Local WhatsApp panel access required."})
                    return
                body = self._body()
                if body is None:
                    return
                if clean_path == "/api/whatsapp/bridge/start":
                    result = whatsapp_manager.ensure_bridge_running()
                elif clean_path == "/api/whatsapp/logout":
                    result = whatsapp_manager.logout() if hasattr(whatsapp_manager, "logout") else {"ok": False, "error": "Logout unavailable."}
                elif clean_path == "/api/whatsapp/watch":
                    result = whatsapp_manager.set_watched_group(
                        str(body.get("action", "")),
                        str(body.get("jid", "")),
                        str(body.get("name", "")),
                    )
                else:
                    action = str(body.get("action", "add")).strip().lower()
                    result = whatsapp_manager.set_vip_contact(
                        str(body.get("contact", "")),
                        action != "remove",
                    )
                status = HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST
                self._respond(status, result)
                return

            if clean_path in {
                "/api/reminders/action",
                "/api/companion/commitment",
                "/api/companion/mode",
                "/api/companion/gaming",
            }:
                if not self._authorized():
                    return
                body = self._body()
                if body is None:
                    return
                if clean_path == "/api/reminders/action":
                    action = str(body.get("action", "")).strip().lower()
                    if action not in {"done", "snooze"}:
                        self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Choose done or snooze."})
                        return
                    from modules.core.local_reminder import acknowledge_local_reminder
                    result = acknowledge_local_reminder(
                        str(body.get("reminder_id", "")),
                        action,
                        body.get("snooze_minutes", 10),
                    )
                elif clean_path == "/api/companion/commitment":
                    action = str(body.get("action", "")).strip().lower()
                    from modules.core.companion_notebook import save_commitment, update_commitment
                    if action == "add":
                        result = save_commitment(
                            str(body.get("title", "")),
                            str(body.get("category", "project")),
                            str(body.get("due_text", "")),
                            str(body.get("related_path", "")),
                            str(body.get("next_step", "")),
                        )
                    elif action in {"done", "delete"}:
                        result = update_commitment(
                            str(body.get("id_or_query", body.get("query", ""))),
                            "done" if action == "done" else "deleted",
                            str(body.get("next_step", "")),
                        )
                    else:
                        self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Choose add, done, or delete."})
                        return
                else:
                    if clean_path == "/api/companion/gaming":
                        from modules.core import gaming_mode
                        result = gaming_mode.set_enabled(bool(body.get("enabled")), source="panel")
                        self._respond(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
                        return
                    from proactive_engine import set_proactive_mode
                    result = set_proactive_mode(str(body.get("mode", "")))
                    if result.get("ok"):
                        _JARVIS_SETTINGS["proactive_mode"] = result["proactive_mode"]
                self._respond(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
                return

            if clean_path in {
                "/api/key-pool/add", "/api/key-pool/remove", "/api/key-pool/test",
                "/api/mcp/preset", "/api/mcp/server/add", "/api/mcp/server/remove", "/api/mcp/reload",
            }:
                if clean_path.startswith("/api/mcp/"):
                    if not self._folder_policy_panel_authorized(require_origin=True):
                        self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "MCP configuration can only be changed from the local panel session."})
                        return
                    body = self._body()
                    if body is None:
                        return
                    try:
                        import mcp_bridge
                        if clean_path == "/api/mcp/preset":
                            result = mcp_bridge.set_preset_enabled(
                                str(body.get("name", "")),
                                bool(body.get("enabled")),
                            )
                        elif clean_path == "/api/mcp/server/add":
                            result = mcp_bridge.save_custom_servers(
                                body.get("config", body),
                                single_name=str(body.get("name", "")),
                            )
                        elif clean_path == "/api/mcp/server/remove":
                            result = mcp_bridge.remove_server(str(body.get("name", "")))
                        else:
                            result = {"ok": True}
                        if result.get("ok"):
                            result["reload"] = mcp_bridge.reload_global_bridge()
                    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
                        result = {"ok": False, "error": str(exc)}
                    self._respond(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
                    return
                if not self._folder_policy_panel_authorized(require_origin=True):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "API key pools can only be changed from the local panel session."})
                    return
                body = self._body()
                if body is None:
                    return
                from modules.core import key_pool_manager
                if clean_path == "/api/key-pool/add":
                    result = key_pool_manager.add_provider_key(
                        str(body.get("provider", "")),
                        str(body.get("raw_key", "")),
                    )
                elif clean_path == "/api/key-pool/remove":
                    result = key_pool_manager.remove_provider_key(
                        str(body.get("provider", "")),
                        str(body.get("key_id", "")),
                    )
                else:
                    result = key_pool_manager.test_provider_key(
                        str(body.get("provider", "")),
                        str(body.get("key_id", "")),
                    )
                if result.get("ok") and clean_path in {"/api/key-pool/add", "/api/key-pool/remove"}:
                    if str(body.get("provider", "")).strip().lower() == "gemini":
                        from config import get_api_keys
                        client_pool.reload_keys(get_api_keys())
                if clean_path == "/api/key-pool/test":
                    self._respond(HTTPStatus.OK, result)
                elif result.get("ok"):
                    self._respond(HTTPStatus.OK, result)
                elif result.get("error") == "Secure credential storage is unavailable.":
                    self._respond(HTTPStatus.SERVICE_UNAVAILABLE, result)
                else:
                    self._respond(HTTPStatus.BAD_REQUEST, result)
                return

            if clean_path in {"/api/folder-policy/pick", "/api/folder-policy/grants/add", "/api/folder-policy/grants/remove", "/api/folder-policy/requests/decision"}:
                self._handle_folder_policy_post(clean_path)
                return

            if clean_path == "/api/api-usage/reset":
                if not self._authorized():
                    self._respond(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized."})
                    return
                from api_usage_tracker import reset_api_usage
                reset_api_usage()
                self._respond(HTTPStatus.OK, {"ok": True, "message": "API usage metrics reset."})
                return

            if clean_path == "/api/mobile/pair":

                supplied = self.headers.get("X-Jarvis-Token", "")

                if not supplied and "?" in self.path:

                    supplied = parse_qs(urlparse(self.path).query).get("token", [""])[0]

                if not secrets.compare_digest(supplied, token):

                    self._respond(HTTPStatus.UNAUTHORIZED, {"error": "Master pairing token required."})

                    return

                body = self._body()

                if body is None:

                    return

                device_id = str(body.get("device_id", "")).strip()

                name = str(body.get("name", "Android phone")).strip()[:80] or "Android phone"

                if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", device_id):

                    self._respond(HTTPStatus.BAD_REQUEST, {"error": "Invalid device id."})

                    return

                device_token = secrets.token_urlsafe(32)

                devices = [d for d in _device_registry() if d.get("device_id") != device_id]

                devices.append({"device_id": device_id, "name": name, "token_hash": _token_hash(device_token), "created_at": int(time.time()), "revoked": False, "last_seen": int(time.time())})

                _save_device_registry(devices)

                self._respond(HTTPStatus.OK, {"ok": True, "device_id": device_id, "device_token": device_token})

                return

            if clean_path == "/api/mobile/stream/start" and self._authorized():

                _start_stream()

                self._respond(HTTPStatus.OK, {"ok": True, "active": True, "message": "Live PC preview started."})

                return

            if clean_path == "/api/mobile/stream/settings" and self._authorized():

                global _stream_fps, _stream_quality, _stream_width

                body = self._body() or {}

                try:

                    _stream_fps = max(5, min(60, int(body.get("fps", _stream_fps))))

                    _stream_quality = max(45, min(90, int(body.get("quality", _stream_quality))))

                    _stream_width = max(640, min(1920, int(body.get("width", _stream_width))))

                except (TypeError, ValueError):

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid stream settings."})

                    return

                self._respond(HTTPStatus.OK, {"ok": True, "fps": _stream_fps, "quality": _stream_quality, "width": _stream_width})

                return

            if clean_path == "/api/mobile/stream/stop" and self._authorized():

                _stop_stream()

                self._respond(HTTPStatus.OK, {"ok": True, "active": False, "message": "Live PC preview stopped."})

                return

            if not self._authorized():

                return

            if clean_path == "/api/mobile/revoke":

                devices = _device_registry()

                for device in devices:

                    if device.get("device_id") == self.device_id:

                        device["revoked"] = True

                _save_device_registry(devices)

                self._respond(HTTPStatus.OK, {"ok": True})

                return

            if clean_path == "/api/mobile/revoke-all" and self._authorized():

                devices = _device_registry()

                for device in devices:

                    device["revoked"] = True

                _save_device_registry(devices)

                self._respond(HTTPStatus.OK, {"ok": True, "revoked": len(devices)})

                return

            if clean_path == "/api/mobile/alerts/ack":

                body = self._body()

                if body is None:

                    return

                ids = body.get("ids") if isinstance(body.get("ids"), list) else []

                wanted = {str(item)[:120] for item in ids if str(item).strip()}

                alerts_file = WORK / "phone_alerts.json"

                try:

                    alerts = json.loads(alerts_file.read_text(encoding="utf-8")) if alerts_file.is_file() else []

                    changed = False

                    for item in alerts if isinstance(alerts, list) else []:

                        if str(item.get("id", "")) in wanted:

                            mobile_read = item.setdefault("mobile_read", {})

                            if not mobile_read.get(self.device_id):

                                mobile_read[self.device_id] = int(time.time())

                                changed = True

                    if changed:

                        alerts_file.write_text(json.dumps(alerts[-50:], indent=2), encoding="utf-8")

                    self._respond(HTTPStatus.OK, {"ok": True, "acknowledged": len(wanted)})

                except (OSError, json.JSONDecodeError):

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Alert acknowledgement unavailable."})

                return

            if clean_path == "/api/mobile/rotate":

                devices = _device_registry()

                new_token = secrets.token_urlsafe(32)

                found = False

                for device in devices:

                    if device.get("device_id") == self.device_id and not device.get("revoked", False):

                        device["token_hash"] = _token_hash(new_token)

                        device["created_at"] = int(time.time())

                        found = True

                if not found:

                    self._respond(HTTPStatus.BAD_REQUEST, {"error": "Only a paired device can rotate its token."})

                else:

                    _save_device_registry(devices)

                    self._respond(HTTPStatus.OK, {"ok": True, "device_token": new_token})

                return

            if clean_path == "/api/mobile/phone-stream/frame":

                try:

                    size = int(self.headers.get("Content-Length", "0"))

                    if size <= 0 or size > 8_000_000:

                        raise ValueError("invalid phone frame size")

                    raw = self.rfile.read(size)

                    if len(raw) != size or not raw.startswith(b"\xff\xd8"):

                        raise ValueError("invalid JPEG frame")

                    global _phone_stream_frame, _phone_stream_started_at

                    with _phone_stream_lock:

                        _phone_stream_frame = raw

                        _phone_stream_started_at = time.time()

                    self._respond(HTTPStatus.OK, {"ok": True, "received": size})

                except (ValueError, OSError) as exc:

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

                return

            if clean_path.startswith("/api/mobile/transfer/") and clean_path.endswith("/chunk"):

                # Resumable phone upload endpoint. Chunks are written beneath the

                # existing inbox and are never executed or opened automatically.

                try:

                    transfer_id = clean_path.split("/")[4]

                    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", transfer_id):

                        raise ValueError("invalid transfer id")

                    query = parse_qs(urlparse(self.path).query)

                    offset = int(query.get("offset", ["0"])[0])

                    total = int(query.get("total", ["0"])[0])

                    filename = Path(query.get("name", ["phone-upload"])[0]).name

                    if offset < 0 or total <= 0 or total > 100_000_000 or filename in {"", ".", ".."}:

                        raise ValueError("invalid transfer metadata")

                    size = int(self.headers.get("Content-Length", "0"))

                    if size <= 0 or size > 1_048_576:

                        raise ValueError("chunk must be between 1 byte and 1 MiB")

                    raw = self.rfile.read(size)

                    if len(raw) != size or offset + size > total:

                        raise ValueError("chunk range is invalid")

                    inbox = Path(os.getenv("JARVIS_PHONE_INBOX", str(get_desktop_path() / "from phone"))).expanduser().resolve()

                    inbox.mkdir(parents=True, exist_ok=True)

                    transfer_dir = (inbox / ".jarvis-transfers").resolve()

                    transfer_dir.mkdir(parents=True, exist_ok=True)

                    part = (transfer_dir / f"{transfer_id}.part").resolve()

                    part.relative_to(transfer_dir)

                    with part.open("r+b" if part.exists() else "wb") as fh:

                        fh.seek(offset); fh.write(raw)

                    if offset + size >= total:

                        final_path = (inbox / filename).resolve()

                        final_path.relative_to(inbox)

                        part.replace(final_path)

                        notify("Jarvis phone inbox", f"Received file from phone: {filename}")

                        self._respond(HTTPStatus.OK, {"ok": True, "state": "delivered", "filename": filename})

                    else:

                        self._respond(HTTPStatus.OK, {"ok": True, "state": "transferring", "offset": offset + size, "total": total})

                except (ValueError, OSError) as exc:

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

                return

            if clean_path == "/api/inbox":

                try:

                    size = int(self.headers.get("Content-Length", "0"))

                    if not 0 < size <= 35_000_000:

                        raise ValueError("payload is empty or too large")

                    body = json.loads(self.rfile.read(size))

                    note = str(body.get("note", "")).strip()[:10_000]

                    inbox = Path(os.getenv("JARVIS_PHONE_INBOX", str(get_desktop_path() / "from phone"))).expanduser().resolve()

                    inbox.mkdir(parents=True, exist_ok=True)

                    saved = []

                    if note:

                        note_path = inbox / f"phone-note-{int(time.time())}.txt"

                        note_path.write_text(note, encoding="utf-8")

                        saved.append(note_path.name)

                    file_info = body.get("file") or {}

                    if file_info:

                        filename = Path(str(file_info.get("name", "phone-upload"))).name

                        if not filename or filename in {".", ".."}:

                            raise ValueError("invalid filename")

                        raw = base64.b64decode(str(file_info.get("data", "")), validate=True)

                        if len(raw) > 25_000_000:

                            raise ValueError("file exceeds 25 MB")

                        (inbox / filename).write_bytes(raw)

                        saved.append(filename)

                    if not saved:

                        raise ValueError("nothing to save")

                    notify("Jarvis phone inbox", "New content arrived from your phone: " + ", ".join(saved))

                    self._respond(HTTPStatus.OK, {"ok": True, "saved": saved})

                except (ValueError, json.JSONDecodeError, OSError) as exc:

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

                return

            if clean_path == "/api/clipboard" and self._authorized():

                try:

                    size = int(self.headers.get("Content-Length", "0"))

                    if not 0 < size <= 100_000:

                        raise ValueError("clipboard text is empty or too large")

                    body = json.loads(self.rfile.read(size))

                    text = str(body.get("text", ""))[:50_000]

                    if not text.strip():

                        raise ValueError("clipboard text is empty")

                    pyperclip.copy(text)

                    self._respond(HTTPStatus.OK, {"ok": True, "length": len(text)})

                except Exception as exc:

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

                return

            if clean_path == "/api/mobile/chat/edit" and self._authorized():
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 100_000:
                        raise ValueError("Payload size invalid")
                    body = json.loads(self.rfile.read(size))
                    msg_id = str(body.get("id", "")).strip()
                    new_text = str(body.get("new_text", "")).strip()
                    if not msg_id or not new_text:
                        raise ValueError("id and new_text required")
                    chat_file = WORK / "phone_chat_messages.json"
                    rows = json.loads(chat_file.read_text(encoding="utf-8")) if chat_file.is_file() else []
                    found = False
                    now_utc = datetime.now(timezone.utc)
                    for row in rows:
                        if isinstance(row, dict) and row.get("id") == msg_id:
                            found = True
                            ts_str = row.get("timestamp", "")
                            if ts_str:
                                try:
                                    msg_time = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                                    if now_utc - msg_time > timedelta(minutes=30):
                                        self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Message is older than 30 minutes and cannot be edited."})
                                        return
                                except Exception:
                                    pass
                            row["text"] = new_text
                            break
                    if not found:
                        self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Message not found"})
                        return
                    chat_file.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
                    self._respond(HTTPStatus.OK, {"ok": True, "message": "Message updated"})
                except Exception as exc:
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if clean_path == "/api/mobile/chat/delete" and self._authorized():
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 100_000:
                        raise ValueError("Payload size invalid")
                    body = json.loads(self.rfile.read(size))
                    msg_id = str(body.get("id", "")).strip()
                    if not msg_id:
                        raise ValueError("id required")
                    chat_file = WORK / "phone_chat_messages.json"
                    rows = json.loads(chat_file.read_text(encoding="utf-8")) if chat_file.is_file() else []
                    found_idx = -1
                    now_utc = datetime.now(timezone.utc)
                    for idx, row in enumerate(rows):
                        if isinstance(row, dict) and row.get("id") == msg_id:
                            ts_str = row.get("timestamp", "")
                            if ts_str:
                                try:
                                    msg_time = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                                    if now_utc - msg_time > timedelta(minutes=30):
                                        self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Message is older than 30 minutes and cannot be deleted."})
                                        return
                                except Exception:
                                    pass
                            found_idx = idx
                            break
                    if found_idx < 0:
                        self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Message not found"})
                        return
                    rows.pop(found_idx)
                    chat_file.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
                    self._respond(HTTPStatus.OK, {"ok": True, "message": "Message deleted"})
                except Exception as exc:
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if clean_path == "/api/mobile/chat/clear" and self._authorized():
                try:
                    chat_file = WORK / "phone_chat_messages.json"
                    if chat_file.is_file():
                        chat_file.unlink()
                    self._respond(HTTPStatus.OK, {"ok": True, "message": "Chat cleared"})
                except Exception as exc:
                    self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            if clean_path == "/api/mobile/message" and self._authorized():

                try:

                    size = int(self.headers.get("Content-Length", "0"))

                    if not 0 < size <= 100_000:

                        raise ValueError("message is empty or too large")

                    body = json.loads(self.rfile.read(size))

                    text = str(body.get("text", ""))[:50_000]

                    if not text.strip():

                        raise ValueError("message is empty")

                    inbox = Path(os.getenv("JARVIS_PHONE_INBOX", str(get_desktop_path() / "from phone"))).expanduser().resolve()

                    inbox.mkdir(parents=True, exist_ok=True)

                    filename = f"message-{time.strftime('%Y%m%d-%H%M%S')}.txt"

                    target = (inbox / filename).resolve()

                    target.relative_to(inbox)

                    target.write_text(text.rstrip() + "\n", encoding="utf-8")

                    notify("Jarvis phone inbox", f"New message from phone saved as {filename}")

                    self._respond(HTTPStatus.OK, {"ok": True, "filename": filename, "path": str(target)})

                except (ValueError, json.JSONDecodeError, OSError) as exc:

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

                return

            # ── Video Studio POST Endpoints (must run before general _body consumption) ──
            if clean_path == "/api/video/upload-audio":
                if not self._authorized():
                    self._respond(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized."})
                    return
                body = self._body(max_size=50_000_000)
                if body is None:
                    return
                from video_engine.api_handler import save_audio_upload
                filename = str(body.get("filename", "audio.mp3"))
                b64_data = str(body.get("content", ""))
                res = save_audio_upload(filename, b64_data)
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/video/preview":
                if not self._authorized():
                    self._respond(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized."})
                    return
                body = self._body(max_size=2_000_000)
                if body is None:
                    return
                from video_engine.api_handler import generate_stills
                audio_path = body.get("audio_path")
                times = body.get("times")
                titles = body.get("titles")
                res = generate_stills(audio_path=audio_path, times=times, titles=titles)
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/video/render":
                if not self._authorized():
                    self._respond(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized."})
                    return
                body = self._body(max_size=2_000_000)
                if body is None:
                    return
                from video_engine.api_handler import start_render_job
                engine = str(body.get("engine", "neon_stickman"))
                audio_path = body.get("audio_path")
                titles = body.get("titles", [])
                scene_times = body.get("times", [])
                composition = str(body.get("composition", "Athar"))
                res = start_render_job(
                    engine=engine,
                    audio_path=audio_path,
                    titles=titles,
                    scene_times=scene_times,
                    composition=composition,
                )
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/hud/action":
                if not self._authorized():
                    return
                body = self._body(max_size=65_536)
                if body is None:
                    return
                from modules.desktop import hud_cards as _hud
                act = str(body.get("action") or "").strip().lower()
                cid = str(body.get("card_id") or "").strip()
                if act == "dismiss":
                    res = _hud.dismiss_card(cid or "all", work_dir=WORK)
                elif act == "toggle_item":
                    try:
                        idx = int(body.get("index", -1))
                    except (TypeError, ValueError):
                        idx = -1
                    res = _hud.toggle_checklist_item(cid, idx, work_dir=WORK)
                elif act == "timer":
                    t_act = str(body.get("timer_action") or "toggle_pause").strip().lower()
                    add_sec = int(body.get("add_seconds") or 300)
                    res = _hud.control_timer_card(cid, t_act, add_seconds=add_sec, work_dir=WORK)
                elif act == "quiz":
                    q_act = str(body.get("quiz_action") or "next").strip().lower()
                    opt_raw = body.get("option_index")
                    opt_idx = int(opt_raw) if opt_raw is not None else None
                    res = _hud.answer_quiz_card(cid, q_act, option_index=opt_idx, work_dir=WORK)
                elif act == "save_learning":
                    res = _hud.save_card_to_learning(cid, work_dir=WORK)
                elif act == "download_cancel":
                    res = _hud.request_download_cancel(cid, work_dir=WORK)
                elif act == "unishare_toggle":
                    from modules.unishare import bulk_uploader as _ubu
                    try:
                        inum = int(body.get("num", 0))
                    except (TypeError, ValueError):
                        inum = 0
                    res = _ubu.toggle_plan_item_selection(inum, work_dir=WORK)
                elif act == "unishare_page":
                    from modules.unishare import bulk_uploader as _ubu
                    try:
                        pnum = int(payload.get("page", 1))
                    except (TypeError, ValueError):
                        pnum = 1
                    res = _ubu.set_plan_page(pnum, work_dir=WORK)
                elif act == "unishare_publish":
                    import threading as _th
                    from modules.unishare import bulk_uploader as _ubu
                    plan_now = _ubu.get_current_plan(work_dir=WORK)
                    if not plan_now.get("ok"):
                        res = plan_now
                    else:
                        selected_nums = [
                            int(it["num"])
                            for it in (plan_now.get("items") or [])
                            if it.get("status") != "published"
                            and bool(it.get("selected", it.get("status") == "ready"))
                        ]
                        if not selected_nums:
                            res = {"ok": False, "error": "لا توجد ملفات محدّدة للنشر."}
                        elif _ubu.is_publish_in_progress(work_dir=WORK):
                            res = {"ok": True, "already_running": True, "message": "⏳ عملية النشر جارية بالفعل..."}
                        else:
                            _ubu._push_plan_hud_card(
                                plan_now,
                                publishing=True,
                                status_note=f"⏳ جاري رفع ونشر {len(selected_nums)} ملفات إلى Google Drive وUniShare...",
                                work_dir=WORK,
                            )

                            def _bg_pub(nums: list[int]) -> None:
                                try:
                                    _ubu.publish_plan(item_numbers=nums, work_dir=WORK, show_card=True)
                                except Exception as _pub_exc:
                                    log_background_event("unishare", "publish_bg_error", ok=False, detail=str(_pub_exc), work_dir=WORK)

                            _th.Thread(target=_bg_pub, args=(selected_nums,), daemon=True, name="UniSharePublish").start()
                            res = {"ok": True, "started": True, "count": len(selected_nums), "message": f"بدأ نشر {len(selected_nums)} ملفات..."}
                else:
                    res = {"ok": False, "error": f"Unknown HUD action: {act}"}
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            body = {} if clean_path in {"/api/service/start", "/api/service/stop", "/api/mic/mute", "/api/permissions/reject-all", "/api/screenshot/test"} and self.headers.get("Content-Length", "0") in {"", "0"} else self._body()

            if body is None:

                return

            if clean_path == "/api/permissions/reject-all":
                if not self._authorized():
                    return
                from tools import list_pending_confirmations, resolve_decision
                pending = list_pending_confirmations()
                rejected_count = 0
                for item in pending:
                    tok = str(item.get("token") or "").strip()
                    if not tok:
                        continue
                    try:
                        res = resolve_decision(tok, False)
                        if res.get("ok"):
                            rejected_count += 1
                    except Exception:
                        continue
                log_background_event(
                    "dashboard",
                    "permissions_rejected_all",
                    ok=True,
                    detail=f"rejected={rejected_count} of {len(pending)}",
                    data={"rejected": rejected_count, "total": len(pending)},
                )
                self._respond(HTTPStatus.OK, {"ok": True, "rejected": rejected_count, "total": len(pending)})
                return

            if clean_path == "/api/screenshot/test":
                if not self._authorized():
                    return
                requested_monitor = str(body.get("monitor") or _JARVIS_SETTINGS.get("screenshot_monitor") or "active_monitor").strip().lower()
                captured = take_screenshot(
                    capture_source="Dashboard monitor test",
                    active_window_only=(requested_monitor == "active_window"),
                    monitor=requested_monitor,
                )
                status = HTTPStatus.OK if captured.get("ok") else HTTPStatus.BAD_REQUEST
                self._respond(status, captured)
                return

            if clean_path == "/api/rules/approve":
                if not self._authorized():
                    return
                import context_store as _cstore

                res = _cstore.promote_learned_rule(body.get("id"))
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/memory/lock":
                if not self._authorized():
                    return
                import context_store as _cstore

                res = _cstore.set_memory_locked(
                    str(body.get("key") or ""),
                    str(body.get("kind") or "fact"),
                    bool(body.get("locked", True)),
                )
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/memory/delete":
                if not self._authorized():
                    return
                import context_store as _cstore

                key = str(body.get("key") or "").strip()
                kind = str(body.get("kind") or "fact").strip().lower() or "fact"
                ok_del = _cstore.delete_memory(key, kind, confirm_delete=True)
                if ok_del:
                    log_background_event("memory", "memory_deleted_by_user", ok=True, detail=f"[{kind}] {key}")
                    self._respond(HTTPStatus.OK, {"ok": True, "message": f"تم حذف الذكرى «{key}»."})
                else:
                    self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Memory '{key}' not found."})
                return

            if clean_path == "/api/interests/delete":
                if not self._authorized():
                    return
                from interest_radar import get_radar as _get_radar

                topic = str(body.get("topic") or "").strip()
                if not topic:
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Topic is required."})
                    return
                removed = _get_radar().untrack(topic)
                self._respond(
                    HTTPStatus.OK if removed else HTTPStatus.NOT_FOUND,
                    {"ok": removed, "message": f"تم إيقاف متابعة «{topic}» في الرادار." if removed else f"Topic '{topic}' not found."},
                )
                return

            if clean_path == "/api/relations/delete":
                if not self._authorized():
                    return
                import context_store as _cstore

                try:
                    rel_id = int(body.get("id"))
                except (TypeError, ValueError):
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid relation id."})
                    return
                ok_del = _cstore.delete_relation(rel_id)
                self._respond(
                    HTTPStatus.OK if ok_del else HTTPStatus.NOT_FOUND,
                    {"ok": ok_del, "message": f"تم حذف العلاقة #{rel_id}." if ok_del else "Relation not found."},
                )
                return

            if clean_path == "/api/rules/delete":
                if not self._authorized():
                    return
                import context_store as _cstore
                rule_id = body.get("id")
                res = _cstore.delete_learned_rule(rule_id)
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/chrome-bridge/secret":
                if not self._folder_policy_panel_authorized():
                    return
                from modules.desktop import chrome_bridge as _cb
                secret = _cb.get_or_create_bridge_secret()
                status = _cb.get_bridge_status()
                self._respond(HTTPStatus.OK, {"ok": True, "secret": secret, "status": status})
                return

            if clean_path == "/api/chrome-bridge/reset":
                if not self._folder_policy_panel_authorized():
                    return
                from modules.desktop import chrome_bridge as _cb
                self._respond(HTTPStatus.OK, _cb.reset_extension_pairing())
                return

            if clean_path == "/api/learning/domain/archive":
                if not self._authorized():
                    return
                from modules.core import learning_engine as _le
                domain = str(body.get("domain") or "").strip()
                res = _le.archive_domain(domain)
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/learning/domain/level":
                if not self._authorized():
                    return
                self._respond(HTTPStatus.OK, {"ok": True, "deprecated": True, "message": "Difficulty levels were retired in favor of progressive tracks."})
                return

            if clean_path in {"/api/permissions/approve", "/api/permissions/reject"}:
                if not self._authorized():
                    return
                permission_token = str(body.get("token", "")).strip()
                if not permission_token or len(permission_token) > 64:
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "A valid approval token is required."})
                    return
                from tools import resolve_decision
                edited_args = body.get("edited_arguments") if isinstance(body.get("edited_arguments"), dict) else None
                result = resolve_decision(
                    permission_token,
                    clean_path.endswith("/approve"),
                    edited_arguments=edited_args,
                )
                status = HTTPStatus.ACCEPTED if result.get("ok") else HTTPStatus.CONFLICT
                self._respond(status, result)
                return

            if clean_path == "/api/settings":

                if not self._authorized():

                    return

                old_profile = _JARVIS_SETTINGS.get("profile", DEFAULT_PROFILE)
                profile = str(body.get("profile", old_profile))
                if profile not in PROFILE_NAMES:
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Unknown profile."})
                    return

                # If switching to a new profile and tools weren't explicitly overridden in the request,
                # apply that profile's tailored recommended tools & permission preset!
                profile_changed = (profile != old_profile) and ("profile" in body)
                if profile_changed and "tools" not in body:
                    preset = PROFILE_PRESETS.get(profile, {})
                    tools = preset.get("tools", DEFAULT_TOOL_STATE)
                    permission_mode = preset.get("permission_mode", "normal")
                else:
                    tools = body.get("tools") or _JARVIS_SETTINGS.get("tools", DEFAULT_TOOL_STATE)
                    permission_mode = str(body.get("permission_mode", _JARVIS_SETTINGS.get("permission_mode", "normal")))

                if permission_mode not in PERMISSION_MODES:
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Unknown permission mode."})
                    return

                proactive_mode = str(body.get("proactive_mode", _JARVIS_SETTINGS.get("proactive_mode", "balanced"))).strip().lower()
                if proactive_mode not in {"balanced", "quiet"}:
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Unknown proactive mode."})
                    return

                if not isinstance(tools, dict):
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid tool settings."})
                    return

                _JARVIS_SETTINGS["profile"] = profile
                _JARVIS_SETTINGS["permission_mode"] = permission_mode
                _JARVIS_SETTINGS["proactive_mode"] = proactive_mode
                perm_env = "high_security" if permission_mode == "read_only" else ("advanced" if permission_mode == "advanced" else "normal")
                os.environ["JARVIS_PERMISSION_PROFILE"] = perm_env
                _update_env_file("JARVIS_PERMISSION_PROFILE", perm_env)
                _JARVIS_SETTINGS["tools"] = {name: bool(tools.get(name, enabled)) for name, enabled in DEFAULT_TOOL_STATE.items()}

                # Push-to-Talk and input mode updates
                if "input_mode" in body:
                    in_mode = str(body["input_mode"]).strip().lower()
                    if in_mode in INPUT_MODES:
                        _JARVIS_SETTINGS["input_mode"] = in_mode
                        os.environ["JARVIS_INPUT_MODE"] = in_mode
                        _update_env_file("JARVIS_INPUT_MODE", in_mode)
                elif "ptt_enabled" in body:
                    in_mode = "both" if body["ptt_enabled"] else "voice"
                    _JARVIS_SETTINGS["input_mode"] = in_mode
                    os.environ["JARVIS_INPUT_MODE"] = in_mode
                    _update_env_file("JARVIS_INPUT_MODE", in_mode)

                if "ptt_key" in body:
                    pk = str(body["ptt_key"]).strip().lower()
                    if pk in AVAILABLE_PTT_KEYS:
                        _JARVIS_SETTINGS["ptt_key"] = pk
                        os.environ["JARVIS_PTT_KEY"] = pk
                        _update_env_file("JARVIS_PTT_KEY", pk)

                # Extended customization settings (live + persisted in settings.bin and .env)
                changed_custom: list[str] = []
                if "screenshot_monitor" in body:
                    mon = str(body["screenshot_monitor"]).strip().lower()
                    if mon in {"active_monitor", "active_window", "all"} or (mon.isdigit() and 1 <= int(mon) <= 8):
                        _JARVIS_SETTINGS["screenshot_monitor"] = mon
                        os.environ["JARVIS_SCREENSHOT_MONITOR"] = mon
                        _update_env_file("JARVIS_SCREENSHOT_MONITOR", mon)
                        changed_custom.append(f"screenshot_monitor={mon}")

                if "task_provider_order" in body:
                    order_str = str(body["task_provider_order"]).strip().lower()
                    if order_str in PROVIDER_ORDERS:
                        _JARVIS_SETTINGS["task_provider_order"] = order_str
                        os.environ["JARVIS_TASK_PROVIDER_ORDER"] = order_str
                        _update_env_file("JARVIS_TASK_PROVIDER_ORDER", order_str)
                        order_tuple = tuple(p.strip() for p in order_str.split(",") if p.strip())
                        try:
                            import config as _cfg
                            from modules.core import routing_manager as _rm
                            _cfg.TASK_PROVIDER_ORDER = order_tuple
                            _rm.TASK_PROVIDER_ORDER = order_tuple
                        except Exception:
                            pass
                        changed_custom.append(f"provider_order={order_str}")

                if "browser_channel" in body:
                    br = str(body["browser_channel"]).strip().lower()
                    if br in BROWSER_CHANNELS:
                        _JARVIS_SETTINGS["browser_channel"] = br
                        os.environ["JARVIS_BROWSER_CHANNEL"] = br
                        _update_env_file("JARVIS_BROWSER_CHANNEL", br)
                        changed_custom.append(f"browser={br}")

                if "speech_rms_threshold" in body:
                    try:
                        rms = max(100, min(3000, int(float(body["speech_rms_threshold"]))))
                        _JARVIS_SETTINGS["speech_rms_threshold"] = rms
                        os.environ["JARVIS_SPEECH_RMS_THRESHOLD"] = str(rms)
                        _update_env_file("JARVIS_SPEECH_RMS_THRESHOLD", str(rms))
                        changed_custom.append(f"rms={rms}")
                    except (TypeError, ValueError):
                        pass

                if "input_gain" in body:
                    try:
                        gain = round(max(1.0, min(8.0, float(body["input_gain"]))), 1)
                        _JARVIS_SETTINGS["input_gain"] = gain
                        os.environ["JARVIS_INPUT_GAIN"] = f"{gain:g}"
                        _update_env_file("JARVIS_INPUT_GAIN", f"{gain:g}")
                        changed_custom.append(f"gain={gain:g}")
                    except (TypeError, ValueError):
                        pass

                if "voice_volume" in body:
                    try:
                        vol = max(0, min(150, int(round(float(body["voice_volume"])))))
                        _JARVIS_SETTINGS["voice_volume"] = vol
                        os.environ["JARVIS_OUTPUT_VOLUME"] = str(vol)
                        _update_env_file("JARVIS_OUTPUT_VOLUME", str(vol))
                        changed_custom.append(f"voice_volume={vol}%")
                    except (TypeError, ValueError):
                        pass

                if "live_keepalive_seconds" in body:
                    try:
                        ka = max(0, min(120, int(float(body["live_keepalive_seconds"]))))
                        _JARVIS_SETTINGS["live_keepalive_seconds"] = ka
                        os.environ["JARVIS_LIVE_KEEPALIVE_SECONDS"] = str(ka)
                        _update_env_file("JARVIS_LIVE_KEEPALIVE_SECONDS", str(ka))
                        changed_custom.append(f"keepalive={ka}s")
                    except (TypeError, ValueError):
                        pass

                if "digest_enabled" in body:
                    dig = bool(body["digest_enabled"])
                    _JARVIS_SETTINGS["digest_enabled"] = dig
                    os.environ["JARVIS_DIGEST"] = "1" if dig else "0"
                    _update_env_file("JARVIS_DIGEST", "1" if dig else "0")
                    changed_custom.append(f"digest={dig}")

                if "confirm_discord_send" in body:
                    cds = bool(body["confirm_discord_send"])
                    _JARVIS_SETTINGS["confirm_discord_send"] = cds
                    os.environ["JARVIS_CONFIRM_DISCORD_SEND"] = "1" if cds else "0"
                    _update_env_file("JARVIS_CONFIRM_DISCORD_SEND", "1" if cds else "0")
                    changed_custom.append(f"confirm_discord_send={cds}")

                if "learn_autopilot" in body:
                    auto_l = bool(body["learn_autopilot"])
                    _JARVIS_SETTINGS["learn_autopilot"] = auto_l
                    os.environ["JARVIS_LEARN_AUTOPILOT"] = "1" if auto_l else "0"
                    _update_env_file("JARVIS_LEARN_AUTOPILOT", "1" if auto_l else "0")
                    changed_custom.append(f"learn_autopilot={auto_l}")

                if "learn_morning_hour" in body:
                    try:
                        mh = max(5, min(22, int(float(body["learn_morning_hour"]))))
                        _JARVIS_SETTINGS["learn_morning_hour"] = mh
                        os.environ["JARVIS_LEARN_MORNING_HOUR"] = str(mh)
                        _update_env_file("JARVIS_LEARN_MORNING_HOUR", str(mh))
                        changed_custom.append(f"morning={mh}h")
                    except (TypeError, ValueError):
                        pass

                if "learn_evening_hour" in body:
                    try:
                        eh = max(12, min(23, int(float(body["learn_evening_hour"]))))
                        _JARVIS_SETTINGS["learn_evening_hour"] = eh
                        os.environ["JARVIS_LEARN_EVENING_HOUR"] = str(eh)
                        _update_env_file("JARVIS_LEARN_EVENING_HOUR", str(eh))
                        changed_custom.append(f"evening={eh}h")
                    except (TypeError, ValueError):
                        pass

                if "learn_snooze_hours" in body:
                    try:
                        sh = round(max(0.5, min(12.0, float(body["learn_snooze_hours"]))), 1)
                        _JARVIS_SETTINGS["learn_snooze_hours"] = sh
                        os.environ["JARVIS_LEARN_SNOOZE_HOURS"] = f"{sh:g}"
                        _update_env_file("JARVIS_LEARN_SNOOZE_HOURS", f"{sh:g}")
                        changed_custom.append(f"snooze={sh:g}h")
                    except (TypeError, ValueError):
                        pass

                if "hud_accent" in body:
                    acc = str(body["hud_accent"]).strip().lower()
                    if acc in HUD_ACCENTS:
                        _JARVIS_SETTINGS["hud_accent"] = acc
                        changed_custom.append(f"accent={acc}")

                if "hud_density" in body:
                    dens = str(body["hud_density"]).strip().lower()
                    if dens in HUD_DENSITIES:
                        _JARVIS_SETTINGS["hud_density"] = dens
                        changed_custom.append(f"density={dens}")

                _save_settings(_JARVIS_SETTINGS)
                log_background_event(
                    "dashboard",
                    "settings_updated",
                    ok=True,
                    detail=", ".join(changed_custom) if changed_custom else f"profile={profile} perm={permission_mode}",
                )

                defaults = _customization_defaults()
                resp_payload = {
                    "ok": True,
                    "profile": profile,
                    "permission_mode": permission_mode,
                    "tools": _JARVIS_SETTINGS["tools"],
                    "input_mode": _JARVIS_SETTINGS.get("input_mode", "both"),
                    "ptt_key": _JARVIS_SETTINGS.get("ptt_key", "capslock"),
                    "proactive_mode": _JARVIS_SETTINGS.get("proactive_mode", "balanced"),
                    "ptt_enabled": _JARVIS_SETTINGS.get("input_mode", "both") in {"ptt", "both"},
                    "encrypted": True,
                }
                for k, v in defaults.items():
                    resp_payload[k] = _JARVIS_SETTINGS.get(k, v)
                self._respond(HTTPStatus.OK, resp_payload)

                return

            if clean_path == "/api/backup/import":

                if not self._authorized():

                    return

                try:

                    encrypted = str(body.get("backup", ""))

                    imported = json.loads(_settings_cipher().decrypt(encrypted.encode()).decode())

                    profile = str(imported.get("profile", DEFAULT_PROFILE))

                    permission_mode = str(imported.get("permission_mode", "normal"))

                    tools_state = imported.get("tools", DEFAULT_TOOL_STATE)

                    if profile not in PROFILE_NAMES or permission_mode not in PERMISSION_MODES or not isinstance(tools_state, dict):

                        raise ValueError("invalid backup")

                    _JARVIS_SETTINGS["profile"] = profile

                    _JARVIS_SETTINGS["permission_mode"] = permission_mode

                    os.environ["JARVIS_PERMISSION_PROFILE"] = "high_security" if permission_mode == "read_only" else ("advanced" if permission_mode == "advanced" else "normal")

                    _JARVIS_SETTINGS["tools"] = {name: bool(tools_state.get(name, enabled)) for name, enabled in DEFAULT_TOOL_STATE.items()}

                    _save_settings(_JARVIS_SETTINGS)

                    self._respond(HTTPStatus.OK, {"ok": True, "profile": profile, "tools": _JARVIS_SETTINGS["tools"]})

                except (InvalidToken, ValueError, json.JSONDecodeError, UnicodeDecodeError):

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Backup is invalid or belongs to another Jarvis installation."})

                return

            if clean_path == "/api/service/start":

                if not self._authorized():

                    return

                launcher = ROOT / ".venv" / "Scripts" / "pythonw.exe"

                if not launcher.is_file():

                    launcher = Path(sys.executable)

                try:

                    subprocess.Popen([str(launcher), str(ROOT / "launcher.pyw")], cwd=ROOT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), close_fds=True)

                    self._respond(HTTPStatus.OK, {"ok": True, "message": "Jarvis services are starting."})

                except OSError as exc:

                    self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

                return

            if clean_path == "/api/mic/mute":

                if not self._authorized():

                    return

                muted = bool(body.get("muted", not MIC_MUTE_FILE.is_file()))

                try:

                    MIC_MUTE_FILE.parent.mkdir(exist_ok=True)

                    if muted:

                        MIC_MUTE_FILE.write_text("muted\n", encoding="utf-8")

                    else:

                        MIC_MUTE_FILE.unlink(missing_ok=True)

                    self._respond(HTTPStatus.OK, {"ok": True, "muted": muted, "message": "Microphone muted." if muted else "Microphone unmuted."})

                except OSError as exc:

                    self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

                return

            if clean_path == "/api/service/stop":

                if not self._authorized():

                    return

                stopper = ROOT / ".venv" / "Scripts" / "pythonw.exe"

                if not stopper.is_file():

                    stopper = Path(sys.executable)

                try:

                    subprocess.Popen([str(stopper), str(ROOT / "stop_jarvis.py"), "--keep-dashboard"], cwd=ROOT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), close_fds=True)

                    self._respond(HTTPStatus.OK, {"ok": True, "message": "Jarvis voice services stopped; dashboard remains active."})

                except OSError as exc:

                    self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

                return

            if clean_path == "/api/launch":

                app = str(body.get("app", "")).strip().lower()

                result = launch_application(app)

                self._respond(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)

                return

            if clean_path == "/api/close":

                app = str(body.get("app", "")).strip().lower()

                force = bool(body.get("force", False))

                result = close_application(app, force=force)

                self._respond(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)

                return

            if clean_path == "/api/action":

                act = str(body.get("action", "")).strip()

                args = body.get("args") or {}

                if act in PHONE_ALLOWED_TOOL_NAMES:

                    res = execute_tool(act, args)

                    self._respond(HTTPStatus.OK, res)

                else:

                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Action '{act}' is not allowed."})

                return

            if clean_path == "/api/chat":

                text = str(body.get("text", "")).strip()

                if not text or len(text) > 4_000:

                    self._respond(HTTPStatus.BAD_REQUEST, {"error": "Enter a request of up to 4,000 characters."})

                    return

                if not limiter.allow():

                    self._respond(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Phone requests are limited. Try again in a minute."})

                    return

                history = body.get("history") if isinstance(body.get("history"), list) else []
                safe_history = [
                    {"role": str(item.get("role", "user"))[:20], "text": str(item.get("text", "")).strip()[:2_000]}
                    for item in history
                    if isinstance(item, dict) and str(item.get("text", "")).strip()
                ][-12:]
                client_request_id = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("client_request_id", "")))[:100] or secrets.token_urlsafe(18)
                workspace_id = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("workspace_id", "general")))[:80] or "general"
                requested_channel = str(body.get("channel", "phone")).strip().lower()
                channel = requested_channel if requested_channel in {"phone", "desktop"} else "phone"
                import conversation_history
                conversation_id = conversation_history.begin_turn(text, channel)
                if not safe_history and workspace_id == "general":
                    safe_history = conversation_history.recent_context_messages(limit=12)
                try:

                    reply = run_phone_turn(
                        client_pool,
                        model,
                        text,
                        safe_history,
                        client_request_id=client_request_id,
                        workspace_id=workspace_id,
                        channel=channel,
                    )
                    task = TASK_LEDGER.by_client_request_id(client_request_id) if TASK_LEDGER else None
                    conversation_status = task.state if task and task.state in {"completed", "failed", "awaiting_confirmation"} else "completed"
                    conversation_history.finish_turn(conversation_id, reply, conversation_status)
                    self._respond(HTTPStatus.OK, {
                        "reply": reply,
                        "conversation_id": conversation_id,
                        "task_id": task.id if task else None,
                        "client_request_id": client_request_id,
                        "workspace_id": workspace_id,
                    })

                except Exception as exc:

                    print(f"[phone] Gemini request failed: {type(exc).__name__}: {exc}")
                    _phone_progress(f"The request failed before completion: {str(exc)[:500]}")
                    if TASK_LEDGER:
                        task = TASK_LEDGER.by_client_request_id(client_request_id)
                        if task:
                            TASK_LEDGER.update(task.id, "failed", f"Request failed: {type(exc).__name__}: {str(exc)[:500]}")

                    message = str(exc).lower()

                    if "resource_exhausted" in message or "quota" in message or "429" in message:
                        error_reply = "Gemini API quota is currently exhausted. Jarvis will work again when your quota resets."
                        conversation_history.finish_turn(conversation_id, error_reply, "failed")
                        self._respond(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Gemini API quota is currently exhausted. Jarvis will work again when your quota resets."})

                    else:
                        error_reply = f"Gemini error: {exc}"
                        conversation_history.finish_turn(conversation_id, error_reply, "failed")
                        self._respond(HTTPStatus.BAD_GATEWAY, {"error": f"Gemini error: {exc}"})

                return

            if clean_path == "/api/tts":

                text = str(body.get("text", "")).strip()

                if not text or len(text) > 2_000:

                    self._respond(HTTPStatus.BAD_REQUEST, {"error": "Provide text up to 2,000 characters."})

                    return

                try:

                    audio_b64 = generate_neural_tts(text)

                    if not audio_b64:

                        self._respond(HTTPStatus.OK, {"audio": ""})

                    else:

                        self._respond(HTTPStatus.OK, {"audio": audio_b64})

                except Exception as exc:

                    print(f"[phone] TTS error: {type(exc).__name__}: {exc}")

                    self._respond(HTTPStatus.BAD_GATEWAY, {"error": f"TTS error: {exc}"})

                return

            # ── AI Studio POST Endpoints ──
            if clean_path == "/api/ai-studio/generate":
                from modules.content.script_studio import generate_video_script
                topic = str(body.get("topic", "")).strip()
                platform = str(body.get("platform", "YouTube Shorts")).strip()
                duration = int(body.get("duration", 60))
                tone = str(body.get("tone", "intriguing, fast-paced")).strip()
                audience = str(body.get("audience", "AI & Tech enthusiasts")).strip()
                result = generate_video_script(
                    topic=topic,
                    platform=platform,
                    duration_seconds=duration,
                    tone=tone,
                    target_audience=audience
                )
                self._respond(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
                return

            if clean_path == "/api/ai-studio/tts":
                import edge_tts
                text = str(body.get("text", "")).strip()
                voice = str(body.get("voice", "")).strip()
                if not text:
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "No text provided for voiceover."})
                    return
                audio_dir = WORK / "audio"
                audio_dir.mkdir(parents=True, exist_ok=True)
                file_id = f"voiceover_{int(time.time())}_{secrets.token_hex(4)}.mp3"
                mp3_path = audio_dir / file_id
                try:
                    clean_text = re.sub(r"[*_#`~\[\]]", "", text).strip()
                    if not voice:
                        from config import ARABIC_TTS_VOICE, ENGLISH_TTS_VOICE
                        voice = ARABIC_TTS_VOICE if re.search(r"[\u0600-\u06FF]", clean_text) else ENGLISH_TTS_VOICE
                    
                    async def _render():
                        comm = edge_tts.Communicate(clean_text, voice=voice, pitch="-4Hz", rate="+5%")
                        await comm.save(str(mp3_path))
                    
                    import asyncio
                    from dashboard.tts import _get_tts_loop
                    loop = _get_tts_loop()
                    future = asyncio.run_coroutine_threadsafe(_render(), loop)
                    future.result(timeout=30.0)

                    self._respond(HTTPStatus.OK, {
                        "ok": True,
                        "file": file_id,
                        "audio_url": f"/api/ai-studio/audio?file={file_id}",
                        "voice_used": voice
                    })
                except Exception as exc:
                    self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"TTS synthesis failed: {exc}"})
                return

            # ── Unishaire POST Endpoints ──
            if clean_path == "/api/unishaire/link":
                from modules.workspace.project_assistant import set_project_path
                path_str = str(body.get("path", "")).strip()
                res = set_project_path(path_str)
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/unishaire/verify":
                from modules.workspace.project_assistant import verify_course_document
                f_path = str(body.get("file_path", "")).strip()
                t_content = str(body.get("text", "")).strip()
                subject = str(body.get("subject", "University Course")).strip()
                res = verify_course_document(file_path=f_path, text=t_content, subject=subject)
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            # ── TV & Media Controls POST Endpoints ──
            if clean_path == "/api/tv/action":
                import webbrowser
                import ctypes
                action = str(body.get("action", "")).strip()
                query = str(body.get("query", "")).strip()
                url = str(body.get("url", "")).strip()

                if action == "launch_youtube":
                    target_url = url if url.startswith("http") else (f"https://www.youtube.com/results?search_query={quote(query)}" if query else "https://www.youtube.com")
                    webbrowser.open(target_url)
                    self._respond(HTTPStatus.OK, {"ok": True, "message": f"Launched YouTube: {query or target_url}"})
                    return
                elif action == "play_pause":
                    ctypes.windll.user32.keybd_event(0xB3, 0, 0, 0)
                    ctypes.windll.user32.keybd_event(0xB3, 0, 2, 0)
                    self._respond(HTTPStatus.OK, {"ok": True, "message": "Play / Pause toggled"})
                    return
                elif action == "volume_up":
                    for _ in range(3):
                        ctypes.windll.user32.keybd_event(0xAF, 0, 0, 0)
                        ctypes.windll.user32.keybd_event(0xAF, 0, 2, 0)
                    self._respond(HTTPStatus.OK, {"ok": True, "message": "Volume increased"})
                    return
                elif action == "volume_down":
                    for _ in range(3):
                        ctypes.windll.user32.keybd_event(0xAE, 0, 0, 0)
                        ctypes.windll.user32.keybd_event(0xAE, 0, 2, 0)
                    self._respond(HTTPStatus.OK, {"ok": True, "message": "Volume decreased"})
                    return
                elif action == "mute":
                    ctypes.windll.user32.keybd_event(0xAD, 0, 0, 0)
                    ctypes.windll.user32.keybd_event(0xAD, 0, 2, 0)
                    self._respond(HTTPStatus.OK, {"ok": True, "message": "Mute toggled"})
                    return
                elif action == "quick_kids":
                    kids_topic = str(body.get("topic", "Tom and Jerry cartoon")).strip()
                    webbrowser.open(f"https://www.youtube.com/results?search_query={quote(kids_topic)}")
                    self._respond(HTTPStatus.OK, {"ok": True, "message": f"Playing kids video: {kids_topic}"})
                    return
                else:
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Unknown action '{action}'"})
                    return

            # ── Discord Manager POST Endpoints ──
            if clean_path == "/api/discord/search":
                if not self._authorized():
                    return
                body = self._body() or {}
                import discord_service as _discord_service
                try:
                    result_limit = max(1, min(int(body.get("limit", 10)), 10))
                except (TypeError, ValueError):
                    result_limit = 10
                result = _discord_service.search_discord_messages(
                    str(body.get("query", "")),
                    str(body.get("channel", "")),
                    str(body.get("author", "")),
                    result_limit,
                )
                self._respond(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
                return

            if clean_path == "/api/discord/voice-test":
                if not self._authorized():
                    return
                import discord_service as _discord_service
                voice_channel = os.getenv("DISCORD_DEFAULT_VOICE_CHANNEL", "").strip() or "Salle de réunion"
                result = _discord_service.speak_in_voice_channel(
                    channel_name=voice_channel,
                    message="This is a short JARVIS voice audio test.",
                )
                self._respond(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST, result)
                return

            if clean_path == "/api/discord/channels":
                from modules.discord.admin import create_discord_channel
                c_name = str(body.get("name", "")).strip()
                c_type = str(body.get("type", "text")).strip()
                c_topic = str(body.get("topic", "")).strip()
                c_cat = str(body.get("category", "")).strip()
                res = create_discord_channel(name=c_name, channel_type=c_type, topic=c_topic, category_name=c_cat)
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/discord/channels/delete":
                from modules.discord.admin import delete_discord_channel
                target_chan = str(body.get("channel", "")).strip()
                res = delete_discord_channel(target_chan)
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/discord/roles":
                from modules.discord.admin import create_discord_role, assign_discord_role
                action = str(body.get("action", "create")).strip()
                if action == "assign":
                    res = assign_discord_role(str(body.get("member", "")), str(body.get("role", "")))
                else:
                    res = create_discord_role(str(body.get("name", "")), str(body.get("color", "")))
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/discord/reminders":
                from modules.discord.voice_reminder import schedule_voice_reminder
                task_txt = str(body.get("task", "")).strip()
                minutes = float(body.get("minutes", 10.0))
                chan = str(body.get("channel", "")).strip()
                res = schedule_voice_reminder(reminder_text=task_txt, minutes_from_now=minutes, voice_channel=chan)
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            if clean_path == "/api/discord/reminders/cancel":
                from modules.discord.voice_reminder import cancel_reminder
                rem_id = str(body.get("id", "")).strip()
                res = cancel_reminder(rem_id)
                self._respond(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                return

            # ── Model Router & Key Pool POST Endpoints ──
            if clean_path in ("/api/provider-keys", "/api/provider-keys/test"):
                if not self._authorized():
                    self._respond(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Authorization required."})
                    return
                if not self._folder_policy_panel_authorized(require_origin=True):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Provider keys can only be managed from the local panel session."})
                    return
                body = self._body() or {}
                provider = str(body.get("provider", "")).strip().lower()
                if provider != "openrouter":
                    self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Choose OpenRouter."})
                    return
                if clean_path == "/api/provider-keys":
                    key = str(body.get("key", "")).strip()
                    if not key:
                        self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Enter an API key."})
                        return
                    from modules.core.key_pool_manager import add_provider_key
                    result = add_provider_key("openrouter", key)
                    if not result.get("ok"):
                        status = HTTPStatus.SERVICE_UNAVAILABLE if result.get("error") == "Secure credential storage is unavailable." else HTTPStatus.BAD_REQUEST
                        self._respond(status, result)
                        return
                    self._respond(HTTPStatus.OK, {
                        "ok": True,
                        "message": f"{len(result.get('openrouter', []))} OpenRouter key(s) saved to Windows Credential Manager.",
                    })
                    return
                try:
                    from openrouter_client import query_openrouter
                    query_openrouter("Reply with OK only.", model=os.getenv("OPENROUTER_MODEL") or None, task="provider connection test")
                    self._respond(HTTPStatus.OK, {"ok": True, "provider": provider, "message": "Connection succeeded."})
                except Exception as exc:
                    self._respond(HTTPStatus.BAD_GATEWAY, {"ok": False, "provider": provider, "error": f"Connection failed ({type(exc).__name__}). Check the key and selected model."})
                return

            if clean_path == "/api/model-router/keys":
                if not self._folder_policy_panel_authorized(require_origin=True):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Provider keys can only be managed from the local panel session."})
                    return
                from modules.core.model_router import ModelRouter
                new_key = str(body.get("key", "")).strip()
                ok = ModelRouter.get_instance().add_key(new_key)
                if ok:
                    from config import get_api_keys
                    client_pool.reload_keys(get_api_keys())
                self._respond(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {
                    "ok": ok,
                    "message": "Key added successfully" if ok else "Invalid Gemini API key format (must start with AIza)"
                })
                return

            if clean_path == "/api/model-router/keys/delete":
                if not self._folder_policy_panel_authorized(require_origin=True):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Provider keys can only be managed from the local panel session."})
                    return
                from modules.core.model_router import ModelRouter
                del_key = str(body.get("key", "")).strip()
                ok = ModelRouter.get_instance().delete_key(del_key)
                if ok:
                    from config import get_api_keys
                    client_pool.reload_keys(get_api_keys())
                self._respond(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {
                    "ok": ok,
                    "message": "Key deleted from pool" if ok else "Key not found"
                })
                return

            if clean_path == "/api/model-router/test":
                if not self._folder_policy_panel_authorized(require_origin=True):
                    self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Provider tests are available only in the local panel session."})
                    return
                from modules.core.model_router import ModelRouter, TaskCategory
                try:
                    out = ModelRouter.get_instance().generate_text("Reply with 'OK'", task=TaskCategory.FAST)
                    self._respond(HTTPStatus.OK, {"ok": True, "result": out.strip()})
                except Exception as exc:
                    self._respond(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                return

            self._respond(HTTPStatus.NOT_FOUND, {"error": "Not found."})



    return Handler

