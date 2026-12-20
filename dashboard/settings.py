"""Encrypted settings persistence for the phone dashboard."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from config import PHONE_TOKEN

ROOT = Path(__file__).resolve().parent.parent
SETTINGS_FILE = Path(os.environ.get("JARVIS_WORK_DIR") or ROOT / "work").expanduser().resolve() / "jarvis-settings.bin"

DEFAULT_PROFILE = "Normal"
PROFILE_NAMES = {"Gaming", "Coding", "Research", "Quiet", "Normal"}
PERMISSION_MODES = {"read_only", "normal", "advanced"}
INPUT_MODES = {"voice", "ptt", "both"}
BROWSER_CHANNELS = {"msedge", "chrome", "chromium"}
PROVIDER_ORDERS = {"gemini,groq", "groq,gemini", "auto"}
HUD_ACCENTS = {"violet", "cyan", "emerald", "amber", "crimson"}
HUD_DENSITIES = {"comfortable", "compact"}
AVAILABLE_PTT_KEYS = [
    "capslock", "f8", "f9", "f10", "mouse4", "mouse5",
    "rctrl", "lctrl", "ctrl", "ralt", "lalt", "alt", "space", "scrolllock",
]

DEFAULT_TOOL_STATE = {
    "web_search": True, "file_analysis": True, "github": True,
    "notion": True, "desktop_control": True, "voice": True,
    "discord": True, "whatsapp": True, "instagram": True, "valorant_copilot": True,
}

PROFILE_PRESETS = {
    "Gaming": {
        "permission_mode": "advanced",
        "tools": {
            "valorant_copilot": True, "discord": True, "desktop_control": True,
            "voice": True, "web_search": False, "file_analysis": False,
            "github": False, "notion": False, "whatsapp": False, "instagram": False,
        },
    },
    "Coding": {
        "permission_mode": "advanced",
        "tools": {
            "github": True, "file_analysis": True, "desktop_control": True,
            "web_search": True, "notion": True, "voice": False, "discord": False,
            "whatsapp": False, "instagram": False, "valorant_copilot": False,
        },
    },
    "Research": {
        "permission_mode": "normal",
        "tools": {
            "web_search": True, "notion": True, "file_analysis": True, "voice": True,
            "github": False, "desktop_control": False, "discord": False,
            "whatsapp": False, "instagram": False, "valorant_copilot": False,
        },
    },
    "Quiet": {
        "permission_mode": "read_only",
        "tools": {
            "web_search": True, "file_analysis": True, "notion": True, "github": True,
            "voice": False, "desktop_control": False, "discord": False,
            "whatsapp": False, "instagram": False, "valorant_copilot": False,
        },
    },
    "Normal": {
        "permission_mode": "normal",
        "tools": {
            "web_search": True, "file_analysis": True, "github": True, "notion": True,
            "desktop_control": True, "voice": True, "discord": True,
            "whatsapp": True, "instagram": True, "valorant_copilot": True,
        },
    },
}


def _settings_cipher() -> Fernet:
    """Derive a local encryption key without writing API keys to disk."""
    seed = (PHONE_TOKEN + "|" + str(ROOT) + "|jarvis-settings-v1").encode()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(seed).digest()))


def _customization_defaults() -> dict[str, Any]:
    def _safe_int(env_key: str, default: int) -> int:
        try:
            return int(float(os.getenv(env_key, str(default))))
        except ValueError:
            return default

    def _safe_float(env_key: str, default: float) -> float:
        try:
            return float(os.getenv(env_key, str(default)))
        except ValueError:
            return default

    def _safe_bool(env_key: str, default: bool) -> bool:
        raw = os.getenv(env_key)
        if raw is None:
            return default
        return raw.strip().lower() not in {"0", "false", "no", "off"}

    return {
        "screenshot_monitor": os.getenv("JARVIS_SCREENSHOT_MONITOR", "active_monitor").strip().lower() or "active_monitor",
        "task_provider_order": os.getenv("JARVIS_TASK_PROVIDER_ORDER", "gemini,groq").strip().lower() or "gemini,groq",
        "browser_channel": os.getenv("JARVIS_BROWSER_CHANNEL", "msedge").strip().lower() or "msedge",
        "speech_rms_threshold": _safe_int("JARVIS_SPEECH_RMS_THRESHOLD", 450),
        "input_gain": _safe_float("JARVIS_INPUT_GAIN", 4.0),
        "voice_volume": max(0, min(150, _safe_int("JARVIS_OUTPUT_VOLUME", 100))),
        "live_keepalive_seconds": _safe_int("JARVIS_LIVE_KEEPALIVE_SECONDS", 45),
        "digest_enabled": _safe_bool("JARVIS_DIGEST", True),
        "confirm_discord_send": _safe_bool("JARVIS_CONFIRM_DISCORD_SEND", False),
        "learn_autopilot": _safe_bool("JARVIS_LEARN_AUTOPILOT", True),
        "learn_morning_hour": _safe_int("JARVIS_LEARN_MORNING_HOUR", 10),
        "learn_evening_hour": _safe_int("JARVIS_LEARN_EVENING_HOUR", 20),
        "learn_snooze_hours": _safe_float("JARVIS_LEARN_SNOOZE_HOURS", 4.0),
        "hud_accent": "violet",
        "hud_density": "comfortable",
    }


def _load_settings() -> dict[str, Any]:
    defaults = _customization_defaults()
    try:
        raw = SETTINGS_FILE.read_bytes()
        value = json.loads(_settings_cipher().decrypt(raw).decode("utf-8"))
        if isinstance(value, dict):
            value.setdefault("profile", DEFAULT_PROFILE)
            value.setdefault("tools", dict(DEFAULT_TOOL_STATE))
            value.setdefault("permission_mode", "normal")
            value.setdefault("input_mode", os.getenv("JARVIS_INPUT_MODE", "both"))
            value.setdefault("ptt_key", os.getenv("JARVIS_PTT_KEY", "capslock"))
            value.setdefault("proactive_mode", "balanced")
            for k, v in defaults.items():
                value.setdefault(k, v)
            return value
    except (OSError, ValueError, InvalidToken, json.JSONDecodeError):
        pass
    base = {
        "profile": DEFAULT_PROFILE,
        "tools": dict(DEFAULT_TOOL_STATE),
        "permission_mode": "normal",
        "input_mode": os.getenv("JARVIS_INPUT_MODE", "both"),
        "ptt_key": os.getenv("JARVIS_PTT_KEY", "capslock"),
        "proactive_mode": "balanced",
        "updated_at": int(time.time()),
    }
    base.update(defaults)
    return base


def _save_settings(value: dict[str, Any]) -> None:
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    value["updated_at"] = int(time.time())
    SETTINGS_FILE.write_bytes(_settings_cipher().encrypt(json.dumps(value, sort_keys=True).encode("utf-8")))
