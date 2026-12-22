"""Proactive Intelligence Engine — Jarvis notices context and suggests things.

This module runs a lightweight background watcher that:
1. Monitors what app is active on screen
2. Checks the time and user patterns
3. Fires ready-made natural-language suggestions into Jarvis's Live session
   via a shared queue that main.py drains and injects as a Gemini turn.

Suggestions are throttled (max 1 per 5 minutes per topic) to avoid annoyance.
The user can disable proactive mode entirely via JARVIS_PROACTIVE=0 in .env.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import threading
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

# ------------------------------------------------------------------ CONFIG

PROACTIVE_ENABLED = os.getenv("JARVIS_PROACTIVE", "1").strip().lower() not in {"0", "false", "no", "off"}
MIN_GAP_SECONDS = int(os.getenv("JARVIS_PROACTIVE_GAP", "300"))   # min 5 min between same topic
CHECK_INTERVAL  = int(os.getenv("JARVIS_PROACTIVE_INTERVAL", "30"))  # check every 30s

# ------------------------------------------------------------------ STATE

_last_fired: dict[str, float] = defaultdict(float)       # topic -> last fire timestamp
_suggestion_queue: asyncio.Queue[str] | None = None       # injected by main.py
_suggestion_loop: asyncio.AbstractEventLoop | None = None
_lock = threading.Lock()
_active_app_cache: str = ""                               # last known active app
_session_started_at = time.monotonic()
_last_break_nudge_at: float | None = None
_state_lock = threading.Lock()
_GAME_TITLES = (
    "valorant", "counter-strike", "cs2", "league of legends", "fortnite",
    "gta", "apex", "overwatch", "cyberpunk",
)


def _check_whatsapp_companion_events() -> dict[str, Any]:
    """Privacy-safe bridge event triage: sender only for VIP alerts."""
    processed = {"checked": False, "alerts": 0, "commands": 0}
    try:
        from modules.whatsapp.companion import get_events, ack_events

        response = get_events()
        events = response.get("events", []) if isinstance(response, dict) else []
        if not isinstance(events, list) or not events:
            processed["checked"] = True
            return processed

        import whatsapp_manager

        vips = [str(item).strip() for item in whatsapp_manager.get_vip_contacts()]
        ack_ids: list[str] = []
        game_active = is_fullscreen_game_active()
        mode = get_proactive_mode()
        for event in events:
            if not isinstance(event, dict):
                continue
            event_id = str(event.get("id", "")).strip()
            if event.get("type") == "direct_message":
                phone = re.sub(r"[^\d]", "", str(event.get("phone", "")))
                sender = str(event.get("sender", "")).strip() or "Contact"
                folded_sender = sender.casefold()
                is_vip = False
                for vip in vips:
                    vip_digits = re.sub(r"[^\d]", "", str(vip))
                    vip_folded = str(vip).strip().casefold()
                    if (phone and vip_digits and (phone in vip_digits or vip_digits in phone)) or (
                        len(vip_folded) >= 2 and (vip_folded in folded_sender or folded_sender in vip_folded)
                    ):
                        is_vip = True
                        break
                if is_vip:
                    kind = "voice note" if event.get("hasAudio") else "text message"
                    if game_active or mode == "quiet":
                        message = f"[WHATSAPP_VIP_ALERT] VIP WhatsApp {kind} from {sender} (do NOT read content; speak <=5 words only)."
                    else:
                        message = f"[WHATSAPP_VIP_ALERT] WhatsApp {kind} arrived from {sender}; ask if Sir wants it read or summarized."
                    if enqueue_suggestion(message):
                        processed["alerts"] += 1
                        if event_id:
                            ack_ids.append(event_id)
                elif event_id:
                    ack_ids.append(event_id)
            elif event.get("type") == "self_command":
                command = str(event.get("commandText", "")).strip()
                folded = command.casefold()
                if command:
                    prayer_or_urgent = any(
                        cue in folded
                        for cue in ("prayer", "صلاة", "فجر", "ظهر", "عصر", "مغرب", "عشاء", "امتحان", "deadline")
                    )
                    reminder_cue = prayer_or_urgent or any(
                        cue in folded for cue in ("فكرني", "ذكرني", "remind")
                    )
                    try:
                        minutes_match = re.search(r"(?:بعد\s*)?(\d+)\s*(?:دقيقة|دقائق|min|minutes?|hours?|ساعات?|ساعة)", folded)
                        if minutes_match:
                            value = int(minutes_match.group(1))
                            minutes = value * 60 if any(u in minutes_match.group(0) for u in ("hour", "ساع")) else value
                            from modules.core.local_reminder import schedule_local_reminder

                            schedule_local_reminder(
                                minutes,
                                command,
                                priority="high" if prayer_or_urgent else "normal",
                            )
                        else:
                            from modules.core.companion_notebook import save_commitment

                            save_commitment(
                                command,
                                category="reminder" if reminder_cue else "whatsapp_note",
                                next_step="Review or complete this item from WhatsApp self-chat.",
                            )
                        processed["commands"] += 1
                    except Exception:
                        pass
                if event_id:
                    ack_ids.append(event_id)
        if ack_ids:
            ack_events(ack_ids)
        processed["checked"] = True
    except Exception:
        processed["checked"] = True
    return processed


def _work_dir() -> Path:
    root = Path(__file__).resolve().parent
    return Path(os.environ.get("JARVIS_WORK_DIR") or root / "work").expanduser().resolve()


def is_fullscreen_game_active(app_title: str | None = None) -> bool:
    title = str(app_title if app_title is not None else get_active_app_name()).strip().casefold()
    return any(game in title for game in _GAME_TITLES)


def timer_followup_announcement(reminder_text: str, proactive_mode: str, game_active: bool) -> str:
    if game_active:
        return (
            f"System Event: Reminder follow-up: '{reminder_text}'. "
            "Speak ONLY a crisp 4–6 word alert in the user's language, under 3 seconds. "
            "No greeting, explanation, question, or extra chatter."
        )
    if proactive_mode == "quiet":
        return (
            f"System Event: Reminder follow-up: '{reminder_text}'. "
            "Speak no more than six words, with no greeting or extra chatter."
        )
    return (
        f"System Event: Reminder follow-up: '{reminder_text}'. "
        "Speak in at most two short sentences, under 8 seconds total. "
        "Ask Sir to say 'تم / صليت' when finished or 'أجّل 10 دقائق' to snooze."
    )


def get_proactive_mode() -> str:
    try:
        from dashboard.settings import _load_settings

        mode = str(_load_settings().get("proactive_mode", "balanced")).strip().lower()
        return mode if mode in {"balanced", "quiet"} else "balanced"
    except (ImportError, OSError, TypeError, ValueError):
        return "balanced"


def set_proactive_mode(mode: str) -> dict[str, Any]:
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in {"balanced", "quiet"}:
        return {"ok": False, "error": "mode must be balanced or quiet."}
    try:
        from dashboard.settings import _load_settings, _save_settings

        settings = _load_settings()
        settings["proactive_mode"] = clean_mode
        _save_settings(settings)
        return {"ok": True, "proactive_mode": clean_mode}
    except (ImportError, OSError, TypeError, ValueError) as exc:
        return {"ok": False, "error": f"Could not save proactive mode ({type(exc).__name__})."}


def _read_proactive_state() -> dict[str, Any]:
    path = _work_dir() / "proactive-state.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_proactive_state(value: dict[str, Any]) -> None:
    path = _work_dir() / "proactive-state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def maybe_enqueue_startup_briefing() -> dict[str, Any]:
    if get_proactive_mode() != "balanced":
        return {"ok": True, "queued": False, "reason": "quiet_mode"}
    if is_fullscreen_game_active():
        return {"ok": True, "queued": False, "reason": "game_active"}
    try:
        from modules.core.companion_notebook import build_companion_briefing

        briefing = build_companion_briefing()
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
        return {"ok": False, "queued": False, "error": f"Could not build briefing ({type(exc).__name__})."}
    if not briefing.get("awaiting_reminders") and not briefing.get("open_commitments"):
        return {"ok": True, "queued": False, "reason": "nothing_pending"}
    now = time.time()
    with _state_lock:
        state = _read_proactive_state()
        try:
            last_briefing_at = float(state.get("last_briefing_at", 0) or 0)
        except (TypeError, ValueError):
            last_briefing_at = 0
        if now - last_briefing_at < 6 * 60 * 60:
            return {"ok": True, "queued": False, "reason": "throttled"}
        details = [
            f"Reminder awaiting confirmation: {item.get('message', '')}"
            for item in briefing.get("awaiting_reminders", [])[:2]
        ]
        details.extend(
            f"Open commitment: {item.get('title', '')}"
            + (f"; due {item['due_text']}" if item.get("due_text") else "")
            + (f"; next step {item['next_step']}" if item.get("next_step") else "")
            for item in briefing.get("open_commitments", [])[:3]
        )
        if briefing.get("interest_radar"):
            headline = briefing["interest_radar"].get("title", "")
            if headline:
                details.append(f"Interest update: {headline}")
        message = f"[SMART_BRIEFING] {briefing.get('summary', '')}. {'; '.join(details)}"
        previous_value = state.get("last_briefing_at")
        state["last_briefing_at"] = now
        try:
            _write_proactive_state(state)
        except OSError as exc:
            return {"ok": False, "queued": False, "error": f"Could not persist briefing time ({type(exc).__name__})."}
        if not enqueue_suggestion(message):
            if previous_value is None:
                state.pop("last_briefing_at", None)
            else:
                state["last_briefing_at"] = previous_value
            try:
                _write_proactive_state(state)
            except OSError as exc:
                print(f"[proactive] Could not roll back briefing time: {type(exc).__name__}")
            return {"ok": False, "queued": False, "error": "Suggestion queue is unavailable."}
    return {"ok": True, "queued": True, "briefing": briefing}


def _check_session_break() -> bool:
    global _last_break_nudge_at
    if get_proactive_mode() != "balanced" or is_fullscreen_game_active():
        return False
    now = time.monotonic()
    previous = _last_break_nudge_at if _last_break_nudge_at is not None else _session_started_at
    if now - previous < 2 * 60 * 60:
        return False
    if not enqueue_suggestion("[BREAK_NUDGE] You have been working for two hours; consider taking a short break."):
        return False
    _last_break_nudge_at = now
    return True

# ------------------------------------------------------------------ QUEUE INTERFACE

def set_suggestion_queue(q: asyncio.Queue[str], loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Called once by main.py to wire up the thread-safe injection channel."""
    global _suggestion_queue, _suggestion_loop
    _suggestion_queue = q
    try:
        _suggestion_loop = loop or asyncio.get_running_loop()
    except RuntimeError:
        _suggestion_loop = loop


