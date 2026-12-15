"""Windows Credential Manager-backed secrets with environment fallback."""
from __future__ import annotations

import os
import re
import importlib
from typing import Optional

try:
    import keyring
except Exception:  # pragma: no cover
    keyring = None

SERVICE = "Jarvis"


def _get_keyring():
    """Load keyring on demand so a running process can see a later install."""
    global keyring
    if keyring is None:
        try:
            keyring = importlib.import_module("keyring")
        except Exception:
            return None
    return keyring


def get(name: str) -> Optional[str]:
    backend = _get_keyring()
    if backend is not None:
        try:
            value = backend.get_password(SERVICE, name)
            if value:
                return value.strip()
        except Exception:
            pass
    value = os.getenv(name, "")
    return value.strip() or None


def set_secret(name: str, value: str) -> bool:
    backend = _get_keyring()
    if backend is None or not value.strip():
        return False
    try:
        backend.set_password(SERVICE, name, value.strip())
        return True
    except Exception:
        return False


def is_writable() -> bool:
    """Return whether an OS-backed Credential Manager backend is available."""
    backend = _get_keyring()
    if backend is None:
        return False
    try:
        return backend.get_keyring().priority > 0
    except Exception:
        return False


def migrate_from_environment() -> dict[str, bool]:
    """Copy supported secrets to Credential Manager without printing them."""
    result: dict[str, bool] = {}
    for name in ("GEMINI_API_KEYS", "GEMINI_API_KEY", "OPENROUTER_API_KEYS", "OPENROUTER_API_KEY", "GROQ_API_KEYS", "GROQ_API_KEY", "NOTION_TOKEN", "JARVIS_PHONE_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_LEARN_BOT_TOKEN", "JARVIS_FILE_SEND_PIN", "JARVIS_EMAIL_APP_PASSWORD"):
        raw = os.getenv(name, "").strip()
        if raw:
            result[name] = set_secret(name, raw)
    return result
