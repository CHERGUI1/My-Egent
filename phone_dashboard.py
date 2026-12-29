"""Private, Tailscale-only phone dashboard for Jarvis with push alerts and alarms.

This file is the entry-point and server orchestrator.
All heavy logic lives in the `dashboard/` package:
  dashboard/settings.py     - encrypted settings
  dashboard/devices.py      - device registry & token auth
  dashboard/gemini_pool.py  - Gemini client pool
  dashboard/tts.py          - Edge-TTS synthesis
  dashboard/ai_handler.py   - AI turn execution
  dashboard/routes.py       - HTTP route handlers (make_handler)
  dashboard/templates/      - HTML/CSS/JS frontend
"""
from __future__ import annotations

import base64
import datetime as dt
from datetime import datetime, timezone, timedelta
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from copy import deepcopy
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import edge_tts
import pyperclip

from config import (
    ARABIC_TTS_VOICE,
    ENGLISH_TTS_VOICE,
    MODEL_ROLE_FAST_TOOLS,
    PHONE_BIND,
    PHONE_MODEL,
    PHONE_TOKEN,
    get_api_keys as get_config_api_keys,
)


class AutoFlush:
    def __init__(self, f):
        self.f = f

    def write(self, s):
        self.f.write(s)
        self.f.flush()

    def flush(self):
        self.f.flush()


# Automatic logging redirection when launched via pythonw.exe or in background
if sys.executable.lower().endswith("pythonw.exe") or os.getenv("JARVIS_BG", "") == "1":
    _log_dir = Path(os.environ.get("JARVIS_WORK_DIR") or Path(__file__).resolve().parent / "work").expanduser().resolve()
    _log_dir.mkdir(exist_ok=True)
    _log_file = open(_log_dir / "jarvis-phone.log", "a", encoding="utf-8")
    sys.stdout = AutoFlush(_log_file)
    sys.stderr = AutoFlush(_log_file)

from dotenv import load_dotenv
from google import genai
from google.genai import types
from cryptography.fernet import Fernet, InvalidToken
from notifier import notify
from agent_core import TaskLedger
from tools import (
    APPLICATIONS, TOOL_DECLARATIONS, execute_tool, get_system_status,
    get_jarvis_diagnostics, close_application, launch_application, take_screenshot, list_files,
    _resolve_approved_path, register_user_transcript, RESEARCH_REPORTS_DIR,
)

# ── Dashboard sub-modules ─────────────────────────────────────────────────────
from dashboard.settings import (
    _load_settings, _save_settings, DEFAULT_PROFILE, DEFAULT_TOOL_STATE,
    PROFILE_PRESETS, PROFILE_NAMES, PERMISSION_MODES, SETTINGS_FILE,
)
from dashboard.devices import (
    _device_registry, _save_device_registry, _token_hash, PHONE_SYSTEM_INSTRUCTION,
    DEVICE_REGISTRY,
)
from dashboard.gemini_pool import ClientPool, RequestLimiter, get_api_keys
from dashboard.tts import generate_neural_tts
from dashboard.ai_handler import (
    run_phone_turn, _detect_discord_voice_request,
    _detect_discord_live_voice_request, _phone_progress,
    init_handler as _init_ai_handler,
)
from dashboard.routes import make_handler, set_runtime_state

ROOT = Path(__file__).resolve().parent
WORK = Path(os.environ.get("JARVIS_WORK_DIR") or ROOT / "work").expanduser().resolve()
MIC_MUTE_FILE = WORK / "microphone-muted.flag"

_stream_lock = threading.Lock()
_stream_stop = threading.Event()
_stream_thread: threading.Thread | None = None
_stream_frame: bytes = b""
_stream_started_at = 0.0
_stream_fps = 60
_stream_quality = 72
_stream_width = 1920
_stream_encoder = "cpu-jpeg"
_stream_hls_dir = WORK / "jarvis-stream"
_stream_ffmpeg: subprocess.Popen[bytes] | None = None

_phone_stream_lock = threading.Lock()
_phone_stream_frame: bytes = b""
_phone_stream_started_at = 0.0

_JARVIS_SETTINGS: dict = _load_settings()

