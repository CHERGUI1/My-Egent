"""Central configuration for model roles and local Jarvis settings.

Environment variables override the safe defaults below. Secrets are read from
Windows Credential Manager first, then from the project's .env/environment.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=False)


def get_setting(name: str, default: str = "") -> str:
    """Read a trimmed setting, treating empty values as unset."""
    return os.getenv(name, "").strip() or default


def get_secret(name: str) -> str:
    """Read a secret from the OS credential store, with environment fallback."""
    try:
        from secret_store import get as read_secret

        return read_secret(name) or ""
    except Exception:
        return get_setting(name)


def get_api_keys() -> list[str]:
    """Return unique, supported Gemini keys without exposing their values."""
    raw = get_secret("GEMINI_API_KEYS")
    if raw == "__EMPTY_POOL__":
        return []
    raw = raw or get_secret("GEMINI_API_KEY")
    if raw == "__EMPTY_POOL__":
        return []
    candidates = [
        key.strip()
        for key in re.split(r"[,;\n]+", raw)
        if key.strip() and key.strip() != "replace_me"
    ]
    valid = [
        key for key in candidates
        if key.startswith(("AIza", "AQ.")) and len(key) >= 16 and not any(ch.isspace() for ch in key)
    ]
    return list(dict.fromkeys(valid))


def get_openrouter_api_keys() -> list[str]:
    """Return unique OpenRouter keys, keeping them separate from Gemini keys."""
    raw = get_secret("OPENROUTER_API_KEYS")
    if raw == "__EMPTY_POOL__":
        return []
    raw = raw or get_secret("OPENROUTER_API_KEY")
    if raw == "__EMPTY_POOL__":
        return []
    candidates = [key.strip() for key in re.split(r"[,;\n]+", raw) if key.strip()]
    return list(dict.fromkeys(
        key for key in candidates
        if key.startswith("sk-or-") and len(key) >= 16 and not any(ch.isspace() for ch in key)
    ))


def get_groq_api_keys() -> list[str]:
    """Return unique Groq keys, keeping them separate from other providers."""
    raw = get_secret("GROQ_API_KEYS")
    if raw == "__EMPTY_POOL__":
        return []
    raw = raw or get_secret("GROQ_API_KEY")
    if raw == "__EMPTY_POOL__":
        return []
    candidates = [key.strip() for key in re.split(r"[,;\n]+", raw) if key.strip()]
    return list(dict.fromkeys(
        key for key in candidates
        if key.startswith("gsk_") and len(key) >= 16 and not any(ch.isspace() for ch in key)
    ))


def get_telegram_bot_token() -> str:
    """Return the configured Telegram Bot API token, or empty string if unset."""
    raw = get_secret("TELEGRAM_BOT_TOKEN").strip()
    if not raw or raw == "your_telegram_bot_token_here":
        return ""
    return raw


def get_telegram_learn_bot_token() -> str:
    """Return the optional dedicated Learning Telegram Bot token, or empty string if unset."""
    raw = get_secret("TELEGRAM_LEARN_BOT_TOKEN").strip()
    if not raw or raw == "your_learning_bot_token_here":
        return ""
    return raw


def get_telegram_allowed_chat_ids() -> tuple[str, ...]:
    """Return authorized Telegram chat IDs allowed to command JARVIS."""
    raw = get_setting("TELEGRAM_ALLOWED_CHAT_ID", "") or get_setting("TELEGRAM_ALLOWED_CHAT_IDS", "")
    ids = [part.strip() for part in re.split(r"[,;\s]+", raw) if part.strip() and part.strip().lstrip("-").isdigit()]
    return tuple(dict.fromkeys(ids))


def get_telegram_file_pin() -> str:
    """Return the secret PIN required to approve remote Telegram file sends, or '' if unset."""
    raw = get_secret("JARVIS_FILE_SEND_PIN").strip()
    if not raw or raw == "your_pin_here":
        return ""
    if any(ch.isspace() for ch in raw) or len(raw) < 4 or len(raw) > 32:
        return ""
    return raw


def get_email_watcher_config() -> dict[str, object]:
    """Return read-only IMAP email security watcher configuration."""
    address = get_setting("JARVIS_EMAIL_ADDRESS", "").strip()
    app_password = get_secret("JARVIS_EMAIL_APP_PASSWORD").strip() if address else ""
    if app_password in {"your_app_password_here", "your_email_app_password_here"}:
        app_password = ""
    imap_host = get_setting("JARVIS_EMAIL_IMAP_HOST", "").strip()
    try:
        imap_port = int(get_setting("JARVIS_EMAIL_IMAP_PORT", "993") or "993")
    except ValueError:
        imap_port = 993
    try:
        poll_seconds = int(get_setting("JARVIS_EMAIL_POLL_SECONDS", "180") or "180")
    except ValueError:
        poll_seconds = 180
    return {
        "address": address,
        "app_password": app_password,
        "imap_host": imap_host,
        "imap_port": max(1, min(imap_port, 65535)),
        "poll_seconds": max(0, min(poll_seconds, 3600)),
    }


def get_tv_ip() -> str:
    """Return the configured local Smart TV IP address (e.g. 192.168.11.103), or empty string."""
    raw = get_setting("JARVIS_TV_IP", "").strip()
    if not raw or raw.lower() in {"your_tv_ip", "your_tv_ip_here", "none", "auto"}:
        return ""
    return raw


def get_tv_adb_port() -> int:
    """Return the configured Smart TV ADB TCP port (default 5555)."""
    try:
        port = int(get_setting("JARVIS_TV_ADB_PORT", "5555") or "5555")
    except ValueError:
        port = 5555
    return max(1, min(port, 65535))


def _model_list(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))


# Models are assigned by capability. Live audio and text generation use
# different APIs, so keep their roles separate even when their IDs are set
# from one place.
MODEL_ROLE_LIVE_VOICE = get_setting("JARVIS_MODEL", "gemini-3.1-flash-live-preview")
MODEL_ROLE_LIVE_VOICE_FALLBACKS = _model_list(
    get_setting(
        "JARVIS_LIVE_MODEL_FALLBACKS",
        "gemini-2.5-flash-native-audio-preview-12-2025,gemini-3.8-live",
    )
)
MODEL_ROLE_FAST_TOOLS = get_setting("JARVIS_FAST_MODEL", "gemini-3.5-flash-lite")
MODEL_ROLE_FAST_TOOLS_FALLBACKS = _model_list(
    get_setting(
        "JARVIS_FAST_MODEL_FALLBACKS",
        "gemini-3-flash-preview,gemini-3.1-flash-lite,gemini-3.8-flash",
    )
)
MODEL_ROLE_VISION = get_setting("JARVIS_VISION_MODEL", "gemini-3.5-flash-lite")
MODEL_ROLE_PRO = get_setting("JARVIS_PRO_MODEL", "gemini-3-flash-preview")
MODEL_ROLE_TASK = get_setting("JARVIS_TASK_MODEL", MODEL_ROLE_PRO)
MODEL_ROLE_TASK_FALLBACKS = _model_list(
    get_setting(
        "JARVIS_TASK_MODEL_FALLBACKS",
        "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-3.8-flash",
    )
)
TASK_PROVIDER_ORDER = _model_list(get_setting("JARVIS_TASK_PROVIDER_ORDER", "auto"))
OPENROUTER_TASK_MODELS = _model_list(get_setting("OPENROUTER_TASK_MODELS", ""))
GROQ_TASK_MODELS = _model_list(get_setting("GROQ_TASK_MODELS", ""))

PHONE_MODEL = get_setting("JARVIS_PHONE_MODEL", MODEL_ROLE_FAST_TOOLS)
PHONE_TOKEN = get_secret("JARVIS_PHONE_TOKEN") or "jarvis_local_token_8765"
ENGLISH_TTS_VOICE = get_setting("JARVIS_ENGLISH_TTS_VOICE", "en-GB-RyanNeural")
ARABIC_TTS_VOICE = get_setting("JARVIS_ARABIC_TTS_VOICE", "ar-MA-JamalNeural")
# Local-only is the least surprising default. Set an explicit LAN or Tailscale
# address in .env when phone access from another device is desired.
PHONE_BIND = get_setting("JARVIS_PHONE_BIND", "127.0.0.1")
BROWSER_PATH = get_setting("JARVIS_BROWSER")
FILE_ROOTS = tuple(
    Path(path.strip())
    for path in get_setting("JARVIS_FILE_ROOTS").split(";")
    if path.strip()
)
