"""Local PC reminders that trigger Jarvis's Live Voice directly."""
from __future__ import annotations

import datetime as dt
import threading
import uuid
from typing import Any

# Global queue reference injected by main.py or proactive_engine
_suggestion_queue = None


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
        try:
            from ui_dashboard import get_dashboard
            ui = get_dashboard()
            if ui:
                ui.remove_timer_entry(reminder_id)
        except Exception:
            pass
        # 1. Enqueue directly to Jarvis's Live voice queue
        try:
            from proactive_engine import _suggestion_queue
            if _suggestion_queue is not None:
                _suggestion_queue.put_nowait(f"[TIMER_DUE] {reminder_text}")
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