# ── Screen-stream & GPU helpers (kept here, close to server lifecycle) ────────
def _self_tests(pool: Any = None) -> dict[str, Any]:

    checks: dict[str, dict[str, Any]] = {}

    checks["api_key"] = {"ok": bool(get_api_keys()), "detail": "configured" if get_api_keys() else "missing"}

    checks["phone_token"] = {"ok": bool(PHONE_TOKEN), "detail": "configured" if PHONE_TOKEN else "missing"}

    checks["gemini_pool"] = {"ok": bool(pool and pool.clients), "detail": f"{len(pool.clients) if pool else 0} client(s) loaded"}

    try:

        roots = list_files("")

        checks["file_access"] = {"ok": isinstance(roots, (list, dict)), "detail": "approved roots reachable"}

    except Exception as exc:

        checks["file_access"] = {"ok": False, "detail": type(exc).__name__}

    checks["gpu_stream"] = {"ok": _ffmpeg_nvenc_available(), "detail": "NVENC available" if _ffmpeg_nvenc_available() else "CPU fallback"}

    checks["encrypted_settings"] = {"ok": SETTINGS_FILE.is_file(), "detail": "encrypted settings present" if SETTINGS_FILE.is_file() else "created on first save"}

    return {"ok": all(item["ok"] for item in checks.values()), "checks": checks, "timestamp": int(time.time())}



def _tool_enabled(name: str) -> bool:

    state = _JARVIS_SETTINGS.get("tools", DEFAULT_TOOL_STATE)

    if name in {"web_search", "deep_research", "search_web"}:

        return bool(state.get("web_search", True))

    if "file" in name or "document" in name:

        return bool(state.get("file_analysis", True))

    if name in {"open_url", "close_application", "launch_application", "run_shell_command", "desktop_control"}:

        return bool(state.get("desktop_control", True))

    if "voice" in name or "tts" in name:

        return bool(state.get("voice", True))

    return True