def enqueue_suggestion(message: str) -> bool:
    """Schedule a message on the Live event loop from any thread."""
    queue = _suggestion_queue
    loop = _suggestion_loop
    if queue is None or loop is None or loop.is_closed() or not loop.is_running():
        return False

    def put() -> None:
        try:
            queue.put_nowait(str(message))
        except asyncio.QueueFull:
            print("[proactive] suggestion queue is full; event dropped")

    try:
        loop.call_soon_threadsafe(put)
        return True
    except RuntimeError:
        return False


def _can_fire(topic: str) -> bool:
    """True if enough time has passed since this topic last fired."""
    with _lock:
        return (time.time() - _last_fired[topic]) >= MIN_GAP_SECONDS


def _fire(topic: str, message: str) -> None:
    """Enqueue a proactive message for Jarvis to speak."""
    if not PROACTIVE_ENABLED:
        return
    if not _can_fire(topic):
        return
    with _lock:
        _last_fired[topic] = time.time()
    if enqueue_suggestion(message):
        print(f"[proactive] fired topic='{topic}': {message[:80]}")


# ------------------------------------------------------------------ SUGGESTION RULES

def _check_app_context(active_app: str) -> None:
    """Check app context - hardcoded dumb spam prompts removed."""
    pass


def _check_time_context() -> None:
    """Check time context - hardcoded dumb spam prompts removed."""
    pass


