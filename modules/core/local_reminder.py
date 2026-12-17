"""Persistent local reminders that trigger Jarvis's Live Voice directly."""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_suggestion_queue = None
_TIMERS_LOCK = threading.Lock()
_PERSIST_LOCK = threading.Lock()
_ACTIVE_TIMERS: dict[str, dict[str, Any]] = {}
_MAX_FOLLOWUPS = 3
_HIGH_PRIORITY_CUES = (
    "صلاة", "الفجر", "الظهر", "العصر", "المغرب", "العشاء", "دواء", "امتحان",
    "فرض", "موعد", "تسليم", "prayer", "fajr", "dhuhr", "asr", "maghrib",
    "isha", "exam", "deadline", "medication",
)


def work_dir() -> Path:
    root = Path(__file__).resolve().parents[2]
    return Path(os.environ.get("JARVIS_WORK_DIR") or root / "work").expanduser().resolve()


def _reminders_path() -> Path:
    return work_dir() / "local-reminders.json"


def _serialized_reminders() -> list[dict[str, Any]]:
    with _TIMERS_LOCK:
        rows = []
        for item in _ACTIVE_TIMERS.values():
            due_dt = item.get("due_dt")
            rows.append({
                "reminder_id": item["reminder_id"],
                "message": item["message"],
                "due_dt": due_dt.isoformat() if isinstance(due_dt, dt.datetime) else "",
                "priority": item.get("priority", "normal"),
                "state": item.get("state", "scheduled"),
                "followups_sent": int(item.get("followups_sent", 0)),
                "has_fired": bool(item.get("has_fired", False)),
                "followup_minutes": float(item.get("followup_minutes", 10.0)),
                "created_at": float(item.get("created_at", 0)),
            })
        return rows


