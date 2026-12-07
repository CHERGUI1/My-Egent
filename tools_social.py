"""Social media, messaging, phone integration, and companion tools for Jarvis."""

from __future__ import annotations

import datetime as dt
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import ssl
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import httpx
import psutil
import pyperclip
from google import genai
from google.genai import types as gtypes

from config import (
    MODEL_ROLE_FAST_TOOLS,
    MODEL_ROLE_VISION,
    PHONE_TOKEN,
    get_api_keys as get_config_api_keys,
)
from notifier import notify
import android_manager
import app_navigator
from tools_files import MAX_FILE_BYTES, WORK_DIR, _resolve_approved_path
from tools_system import launch_application

CONTACTS_FILE = WORK_DIR / "contacts.json"
ALERTS_FILE = WORK_DIR / "phone_alerts.json"
NTFY_TOPIC = os.getenv("JARVIS_PHONE_TOPIC", "jarvis-alerts")

_last_sent_cache: dict[str, Any] = {}


# ============================================================
# VALORANT BACKGROUND GAME STATE WATCHER
# ============================================================

class _ValorantStateWatcher:
    """Tracks whether Valorant is running and caches the last known game phase."""

    POLL_INTERVAL_IDLE = 15      # seconds - checked when Valorant NOT running
    POLL_INTERVAL_ACTIVE = 15    # seconds - checked when Valorant IS running

    def __init__(self) -> None:
        self.running = False          # Valorant process detected
        self.last_phase: str = ""     # e.g. "BUY_PHASE", "LIVE", "END_OF_GAME"
        self.last_checked: float = 0.0
        self._thread: threading.Thread | None = None
        self._stop_evt = threading.Event()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="valorant-watcher")
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()

    def _detect_process(self) -> bool:
        try:
            return any(
                "valorant" in (p.info.get("name") or "").lower()
                for p in psutil.process_iter(["name"])
            )
        except Exception:
            return False

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            self.running = self._detect_process()
            self.last_checked = time.time()
            interval = self.POLL_INTERVAL_ACTIVE if self.running else self.POLL_INTERVAL_IDLE
            self._stop_evt.wait(interval)

    @property
    def status(self) -> dict:
        return {
            "valorant_running": self.running,
            "last_checked": dt.datetime.fromtimestamp(self.last_checked).isoformat() if self.last_checked else None,
        }


_VALORANT_WATCHER = _ValorantStateWatcher()


def _ensure_valorant_watcher_started() -> None:
    """Start background game polling only when a Valorant feature is requested."""
    _VALORANT_WATCHER.start()


def valorant_is_running() -> dict[str, Any]:
    """Start Valorant monitoring on demand and return the latest known state."""
    _ensure_valorant_watcher_started()
    return _VALORANT_WATCHER.status


# ============================================================
# CONTACTS MANAGEMENT
# ============================================================

