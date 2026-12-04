"""Local, durable transcript of JARVIS user and assistant exchanges."""
from __future__ import annotations

import sqlite3
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

DB_PATH = Path(os.environ.get("JARVIS_WORK_DIR") or Path(__file__).resolve().parent / "work").expanduser().resolve() / "jarvis-conversations.sqlite3"
_LOCK = threading.RLock()
_REAPER_GUARD = threading.Lock()
_REAPER_STARTED = False


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS conversation_turns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_text TEXT NOT NULL,
        assistant_text TEXT NOT NULL DEFAULT '',
        channel TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'in_progress',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        legacy_task_id TEXT UNIQUE
    )""")
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversation_turns)")}
    if "source" not in columns:
        conn.execute("ALTER TABLE conversation_turns ADD COLUMN source TEXT NOT NULL DEFAULT 'user'")
    conn.execute("CREATE INDEX IF NOT EXISTS conversation_created_at ON conversation_turns(created_at DESC)")
    conn.execute("CREATE TABLE IF NOT EXISTS conversation_migrations (name TEXT PRIMARY KEY, applied_at REAL NOT NULL)")
    return conn


def begin_turn(user_text: str, channel: str, source: str = "user") -> int:
    now = time.time()
    with _LOCK, _connect() as conn:
        cursor = conn.execute(
            "INSERT INTO conversation_turns(user_text, assistant_text, channel, status, created_at, updated_at, source) VALUES(?, '', ?, 'in_progress', ?, ?, ?)",
            (str(user_text or "")[:20_000], str(channel or "voice")[:40], now, now, source if source in {"user", "event", "timer", "decision"} else "user"),
        )
        return int(cursor.lastrowid)


def begin_event_turn(event_text: str) -> int:
    value = str(event_text or "")
    source = "timer" if value.startswith("[TIMER_DUE]") else (
        "decision" if value.startswith(("[CODE_RESULT", "[CODE_REJECTED]", "[CODE_EXPIRED]", "[PENDING_", "[FOLDER_ACCESS_RESULT ")) else "event"
    )
    return begin_turn(value, "voice", source)


def save_partial_response(turn_id: int, assistant_text: str) -> None:
    """Persist the speech transcript accumulated so far without closing the turn."""
    with _LOCK, _connect() as conn:
        conn.execute(
            "UPDATE conversation_turns SET assistant_text=? WHERE id=? AND status='in_progress'",
            (str(assistant_text or "")[:40_000], int(turn_id)),
        )


def finish_turn(turn_id: int, assistant_text: str, status: str = "completed") -> None:
    allowed = {"completed", "failed", "awaiting_confirmation", "interrupted"}
    final_status = status if status in allowed else "completed"
    with _LOCK, _connect() as conn:
        conn.execute(
            "UPDATE conversation_turns SET assistant_text=?, status=?, updated_at=? WHERE id=? AND status='in_progress'",
            (str(assistant_text or "")[:40_000], final_status, time.time(), int(turn_id)),
        )


def reap_stale_turns(now: float | None = None, timeout_seconds: int = 60) -> int:
    """Close turns that have remained open past the response timeout."""
    cutoff = (time.time() if now is None else float(now)) - max(1, int(timeout_seconds))
    failure = "JARVIS response was not completed within 60 seconds."
    with _LOCK, _connect() as conn:
        cursor = conn.execute(
            "UPDATE conversation_turns SET assistant_text=CASE WHEN assistant_text='' THEN ? ELSE assistant_text || char(10) || char(10) || ? END, status='failed', updated_at=? WHERE status='in_progress' AND created_at<=?",
            (failure, failure, time.time(), cutoff),
        )
        return max(cursor.rowcount, 0)


def start_stale_turn_reaper() -> None:
    """Run stale-turn cleanup in each JARVIS process that owns conversations."""
    global _REAPER_STARTED
    with _REAPER_GUARD:
        if _REAPER_STARTED:
            return
        _REAPER_STARTED = True

    def _run() -> None:
        while True:
            try:
                reap_stale_turns(timeout_seconds=60)
            except Exception as exc:
                print(f"[conversation-history] stale-turn check failed: {type(exc).__name__}")
            time.sleep(5)

    threading.Thread(target=_run, name="conversation-history-reaper", daemon=True).start()


def list_turns(limit: int = 100, before_id: int | None = None) -> dict[str, Any]:
    count = max(1, min(int(limit), 300))
    with _LOCK, _connect() as conn:
        if before_id is not None and int(before_id) > 0:
            rows = conn.execute(
                "SELECT * FROM conversation_turns WHERE id < ? ORDER BY id DESC LIMIT ?",
                (int(before_id), count + 1),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM conversation_turns ORDER BY id DESC LIMIT ?", (count + 1,)
            ).fetchall()
    has_more = len(rows) > count
    rows = rows[:count]
    return {"ok": True, "has_more": has_more, "turns": [dict(row) for row in reversed(rows)]}


def recent_context_messages(limit: int = 12) -> list[dict[str, str]]:
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT user_text, assistant_text FROM conversation_turns WHERE status IN ('completed','awaiting_confirmation') ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 30)),),
        ).fetchall()
    messages: list[dict[str, str]] = []
    for row in reversed(rows):
        if row["user_text"]:
            messages.append({"role": "user", "text": str(row["user_text"])[:2_000]})
        if row["assistant_text"]:
            messages.append({"role": "assistant", "text": str(row["assistant_text"])[:2_000]})
    return messages[-30:]


def import_legacy_tasks(tasks: list[dict[str, Any]]) -> int:
    """Backfill the task history already persisted by the earlier panel."""
    imported = 0
    with _LOCK, _connect() as conn:
        if conn.execute("SELECT 1 FROM conversation_migrations WHERE name='legacy_task_history'").fetchone():
            return 0
        for task in tasks:
            if not isinstance(task, dict):
                continue
            legacy_id = str(task.get("id", "")).strip()
            user_text = str(task.get("request", "")).strip()
            if not legacy_id or not user_text:
                continue
            assistant_text = str(task.get("assistant_response", "") or "").strip()
            if not assistant_text:
                for event in reversed(task.get("events") or []):
                    detail = str(event.get("detail", ""))
                    if detail.startswith("JARVIS response:"):
                        assistant_text = detail[len("JARVIS response:"):].strip()
                        break
            stamp = str(task.get("created_at", ""))
            try:
                created = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                created = time.time()
            status = str(task.get("state", "completed"))
            if status not in {"completed", "failed", "awaiting_confirmation", "interrupted"}:
                status = "interrupted"
            cursor = conn.execute(
                "INSERT OR IGNORE INTO conversation_turns(user_text, assistant_text, channel, status, created_at, updated_at, legacy_task_id) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (user_text[:20_000], assistant_text[:40_000], str(task.get("channel", "voice"))[:40], status, created, created, legacy_id),
            )
            imported += max(cursor.rowcount, 0)
        conn.execute("INSERT OR REPLACE INTO conversation_migrations(name, applied_at) VALUES('legacy_task_history', ?)", (time.time(),))
    return imported