def _check_routine_triggers() -> None:
    """Fire due time-based routines from the routines engine."""
    try:
        from routines_engine import get_due_routines, format_steps, mark_routine_ran
        due = get_due_routines()
        for routine in due:
            topic = f"routine_{routine['name']}"
            desc = routine.get("description", routine["name"])
            msg = f"[ROUTINE_AUTO] {format_steps(routine)}"
            _fire(topic, msg)
            mark_routine_ran(routine["name"])
    except Exception as e:
        print(f"[proactive] routine check error: {e}")


# ------------------------------------------------------------------ BACKGROUND WATCHER

def _get_active_app() -> str:
    """Get the current foreground window title (non-blocking, best-effort)."""
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
        if length == 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value
    except Exception:
        return ""


def _watcher_loop() -> None:
    """Background thread: check context every CHECK_INTERVAL seconds."""
    global _active_app_cache
    from modules.core.gaming_mode import skip_if_enabled
    while True:
        if skip_if_enabled("proactive_watcher"):
            # A frozen cache would make is_fullscreen_game_active() report the
            # pre-gaming window; empty it so callers read the live foreground.
            _active_app_cache = ""
            time.sleep(CHECK_INTERVAL)
            continue
        try:
            app = _get_active_app()
            if app != _active_app_cache:
                _active_app_cache = app
                if app:
                    # App just switched — check for routine triggers
                    try:
                        from routines_engine import get_engine
                        app_routines = get_engine().get_app_routines(app)
                        for routine in app_routines:
                            topic = f"app_routine_{routine['name']}"
                            msg = f"[ROUTINE_AUTO] {get_engine().format_steps_for_jarvis(routine)}"
                            _fire(topic, msg)
                            get_engine().mark_ran(routine["name"])
                    except Exception:
                        pass

            # Always check app context and time
            if app:
                _check_app_context(app)
            _check_time_context()
            _check_routine_triggers()
            _check_whatsapp_companion_events()
            maybe_enqueue_startup_briefing()
            _check_session_break()

        except Exception as exc:
            print(f"[proactive] watcher error: {exc}")

        time.sleep(CHECK_INTERVAL)


_watcher_thread: threading.Thread | None = None


def start_proactive_watcher() -> None:
    """Start the background proactive watcher thread (call once from main.py)."""
    global _watcher_thread
    if not PROACTIVE_ENABLED:
        print("[proactive] disabled via JARVIS_PROACTIVE=0")
        return
    if _watcher_thread and _watcher_thread.is_alive():
        return
    _watcher_thread = threading.Thread(target=_watcher_loop, daemon=True, name="JarvisProactive")
    _watcher_thread.start()
    print("[proactive] watcher started")


def get_active_app_name() -> str:
    """Public helper: current foreground window title."""
    return _active_app_cache or _get_active_app()
