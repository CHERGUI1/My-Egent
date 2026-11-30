"""Routines Engine — Jarvis learns and executes user-defined routines.

A routine is a named set of steps Jarvis runs automatically when:
  - A trigger condition fires (time-based, app-based, keyword-based)
  - The user explicitly runs it by name ("start streaming routine")

Routines are stored in work/jarvis-routines.json and survive restarts.

Usage:
    from routines_engine import RoutinesEngine
    engine = RoutinesEngine()
    engine.save_routine("streaming", steps=["open OBS", "open Steam", "open Discord"])
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROUTINES_FILE = Path(__file__).resolve().parent / "work" / "jarvis-routines.json"
_LOCK = threading.RLock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class RoutinesEngine:
    """Manages named routines with triggers and step lists."""

    def __init__(self, path: Path = ROUTINES_FILE) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_file()

    # ------------------------------------------------------------------ I/O

    def _ensure_file(self) -> None:
        if not self.path.exists():
            self.path.write_text("[]", encoding="utf-8")

    def _read(self) -> list[dict[str, Any]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []

    def _write(self, routines: list[dict[str, Any]]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(routines, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    # ------------------------------------------------------------------ CRUD

    def save_routine(
        self,
        name: str,
        steps: list[str],
        trigger: str = "manual",
        trigger_value: str = "",
        description: str = "",
    ) -> dict[str, Any]:
        """Create or update a named routine.

        Args:
            name: Unique identifier (e.g. "streaming", "morning", "gaming")
            steps: Ordered list of natural-language actions for Jarvis to run
            trigger: "manual" | "time" | "app_opened" | "keyword"
            trigger_value: For time: "HH:MM", for app: app name, for keyword: phrase
            description: Human-readable description shown in the panel
        """
        with _LOCK:
            routines = self._read()
            existing = next((r for r in routines if r["name"].lower() == name.lower()), None)
            routine = {
                "name": name,
                "description": description or f"Routine: {name}",
                "steps": steps,
                "trigger": trigger,
                "trigger_value": trigger_value,
                "enabled": True,
                "last_run": None,
                "created_at": existing.get("created_at", _now_iso()) if existing else _now_iso(),
                "updated_at": _now_iso(),
                "run_count": existing.get("run_count", 0) if existing else 0,
            }
            if existing:
                routines[routines.index(existing)] = routine
            else:
                routines.append(routine)
            self._write(routines)
        return routine

    def get_routine(self, name: str) -> dict[str, Any] | None:
        with _LOCK:
            routines = self._read()
        return next((r for r in routines if r["name"].lower() == name.lower()), None)

    def list_routines(self) -> list[dict[str, Any]]:
        with _LOCK:
            return self._read()

    def delete_routine(self, name: str) -> bool:
        with _LOCK:
            routines = self._read()
            new = [r for r in routines if r["name"].lower() != name.lower()]
            if len(new) == len(routines):
                return False
            self._write(new)
        return True

    def set_enabled(self, name: str, enabled: bool) -> bool:
        with _LOCK:
            routines = self._read()
            for r in routines:
                if r["name"].lower() == name.lower():
                    r["enabled"] = enabled
                    r["updated_at"] = _now_iso()
                    self._write(routines)
                    return True
        return False

    def mark_ran(self, name: str) -> None:
        with _LOCK:
            routines = self._read()
            for r in routines:
                if r["name"].lower() == name.lower():
                    r["last_run"] = _now_iso()
                    r["run_count"] = r.get("run_count", 0) + 1
                    self._write(routines)
                    return

    # ------------------------------------------------------------------ TRIGGER CHECK

    def get_due_time_routines(self) -> list[dict[str, Any]]:
        """Return enabled time-triggered routines whose time just fired (±1 min window)."""
        now = datetime.now()
        current_hhmm = now.strftime("%H:%M")
        due = []
        with _LOCK:
            routines = self._read()
        for r in routines:
            if not r.get("enabled"):
                continue
            if r.get("trigger") != "time":
                continue
            if r.get("trigger_value", "") != current_hhmm:
                continue
            # Avoid re-firing if already ran in this minute
            last = r.get("last_run")
            if last:
                try:
                    last_dt = datetime.fromisoformat(last)
                    if (time.time() - last_dt.timestamp()) < 90:
                        continue
                except Exception:
                    pass
            due.append(r)
        return due

    def get_app_routines(self, app_name: str) -> list[dict[str, Any]]:
        """Return enabled app-triggered routines that match the opened app."""
        lower = app_name.lower()
        with _LOCK:
            routines = self._read()
        return [
            r for r in routines
            if r.get("enabled")
            and r.get("trigger") == "app_opened"
            and r.get("trigger_value", "").lower() in lower
        ]

    def get_keyword_routines(self, text: str) -> list[dict[str, Any]]:
        """Return keyword-triggered routines matching text spoken by the user."""
        lower = text.lower()
        with _LOCK:
            routines = self._read()
        return [
            r for r in routines
            if r.get("enabled")
            and r.get("trigger") == "keyword"
            and r.get("trigger_value", "").lower() in lower
        ]

    def format_steps_for_jarvis(self, routine: dict[str, Any]) -> str:
        """Format routine steps as a single natural-language delegate_task request."""
        steps = routine.get("steps", [])
        name = routine.get("name", "unnamed")
        if not steps:
            return f"Run the '{name}' routine (no steps defined)."
        joined = " Then: ".join(steps)
        return f"Run the '{name}' routine in order: {joined}"


# Singleton
_engine: RoutinesEngine | None = None


def get_engine() -> RoutinesEngine:
    global _engine
    if _engine is None:
        _engine = RoutinesEngine()
    return _engine


# ------------------------------------------------------------------ convenience API

def save_routine(name: str, steps: list[str], trigger: str = "manual",
                 trigger_value: str = "", description: str = "") -> dict[str, Any]:
    return get_engine().save_routine(name, steps, trigger, trigger_value, description)


def list_routines() -> list[dict[str, Any]]:
    return get_engine().list_routines()


def get_routine(name: str) -> dict[str, Any] | None:
    return get_engine().get_routine(name)


def delete_routine(name: str) -> bool:
    return get_engine().delete_routine(name)


def mark_routine_ran(name: str) -> None:
    return get_engine().mark_ran(name)


def get_due_routines() -> list[dict[str, Any]]:
    return get_engine().get_due_time_routines()


def format_steps(routine: dict[str, Any]) -> str:
    return get_engine().format_steps_for_jarvis(routine)