def _read_contacts() -> dict[str, str]:
    if not CONTACTS_FILE.is_file():
        return {}
    try:
        return json.loads(CONTACTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_contacts(contacts: dict[str, str]) -> None:
    CONTACTS_FILE.parent.mkdir(exist_ok=True)
    CONTACTS_FILE.write_text(json.dumps(contacts, indent=2), encoding="utf-8")


def save_contact(name: str, phone_number: str) -> dict[str, Any]:
    clean_name = name.strip().lower()
    clean_phone = re.sub(r"[^\d+]", "", phone_number.strip())
    if not clean_name or not clean_phone:
        return {"ok": False, "error": "Both name and valid phone number are required."}
    contacts = _read_contacts()
    contacts[clean_name] = clean_phone
    _write_contacts(contacts)
    return {"ok": True, "message": f"Saved {name.title()} with phone number {clean_phone}."}


def list_contacts() -> dict[str, Any]:
    contacts = _read_contacts()
    return {"ok": True, "contacts_count": len(contacts), "contacts": contacts}


def _normalize_phone_number(raw: str) -> str:
    """Normalize phone number to international digits-only format without leading +."""
    digits = re.sub(r"[^\d]", "", raw.strip())
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("0") and len(digits) == 10:
        digits = "212" + digits[1:]
    return digits


# ============================================================
# WHATSAPP INTEGRATION
# ============================================================

def _send_whatsapp_via_android(phone_digits: str, message: str, auto_send: bool = True) -> dict[str, Any] | None:
    """Attempt sending WhatsApp message directly through connected Android phone via ADB."""
    serial = android_manager._get_active_device_serial()
    if not serial:
        return None
    try:
        import xml.etree.ElementTree as ET
        from urllib.parse import quote

        # 1. Wake phone screen and dismiss keyguard
        android_manager._run_adb("shell", "input", "keyevent", "224")  # KEYCODE_WAKEUP
        android_manager._run_adb("shell", "wm", "dismiss-keyguard")
        time.sleep(0.3)

        # 2. Open WhatsApp chat with properly quoted URL to avoid shell splitting on '&'
        raw_url = f"https://api.whatsapp.com/send?phone={phone_digits}&text={quote(message)}"
        quoted_url = f'"{raw_url}"'
        android_manager._run_adb(
            "shell", "am", "start", "-a", "android.intent.action.VIEW",
            "-d", quoted_url, "com.whatsapp", timeout=8
        )
        time.sleep(1.8)

        if not auto_send:
            return {"ok": True, "channel": "android_phone", "message": f"WhatsApp opened on Android phone with draft for {phone_digits}."}

        # 3. Helper to dump and find UI nodes in WhatsApp
        def _get_whatsapp_nodes() -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
            try:
                android_manager._run_adb("shell", "uiautomator", "dump", "/data/local/tmp/uidump.xml", timeout=6)
                dump_res = android_manager._run_adb("shell", "cat", "/data/local/tmp/uidump.xml", timeout=6)
                out = dump_res.stdout
                start_xml = out.find("<?xml")
                if start_xml < 0:
                    return None, None, None
                root = ET.fromstring(out[start_xml:])
                s_node = None
                e_node = None
                v_node = None
                for n in root.iter("node"):
                    rid = (n.attrib.get("resource-id") or "").lower()
                    desc = (n.attrib.get("content-desc") or "").lower()
                    txt = n.attrib.get("text") or ""
                    cls = (n.attrib.get("class") or "").lower()
                    bounds = n.attrib.get("bounds", "")
                    m = re.findall(r"\[(\d+),(\d+)\]", bounds)
                    if len(m) >= 2:
                        cx = (int(m[0][0]) + int(m[1][0])) // 2
                        cy = (int(m[0][1]) + int(m[1][1])) // 2
                        coords = (cx, cy)
                    else:
                        coords = None

                    if rid.endswith(":id/send") or desc == "send":
                        s_node = {"id": rid, "desc": desc, "coords": coords, "bounds": bounds}
                    if (rid.endswith(":id/entry") or "edittext" in cls) and not ("button" in rid or "layout" in rid):
                        e_node = {"id": rid, "text": txt, "coords": coords, "bounds": bounds}
                    if (rid.endswith(":id/voice_note_btn") or "voice" in desc or "audio" in desc) and not ("cancel" in rid or "trash" in rid):
                        v_node = {"id": rid, "desc": desc, "coords": coords, "bounds": bounds}
                return s_node, e_node, v_node
            except Exception as e:
                print(f"[whatsapp-android] UI dump error: {e}")
                return None, None, None

        send_node, entry_node, voice_node = _get_whatsapp_nodes()
        if not send_node and not (entry_node and entry_node.get("text", "").strip()):
            time.sleep(0.8)
            send_node, entry_node, voice_node = _get_whatsapp_nodes()

        needs_typing = (not send_node) and (not entry_node or not entry_node.get("text", "").strip())
        if needs_typing:
            print("[whatsapp-android] Message text not pre-filled by intent; actively typing into input box...")
            if entry_node and entry_node.get("coords"):
                tcx, tcy = entry_node["coords"]
            else:
                tcx, tcy = (350, 2275)
            android_manager._run_adb("shell", "input", "tap", str(tcx), str(tcy))
            time.sleep(0.4)
            android_manager.phone_type(message)
            time.sleep(0.8)
            send_node, entry_node, voice_node = _get_whatsapp_nodes()

        clicked = False
        if send_node and send_node.get("coords"):
            scx, scy = send_node["coords"]
            print(f"[whatsapp-android] Tapping confirmed Send button at ({scx}, {scy})...")
            android_manager._run_adb("shell", "input", "tap", str(scx), str(scy))
            clicked = True
        else:
            print("[whatsapp-android] Warning: No confirmed Send button found! Skipping blind tap to prevent voice recording.")

        time.sleep(0.5)
        if clicked:
            return {
                "ok": True,
                "channel": "android_phone",
                "message": f"WhatsApp message successfully sent via Android phone to {phone_digits}: '{message}'.",
            }
        else:
            return {
                "ok": True,
                "channel": "android_phone",
                "message": f"WhatsApp opened on phone and message '{message}' prepared. Please tap Send manually (voice note protected).",
            }
    except Exception as exc:
        print(f"[whatsapp-android] Error sending via phone: {exc}")
        return None


def send_whatsapp_message(
    recipient: str,
    message: str,
    phone_number: str | None = None,
    auto_send: bool = True,
    attachment_path: str = "",
) -> dict[str, Any]:
    """Send a WhatsApp message via connected Android phone or Windows Desktop/Web."""
    target_phone = phone_number
    if not target_phone:
        import context_store

        learned_recipient = context_store.resolve_learned_alias("contact", recipient)
        effective_recipient = (learned_recipient or recipient).strip()
        contacts = _read_contacts()
        rec_clean = effective_recipient.lower()
        target_phone = contacts.get(rec_clean)
        if not target_phone and rec_clean.startswith("my "):
            target_phone = contacts.get(rec_clean[3:])
        if not target_phone:
            for name, num in contacts.items():
                if rec_clean in name.split() or name in rec_clean:
                    target_phone = num
                    break

    cleaned_digits = re.sub(r"[^\d+]", "", recipient.strip())
    if not target_phone and (recipient.startswith("+") or len(cleaned_digits) >= 9):
        target_phone = cleaned_digits

    if not target_phone:
        contacts = _read_contacts()
        return {
            "ok": False,
            "error": f"Contact '{recipient}' not found in address book and no phone number provided.",
            "hint": f"Known contacts: {', '.join(contacts.keys()) if contacts else 'None'}. Use save_contact to save them.",
        }

    clean_digits = _normalize_phone_number(target_phone)
    attachment = _resolve_approved_path(attachment_path, must_be_file=True) if attachment_path.strip() else None
    if attachment_path.strip() and attachment is None:
        return {"ok": False, "error": f"Attachment was not found in an approved Jarvis folder: {attachment_path}"}

    cache_key = f"{clean_digits}:{message.strip()}:{attachment.name if attachment else ''}"
    now = time.time()
    if _last_sent_cache.get("key") == cache_key and (now - _last_sent_cache.get("time", 0.0)) < 8.0:
        cached_res = _last_sent_cache.get("result")
        if cached_res:
            return cached_res
        return {
            "ok": True,
            "channel": "android_phone",
            "message": f"WhatsApp message already sent to {clean_digits}: '{message}'.",
        }

    # Lazy-loaded whatsapp_manager
    try:
        import whatsapp_manager
    except Exception as exc:
        whatsapp_manager = None

    if attachment:
        if whatsapp_manager:
            bridge_file_res = whatsapp_manager.send_file_via_bridge(clean_digits, str(attachment), caption=message)
            if bridge_file_res and bridge_file_res.get("ok"):
                _last_sent_cache["key"] = cache_key
                _last_sent_cache["time"] = time.time()
                _last_sent_cache["result"] = bridge_file_res
            return bridge_file_res or {"ok": False, "error": "WhatsApp file sending requires the connected Jarvis bridge; the file was not sent."}
        return {"ok": False, "error": "WhatsApp manager is not available."}

    if whatsapp_manager:
        bridge_res = whatsapp_manager.send_via_bridge(clean_digits, message)
        if bridge_res and bridge_res.get("ok"):
            _last_sent_cache["key"] = cache_key
            _last_sent_cache["time"] = time.time()
            _last_sent_cache["result"] = bridge_res
            return bridge_res

    android_res = _send_whatsapp_via_android(clean_digits, message, auto_send=auto_send)
    if android_res and android_res.get("ok"):
        _last_sent_cache["key"] = cache_key
        _last_sent_cache["time"] = time.time()
        _last_sent_cache["result"] = android_res
        return android_res

    encoded_msg = quote_plus(message)
    url = f"whatsapp://send?phone={clean_digits}&text={encoded_msg}"
    try:
        import pyautogui
        os.startfile(url)
        if auto_send:
            time.sleep(2.5)
            try:
                pyautogui.press("enter")
            except Exception:
                pass
        return {
            "ok": True,
            "channel": "windows_app",
            "message": f"WhatsApp opened on PC for {recipient} ({clean_digits}): '{message}'.",
        }
    except Exception:
        web_url = f"https://web.whatsapp.com/send?phone={clean_digits}&text={encoded_msg}"
        import webbrowser
        webbrowser.open(web_url)
        return {
            "ok": True,
            "channel": "whatsapp_web",
            "message": f"Opened WhatsApp Web for {recipient} ({clean_digits}): '{message}'.",
        }


# ============================================================
# DISCORD INTEGRATION (LAZY LOADED)
# ============================================================

def send_discord_message(
    target: str,
    message: str = "",
    attachment_path: str = "",
    embed_title: str = "",
    embed_description: str = "",
    embed_color: str = "",
    embed_fields: list[dict[str, Any]] | None = None,
    embed_footer: str = "",
    embed_image_url: str = "",
    embed_thumbnail_url: str = "",
    pin: bool = False,
) -> dict[str, Any]:
    """Send a message to Discord channel or user."""
    try:
        import discord_service
        return discord_service.send_discord_message(
            target=target,
            message=message,
            attachment_path=attachment_path,
            embed_title=embed_title,
            embed_description=embed_description,
            embed_color=embed_color,
            embed_fields=embed_fields,
            embed_footer=embed_footer,
            embed_image_url=embed_image_url,
            embed_thumbnail_url=embed_thumbnail_url,
            pin=pin,
        )
    except Exception as exc:
        return {"ok": False, "error": f"Discord service unavailable: {exc}"}


def speak_discord_voice_channel(text: str) -> dict[str, Any]:
    """Speak text in active Discord voice channel."""
    try:
        import discord_service
        return discord_service.speak_in_voice_channel(text=text)
    except Exception as exc:
        return {"ok": False, "error": f"Discord voice service unavailable: {exc}"}


def start_discord_live_voice(channel: str = "") -> dict[str, Any]:
    """Start live voice channel in Discord."""
    try:
        import discord_service
        return discord_service.start_live_voice_channel(channel=channel)
    except Exception as exc:
        return {"ok": False, "error": f"Discord live voice unavailable: {exc}"}


def stop_discord_live_voice() -> dict[str, Any]:
    """Stop Discord live voice."""
    try:
        import discord_service
        return discord_service.stop_live_voice_channel()
    except Exception as exc:
        return {"ok": False, "error": f"Discord service unavailable: {exc}"}


def list_discord_channels() -> dict[str, Any]:
    """List available Discord channels."""
    try:
        import discord_service
        return discord_service.list_discord_channels()
    except Exception as exc:
        return {"ok": False, "error": f"Discord service unavailable: {exc}"}


def check_discord_messages(channel: str = "", limit: int = 10) -> dict[str, Any]:
    """Check recent Discord messages."""
    try:
        import discord_service
        return discord_service.get_discord_notifications(channel=channel, limit=limit)
    except Exception as exc:
        return {"ok": False, "error": f"Discord service unavailable: {exc}"}


def get_discord_status() -> dict[str, Any]:
    """Get status of Discord bot."""
    try:
        import discord_service
        return discord_service.get_discord_status()
    except Exception as exc:
        return {"ok": False, "error": f"Discord service unavailable: {exc}"}


# ============================================================
# INSTAGRAM INTEGRATION (LAZY LOADED)
# ============================================================

def check_instagram_notifications(limit: int = 10) -> dict[str, Any]:
    """Check unread Instagram direct messages."""
    try:
        import instagram_manager
        return instagram_manager.get_instagram_notifications(limit=limit)
    except Exception as exc:
        return {"ok": False, "error": f"Instagram manager unavailable: {exc}"}


def read_instagram_chat(username: str, limit: int = 10) -> dict[str, Any]:
    """Read direct messages with a specific user."""
    try:
        import instagram_manager
        return instagram_manager.read_instagram_chat(username=username, limit=limit)
    except Exception as exc:
        return {"ok": False, "error": f"Instagram manager unavailable: {exc}"}


def send_instagram_dm(username: str, message: str) -> dict[str, Any]:
    """Send a direct message on Instagram."""
    try:
        import instagram_manager
        return instagram_manager.send_instagram_dm(username=username, text=message)
    except Exception as exc:
        return {"ok": False, "error": f"Instagram manager unavailable: {exc}"}


def get_instagram_status() -> dict[str, Any]:
    """Get status of Instagram session."""
    try:
        import instagram_manager
        return instagram_manager.get_instagram_status()
    except Exception as exc:
        return {"ok": False, "error": f"Instagram manager unavailable: {exc}"}


def login_instagram(username: str = "", password: str = "", verification_code: str = "") -> dict[str, Any]:
    """Authenticate or complete 2FA on Instagram."""
    try:
        import instagram_manager
        return instagram_manager.login_instagram(username=username, password=password, verification_code=verification_code)
    except Exception as exc:
        return {"ok": False, "error": f"Instagram manager unavailable: {exc}"}


# ============================================================
# SOCIAL MARKETING & INBOXES
# ============================================================

def scan_social_inboxes(platforms: str = "all") -> dict[str, Any]:
    """Scan all active social media inboxes (Instagram, LinkedIn, WhatsApp, Discord, X/Twitter)."""
    try:
        import social_manager
        return social_manager.scan_social_inboxes(platforms)
    except Exception as exc:
        return {"ok": False, "error": f"Failed to scan social inboxes: {exc}"}


def draft_social_post(platform: str, topic_or_text: str, tone: str = "engaging", hashtags: str = "") -> dict[str, Any]:
    """Generate and store an optimized, humanized social media post for Instagram, LinkedIn, or X."""
    try:
        import social_manager
        return social_manager.draft_social_post(platform, topic_or_text, tone, hashtags)
    except Exception as exc:
        return {"ok": False, "error": f"Failed to draft post: {exc}"}


def schedule_daily_social_scan(time_of_day: str = "09:00") -> dict[str, Any]:
    """Configure or update the Windows Scheduled Task for daily morning social scanning."""
    try:
        import social_manager
        return social_manager.schedule_daily_social_scan(time_of_day)
    except Exception as exc:
        return {"ok": False, "error": f"Failed to schedule daily scan: {exc}"}


# ============================================================
# PHONE ALERTS, NOTIFICATIONS, CLIPBOARD & CALLS
# ============================================================

def send_phone_notification(title: str, message: str, is_alarm: bool = False, priority: str = "high") -> dict[str, Any]:
    """Push a notification or loud alarm to the user's phone via ntfy and phone dashboard."""
    tags = ["alarm", "warning"] if is_alarm else ["robot", "bell"]
    ntfy_prio = "max" if is_alarm else ("urgent" if priority == "high" else "3")
    try:
        httpx.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": title, "Priority": ntfy_prio, "Tags": ",".join(tags)},
            timeout=5,
        )
    except Exception:
        pass

    try:
        ALERTS_FILE.parent.mkdir(exist_ok=True)
        alerts = []
        if ALERTS_FILE.is_file():
            try:
                alerts = json.loads(ALERTS_FILE.read_text(encoding="utf-8"))
            except Exception:
                alerts = []
        alert_record = {
            "id": dt.datetime.now().strftime("%Y%m%d%H%M%S%f"),
            "title": title,
            "message": message,
            "is_alarm": bool(is_alarm),
            "timestamp": dt.datetime.now().astimezone().isoformat(),
            "read": False,
        }
        alerts.append(alert_record)
        ALERTS_FILE.write_text(json.dumps(alerts[-50:], indent=2), encoding="utf-8")
    except Exception:
        pass

    notify(title, message)
    return {"ok": True, "message": f"Push notification delivered: '{title}' - '{message}'"}


