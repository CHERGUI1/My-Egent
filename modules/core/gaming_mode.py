"""Gaming mode: one persisted switch that pauses non-essential background work.

Single source of truth for "should heavy background loops run right now?".
State lives in ``work/gaming_mode.json`` so the voice process, the dashboard
process and tools all agree, and the mode survives a restart.

What gaming mode pauses (each loop calls ``is_enabled()`` itself):
  interest radar, proactive watcher, conversation digest + memory extractor,
  daily health report, phone-inbox polling.

What it deliberately never touches: the voice session, Telegram bots, the
security email watcher, TV control, and local reminders/timers.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from modules.core.background_log import log_background_event

_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"mtime": None, "path": None, "enabled": False}

PAUSED_COMPONENTS = (
    "interest_radar",
    "proactive_watcher",
    "conversation_digest",
    "memory_extractor",
    "daily_health_report",
    "phone_inbox_watcher",
)


def _work_dir() -> Path:
    root = Path(__file__).resolve().parents[2]
    return Path(os.environ.get("JARVIS_WORK_DIR") or root / "work").expanduser().resolve()


def _state_path() -> Path:
    return _work_dir() / "gaming_mode.json"


def _read_state() -> dict[str, Any]:
    try:
        value = json.loads(_state_path().read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def is_enabled() -> bool:
    """Cheap check (one stat call when unchanged); safe from any thread."""
    path = _state_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = None
    with _LOCK:
        if _CACHE["path"] == str(path) and _CACHE["mtime"] == mtime:
            return bool(_CACHE["enabled"])
        enabled = bool(_read_state().get("enabled")) if mtime is not None else False
        _CACHE.update(path=str(path), mtime=mtime, enabled=enabled)
        return enabled


def get_status() -> dict[str, Any]:
    state = _read_state()
    enabled = is_enabled()
    return {
        "ok": True,
        "gaming_mode": enabled,
        "since": state.get("since") if enabled else None,
        "source": state.get("source") if enabled else None,
        "paused": list(PAUSED_COMPONENTS) if enabled else [],
    }


_PRIORITY_LOCK = threading.Lock()
_APPLIED_LOW_PRIORITY: bool | None = None


def sync_process_priority(enabled: bool | None = None) -> bool:
    """Lower this process to BELOW_NORMAL on Windows during Gaming Mode so games get CPU priority."""
    global _APPLIED_LOW_PRIORITY
    want_low = is_enabled() if enabled is None else bool(enabled)
    with _PRIORITY_LOCK:
        if _APPLIED_LOW_PRIORITY is want_low:
            return want_low
        try:
            import psutil

            proc = psutil.Process()
            if os.name == "nt":
                target = psutil.BELOW_NORMAL_PRIORITY_CLASS if want_low else psutil.NORMAL_PRIORITY_CLASS
                proc.nice(target)
            else:
                proc.nice(10 if want_low else 0)
            _APPLIED_LOW_PRIORITY = want_low
            log_background_event(
                "gaming_mode",
                "priority_lowered" if want_low else "priority_restored",
                detail=f"pid={os.getpid()}",
            )
        except Exception:
            pass
    return want_low


def set_enabled(enabled: bool, source: str = "unknown") -> dict[str, Any]:
    """Persist the mode (atomic replace) and log the transition."""
    enabled = bool(enabled)
    previous = is_enabled()
    path = _state_path()
    payload = {
        "enabled": enabled,
        "since": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": str(source or "unknown")[:40],
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        log_background_event("gaming_mode", "save_failed", ok=False, detail=f"{type(exc).__name__}: {exc}")
        return {"ok": False, "error": f"Could not save gaming mode ({type(exc).__name__})."}
    with _LOCK:
        _CACHE["mtime"] = None  # force re-read on next is_enabled()
    sync_process_priority(enabled)
    log_background_event(
        "gaming_mode",
        "enabled" if enabled else "disabled",
        detail=f"source={payload['source']} changed={previous != enabled}",
        data={"paused": list(PAUSED_COMPONENTS) if enabled else []},
    )
    return get_status()


def skip_if_enabled(component: str) -> bool:
    """Gate helper for loops. Returns True when the caller must skip this cycle.

    Logs once per pause/resume transition per component, not once per cycle.
    """
    paused = is_enabled()
    sync_process_priority(paused)
    with _LOCK:
        was_paused = component in _SKIPPING
        if paused and not was_paused:
            _SKIPPING.add(component)
            transition = "paused"
        elif not paused and was_paused:
            _SKIPPING.discard(component)
            transition = "resumed"
        else:
            transition = ""
    if transition:
        log_background_event("gaming_mode", f"{component}_{transition}")
    return paused


_SKIPPING: set[str] = set()
