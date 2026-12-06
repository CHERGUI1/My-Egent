"""Windows Credential Manager-backed secrets with environment fallback."""
from __future__ import annotations

import os
import re
from typing import Optional

try:
    import keyring
except Exception:  # pragma: no cover
    keyring = None

SERVICE = "Jarvis"


def get(name: str) -> Optional[str]:
    if keyring is not None:
        try:
            value = keyring.get_password(SERVICE, name)
            if value:
                return value.strip()
        except Exception:
            pass
    value = os.getenv(name, "")
    return value.strip() or None


def set_secret(name: str, value: str) -> bool:
    if keyring is None or not value.strip():
        return False
    try:
        keyring.set_password(SERVICE, name, value.strip())
        return True
    except Exception:
        return False


def is_writable() -> bool:
    """Return whether an OS-backed Credential Manager backend is available."""
    if keyring is None:
        return False
    try:
        return keyring.get_keyring().priority > 0
    except Exception:
        return False


def migrate_from_environment() -> dict[str, bool]:
    """Copy supported secrets to Credential Manager without printing them."""
    result: dict[str, bool] = {}
    for name in ("GEMINI_API_KEYS", "GEMINI_API_KEY", "OPENROUTER_API_KEYS", "OPENROUTER_API_KEY", "NOTION_TOKEN", "JARVIS_PHONE_TOKEN"):
        raw = os.getenv(name, "").strip()
        if raw:
            result[name] = set_secret(name, raw)
    return result