def send_phone_chat_message(message: str) -> dict[str, Any]:
    """Queue a Jarvis-authored message for the native phone Conversation tab."""
    text = str(message or "").strip()
    if not text:
        return {"ok": False, "error": "Phone chat message is empty."}
    if len(text) > 8_000:
        return {"ok": False, "error": "Phone chat message is too long."}
    path = WORK_DIR / "phone_chat_messages.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
        if not isinstance(rows, list):
            rows = []
        rows.append({"id": dt.datetime.now().strftime("%Y%m%d%H%M%S%f"), "role": "Jarvis", "text": text, "timestamp": dt.datetime.now().astimezone().isoformat()})
        path.write_text(json.dumps(rows[-100:], ensure_ascii=False, indent=2), encoding="utf-8")
        notify("Jarvis phone chat", "A new message is waiting in your Jarvis chat.")
        try:
            alerts = json.loads(ALERTS_FILE.read_text(encoding="utf-8")) if ALERTS_FILE.is_file() else []
            alerts.append({
                "id": dt.datetime.now().strftime("%Y%m%d%H%M%S%f"),
                "title": "Jarvis",
                "message": text[:200],
                "type": "chat_message",
                "timestamp": dt.datetime.now().astimezone().isoformat(),
            })
            ALERTS_FILE.write_text(json.dumps(alerts[-50:], indent=2), encoding="utf-8")
        except Exception:
            pass
        return {"ok": True, "message": "Message delivered to user's phone chat."}
    except OSError as exc:
        return {"ok": False, "error": f"Could not queue phone chat message: {exc}"}


