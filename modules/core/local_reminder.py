"""Local PC reminders that trigger Jarvis's Live Voice directly."""
from __future__ import annotations

import datetime as dt
import threading
import uuid
from typing import Any

# Global queue reference injected by main.py or proactive_engine
_suggestion_queue = None
_TIMERS_LOCK = threading.Lock()
_ACTIVE_TIMERS: dict[str, dict[str, Any]] = {}


def list_local_reminders() -> list[dict[str, Any]]:
    """Return active upcoming local timers sorted by due time."""
    now = dt.datetime.now().astimezone()
    with _TIMERS_LOCK:
        rows = []
        for item in _ACTIVE_TIMERS.values():
            due_dt = item.get("due_dt")
            remaining_s = max(0, int((due_dt - now).total_seconds())) if isinstance(due_dt, dt.datetime) else 0
            rows.append({
                "reminder_id": item["reminder_id"],
                "message": item["message"],
                "due_at": item["due_at"],
                "due_hhmm": item["due_hhmm"],
                "remaining_seconds": remaining_s,
            })
        rows.sort(key=lambda r: r["remaining_seconds"])
        return rows


def set_reminder_queue(q) -> None:
    global _suggestion_queue
    _suggestion_queue = q


def schedule_local_reminder(minutes: float, message: str) -> dict[str, Any]:
    """Schedule a reminder that Jarvis will speak aloud in the live voice session."""
    try:
        delay_minutes = float(minutes)
    except (TypeError, ValueError):
        return {"ok": False, "error": "minutes must be a number greater than zero."}
    reminder_text = str(message or "").strip()
    if delay_minutes <= 0 or delay_minutes > 7 * 24 * 60:
        return {"ok": False, "error": "Choose a reminder time between 0 and 10080 minutes (7 days)."}
    if not reminder_text:
        return {"ok": False, "error": "Provide the reminder message."}

    reminder_id = uuid.uuid4().hex[:10]
    due_at = dt.datetime.now().astimezone() + dt.timedelta(minutes=delay_minutes)

    def notify() -> None:
        print(f"[local-reminder:{reminder_id}] Timer expired: {reminder_text}")
        with _TIMERS_LOCK:
            _ACTIVE_TIMERS.pop(reminder_id, None)
        try:
            from ui_dashboard import get_dashboard
            ui = get_dashboard()
            if ui:
                ui.remove_timer_entry(reminder_id)
        except Exception:
            pass
        # 1. Schedule delivery safely onto Jarvis's Live event loop.
        try:
            from proactive_engine import enqueue_suggestion
            if enqueue_suggestion(f"[TIMER_DUE] {reminder_text}"):
                print(f"[local-reminder:{reminder_id}] Dispatched to Jarvis Live Voice!")
                return
        except Exception as e:
            print(f"[local-reminder] Error dispatching to live voice: {e}")

        # 2. Fallback sound
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass

    timer = threading.Timer(delay_minutes * 60, notify)
    timer.name = f"jarvis-local-reminder-{reminder_id}"
    timer.daemon = True
    timer.start()

    with _TIMERS_LOCK:
        _ACTIVE_TIMERS[reminder_id] = {
            "reminder_id": reminder_id,
            "message": reminder_text,
            "due_at": due_at.isoformat(timespec="minutes"),
            "due_hhmm": due_at.strftime("%H:%M"),
            "due_dt": due_at,
            "timer": timer,
        }

    # Update Dashboard UI if available
    try:
        from ui_dashboard import get_dashboard
        ui = get_dashboard()
        if ui:
            ui.add_timer_entry(reminder_id, reminder_text, due_at.strftime('%H:%M'))
    except Exception:
        pass

    return {
        "ok": True,
        "reminder_id": reminder_id,
        "message": reminder_text,
        "minutes": delay_minutes,
        "due_at": due_at.isoformat(timespec="minutes"),
        "delivery": "Jarvis will speak this aloud in your live voice session when the time arrives.",
        "message_to_user": f"Local reminder scheduled for {due_at.strftime('%H:%M')}. Jarvis will remind you verbally.",
    }
