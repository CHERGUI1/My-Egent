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
import os
import time
import threading
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Callable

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
    while True:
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