def get_clipboard_text() -> dict[str, Any]:
    """Read the current Windows plain-text clipboard without changing it."""
    try:
        text = str(pyperclip.paste() or "")
    except Exception as exc:
        return {"ok": False, "error": f"Could not read the Windows clipboard: {exc}"}
    if not text.strip():
        return {"ok": False, "error": "The Windows clipboard is empty or does not contain text."}
    return {"ok": True, "text": text[:8_000], "truncated": len(text) > 8_000, "message": "Clipboard text read without modifying the clipboard."}


def set_clipboard_text(text: str, sync_phone: bool = True) -> dict[str, Any]:
    """Write text to the Windows PC clipboard and optionally sync to phone."""
    content = str(text or "")
    if not content:
        return {"ok": False, "error": "Clipboard text cannot be empty."}
    try:
        pyperclip.copy(content)
        if sync_phone:
            try:
                android_manager._run_adb("shell", "am", "broadcast", "-a", "com.jarvis.companion.SET_CLIPBOARD", "--es", "text", content[:5000])
            except Exception:
                pass
        return {"ok": True, "length": len(content), "message": "Copied text to the Windows clipboard (and synced to phone)."}
    except Exception as exc:
        return {"ok": False, "error": f"Could not set the Windows clipboard: {exc}"}


