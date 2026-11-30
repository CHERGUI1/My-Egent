"""Instagram Manager for Jarvis.
Provides private Instagram integration via instagrapi:
1. Session persistence in work/instagram_session.json.
2. Direct message checking and notifications.
3. Chat reading and history.
4. Sending direct messages to Instagram users.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from instagrapi import Client
from instagrapi.exceptions import (
    ChallengeRequired,
    BadPassword,
    LoginRequired,
    TwoFactorRequired,
)

ROOT = Path(__file__).resolve().parent
WORK_DIR = ROOT / "work"
WORK_DIR.mkdir(exist_ok=True)
SESSION_FILE = WORK_DIR / "instagram_session.json"

_CLIENT: Client | None = None
_IS_LOGGED_IN = False
_LOGGED_USER: str = ""


def _get_client() -> Client:
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = Client()
        _CLIENT.delay_range = [1, 3]
    return _CLIENT


def get_instagram_status() -> dict[str, Any]:
    """Returns the authentication and connection status of Instagram."""
    global _IS_LOGGED_IN, _LOGGED_USER
    username = os.getenv("INSTAGRAM_USERNAME", "").strip()

    if not _IS_LOGGED_IN and SESSION_FILE.is_file():
        # Attempt silent restore from cached session
        try:
            cl = _get_client()
            cl.load_settings(SESSION_FILE)
            if cl.user_id:
                _IS_LOGGED_IN = True
                _LOGGED_USER = username or str(cl.user_id)
        except Exception:
            _IS_LOGGED_IN = False

    if _IS_LOGGED_IN:
        return {
            "ok": True,
            "logged_in": True,
            "username": _LOGGED_USER,
            "session_file": str(SESSION_FILE),
            "message": f"Instagram is logged in as @{_LOGGED_USER}.",
        }

    has_credentials = bool(username and os.getenv("INSTAGRAM_PASSWORD"))
    return {
        "ok": True,
        "logged_in": False,
        "has_credentials": has_credentials,
        "username": username or None,
        "message": (
            f"Instagram credentials found for @{username}, ready to login."
            if has_credentials
            else "Instagram credentials not configured. Set INSTAGRAM_USERNAME and INSTAGRAM_PASSWORD in .env or run instagram_login."
        ),
    }


def login_instagram(username: str = "", password: str = "", verification_code: str = "") -> dict[str, Any]:
    """Logs into Instagram and saves session for subsequent automatic re-use."""
    global _IS_LOGGED_IN, _LOGGED_USER
    user = username.strip() or os.getenv("INSTAGRAM_USERNAME", "").strip()
    pwd = password.strip() or os.getenv("INSTAGRAM_PASSWORD", "").strip()

    if not user or not pwd:
        return {
            "ok": False,
            "error": "Instagram username and password are required. Provide them or set in .env.",
        }

    cl = _get_client()

    # Try loading existing session first
    if SESSION_FILE.is_file():
        try:
            cl.load_settings(SESSION_FILE)
            cl.get_timeline_feed()
            _IS_LOGGED_IN = True
            _LOGGED_USER = user
            return {"ok": True, "message": f"Successfully restored existing Instagram session for @{user}."}
        except Exception:
            pass

    try:
        if verification_code:
            cl.login(user, pwd, verification_code=verification_code)
        else:
            cl.login(user, pwd)

        cl.dump_settings(SESSION_FILE)
        _IS_LOGGED_IN = True
        _LOGGED_USER = user
        return {"ok": True, "username": user, "message": f"Successfully authenticated with Instagram as @{user}."}
    except TwoFactorRequired:
        return {
            "ok": False,
            "two_factor_required": True,
            "error": "Two-factor authentication required. Please provide your 2FA verification code using instagram_login.",
        }
    except ChallengeRequired:
        return {
            "ok": False,
            "challenge_required": True,
            "error": "Instagram security challenge required. Please log into Instagram in your browser or approve the login challenge.",
        }
    except BadPassword:
        return {"ok": False, "error": "Invalid Instagram password."}
    except Exception as exc:
        return {"ok": False, "error": f"Instagram login failed: {exc}"}


def _ensure_authenticated() -> tuple[bool, str]:
    status = get_instagram_status()
    if status.get("logged_in"):
        return True, ""

    if status.get("has_credentials"):
        login_res = login_instagram()
        if login_res.get("ok"):
            return True, ""
        return False, login_res.get("error", "Instagram login failed.")

    return False, "Instagram is not authenticated. Please add INSTAGRAM_USERNAME and INSTAGRAM_PASSWORD to .env."


def get_instagram_notifications(limit: int = 10) -> dict[str, Any]:
    """Retrieves unread direct threads or recent Instagram messages."""
    ok, err = _ensure_authenticated()
    if not ok:
        return {"ok": False, "error": err}

    cl = _get_client()
    try:
        # Fetch unread threads first, or fall back to recent threads
        threads = cl.direct_threads(amount=limit)
        items = []
        for t in threads:
            users = [u.username for u in t.users if u.username != _LOGGED_USER]
            title = ", ".join(users) or t.thread_title or "Direct Chat"
            last_msg = ""
            if t.messages:
                last_msg = t.messages[0].text or "[Media/Attachment]"

            items.append({
                "thread_id": str(t.id),
                "title": title,
                "users": users,
                "last_message": last_msg,
                "unread": bool(t.read_state != 0),
            })

        if not items:
            return {
                "ok": True,
                "count": 0,
                "threads": [],
                "message": "No direct Instagram messages found at this time, sir.",
            }

        summary = [f"@{t['title']}: '{t['last_message']}'" for t in items[:5]]
        return {
            "ok": True,
            "count": len(items),
            "threads": items,
            "message": f"Found {len(items)} Instagram direct thread(s): " + "; ".join(summary),
        }
    except LoginRequired:
        return {"ok": False, "error": "Instagram session expired. Please re-login."}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to fetch Instagram messages: {exc}"}


def read_instagram_chat(username: str, max_messages: int = 15) -> dict[str, Any]:
    """Reads recent messages from a direct conversation with a specific Instagram user."""
    ok, err = _ensure_authenticated()
    if not ok:
        return {"ok": False, "error": err}

    target_user = username.strip().replace("@", "")
    cl = _get_client()

    try:
        user_id = cl.user_id_from_username(target_user)
        # Find thread with this user
        threads = cl.direct_threads(amount=20)
        target_thread = None
        for t in threads:
            if any(str(u.pk) == str(user_id) or u.username.lower() == target_user.lower() for u in t.users):
                target_thread = t
                break

        if not target_thread:
            return {
                "ok": True,
                "username": target_user,
                "count": 0,
                "messages": [],
                "message": f"No active chat history found with @{target_user}, sir.",
            }

        thread_messages = cl.direct_messages(target_thread.id, amount=max_messages)
        formatted = []
        for m in reversed(thread_messages):
            sender = "You" if str(m.user_id) == str(cl.user_id) else target_user
            text = m.text or "[Media/Attachment]"
            formatted.append({"sender": sender, "text": text, "timestamp": str(m.timestamp)})

        summary_lines = [f"- {m['sender']}: {m['text']}" for m in formatted]
        return {
            "ok": True,
            "username": target_user,
            "count": len(formatted),
            "messages": formatted,
            "summary": f"Recent Instagram messages with @{target_user}:\n" + "\n".join(summary_lines),
            "message": f"Read {len(formatted)} message(s) from @{target_user}'s Instagram chat.",
        }
    except Exception as exc:
        return {"ok": False, "error": f"Failed to read Instagram chat for @{target_user}: {exc}"}


def send_instagram_dm(username: str, message: str) -> dict[str, Any]:
    """Sends a direct message to an Instagram user."""
    ok, err = _ensure_authenticated()
    if not ok:
        return {"ok": False, "error": err}

    target_user = username.strip().replace("@", "")
    msg_text = message.strip()
    if not target_user or not msg_text:
        return {"ok": False, "error": "Both username and message text are required."}

    cl = _get_client()
    try:
        user_id = cl.user_id_from_username(target_user)
        sent = cl.direct_send(msg_text, user_ids=[int(user_id)])
        return {
            "ok": True,
            "recipient": target_user,
            "user_id": str(user_id),
            "message": f"Sent Instagram direct message to @{target_user}: '{msg_text}'",
        }
    except Exception as exc:
        return {"ok": False, "error": f"Failed to send Instagram DM to @{target_user}: {exc}"}
