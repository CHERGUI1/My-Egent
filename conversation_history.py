"""Local, durable transcript of JARVIS user and assistant exchanges."""
from __future__ import annotations

import sqlite3
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

DB_PATH = Path(os.environ.get("JARVIS_WORK_DIR") or Path(__file__).resolve().parent / "work").expanduser().resolve() / "jarvis-conversations.sqlite3"
_LOCK = threading.RLock()
_REAPER_GUARD = threading.Lock()
_REAPER_STARTED = False
_ACTIVE_TOOL_TURNS: dict[int, float] = {}
_POST_TOOL_GRACE_UNTIL: dict[int, float] = {}
_MAX_ACTIVE_TOOL_SECONDS = 600.0
# Outcomes such as "request sent to site X, awaiting reply" were cut off at 300 characters.
TOOL_SUMMARY_MAX_CHARS = 800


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
        legacy_task_id TEXT UNIQUE,
        tool_summaries TEXT NOT NULL DEFAULT ''
    )""")
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversation_turns)")}
    if "source" not in columns:
        conn.execute("ALTER TABLE conversation_turns ADD COLUMN source TEXT NOT NULL DEFAULT 'user'")
    if "tool_summaries" not in columns:
        conn.execute("ALTER TABLE conversation_turns ADD COLUMN tool_summaries TEXT NOT NULL DEFAULT ''")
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
    clean_id = int(turn_id)
    with _LOCK, _connect() as conn:
        _ACTIVE_TOOL_TURNS.pop(clean_id, None)
        _POST_TOOL_GRACE_UNTIL.pop(clean_id, None)
        conn.execute(
            "UPDATE conversation_turns SET assistant_text=?, status=?, updated_at=? "
            "WHERE id=? AND (status='in_progress' OR (?='interrupted' AND status='failed'))",
            (str(assistant_text or "")[:40_000], final_status, time.time(), clean_id, final_status),
        )


_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_-]{20,}", re.IGNORECASE),
    re.compile(r"gsk_[0-9A-Za-z_-]{20,}", re.IGNORECASE),
    re.compile(r"sk-or-[0-9A-Za-z_-]{12,}", re.IGNORECASE),
    re.compile(r"sk-[0-9A-Za-z_-]{20,}", re.IGNORECASE),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"(?i)\b(api[_ -]?key|token|secret|password)\s*[:=]\s*[^\s,;}]+"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)\bgh[pousr]_[A-Za-z0-9_]{20,}"),
    re.compile(r"\b(?:xox[baprs]-)[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)


def redact_sensitive_text(value: str) -> str:
    """Redact common credentials before storing or forwarding text."""
    clean = str(value or "")
    for pattern in _SECRET_PATTERNS:
        clean = pattern.sub("[REDACTED]", clean)
    return clean


def _redact_tool_summary(value: str) -> str:
    clean = redact_sensitive_text(value)
    return " ".join(clean.split())


def append_tool_summary(turn_id: int | None, tool_name: str, result: Any) -> None:
    """Store one compact, redacted tool outcome on its conversation turn."""
    if turn_id is None:
        return
    try:
        import json

        if isinstance(result, dict):
            priority = ("message", "error", "_user_visible_outcome", "summary", "ok")
            ordered = {key: result[key] for key in priority if key in result}
            ordered.update((key, value) for key, value in result.items() if key not in ordered)
            result = ordered
        payload = json.dumps(result, ensure_ascii=False, default=str, separators=(",", ":"))
    except Exception:
        payload = str(result)
    summary = _redact_tool_summary(f"{str(tool_name or 'tool')}: {payload}")[:TOOL_SUMMARY_MAX_CHARS]
    if not summary:
        return
    clean_id = int(turn_id)
    with _LOCK, _connect() as conn:
        row = conn.execute("SELECT tool_summaries FROM conversation_turns WHERE id=?", (clean_id,)).fetchone()
        if not row:
            return
        current = str(row["tool_summaries"] or "")
        combined = f"{current}\n{summary}" if current else summary
        conn.execute(
            "UPDATE conversation_turns SET tool_summaries=?, updated_at=? WHERE id=?",
            (combined, time.time(), clean_id),
        )


def mark_turn_tool_active(
    turn_id: int | None,
    active: bool,
    *,
    now: float | None = None,
    post_tool_grace_seconds: int = 60,
) -> None:
    """Protect an in-progress turn from the 60s reaper while a long tool runs."""
    if turn_id is None:
        return
    clean_id = int(turn_id)
    ts = time.time() if now is None else float(now)
    with _LOCK:
        if active:
            _ACTIVE_TOOL_TURNS[clean_id] = ts
            _POST_TOOL_GRACE_UNTIL.pop(clean_id, None)
        else:
            _ACTIVE_TOOL_TURNS.pop(clean_id, None)
            _POST_TOOL_GRACE_UNTIL[clean_id] = ts + max(5, int(post_tool_grace_seconds))


def reap_stale_turns(now: float | None = None, timeout_seconds: int = 60) -> int:
    """Close turns that have remained open past the response timeout."""
    ts = time.time() if now is None else float(now)
    cutoff = ts - max(1, int(timeout_seconds))
    failure = "JARVIS response was not completed within 60 seconds."
    with _LOCK, _connect() as conn:
        expired_active = [tid for tid, started in _ACTIVE_TOOL_TURNS.items() if (ts - started) > _MAX_ACTIVE_TOOL_SECONDS]
        for tid in expired_active:
            _ACTIVE_TOOL_TURNS.pop(tid, None)
        expired_grace = [tid for tid, until in _POST_TOOL_GRACE_UNTIL.items() if until <= ts]
        for tid in expired_grace:
            _POST_TOOL_GRACE_UNTIL.pop(tid, None)
        protected_ids = sorted(set(_ACTIVE_TOOL_TURNS.keys()) | set(_POST_TOOL_GRACE_UNTIL.keys()))
        if protected_ids:
            placeholders = ",".join("?" for _ in protected_ids)
            cursor = conn.execute(
                f"UPDATE conversation_turns SET assistant_text=CASE WHEN assistant_text='' THEN ? ELSE assistant_text || char(10) || char(10) || ? END, status='failed', updated_at=? WHERE status='in_progress' AND created_at<=? AND id NOT IN ({placeholders})",
                (failure, failure, ts, cutoff, *protected_ids),
            )
        else:
            cursor = conn.execute(
                "UPDATE conversation_turns SET assistant_text=CASE WHEN assistant_text='' THEN ? ELSE assistant_text || char(10) || char(10) || ? END, status='failed', updated_at=? WHERE status='in_progress' AND created_at<=?",
                (failure, failure, ts, cutoff),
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


def _is_raw_tool_call_blob(text: str) -> bool:
    """Skip leaked `<tool_call>` or raw JSON tool-call blobs so history never trains future turns to repeat them."""
    stripped = str(text or "").strip()
    if not stripped:
        return False
    if "<tool_call>" in stripped.lower():
        return True
    return stripped.startswith("{") and stripped.endswith("}") and '"name"' in stripped and '"arguments"' in stripped


def recent_context_messages(limit: int = 12) -> list[dict[str, str]]:
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT user_text, assistant_text, tool_summaries FROM conversation_turns WHERE status IN ('completed','awaiting_confirmation','failed','interrupted') ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 30)),),
        ).fetchall()
    messages: list[dict[str, str]] = []
    for row in reversed(rows):
        if row["user_text"]:
            messages.append({"role": "user", "text": str(row["user_text"])[:2_000]})
        if row["assistant_text"] and not _is_raw_tool_call_blob(row["assistant_text"]):
            messages.append({"role": "assistant", "text": str(row["assistant_text"])[:2_000]})
        if row["tool_summaries"]:
            messages.append({"role": "assistant", "text": "Tool outcomes: " + str(row["tool_summaries"])})
    return messages[-30:]


def recent_dialogue_context(limit: int = 10, max_chars: int = 12_000) -> str:
    """Format recent real user turns, assistant speech, and tool outcomes under a hard character cap."""
    count = max(1, min(int(limit), 10))
    cap = max(500, min(int(max_chars), 12_000))
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT user_text, assistant_text, tool_summaries, status FROM conversation_turns "
            "WHERE source='user' AND status IN ('completed','awaiting_confirmation','failed','interrupted') "
            "ORDER BY id DESC LIMIT ?",
            (count,),
        ).fetchall()
    blocks = []
    for row in reversed(rows):
        pieces = []
        if row["user_text"]:
            pieces.append("User: " + str(row["user_text"]))
        if row["assistant_text"] and not _is_raw_tool_call_blob(row["assistant_text"]):
            pieces.append("JARVIS: " + str(row["assistant_text"]))
        if row["tool_summaries"]:
            pieces.append("Tool outcomes: " + str(row["tool_summaries"]))
        if pieces:
            blocks.append("\n".join(pieces))
    selected: list[str] = []
    remaining = cap
    for block in reversed(blocks):
        if len(block) <= remaining:
            selected.insert(0, block)
            remaining -= len(block) + (2 if selected else 0)
            continue
        if not selected:
            lines = block.splitlines()
            per_line = max(1, (cap - max(0, len(lines) - 1)) // max(1, len(lines)))
            selected = [line[:per_line] for line in lines]
        break
    return "\n\n".join(selected)[-cap:]


def combine_contexts(persistent_context: str, dialogue_context: str, max_chars: int) -> str:
    """Combine durable PC memory and recent dialogue under one strict character budget."""
    cap = max(500, min(int(max_chars), 12_000))
    persistent = str(persistent_context or "").strip()
    dialogue = str(dialogue_context or "").strip()
    if len(persistent) + len(dialogue) <= cap - (2 if persistent and dialogue else 0):
        return "\n\n".join(part for part in (persistent, dialogue) if part)
    if not persistent:
        return dialogue[-cap:]
    if not dialogue:
        return persistent[:cap]

    usable = cap - 2
    persistent_limit = min(len(persistent), usable // 3)
    dialogue_limit = min(len(dialogue), usable - persistent_limit)
    remaining = usable - persistent_limit - dialogue_limit
    persistent_limit += min(remaining, len(persistent) - persistent_limit)
    return persistent[:persistent_limit] + "\n\n" + dialogue[-dialogue_limit:]


_ARABIC_MARKS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_WORD_RE = re.compile(r"[\w]+", re.UNICODE)
_STOP_WORDS = {
    "هل", "ما", "ماذا", "عن", "في", "على", "من", "الى", "إلى", "هو", "هي", "كان", "كنا", "تذكر", "تتذكر",
    "لي", "قلت", "قلنا", "تحدثنا", "البارحة", "امس", "أمس", "اليوم", "the", "and", "you", "did", "what",
    "about", "that", "this", "est", "les", "des", "une", "que", "qui", "for", "with",
    "واش", "شنو", "علاش", "ديال", "فين", "كيفاش", "ذكر",
}


def normalize_search_text(value: str) -> str:
    """Casefold and fold Arabic spelling variants so 'أمس'/'امس' and 'مشروع'/'المشروع' can match."""
    text = _ARABIC_MARKS_RE.sub("", str(value or "")).casefold()
    for source, target in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ى", "ي"), ("ة", "ه"), ("ؤ", "و"), ("ئ", "ي")):
        text = text.replace(source, target)
    return text


def _query_terms(query: str) -> list[str]:
    terms: list[str] = []
    for word in _WORD_RE.findall(normalize_search_text(query)):
        if word in _STOP_WORDS or len(word) < 2:
            continue
        stem = word[2:] if word.startswith("ال") and len(word) > 4 else word
        if stem not in terms:
            terms.append(stem)
    return terms


def _local_day_bounds(day: str | None, now: float | None = None) -> tuple[float, float] | None:
    """Resolve 'today', 'yesterday' or YYYY-MM-DD to local-time [start, end) epoch bounds."""
    value = str(day or "").strip().casefold()
    if not value:
        return None
    current = datetime.fromtimestamp(time.time() if now is None else float(now))
    midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
    offsets = {"today": 0, "اليوم": 0, "yesterday": 1, "امس": 1, "أمس": 1, "البارحة": 1, "البارحه": 1}
    if value in offsets:
        start = midnight.timestamp() - offsets[value] * 86_400
    else:
        try:
            start = datetime.strptime(value[:10], "%Y-%m-%d").timestamp()
        except ValueError:
            return None
    # Use calendar arithmetic through datetime so DST days stay exact.
    start_dt = datetime.fromtimestamp(start)
    end_dt = datetime.fromtimestamp(start + 90_000).replace(hour=0, minute=0, second=0, microsecond=0)
    return start_dt.timestamp(), end_dt.timestamp()


def _clip_around(text: str, terms: list[str], width: int) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= width:
        return clean
    folded = normalize_search_text(clean)
    positions = [folded.find(term) for term in terms if folded.find(term) >= 0]
    start = max(0, (min(positions) if positions else 0) - width // 4)
    piece = clean[start:start + width]
    return ("…" if start else "") + piece + ("…" if start + width < len(clean) else "")


def search_history(
    query: str = "",
    day: str | None = None,
    days_back: int = 30,
    limit: int = 6,
    *,
    now: float | None = None,
    max_chars: int = 6_000,
) -> dict[str, Any]:
    """Search the durable transcript. Without a query, summarize what the user said on one day."""
    current = time.time() if now is None else float(now)
    bounds = _local_day_bounds(day, current)
    if day and bounds is None:
        return {"ok": False, "error": "day must be today, yesterday, or YYYY-MM-DD."}
    if bounds is None:
        horizon = max(1, min(int(days_back or 30), 365))
        bounds = (current - horizon * 86_400, current + 1)
    count = max(1, min(int(limit or 6), 12))
    terms = _query_terms(query)
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT id, created_at, status, user_text, assistant_text, tool_summaries FROM conversation_turns "
            "WHERE source='user' AND created_at>=? AND created_at<? AND status!='in_progress' ORDER BY id DESC LIMIT 4000",
            bounds,
        ).fetchall()
    if str(query or "").strip() and not terms:
        terms = [normalize_search_text(query).strip()]
    stamp = lambda ts: datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")  # noqa: E731
    if not terms:
        lines: list[str] = []
        used = 0
        for row in reversed(rows):
            line = f"{stamp(row['created_at'])} — {_clip_around(row['user_text'], [], 160)}"
            if used + len(line) > max_chars:
                break
            lines.append(line)
            used += len(line) + 1
        return {"ok": True, "mode": "day_overview", "count": len(lines), "user_requests": lines[:60]}
    scored: list[tuple[float, int, sqlite3.Row]] = []
    for row in rows:
        user_text = normalize_search_text(row["user_text"])
        other_text = normalize_search_text(f"{row['assistant_text']} {row['tool_summaries']}")
        hits = sum(2 for term in terms if term in user_text) + sum(1 for term in terms if term in other_text)
        if hits:
            matched = sum(1 for term in terms if term in user_text or term in other_text)
            scored.append((matched * 10 + hits, int(row["id"]), row))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    results: list[dict[str, Any]] = []
    used = 0
    for _score, _id, row in scored[:count]:
        item = {
            "id": _id,
            "when": stamp(row["created_at"]),
            "user": _clip_around(row["user_text"], terms, 320),
            "jarvis": _clip_around(row["assistant_text"], terms, 420),
        }
        if row["tool_summaries"]:
            item["tools"] = _clip_around(row["tool_summaries"], terms, 200)
        size = sum(len(str(value)) for value in item.values())
        if results and used + size > max_chars:
            break
        results.append(item)
        used += size
    results.sort(key=lambda item: item["id"])
    return {"ok": True, "mode": "search", "terms": terms, "count": len(results), "results": results}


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