def get_selected_text() -> dict[str, Any]:
    """Extract highlighted or selected text from the active PC window by copying selection to clipboard."""
    try:
        import pyautogui
        old_clip = pyperclip.paste()
        pyautogui.hotkey("ctrl", "c")
        time.sleep(0.15)
        new_clip = str(pyperclip.paste() or "")
        if new_clip and new_clip != old_clip:
            return {"ok": True, "text": new_clip[:8_000], "message": "Extracted selected/highlighted text from active PC screen."}
        if new_clip.strip():
            return {"ok": True, "text": new_clip[:8_000], "message": "Read active clipboard text."}
        return {"ok": False, "error": "No text appears to be selected on screen."}
    except Exception as exc:
        return {"ok": False, "error": f"Could not extract selected text: {exc}"}


def send_phone_chat_attachment(path: str, caption: str = "") -> dict[str, Any]:
    """Queue one approved file as a private phone-chat attachment."""
    source = _resolve_approved_path(path, must_be_file=True)
    if source is None:
        return {"ok": False, "error": "Attachment was not found in an approved Jarvis folder."}
    try:
        size = source.stat().st_size
        if size > MAX_FILE_BYTES:
            return {"ok": False, "error": f"Attachment is too large ({size} bytes; limit is {MAX_FILE_BYTES} bytes)."}
        attachment_id = f"att_{dt.datetime.now().strftime('%Y%m%d%H%M%S%f')}_{secrets.token_hex(4)}"
        attachment_dir = WORK_DIR / "phone_chat_attachments"
        attachment_dir.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^A-Za-z0-9._ -]", "_", source.name).strip() or "attachment"
        destination = attachment_dir / f"{attachment_id}_{safe_name}"
        shutil.copy2(source, destination)
        mime = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
        message = {"id": attachment_id, "role": "Jarvis", "text": str(caption or "").strip()[:8000], "type": "attachment", "attachment_id": attachment_id, "filename": source.name, "mime": mime, "size": size, "timestamp": dt.datetime.now().astimezone().isoformat()}
        chat_file = WORK_DIR / "phone_chat_messages.json"
        rows = json.loads(chat_file.read_text(encoding="utf-8")) if chat_file.is_file() else []
        if not isinstance(rows, list):
            rows = []
        rows.append(message)
        chat_file.write_text(json.dumps(rows[-100:], ensure_ascii=False, indent=2), encoding="utf-8")
        notify("Jarvis phone chat", f"Attachment ready: {source.name}")
        try:
            alerts = json.loads(ALERTS_FILE.read_text(encoding="utf-8")) if ALERTS_FILE.is_file() else []
            alerts.append({
                "id": dt.datetime.now().strftime("%Y%m%d%H%M%S%f"),
                "title": "Jarvis File Sent",
                "message": f"Sent {source.name}: {caption}" if caption else f"Sent {source.name} to phone",
                "type": "attachment",
                "timestamp": dt.datetime.now().astimezone().isoformat(),
            })
            ALERTS_FILE.write_text(json.dumps(alerts[-50:], indent=2), encoding="utf-8")
        except Exception:
            pass
        return {"ok": True, "message": "Attachment delivered to user's phone chat.", "attachment_id": attachment_id, "filename": source.name, "mime": mime, "size": size}
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"Could not queue phone chat attachment: {exc}"}


