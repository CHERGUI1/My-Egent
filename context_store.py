"""Small local context store for Jarvis.

SQLite keeps durable preferences, compact memories, task state, and verified
tool outcomes without running a local model or scanning the whole disk.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DB_PATH = Path(os.environ.get("JARVIS_WORK_DIR") or Path(__file__).resolve().parent / "work").expanduser().resolve() / "jarvis-context.sqlite3"
_LOCK = threading.RLock()
_SECRET_PATTERN = re.compile(r"(?:AIza[0-9A-Za-z_-]{12,}|AQ\.[0-9A-Za-z_-]{12,}|sk-or-[0-9A-Za-z_-]{12,}|password\s*=|api[_-]?key\s*=)", re.IGNORECASE)


def _db_path() -> Path:
    env_dir = os.environ.get("JARVIS_WORK_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve() / "jarvis-context.sqlite3"
    return DB_PATH


def _connect() -> sqlite3.Connection:
    db_file = _db_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_file, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS memories (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      kind TEXT NOT NULL,
      key TEXT NOT NULL,
      value TEXT NOT NULL,
      importance INTEGER NOT NULL DEFAULT 50,
      updated_at REAL NOT NULL
    );
    CREATE UNIQUE INDEX IF NOT EXISTS memories_kind_key ON memories(kind, key);
    CREATE TABLE IF NOT EXISTS learned_aliases (
      domain TEXT NOT NULL,
      alias_norm TEXT NOT NULL,
      raw_alias TEXT NOT NULL,
      canonical TEXT NOT NULL,
      note TEXT NOT NULL DEFAULT '',
      hits INTEGER NOT NULL DEFAULT 1,
      updated_at REAL NOT NULL,
      PRIMARY KEY(domain, alias_norm)
    );
    CREATE TABLE IF NOT EXISTS events (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      kind TEXT NOT NULL,
      summary TEXT NOT NULL,
      ok INTEGER,
      details TEXT,
      created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS tasks (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      title TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'active',
      details TEXT,
      updated_at REAL NOT NULL
    );
    """)
    return conn


def remember(key: str, value: Any, *, kind: str = "preference", importance: int = 50) -> None:
    encoded = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    with _LOCK, _connect() as conn:
        conn.execute("""INSERT INTO memories(kind,key,value,importance,updated_at)
          VALUES(?,?,?,?,?) ON CONFLICT(kind,key) DO UPDATE SET value=excluded.value,
          importance=excluded.importance,updated_at=excluded.updated_at""",
          (kind, key, encoded, max(0, min(100, int(importance))), time.time()))


def normalize_alias_key(raw: str) -> str:
    cleaned = re.sub(r"^(?:تطبيق|برنامج|لعبة|مشغل|مجلد|ملف|روم|قناة)\s+", "", str(raw or "").strip().casefold())
    cleaned = re.sub(r"\s+(?:app|application|game|folder)$", "", cleaned)
    cleaned = re.sub(r"[^\w\u0600-\u06ff]+", " ", cleaned, flags=re.UNICODE)
    return " ".join(cleaned.split())


