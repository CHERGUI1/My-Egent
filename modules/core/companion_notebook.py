"""Local SQLite notebook for commitments and resume checkpoints."""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_DB_LOCK = threading.RLock()


def _database_path() -> Path:
    root = Path(__file__).resolve().parents[2]
    return Path(os.environ.get("JARVIS_WORK_DIR") or root / "work").expanduser().resolve() / "companion-notebook.sqlite3"


def _connect() -> sqlite3.Connection:
    path = _database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 10000")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS commitments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            category TEXT NOT NULL,
            due_text TEXT NOT NULL DEFAULT '',
            related_path TEXT NOT NULL DEFAULT '',
            next_step TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS commitments_status_updated
            ON commitments(status, updated_at DESC);
        CREATE TABLE IF NOT EXISTS checkpoints (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain TEXT NOT NULL,
            title TEXT NOT NULL,
            path TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            next_step TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS checkpoints_created
            ON checkpoints(created_at DESC);
        """
    )
    return connection


@contextmanager
def _database() -> Iterator[sqlite3.Connection]:
    connection = _connect()
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def save_commitment(
    title: str,
    category: str = "project",
    due_text: str = "",
    related_path: str = "",
    next_step: str = "",
) -> dict[str, Any]:
    clean_title = str(title or "").strip()
    if not clean_title:
        return {"ok": False, "error": "A commitment title is required."}
    now = _now()
    with _DB_LOCK, _database() as connection:
        existing = connection.execute(
            "SELECT id FROM commitments WHERE status = 'open' AND lower(title) = lower(?) ORDER BY id DESC LIMIT 1",
            (clean_title,),
        ).fetchone()
        if existing:
            commitment_id = int(existing["id"])
            connection.execute(
                """UPDATE commitments SET title = ?, category = ?, due_text = ?,
                   related_path = ?, next_step = ?, updated_at = ? WHERE id = ?""",
                (clean_title, str(category or "project").strip(), str(due_text or "").strip(),
                 str(related_path or "").strip(), str(next_step or "").strip(), now, commitment_id),
            )
        else:
            cursor = connection.execute(
                """INSERT INTO commitments
                   (title, category, due_text, related_path, next_step, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'open', ?, ?)""",
                (clean_title, str(category or "project").strip(), str(due_text or "").strip(),
                 str(related_path or "").strip(), str(next_step or "").strip(), now, now),
            )
            commitment_id = int(cursor.lastrowid)
        row = connection.execute("SELECT * FROM commitments WHERE id = ?", (commitment_id,)).fetchone()
    return {"ok": True, "commitment": _dict(row)}


def update_commitment(
    id_or_query: str,
    status: str = "done",
    next_step: str = "",
) -> dict[str, Any]:
    clean_status = str(status or "").strip().lower()
    if clean_status not in {"open", "done", "deleted"}:
        return {"ok": False, "error": "status must be open, done, or deleted."}
    query = str(id_or_query or "").strip()
    if not query:
        return {"ok": False, "error": "A commitment id or title query is required."}
    with _DB_LOCK, _database() as connection:
        if query.isdigit():
            row = connection.execute("SELECT * FROM commitments WHERE id = ?", (int(query),)).fetchone()
        else:
            row = connection.execute(
                """SELECT * FROM commitments
                   WHERE lower(title) LIKE lower(?) ORDER BY updated_at DESC, id DESC LIMIT 1""",
                (f"%{query}%",),
            ).fetchone()
        if row is None:
            return {"ok": False, "error": "No matching commitment was found."}
        connection.execute(
            "UPDATE commitments SET status = ?, next_step = ?, updated_at = ? WHERE id = ?",
            (clean_status, str(next_step or row["next_step"] or "").strip(), _now(), int(row["id"])),
        )
        updated = connection.execute("SELECT * FROM commitments WHERE id = ?", (int(row["id"]),)).fetchone()
    return {"ok": True, "commitment": _dict(updated)}


def list_commitments(status: str = "open", limit: int = 20) -> list[dict[str, Any]]:
    clean_status = str(status or "").strip().lower()
    if clean_status not in {"open", "done", "deleted", "all"}:
        clean_status = "open"
    try:
        row_limit = max(1, min(100, int(limit)))
    except (TypeError, ValueError):
        row_limit = 20
    with _DB_LOCK, _database() as connection:
        if clean_status == "all":
            rows = connection.execute(
                "SELECT * FROM commitments ORDER BY updated_at DESC, id DESC LIMIT ?",
                (row_limit,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM commitments WHERE status = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
                (clean_status, row_limit),
            ).fetchall()
    return [dict(row) for row in rows]


def save_checkpoint(
    domain: str,
    title: str,
    path: str = "",
    detail: str = "",
    next_step: str = "",
) -> dict[str, Any]:
    clean_domain = str(domain or "").strip()
    clean_title = str(title or "").strip()
    if not clean_domain or not clean_title:
        return {"ok": False, "error": "Checkpoint domain and title are required."}
    with _DB_LOCK, _database() as connection:
        cursor = connection.execute(
            """INSERT INTO checkpoints (domain, title, path, detail, next_step, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (clean_domain, clean_title, str(path or "").strip(), str(detail or "").strip(),
             str(next_step or "").strip(), _now()),
        )
        row = connection.execute("SELECT * FROM checkpoints WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return {"ok": True, "checkpoint": _dict(row)}


def get_latest_checkpoints(limit: int = 5) -> list[dict[str, Any]]:
    try:
        row_limit = max(1, min(50, int(limit)))
    except (TypeError, ValueError):
        row_limit = 5
    with _DB_LOCK, _database() as connection:
        rows = connection.execute(
            "SELECT * FROM checkpoints ORDER BY created_at DESC, id DESC LIMIT ?",
            (row_limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def _unread_interest_headline() -> dict[str, Any] | None:
    try:
        from interest_radar import get_unread_interest_headlines

        headlines = get_unread_interest_headlines(1)
        if isinstance(headlines, list) and headlines:
            first = headlines[0]
            return dict(first) if isinstance(first, dict) else {"title": str(first)}
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return None
    return None


def build_companion_briefing(include_radar: bool = True) -> dict[str, Any]:
    """Build a concise local-only briefing without invoking an LLM."""
    from modules.core.local_reminder import list_local_reminders

    all_reminders = list_local_reminders()
    reminders = [
        row for row in all_reminders
        if row.get("state") == "awaiting_confirmation"
    ]
    scheduled_reminders = [
        row for row in all_reminders
        if row.get("state") == "scheduled"
    ]
    commitments = list_commitments("open", 5)
    checkpoints = get_latest_checkpoints(1)
    where_we_left_off = checkpoints[0] if checkpoints else None
    radar = _unread_interest_headline() if include_radar else None
    sections = []
    if reminders:
        sections.append(f"{len(reminders)} reminder(s) awaiting confirmation")
    if scheduled_reminders:
        sections.append(f"{len(scheduled_reminders)} scheduled upcoming reminder(s)")
    if commitments:
        sections.append(f"{len(commitments)} open commitment(s)")
    if where_we_left_off:
        sections.append(f"last worked on {where_we_left_off['title']}")
    if radar:
        sections.append(f"interest update: {radar.get('title', 'new headline')}")
    summary = "; ".join(sections) if sections else "No reminders or open commitments need attention."
    return {
        "ok": True,
        "awaiting_reminders": reminders,
        "scheduled_reminders": scheduled_reminders,
        "open_commitments": commitments,
        "where_we_left_off": where_we_left_off,
        "interest_radar": radar,
        "summary": summary,
    }
