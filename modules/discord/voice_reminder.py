"""Proactive Discord Voice Reminder Engine for JARVIS.

Allows user to say:
"Remind me in 20 minutes to work on the university website"
JARVIS will:
1. Schedule the reminder with persistent storage.
2. Continually monitor pending reminders in a resilient background thread.
3. Automatically detect if someone is active in a voice channel, or join the default channel.
4. Speak the reminder aloud: "Sir, a reminder to work on the university website."
5. Verify playback result before marking status.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

REMINDERS_FILE = Path("work") / "voice_reminders.json"
REMINDERS_FILE.parent.mkdir(parents=True, exist_ok=True)

_LOCK = threading.Lock()
_WORKER_THREAD: threading.Thread | None = None
_RUNNING = False


def _load_reminders() -> list[dict[str, Any]]:
    with _LOCK:
        if not REMINDERS_FILE.exists():
            return []
        try:
            data = json.loads(REMINDERS_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []


def _save_reminders(items: list[dict[str, Any]]) -> None:
    with _LOCK:
        try:
            REMINDERS_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass


def schedule_voice_reminder(
    reminder_text: str,
    minutes_from_now: float,
    voice_channel: str = "",
) -> dict[str, Any]:
    """Schedule a proactive vocal reminder in Discord voice channel."""
    clean_text = reminder_text.strip()
    if not clean_text:
        return {"ok": False, "error": "Reminder text cannot be empty."}

    duration_sec = max(5.0, float(minutes_from_now) * 60.0)
    trigger_time = time.time() + duration_sec

    reminder_id = str(uuid.uuid4())[:8]
    item = {
        "id": reminder_id,
        "text": clean_text,
        "channel": voice_channel.strip() or os.getenv("DISCORD_DEFAULT_VOICE_CHANNEL", "Salle de réunion"),
        "created_at": time.time(),
        "trigger_at": trigger_time,
        "minutes": minutes_from_now,
        "status": "pending",
    }

    items = _load_reminders()
    items.append(item)
    _save_reminders(items)

    ensure_worker_started()

    scheduled_time_str = time.strftime("%H:%M:%S", time.localtime(trigger_time))
    return {
        "ok": True,
        "reminder_id": reminder_id,
        "scheduled_for": scheduled_time_str,
        "message": f"Reminder scheduled. I will join '{item['channel']}' at {scheduled_time_str} to remind you.",
    }


def list_reminders() -> dict[str, Any]:
    """List pending and recent voice reminders."""
    items = _load_reminders()
    pending = [i for i in items if i.get("status") == "pending"]
    return {"ok": True, "reminders": pending}


def cancel_reminder(reminder_id: str) -> dict[str, Any]:
    """Cancel a pending voice reminder."""
    items = _load_reminders()
    found = False
    for i in items:
        if i.get("id") == reminder_id and i.get("status") == "pending":
            i["status"] = "cancelled"
            found = True
            break
    if found:
        _save_reminders(items)
        return {"ok": True, "message": f"Reminder #{reminder_id} cancelled."}
    return {"ok": False, "error": f"No pending reminder found with ID {reminder_id}."}


def _worker_loop() -> None:
    global _RUNNING
    while _RUNNING:
        try:
            now = time.time()
            items = _load_reminders()
            changed = False

            for item in items:
                if item.get("status") == "pending" and now >= item.get("trigger_at", 0):
                    channel = item.get("channel") or os.getenv("DISCORD_DEFAULT_VOICE_CHANNEL", "Salle de réunion")
                    msg = f"Excuse me Sir. A scheduled reminder from your agenda: {item.get('text')}"

                    try:
                        import discord_service

                        # Smart channel check: if user is sitting in any active VC, target it
                        client = getattr(discord_service, "_CLIENT", None)
                        if client and client.is_ready():
                            for g in client.guilds:
                                for vc in getattr(g, "voice_channels", []):
                                    # If channel has human members (excluding bots)
                                    humans = [m for m in vc.members if not getattr(m, "bot", False)]
                                    if humans:
                                        channel = vc.name
                                        break

                        res = discord_service.speak_in_voice_channel(channel_name=channel, message=msg)

                        # Strictly verify ok status from discord_service
                        if isinstance(res, dict) and res.get("ok") is True:
                            item["status"] = "completed"
                            item["delivered_at"] = now
                            item["delivered_channel"] = channel
                            changed = True
                        else:
                            err_msg = res.get("error", "Discord voice playback returned failure") if isinstance(res, dict) else "Unknown failure"
                            item["status"] = "failed"
                            item["error"] = err_msg
                            changed = True
                    except Exception as exc:
                        item["status"] = "failed"
                        item["error"] = str(exc)
                        changed = True

            if changed:
                _save_reminders(items)
        except Exception:
            pass

        time.sleep(5)


def ensure_worker_started() -> None:
    global _WORKER_THREAD, _RUNNING
    if not _RUNNING or _WORKER_THREAD is None or not _WORKER_THREAD.is_alive():
        _RUNNING = True
        _WORKER_THREAD = threading.Thread(target=_worker_loop, daemon=True, name="jarvis-voice-reminder")
        _WORKER_THREAD.start()


# Resilient auto-start on import so unhandled reminders from previous sessions run immediately
ensure_worker_started()