def learn_correction(
    domain: str,
    heard_or_alias: str,
    canonical: str,
    note: str = "",
) -> dict[str, Any]:
    """Persist a user-confirmed correction, phonetic alias, or behavioral rule."""
    clean_domain = re.sub(r"[^a-z0-9_]", "", str(domain or "general").strip().lower()) or "general"
    raw_alias = " ".join(str(heard_or_alias or "").strip().split())[:120]
    clean_canonical = " ".join(str(canonical or "").strip().split())[:260]
    clean_note = " ".join(str(note or "").strip().split())[:300]
    if not raw_alias or not clean_canonical:
        return {"ok": False, "error": "Both heard_or_alias and canonical target are required."}
    if _SECRET_PATTERN.search(f"{raw_alias} {clean_canonical} {clean_note}"):
        return {"ok": False, "error": "Refusing to store credentials or secret tokens in learned corrections."}
    alias_norm = normalize_alias_key(raw_alias)
    if not alias_norm:
        return {"ok": False, "error": "Alias contains no usable characters."}
    now = time.time()
    with _LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO learned_aliases(domain, alias_norm, raw_alias, canonical, note, hits, updated_at)
            VALUES(?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(domain, alias_norm) DO UPDATE SET
              raw_alias=excluded.raw_alias,
              canonical=excluded.canonical,
              note=CASE WHEN excluded.note != '' THEN excluded.note ELSE learned_aliases.note END,
              hits=learned_aliases.hits + 1,
              updated_at=excluded.updated_at
            """,
            (clean_domain, alias_norm, raw_alias, clean_canonical, clean_note, now),
        )
    summary = f"[{clean_domain}] '{raw_alias}' -> '{clean_canonical}'" + (f" ({clean_note})" if clean_note else "")
    remember(f"{clean_domain}:{alias_norm}", summary, kind="learned_correction", importance=95)
    return {
        "ok": True,
        "domain": clean_domain,
        "heard_or_alias": raw_alias,
        "canonical": clean_canonical,
        "message": f"Learned permanently ({clean_domain}): '{raw_alias}' -> '{clean_canonical}'.",
    }


def resolve_learned_alias(domain: str, query: str) -> str | None:
    """Fast deterministic lookup of a previously learned alias in a domain."""
    clean_domain = re.sub(r"[^a-z0-9_]", "", str(domain or "general").strip().lower()) or "general"
    alias_norm = normalize_alias_key(query)
    if not alias_norm:
        return None
    with _LOCK, _connect() as conn:
        row = conn.execute(
            "SELECT canonical FROM learned_aliases WHERE domain IN (?, 'general') AND alias_norm=? ORDER BY CASE WHEN domain=? THEN 0 ELSE 1 END, updated_at DESC LIMIT 1",
            (clean_domain, alias_norm, clean_domain),
        ).fetchone()
    return str(row["canonical"]) if row else None


def recent_context(limit: int = 12) -> str:
    with _LOCK, _connect() as conn:
        corrections = conn.execute(
            "SELECT key, value FROM memories WHERE kind='learned_correction' ORDER BY updated_at DESC LIMIT 12"
        ).fetchall()
        rows = conn.execute(
            "SELECT kind, key, value FROM memories WHERE kind != 'learned_correction' ORDER BY importance DESC, updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        events = conn.execute("SELECT kind,summary,ok FROM events ORDER BY id DESC LIMIT 8").fetchall()
        tasks = conn.execute("SELECT title,status FROM tasks WHERE status IN ('active','waiting') ORDER BY updated_at DESC LIMIT 8").fetchall()
    lines = [f"- learned_correction: {c['value']}" for c in corrections]
    lines += [f"- {r['kind']} {r['key']}: {r['value']}" for r in rows]
    lines += [f"- recent {e['kind']} ({'success' if e['ok'] else 'failure' if e['ok'] is not None else 'pending'}): {e['summary']}" for e in reversed(events)]
    lines += [f"- active task ({t['status']}): {t['title']}" for t in tasks]
    return "\n".join(lines)


def record_event(kind: str, summary: str, ok: bool | None, details: Any = None) -> None:
    with _LOCK, _connect() as conn:
        conn.execute("INSERT INTO events(kind,summary,ok,details,created_at) VALUES(?,?,?,?,?)",
                     (kind, summary[:500], None if ok is None else int(ok), json.dumps(details, ensure_ascii=False)[:4000] if details is not None else None, time.time()))


def upsert_task(title: str, status: str = "active", details: Any = None) -> int:
    with _LOCK, _connect() as conn:
        row = conn.execute("SELECT id FROM tasks WHERE title=? AND status IN ('active','waiting') ORDER BY id DESC LIMIT 1", (title[:300],)).fetchone()
        payload = json.dumps(details, ensure_ascii=False) if details is not None else None
        if row:
            conn.execute("UPDATE tasks SET status=?,details=?,updated_at=? WHERE id=?", (status, payload, time.time(), row["id"]))
            return int(row["id"])
        cur = conn.execute("INSERT INTO tasks(title,status,details,updated_at) VALUES(?,?,?,?)", (title[:300], status, payload, time.time()))
        return int(cur.lastrowid)


def search_memories(query: str, limit: int = 6) -> list[dict[str, Any]]:
    """Search stored long-term memories matching key or value tokens."""
    tokens = [t.strip().lower() for t in query.split() if len(t.strip()) > 2]
    if not tokens:
        tokens = [query.strip().lower()]
    
    with _LOCK, _connect() as conn:
        all_rows = conn.execute("SELECT kind, key, value, importance, updated_at FROM memories ORDER BY importance DESC, updated_at DESC").fetchall()
    
    scored = []
    for r in all_rows:
        text = f"{r['kind']} {r['key']} {r['value']}".lower()
        score = sum(1 for tok in tokens if tok in text)
        if score > 0:
            scored.append((score, dict(r)))
    
    scored.sort(key=lambda x: (x[0], x[1]["importance"]), reverse=True)
    return [item[1] for item in scored[:limit]]


def list_memories(kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """List all stored long-term memories."""
    with _LOCK, _connect() as conn:
        if kind:
            rows = conn.execute("SELECT kind, key, value, importance, updated_at FROM memories WHERE kind=? ORDER BY importance DESC, updated_at DESC LIMIT ?", (kind, limit)).fetchall()
        else:
            rows = conn.execute("SELECT kind, key, value, importance, updated_at FROM memories ORDER BY importance DESC, updated_at DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def delete_memory(key: str, kind: str = "fact") -> bool:
    """Delete a memory by key."""
    with _LOCK, _connect() as conn:
        cur = conn.execute("DELETE FROM memories WHERE key=? AND kind=?", (key, kind))
        return cur.rowcount > 0


def initialise() -> None:
    with _LOCK:
        conn = _connect()
        conn.close()


def remember_defaults(values: dict[str, Any]) -> None:
    """Persist non-secret runtime preferences for continuity across restarts."""
    for key, value in values.items():
        if value not in (None, ""):
            remember(key, value, kind="preference", importance=70)