def _ffmpeg_nvenc_available() -> bool:

    """Return true only when FFmpeg and the NVIDIA H.264 encoder are usable."""

    executable = os.getenv("JARVIS_FFMPEG", "") or shutil.which("ffmpeg")

    if not executable:

        return False

    try:

        result = subprocess.run([executable, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

        return "h264_nvenc" in (result.stdout or "")

    except (OSError, subprocess.SubprocessError):

        return False



def _start_gpu_hls() -> bool:

    """Start a low-latency FHD/60 HLS stream backed by NVENC."""

    global _stream_ffmpeg, _stream_encoder

    executable = os.getenv("JARVIS_FFMPEG", "") or shutil.which("ffmpeg")

    if not executable or not _ffmpeg_nvenc_available():

        return False

    _stream_hls_dir.mkdir(parents=True, exist_ok=True)

    for item in _stream_hls_dir.glob("*"):

        try:

            item.unlink()

        except OSError:

            pass

    playlist = _stream_hls_dir / "index.m3u8"

    command = [

        executable, "-hide_banner", "-loglevel", "error", "-f", "gdigrab", "-framerate", "60",

        "-draw_mouse", "1", "-i", "desktop", "-vf",

        "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2",

        "-c:v", "h264_nvenc", "-preset", "p5", "-tune", "ll", "-rc", "cbr",

        "-b:v", "8M", "-maxrate", "12M", "-bufsize", "16M", "-r", "60", "-g", "60",

        "-keyint_min", "60", "-sc_threshold", "0", "-f", "hls", "-hls_time", "1",

        "-hls_list_size", "6", "-hls_flags", "delete_segments+append_list+independent_segments+omit_endlist",

        "-hls_segment_filename", str(_stream_hls_dir / "seg_%05d.ts"), str(playlist),

    ]

    try:

        _stream_ffmpeg = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    except OSError:

        _stream_ffmpeg = None

        return False

    _stream_encoder = "h264_nvenc"

    return True



def _stop_gpu_hls() -> None:

    global _stream_ffmpeg, _stream_encoder

    process = _stream_ffmpeg

    _stream_ffmpeg = None

    if process and process.poll() is None:

        process.terminate()

        try:

            process.wait(timeout=2)

        except subprocess.TimeoutExpired:

            process.kill()

    _stream_encoder = "cpu-jpeg"



def _stream_worker() -> None:

    global _stream_frame

    try:

        import io

        import mss

        from PIL import Image

    except Exception:

        return

    with mss.mss() as capture:

        monitor = capture.monitors[0]

        while not _stream_stop.wait(1 / max(1, _stream_fps)):

            try:

                shot = capture.grab(monitor)

                image = Image.frombytes("RGB", shot.size, shot.rgb)

                buffer = io.BytesIO()

                image.thumbnail((_stream_width, int(_stream_width * 9 / 16)))

                image.convert("RGB").save(buffer, format="JPEG", quality=_stream_quality, optimize=True)

                with _stream_lock:

                    _stream_frame = buffer.getvalue()

            except Exception:

                continue



def _start_stream() -> None:

    global _stream_thread, _stream_started_at

    with _stream_lock:

        if _stream_thread and _stream_thread.is_alive():

            return

        _stream_stop.clear()

        _stream_started_at = time.time()

        if not _start_gpu_hls():

            _stream_thread = threading.Thread(target=_stream_worker, name="jarvis-screen-stream", daemon=True)

            _stream_thread.start()



def _stop_stream() -> None:

    global _stream_frame

    _stream_stop.set()

    _stop_gpu_hls()

    with _stream_lock:

        _stream_frame = b""



def _device_registry() -> list[dict[str, Any]]:

    try:

        raw = json.loads(DEVICE_REGISTRY.read_text(encoding="utf-8")) if DEVICE_REGISTRY.is_file() else []

        return raw if isinstance(raw, list) else []

    except (OSError, json.JSONDecodeError):

        return []



def _save_device_registry(items: list[dict[str, Any]]) -> None:

    DEVICE_REGISTRY.parent.mkdir(parents=True, exist_ok=True)

    DEVICE_REGISTRY.write_text(json.dumps(items, indent=2), encoding="utf-8")




PHONE_ALLOWED_TOOL_NAMES = {

    "delegate_task",

    "get_current_time", "get_system_specs", "get_system_status",

    "search_web", "get_weather", "check_product_price",

    "send_whatsapp_message", "save_contact", "list_contacts",

    "check_whatsapp_notifications", "read_whatsapp_chat", "open_whatsapp_chat",

    "play_whatsapp_voice_note", "transcribe_whatsapp_voice_note",

    "stop_whatsapp_voice_note", "delete_whatsapp_voice_note",

    "send_whatsapp_voice_note", "manage_whatsapp_vip",

    "send_discord_message", "speak_discord_voice_channel", "start_discord_live_voice", "stop_discord_live_voice", "check_discord_messages", "get_discord_status", "list_discord_channels", "get_discord_server_overview", "list_discord_voice_channels", "search_discord_messages",
    "run_background_command", "get_background_command_status", "get_clipboard_text", "set_clipboard_text", "get_selected_text", "send_phone_chat_message", "send_phone_chat_attachment",

    "search_riot_friends", "send_phone_notification", "set_phone_timer",

    "call_user", "schedule_phone_call",

    "open_phone_app", "set_android_alarm", "control_phone",

    "get_phone_status", "connect_phone", "pair_phone", "take_phone_screenshot",

    "setup_phone_usb_wireless", "phone_read_screen", "translate_phone_screen", "phone_tap", "phone_type", "phone_scroll",

    "discord_control", "steam_control", "browser_control", "browser_profiles_tool", "idm_download", "universal_input",

    "media_control", "mute_system_volume", "adjust_system_volume",

    "get_active_window", "take_screenshot", "analyze_screen", "inspect_screen_selection_or_cursor", "find_open_desktop_windows", "activate_open_desktop_window", "inspect_desktop_controls", "activate_desktop_control", "list_available_apps",
    "scan_social_inboxes", "draft_social_post", "schedule_daily_social_scan",

    "search_installed_apps", "refresh_shortcut_index", "close_application", "launch_application",

    "launch_discovered_app", "search_steam_games", "launch_steam_game",

    "open_url", "list_files", "search_files", "read_text_file", "read_pdf_document",

    "open_file", "prepare_attachment", "manage_file", "check_phone_inbox",

    "deep_reasoning",

    # AI Studio & Creator tools
    "generate_video_script", "list_saved_scripts",

    # Discord Admin & Voice Reminders
    "schedule_voice_reminder", "list_voice_reminders", "cancel_voice_reminder",
    "local_timer_reminder",
    "acknowledge_reminder", "save_commitment", "update_commitment", "get_companion_briefing",
    "get_whatsapp_group_digest", "manage_whatsapp_watched_groups", "inspect_whatsapp_study_image",
    "create_discord_channel", "edit_discord_channel", "create_discord_thread", "manage_discord_message", "create_discord_poll",
    "create_discord_category", "configure_discord_server", "delete_discord_channel", "delete_discord_message", "create_discord_role", "assign_discord_role",

    # Workspace & University Portal
    "link_university_workspace", "inspect_project_structure", "read_project_file", "search_project_code",
}



PHONE_TOOL_DECLARATIONS = deepcopy(TOOL_DECLARATIONS)

PHONE_TOOL_DECLARATIONS[0]["function_declarations"] = [

    declaration for declaration in PHONE_TOOL_DECLARATIONS[0]["function_declarations"]

    if declaration["name"] in PHONE_ALLOWED_TOOL_NAMES

]

PHONE_TOOLS = [*PHONE_TOOL_DECLARATIONS]

TASK_LEDGER = TaskLedger()

TASK_LEDGER.recover_interrupted()



def dashboard_html() -> str:
    """Compatibility shim — load from dashboard/templates/index.html."""
    from dashboard.routes import _get_dashboard_html
    return _get_dashboard_html()

class JarvisHTTPServer(ThreadingHTTPServer):

    """Dashboard server that treats normal client disconnects as non-errors."""



    def handle_error(self, request: object, client_address: object) -> None:

        # Mobile browsers, WebSockets, and Tailscale can close a keep-alive

        # socket while the handler is reading it. Windows reports that as

        # WinError 10053/10054; it is not a Jarvis failure and should not

        # produce a frightening traceback in the console.

        exc_type, exc_value, _ = sys.exc_info()

        if isinstance(exc_value, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):

            return

        super().handle_error(request, client_address)






def main() -> None:

    load_dotenv(ROOT / ".env")

    api_keys = get_api_keys()

    token = PHONE_TOKEN

    if not api_keys or not token:

        raise RuntimeError("GEMINI_API_KEY and JARVIS_PHONE_TOKEN must be set in .env.")

    import conversation_history
    conversation_history.start_stale_turn_reaper()

    maximum = max(1, int(os.getenv("JARVIS_PHONE_MAX_REQUESTS_PER_MINUTE", "15")))

    model = PHONE_MODEL

    bind_host = PHONE_BIND

    client_pool = ClientPool(api_keys)

    print(f"[phone] Loaded {len(api_keys)} Gemini API key(s) into pool.")

    # Inject shared mutable state into dashboard.routes for make_handler
    set_runtime_state(
        jarvis_settings=_JARVIS_SETTINGS,
        allowed_tool_names=PHONE_ALLOWED_TOOL_NAMES,
        task_ledger=TASK_LEDGER,
        start_stream=_start_stream,
        stop_stream=_stop_stream,
        self_tests=_self_tests,
        ffmpeg_nvenc_available=_ffmpeg_nvenc_available,
        tools=PHONE_TOOLS,
        jarvis_settings_ref=[_JARVIS_SETTINGS],
    )

    # Inject runtime state into ai_handler (TASK_LEDGER, PHONE_TOOLS, etc.)
    _init_ai_handler(
        task_ledger=TASK_LEDGER,
        phone_tools=PHONE_TOOLS,
        allowed_tool_names=PHONE_ALLOWED_TOOL_NAMES,
        model_fast=MODEL_ROLE_FAST_TOOLS,
        tool_enabled_fn=_tool_enabled,
    )

    try:
        import discord_service
        discord_service.start_discord_service()
        print("[phone] Started Discord bot background service for live voice/text.")

        # Background worker for processing queued voice requests from companion app
        def _bg_voice_queue():
            import time
            while True:
                try:
                    status = discord_service.get_discord_status()
                    if status.get("connected"):
                        live_req = discord_service.claim_live_request()
                        if live_req:
                            rid = str(live_req.get("id", ""))
                            if live_req.get("action") == "start":
                                res = discord_service.start_live_voice_channel(
                                    str(live_req.get("channel", "")),
                                    str(live_req.get("voice", "en-GB-RyanNeural")),
                                )
                            else:
                                res = discord_service.stop_live_voice_channel(str(live_req.get("channel", "")))
                            discord_service.complete_live_request(rid, res)
                            time.sleep(0.2)
                            continue

                        v_req = discord_service.claim_voice_request()
                        if v_req:
                            rid = str(v_req.get("id", ""))
                            res = discord_service.speak_in_voice_channel(
                                str(v_req.get("channel", "")),
                                str(v_req.get("message", "")),
                                str(v_req.get("voice", "en-GB-RyanNeural")),
                            )
                            discord_service.complete_voice_request(rid, res)
                            time.sleep(0.2)
                            continue
                except Exception as exc:
                    print(f"[phone-discord-queue] error: {exc}")
                time.sleep(0.5)

        t_voice_queue = threading.Thread(target=_bg_voice_queue, name="phone-discord-voice-queue", daemon=True)
        t_voice_queue.start()
        print("[phone] Started background Discord voice queue processor.")
    except Exception as exc:
        print(f"[phone] Discord service startup warning: {exc}")

    try:
        from modules.desktop import chrome_bridge
        chrome_bridge.start_chrome_bridge()
    except Exception as exc:
        print(f"[phone] Chrome bridge startup warning: {exc}")

    try:

        server = JarvisHTTPServer((bind_host, 8765), make_handler(token, client_pool, model, RequestLimiter(maximum)))

        print(f"[phone] Dashboard listening privately on {bind_host}:8765")

    except OSError:

        bind_host = "127.0.0.1"

        server = JarvisHTTPServer((bind_host, 8765), make_handler(token, client_pool, model, RequestLimiter(maximum)))

        print(f"[phone] Fallback listening on {bind_host}:8765")

    try:
        server.serve_forever()
    except Exception as exc:
        print(f"[phone] Server error: {exc}")
        import traceback
        traceback.print_exc()





if __name__ == "__main__":

    main()