def _persist_reminders() -> None:
    with _PERSIST_LOCK:
        path = _reminders_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(_serialized_reminders(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temporary.replace(path)
        except OSError as exc:
            print(f"[local-reminder] persistence failed: {type(exc).__name__}: {exc}")


def _timer_fired(reminder_id: str, generation: int) -> None:
    next_delay: float | None = None
    followups_sent = 0
    with _TIMERS_LOCK:
        item = _ACTIVE_TIMERS.get(reminder_id)
        if item is None or item.get("timer_generation") != generation:
            return
        item["timer"] = None
        if item["priority"] == "high":
            item["state"] = "awaiting_confirmation"
            if item.get("has_fired"):
                item["followups_sent"] = min(
                    _MAX_FOLLOWUPS,
                    int(item.get("followups_sent", 0)) + 1,
                )
            else:
                item["followups_sent"] = 0
                item["has_fired"] = True
            followups_sent = item["followups_sent"]
            if followups_sent < _MAX_FOLLOWUPS:
                due_dt = dt.datetime.now().astimezone() + dt.timedelta(
                    minutes=float(item.get("followup_minutes", 10.0))
                )
                item["due_dt"] = due_dt
                item["due_at"] = due_dt.isoformat(timespec="minutes")
                item["due_hhmm"] = due_dt.strftime("%H:%M")
                next_delay = max(0.0, (due_dt - dt.datetime.now().astimezone()).total_seconds())
            else:
                item["due_dt"] = dt.datetime.now().astimezone()
                item["due_at"] = item["due_dt"].isoformat(timespec="minutes")
                item["due_hhmm"] = item["due_dt"].strftime("%H:%M")
            reminder_text = item["message"]
        else:
            item["state"] = "completed"
            reminder_text = item["message"]
            _ACTIVE_TIMERS.pop(reminder_id, None)

    _persist_reminders()
    if next_delay is not None:
        _start_timer(reminder_id, next_delay)
        with _TIMERS_LOCK:
            item = _ACTIVE_TIMERS.get(reminder_id)
            followups_sent = int(item.get("followups_sent", 0)) if item else 0

    if item and item.get("priority") == "high":
        payload = f"[TIMER_FOLLOWUP_DUE id={reminder_id} followup={followups_sent}] {reminder_text}"
    else:
        payload = f"[TIMER_DUE] {reminder_text}"
        try:
            from ui_dashboard import get_dashboard
            ui = get_dashboard()
            if ui:
                ui.remove_timer_entry(reminder_id)
        except Exception:
            pass

    try:
        from proactive_engine import enqueue_suggestion
        if enqueue_suggestion(payload):
            return
    except Exception as exc:
        print(f"[local-reminder] Error dispatching to live voice: {type(exc).__name__}: {exc}")

    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except Exception:
        pass


def _start_timer(reminder_id: str, delay_seconds: float) -> None:
    with _TIMERS_LOCK:
        item = _ACTIVE_TIMERS.get(reminder_id)
        if item is None:
            return
        old_timer = item.get("timer")
        if old_timer is not None:
            old_timer.cancel()
        generation = int(item.get("timer_generation", 0)) + 1
        item["timer_generation"] = generation
        timer = threading.Timer(
            max(0.0, delay_seconds),
            lambda: _timer_fired(reminder_id, generation),
        )
        timer.name = f"jarvis-local-reminder-{reminder_id}"
        timer.daemon = True
        item["timer"] = timer
    timer.start()


def _format_reminder(item: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    due_dt = item.get("due_dt")
    remaining_s = max(0, int((due_dt - now).total_seconds())) if isinstance(due_dt, dt.datetime) else 0
    return {
        "reminder_id": item["reminder_id"],
        "message": item["message"],
        "due_at": item.get("due_at", ""),
        "due_hhmm": item.get("due_hhmm", ""),
        "remaining_seconds": remaining_s,
        "state": item.get("state", "scheduled"),
        "priority": item.get("priority", "normal"),
        "followups_sent": int(item.get("followups_sent", 0)),
    }


def _load_persisted_rows_readonly() -> list[dict[str, Any]]:
    """Read persisted reminders from disk without mutating in-memory timers (for cross-process listing)."""
    path = _reminders_path()
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return []
    if not isinstance(saved, list):
        return []
    now = dt.datetime.now().astimezone()
    rows: list[dict[str, Any]] = []
    for row in saved:
        if not isinstance(row, dict):
            continue
        state = str(row.get("state", "scheduled"))
        if state not in {"scheduled", "awaiting_confirmation"}:
            continue
        try:
            due_dt = dt.datetime.fromisoformat(str(row["due_dt"]))
            if due_dt.tzinfo is None:
                due_dt = due_dt.astimezone()
            rows.append(_format_reminder({
                "reminder_id": str(row["reminder_id"]),
                "message": str(row["message"]).strip(),
                "due_dt": due_dt,
                "due_at": due_dt.isoformat(timespec="minutes"),
                "due_hhmm": due_dt.strftime("%H:%M"),
                "state": state,
                "priority": str(row.get("priority", "normal")),
                "followups_sent": int(row.get("followups_sent", 0)),
            }, now))
        except (KeyError, TypeError, ValueError):
            continue
    return rows


def list_local_reminders() -> list[dict[str, Any]]:
    """Return scheduled and awaiting-confirmation reminders sorted by due time (cross-process safe)."""
    now = dt.datetime.now().astimezone()
    with _TIMERS_LOCK:
        rows = [
            _format_reminder(item, now)
            for item in _ACTIVE_TIMERS.values()
            if item.get("state") in {"scheduled", "awaiting_confirmation"}
        ]
    if not rows:
        rows = _load_persisted_rows_readonly()
    rows.sort(key=lambda row: row["remaining_seconds"])
    return rows


def set_reminder_queue(q) -> None:
    global _suggestion_queue
    _suggestion_queue = q


def schedule_local_reminder(
    minutes: float,
    message: str,
    priority: str = "auto",
    followup_minutes: float = 10.0,
) -> dict[str, Any]:
    """Schedule a local spoken reminder, optionally repeating until acknowledged."""
    try:
        delay_minutes = float(minutes)
        followup_delay = float(followup_minutes)
    except (TypeError, ValueError):
        return {"ok": False, "error": "minutes and followup_minutes must be numbers."}
    reminder_text = str(message or "").strip()
    clean_priority = str(priority or "auto").strip().lower()
    if clean_priority == "auto":
        lowered = reminder_text.casefold()
        clean_priority = "high" if any(cue in lowered for cue in _HIGH_PRIORITY_CUES) else "normal"
    if clean_priority not in {"high", "normal"}:
        return {"ok": False, "error": "priority must be auto, high, or normal."}
    if delay_minutes <= 0 or delay_minutes > 7 * 24 * 60:
        return {"ok": False, "error": "Choose a reminder time between 0 and 10080 minutes (7 days)."}
    if followup_delay <= 0 or followup_delay > 7 * 24 * 60:
        return {"ok": False, "error": "Choose a follow-up time between 0 and 10080 minutes (7 days)."}
    if not reminder_text:
        return {"ok": False, "error": "Provide the reminder message."}

    reminder_id = uuid.uuid4().hex[:10]
    due_dt = dt.datetime.now().astimezone() + dt.timedelta(minutes=delay_minutes)
    item = {
        "reminder_id": reminder_id,
        "message": reminder_text,
        "due_at": due_dt.isoformat(timespec="minutes"),
        "due_hhmm": due_dt.strftime("%H:%M"),
        "due_dt": due_dt,
        "priority": clean_priority,
        "state": "scheduled",
        "followups_sent": 0,
        "has_fired": False,
        "followup_minutes": followup_delay,
        "created_at": time.time(),
        "timer": None,
        "timer_generation": 0,
    }
    with _TIMERS_LOCK:
        _ACTIVE_TIMERS[reminder_id] = item
    _persist_reminders()
    _start_timer(reminder_id, delay_minutes * 60)

    try:
        from ui_dashboard import get_dashboard
        ui = get_dashboard()
        with _TIMERS_LOCK:
            still_active = reminder_id in _ACTIVE_TIMERS
        if ui and still_active:
            ui.add_timer_entry(reminder_id, reminder_text, due_dt.strftime("%H:%M"))
    except Exception:
        pass

    return {
        "ok": True,
        "reminder_id": reminder_id,
        "message": reminder_text,
        "minutes": delay_minutes,
        "priority": clean_priority,
        "due_at": due_dt.isoformat(timespec="minutes"),
        "delivery": "Jarvis will speak this aloud in your live voice session when the time arrives.",
        "message_to_user": f"Local reminder scheduled for {due_dt.strftime('%H:%M')}. Jarvis will remind you verbally.",
    }


def acknowledge_local_reminder(
    reminder_id_or_query: str = "",
    action: str = "done",
    snooze_minutes: float = 10.0,
) -> dict[str, Any]:
    clean_action = str(action or "").strip().lower()
    if clean_action in {"complete", "cancel"}:
        clean_action = "done"
    if clean_action not in {"done", "snooze"}:
        return {"ok": False, "error": "action must be done or snooze."}
    if clean_action == "snooze":
        try:
            snooze = max(1.0, float(snooze_minutes))
        except (TypeError, ValueError):
            return {"ok": False, "error": "snooze_minutes must be a number."}
    query = str(reminder_id_or_query or "").strip()
    with _TIMERS_LOCK:
        rows = list(_ACTIVE_TIMERS.values())
        match = None
        if query:
            match = next((item for item in rows if item["reminder_id"].casefold() == query.casefold()), None)
            if match is None:
                match = next((item for item in rows if query.casefold() in item["message"].casefold()), None)
        else:
            awaiting = [item for item in rows if item.get("state") == "awaiting_confirmation"]
            candidates = awaiting or rows
            match = max(
                candidates,
                key=lambda item: float(item.get("created_at", 0)),
                default=None,
            )
        if match is None:
            return {"ok": False, "error": "No matching active reminder was found."}
        reminder_id = match["reminder_id"]
        timer = match.get("timer")
        if timer is not None:
            timer.cancel()
        if clean_action == "done":
            match["state"] = "completed"
            message = match["message"]
            _ACTIVE_TIMERS.pop(reminder_id, None)
        else:
            due_dt = dt.datetime.now().astimezone() + dt.timedelta(minutes=snooze)
            match["due_dt"] = due_dt
            match["due_at"] = due_dt.isoformat(timespec="minutes")
            match["due_hhmm"] = due_dt.strftime("%H:%M")
            match["state"] = "scheduled"
            match["timer"] = None
            match["timer_generation"] = int(match.get("timer_generation", 0)) + 1
            message = match["message"]
            remaining = max(0.0, (due_dt - dt.datetime.now().astimezone()).total_seconds())
    _persist_reminders()
    if clean_action == "done":
        try:
            from ui_dashboard import get_dashboard
            ui = get_dashboard()
            if ui:
                ui.remove_timer_entry(reminder_id)
        except Exception:
            pass
        return {
            "ok": True,
            "reminder_id": reminder_id,
            "status": "completed",
            "message": message,
        }

    _start_timer(reminder_id, remaining)
    return {
        "ok": True,
        "reminder_id": reminder_id,
        "status": "snoozed",
        "due_hhmm": due_dt.strftime("%H:%M"),
    }


def restore_persisted_reminders() -> dict[str, Any]:
    path = _reminders_path()
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"ok": True, "restored": 0}
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"Could not restore reminders ({type(exc).__name__})."}
    if not isinstance(saved, list):
        return {"ok": False, "error": "Saved reminders have an invalid format."}

    with _TIMERS_LOCK:
        for item in _ACTIVE_TIMERS.values():
            timer = item.get("timer")
            if timer is not None:
                timer.cancel()
        _ACTIVE_TIMERS.clear()
        restored = []
        for row in saved:
            if not isinstance(row, dict):
                continue
            try:
                due_dt = dt.datetime.fromisoformat(str(row["due_dt"]))
                if due_dt.tzinfo is None:
                    due_dt = due_dt.astimezone()
                priority = str(row.get("priority", "normal"))
                state = str(row.get("state", "scheduled"))
                if priority not in {"high", "normal"} or state not in {"scheduled", "awaiting_confirmation"}:
                    continue
                reminder_id = str(row["reminder_id"])
                message = str(row["message"]).strip()
                if not reminder_id or not message:
                    continue
                item = {
                    "reminder_id": reminder_id,
                    "message": message,
                    "due_dt": due_dt,
                    "due_at": due_dt.isoformat(timespec="minutes"),
                    "due_hhmm": due_dt.strftime("%H:%M"),
                    "priority": priority,
                    "state": state,
                    "followups_sent": max(0, min(_MAX_FOLLOWUPS, int(row.get("followups_sent", 0)))),
                    "has_fired": bool(row.get("has_fired", state == "awaiting_confirmation")),
                    "followup_minutes": max(1.0, float(row.get("followup_minutes", 10.0))),
                    "created_at": float(row.get("created_at", 0)),
                    "timer": None,
                    "timer_generation": 0,
                }
                _ACTIVE_TIMERS[reminder_id] = item
                restored.append((
                    reminder_id,
                    max(0.0, (due_dt - dt.datetime.now().astimezone()).total_seconds()),
                    state,
                    item["followups_sent"],
                ))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
    for reminder_id, delay_seconds, state, followups_sent in restored:
        if state == "scheduled" or (state == "awaiting_confirmation" and followups_sent < _MAX_FOLLOWUPS):
            _start_timer(reminder_id, delay_seconds)
    try:
        from modules.core.background_log import log_background_event
        if restored:
            log_background_event("local_reminder", "reminders_restored", ok=True, detail=f"restored={len(restored)}")
    except Exception:
        pass
    return {"ok": True, "restored": len(restored)}