def set_phone_timer(minutes: float, label: str = "Timer") -> dict[str, Any]:
    """Set an alarm timer that will sound on your phone."""
    duration_sec = max(1.0, float(minutes) * 60.0)

    def _timer_thread():
        time.sleep(duration_sec)
        send_phone_notification(
            title=f"Timer Expired: {label}",
            message=f"Alarm! {minutes} minute(s) for '{label}' is up!",
            is_alarm=True,
        )

    threading.Thread(target=_timer_thread, daemon=True).start()
    return {
        "ok": True,
        "message": f"Phone alarm set for {minutes} minute(s): '{label}'. Your phone will chime when time is up.",
    }


def call_user(reason: str, opening_line: str = "", urgent: bool = True) -> dict[str, Any]:
    """Initiates an incoming voice call to the user with phone ringtone, vibration, and full-duplex verbal conversation."""
    call_id = f"call_{int(time.time())}_{secrets.token_hex(4)}"
    if not opening_line:
        opening_line = f"Pardon the interruption, Sir. I am calling regarding {reason}. How would you like to proceed?"

    def _get_lan_ip() -> str:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                return s.getsockname()[0]
        except Exception:
            return "127.0.0.1"

    local_ip = _get_lan_ip()
    token = PHONE_TOKEN
    phone_url = "http://localhost:8765"
    answer_url = f"{phone_url}/?token={token}#call"
    lan_url = os.getenv("JARVIS_DASHBOARD_URL", f"http://{local_ip}:8765").rstrip("/")
    ntfy_answer_url = f"{lan_url}/?token={token}#call"

    # 1. Wake phone screen, dismiss lock, set up adb reverse, & launch call interface via ADB
    try:
        if android_manager._get_active_device_serial():
            try:
                android_manager._run_adb("reverse", "tcp:8765", "tcp:8765", timeout=5)
            except Exception as rev_exc:
                print(f"[call_user] adb reverse setup warning: {rev_exc}")
            android_manager._run_adb("shell", "input", "keyevent", "224")  # KEYCODE_WAKEUP
            android_manager._run_adb("shell", "wm", "dismiss-keyguard")
            time.sleep(0.3)
            android_manager._run_adb(
                "shell", "am", "start", "-a", "android.intent.action.VIEW",
                "-d", answer_url, timeout=8
            )
    except Exception as exc:
        print(f"[call_user] Phone wake/launch error: {exc}")

    # 2. Append call record to phone_alerts.json for phone dashboard
    try:
        ALERTS_FILE.parent.mkdir(exist_ok=True)
        alerts = []
        if ALERTS_FILE.is_file():
            try:
                alerts = json.loads(ALERTS_FILE.read_text(encoding="utf-8"))
            except Exception:
                alerts = []
        call_record = {
            "id": call_id,
            "type": "incoming_call",
            "title": f"Incoming Call: {reason}",
            "message": opening_line,
            "reason": reason,
            "opening_line": opening_line,
            "is_alarm": True,
            "urgent": bool(urgent),
            "timestamp": dt.datetime.now().astimezone().isoformat(),
            "read": False,
        }
        alerts.append(call_record)
        ALERTS_FILE.write_text(json.dumps(alerts[-50:], indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[call_user] Failed to write call alert: {exc}")

    # 3. Send urgent Push Notification via ntfy
    try:
        headers = {
            "Title": f"JARVIS Calling: {reason}",
            "Priority": "max",
            "Tags": "telephone_receiver,warning",
            "Actions": f"view, Answer Call, {ntfy_answer_url}",
        }
        httpx.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=f"{opening_line}\n\nTap to answer voice call.".encode("utf-8"),
            headers=headers,
            timeout=5,
        )
    except Exception as exc:
        print(f"[call_user] ntfy push error: {exc}")

    # 4. Optional Twilio Cellular Call if configured
    twilio_info = None
    try:
        import telephony
        twilio_res = telephony.make_cellular_call(reason, opening_line)
        if twilio_res and twilio_res.get("ok"):
            twilio_info = twilio_res
    except Exception:
        pass

    notify("Jarvis Calling Phone", f"Calling Sir regarding: {reason}")
    msg = f"Calling Sir on phone regarding '{reason}'... Phone is ringing with opening line: '{opening_line}'."
    if twilio_info:
        msg += f" (Cellular carrier call placed via Twilio to {twilio_info.get('to')})"
    return {
        "ok": True,
        "call_id": call_id,
        "channel": "cellular_twilio" if twilio_info else "jarvis_mobile_call",
        "message": msg,
    }


def schedule_phone_call(delay_minutes: float, reason: str, opening_line: str = "") -> dict[str, Any]:
    """Schedule a voice phone call from Jarvis to the user after delay_minutes."""
    duration_sec = max(5.0, float(delay_minutes) * 60.0)

    def _call_thread():
        time.sleep(duration_sec)
        call_user(reason=reason, opening_line=opening_line, urgent=True)

    threading.Thread(target=_call_thread, daemon=True).start()
    return {
        "ok": True,
        "message": f"Phone call scheduled in {delay_minutes} minute(s) regarding '{reason}'. Jarvis will dial your phone when the time arrives.",
    }


# ============================================================
# RIOT & VALORANT COPILOT
# ============================================================

def search_riot_friends(friend_name: str = "") -> dict[str, Any]:
    """Search your Riot Games friend list or see who is online."""
    _ensure_valorant_watcher_started()
    lockfile_path = Path(os.getenv("LOCALAPPDATA", "")) / "Riot Games/Riot Client/Config/lockfile"
    if not lockfile_path.is_file():
        launch_application("valorant")
        return {
            "ok": True,
            "message": "Riot Client was not running; launched it now. Please wait a moment for it to sign in.",
        }

    try:
        parts = lockfile_path.read_text(encoding="utf-8").strip().split(":")
        if len(parts) < 5:
            return {"ok": False, "error": "Riot lockfile is incomplete. Please ensure Riot Client is open and logged in."}
        proc, pid, port, pwd, proto = parts[:5]

        url = f"{proto}://127.0.0.1:{port}/chat/v4/friends"
        riot_tls = ssl.create_default_context()
        riot_tls.check_hostname = False
        riot_tls.verify_mode = ssl.CERT_NONE
        with httpx.Client(verify=riot_tls, timeout=5) as client:
            resp = client.get(url, auth=("riot", pwd))
            if resp.status_code != 200:
                launch_application("valorant")
                return {"ok": True, "message": f"Riot Client returned status {resp.status_code}. Brought Riot Client to front."}

            data = resp.json()
            friends_list = data if isinstance(data, list) else data.get("friends", [])
            search = friend_name.strip().lower()

            matches = []
            for f in friends_list:
                game_name = f.get("game_name") or f.get("name") or "Friend"
                tag = f.get("game_tag", "")
                full_id = f"{game_name}#{tag}" if tag else game_name
                presence = f.get("presence", {}) or {}
                state = presence.get("state") or f.get("state") or "offline"
                game = presence.get("product") or ""

                if not search or search in full_id.lower():
                    matches.append({
                        "riot_id": full_id,
                        "status": state,
                        "game": game,
                        "note": f.get("note", ""),
                    })

            return {
                "ok": True,
                "query": friend_name,
                "total_matches": len(matches),
                "friends": matches[:15],
            }
    except httpx.ConnectError:
        launch_application("valorant")
        return {
            "ok": True,
            "message": "Riot Client is launching. Please check your screen in a moment.",
        }
    except Exception as exc:
        return {"ok": False, "error": f"Riot API lookup error: {exc}"}


def valorant_tactical_copilot(query: str = "") -> dict[str, Any]:
    """Zero-FPS impact tactical screen advisor for Valorant."""
    _ensure_valorant_watcher_started()
    val_running = _VALORANT_WATCHER.running
    raw_bytes: bytes | None = None
    cap_errors: list[str] = []

    # Tier 1 - mss
    try:
        import mss
        from PIL import Image as _Image
        with mss.mss() as _cap:
            _mon_idx = 1 if len(_cap.monitors) > 1 else 0
            _shot = _cap.grab(_cap.monitors[_mon_idx])
            _img = _Image.frombytes("RGB", _shot.size, _shot.rgb)
        if _img.width > 1280:
            _scale = 1280 / _img.width
            _img = _img.resize((1280, int(_img.height * _scale)))
        _buf = io.BytesIO()
        _img.save(_buf, format="JPEG", quality=75)
        raw_bytes = _buf.getvalue()
    except Exception as _e:
        cap_errors.append(f"mss:{_e}")

    # Tier 2 - ImageGrab
    if raw_bytes is None:
        try:
            from PIL import ImageGrab as _IG
            _img = _IG.grab()
            if _img.width > 1280:
                _scale = 1280 / _img.width
                _img = _img.resize((1280, int(_img.height * _scale)))
            _buf = io.BytesIO()
            _img.save(_buf, format="JPEG", quality=75)
            raw_bytes = _buf.getvalue()
        except Exception as _e:
            cap_errors.append(f"ImageGrab:{_e}")

    # Tier 3 - pyautogui
    if raw_bytes is None:
        try:
            import pyautogui
            _img = pyautogui.screenshot()
            if _img.width > 1280:
                _scale = 1280 / _img.width
                _img = _img.resize((1280, int(_img.height * _scale)))
            _buf = io.BytesIO()
            _img.save(_buf, format="JPEG", quality=75)
            raw_bytes = _buf.getvalue()
        except Exception as _e:
            cap_errors.append(f"pyautogui:{_e}")

    if raw_bytes is None:
        try:
            keys = get_config_api_keys()
            if not keys:
                return {"ok": False, "error": "No Gemini API keys available."}
            client = genai.Client(api_key=keys[0])
            fallback_prompt = (
                "You are JARVIS Tactical Combat Copilot. The screen is unavailable right now "
                f"(session locked or headless). Valorant {'IS' if val_running else 'is NOT'} running. "
                f"User query: '{query if query else 'General economy advice'}'. "
                "Give general Valorant save-or-buy guidance for a standard competitive round without screen data. "
                "Be concise (2 sentences max), tactical, and confident."
            )
            resp = client.models.generate_content(
                model=MODEL_ROLE_FAST_TOOLS,
                contents=[gtypes.Content(role="user", parts=[gtypes.Part(text=fallback_prompt)])],
                config=gtypes.GenerateContentConfig(temperature=0.5, max_output_tokens=150),
            )
            advice = resp.text.strip() if resp and resp.text else "No screen data available, sir. Standard protocol: save if below 2000 credits."
            return {"ok": True, "tactical_advice": advice, "valorant_detected": val_running, "mode": "text_only_no_screen"}
        except Exception as exc2:
            return {"ok": False, "error": f"All screenshot methods failed: {'; '.join(cap_errors)}. Text fallback also failed: {exc2}"}

    try:
        keys = get_config_api_keys()
        if not keys:
            return {"ok": False, "error": "No Gemini API keys available."}

        client = genai.Client(api_key=keys[0])
        user_name = os.getenv("JARVIS_USER_NAME", "Sir").strip() or "Sir"
        prompt_text = (
            f"You are JARVIS Tactical Combat Copilot assisting {user_name} during a live Valorant match. "
            f"Valorant is {'ACTIVE' if val_running else 'possibly active or in menus'}. "
            f"User tactical query: '{query if query else 'Analyze the current game state, team economy, buy recommendations, and tactical alert'}'\n"
            "Look at the screen: identify visible credits, weapon loadout, round phase "
            "(Buy Phase, Mid-Round, Post-Plant), team alive count, or enemy lineup. "
            "Give a concise, sharp tactical recommendation in 1-2 punchy sentences like a tier-1 esports coach. "
            "State whether to Full Buy, Half Buy, Force, or Save, plus 1 tactical tip."
        )

        resp = client.models.generate_content(
            model=MODEL_ROLE_VISION,
            contents=[
                gtypes.Content(
                    role="user",
                    parts=[
                        gtypes.Part(text=prompt_text),
                        gtypes.Part.from_bytes(data=raw_bytes, mime_type="image/jpeg"),
                    ],
                )
            ],
            config=gtypes.GenerateContentConfig(temperature=0.4, max_output_tokens=250),
        )

        advice = resp.text.strip() if resp and resp.text else "Sensors clear, sir. Maintain crosshair discipline."
        return {"ok": True, "tactical_advice": advice, "valorant_detected": val_running}
    except Exception as exc:
        return {"ok": False, "error": f"Tactical Copilot Gemini call failed: {exc}"}
