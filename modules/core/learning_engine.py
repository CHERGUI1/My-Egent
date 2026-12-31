"""Daily Article & Gentle Memory-Refresh Engine for JARVIS (v2).

Design invariants:
- General & domain-agnostic: works for ANY topic (technical, financial, scientific,
  business, tools, etc.) with zero hardcoded legacy subject seeds.
- Progressive articles without schema bloat: passes ordered prior (title, takeaway)
  pairs for a topic to a strong writing model so each article builds logically on
  previous ones, or rotates broad discovery categories when exploring freely.
- Hard quiz-once invariant: a new article can trigger at most ONE same-day check
  (either on-demand via button or once after a daytime delay). Ignored or skipped
  questions NEVER spam retries.
- Simple 5-box Leitner memory refresh (`[2, 5, 14, 30, 60]` days) with a single
  practical recall question format (voice or text, 1-shot grading).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from modules.core.background_log import log_background_event

_ROOT_DIR = Path(__file__).resolve().parent.parent.parent
_LOCK = threading.RLock()

TextGenerator = Callable[[str], str]

SCHEMA_VERSION = "2"
LEITNER_DAYS: tuple[int, ...] = (2, 5, 14, 30, 60)
DEFAULT_QUIZ_DELAY_HOURS = 4.0
DEFAULT_QUESTION_WINDOW_HOURS = 24.0
MAX_CONTENT_CHARS = 6_000

# Broad, neutral discovery categories rotated when exploring outside a dedicated track.
DISCOVERY_CATEGORIES: tuple[str, ...] = (
    "الذكاء الاصطناعي وتقنيات المستقبل",
    "الأمن السيبراني والشبكات",
    "الأسواق المالية والاستثمار والبورصة",
    "التجارة الإلكترونية وريادة الأعمال",
    "هندسة الأنظمة والبرمجة الحديثة",
    "العلوم التطبيقية والتفكير التحليلي",
)

# Exact legacy v1 hardcoded default domain names (soft-archived once on v1 -> v2 migration).
_LEGACY_SEED_NAMES = {
    "قراءة كود بايثون وجارفيس",
    "ميكانيك الأجسام الصلبة",
    "الاستيراد والتجارة من علي بابا",
}


def _work_dir(work_dir: Path | None = None) -> Path:
    if work_dir is not None:
        return Path(work_dir).expanduser().resolve()
    env_dir = os.environ.get("JARVIS_WORK_DIR")
    return Path(env_dir).expanduser().resolve() if env_dir else (_ROOT_DIR / "work").resolve()


def db_path(work_dir: Path | None = None) -> Path:
    return _work_dir(work_dir) / "jarvis-learning.sqlite3"


def _normalize(value: str) -> str:
    text = re.sub(r"[\u064b-\u065f\u0670\u0640]", "", str(value or "")).casefold()
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ى", "ي"), ("ة", "ه")):
        text = text.replace(a, b)
    return " ".join(text.split())


def _connect(work_dir: Path | None = None) -> sqlite3.Connection:
    path = db_path(work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS learning_domains (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            level INTEGER NOT NULL DEFAULT 2,
            notes TEXT NOT NULL DEFAULT '',
            source_path TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'track',
            status TEXT NOT NULL DEFAULT 'active',
            active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS learning_cards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            takeaway TEXT NOT NULL DEFAULT '',
            source_ref TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'taught',
            initial_quiz_sent INTEGER NOT NULL DEFAULT 0,
            box INTEGER NOT NULL DEFAULT 0,
            interval_days REAL NOT NULL DEFAULT 0.0,
            ease REAL NOT NULL DEFAULT 2.5,
            repetitions INTEGER NOT NULL DEFAULT 0,
            lapses INTEGER NOT NULL DEFAULT 0,
            last_quiz_mode TEXT NOT NULL DEFAULT 'open',
            next_review_at REAL NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            FOREIGN KEY(domain_id) REFERENCES learning_domains(id)
        );
        CREATE INDEX IF NOT EXISTS idx_cards_due ON learning_cards(next_review_at);
        CREATE INDEX IF NOT EXISTS idx_cards_domain ON learning_cards(domain_id);
        CREATE TABLE IF NOT EXISTS learning_quiz_messages (
            message_id INTEGER PRIMARY KEY,
            chat_id TEXT NOT NULL,
            card_id INTEGER NOT NULL,
            quiz_mode TEXT NOT NULL DEFAULT 'open',
            question TEXT NOT NULL,
            options_json TEXT NOT NULL DEFAULT '[]',
            correct_answer TEXT NOT NULL DEFAULT '',
            answered INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS learning_lesson_messages (
            message_id INTEGER PRIMARY KEY,
            chat_id TEXT NOT NULL,
            card_id INTEGER NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS learning_discussions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL,
            card_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            message_id INTEGER,
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_discussions_card ON learning_discussions(chat_id, card_id, id);
        CREATE TABLE IF NOT EXISTS learning_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )

    # Strictly additive migrations for existing v1 databases (preserves all rows safely).
    dom_cols = {row["name"] for row in conn.execute("PRAGMA table_info(learning_domains)")}
    if "kind" not in dom_cols:
        conn.execute("ALTER TABLE learning_domains ADD COLUMN kind TEXT NOT NULL DEFAULT 'track'")
    if "status" not in dom_cols:
        conn.execute("ALTER TABLE learning_domains ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")

    card_cols = {row["name"] for row in conn.execute("PRAGMA table_info(learning_cards)")}
    if "takeaway" not in card_cols:
        conn.execute("ALTER TABLE learning_cards ADD COLUMN takeaway TEXT NOT NULL DEFAULT ''")
    if "initial_quiz_sent" not in card_cols:
        conn.execute("ALTER TABLE learning_cards ADD COLUMN initial_quiz_sent INTEGER NOT NULL DEFAULT 0")
    if "box" not in card_cols:
        conn.execute("ALTER TABLE learning_cards ADD COLUMN box INTEGER NOT NULL DEFAULT 0")

    q_cols = {row["name"] for row in conn.execute("PRAGMA table_info(learning_quiz_messages)")}
    if "answered" not in q_cols:
        conn.execute("ALTER TABLE learning_quiz_messages ADD COLUMN answered INTEGER NOT NULL DEFAULT 0")

    ver_row = conn.execute("SELECT value FROM learning_meta WHERE key='schema_version'").fetchone()
    if not ver_row or str(ver_row["value"]) != SCHEMA_VERSION:
        _migrate_v1_to_v2(conn)
        conn.execute("INSERT OR REPLACE INTO learning_meta(key, value) VALUES('schema_version', ?)", (SCHEMA_VERSION,))
    return conn


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """Safely upgrade a v1 database without losing data or firing legacy quiz spam."""
    now = time.time()
    # 1. Stop any legacy 'taught' cards from firing stale v1 4-hour quizzes.
    conn.execute(
        """
        UPDATE learning_cards
        SET state = 'review',
            initial_quiz_sent = 1,
            box = CASE WHEN repetitions >= 3 THEN 2 WHEN repetitions >= 1 THEN 1 ELSE 0 END,
            next_review_at = MAX(next_review_at, ?),
            updated_at = ?
        WHERE state = 'taught'
        """,
        (now + 2 * 86_400.0, now),
    )
    # 2. Mark existing v1 review cards as already checked initially.
    conn.execute("UPDATE learning_cards SET initial_quiz_sent = 1 WHERE state != 'taught'")
    # 3. Soft-archive the 3 old hardcoded default seed domains (data preserved, excluded from active loops).
    placeholders = ",".join("?" for _ in _LEGACY_SEED_NAMES)
    conn.execute(
        f"UPDATE learning_domains SET active = 0, status = 'archived', updated_at = ? WHERE name IN ({placeholders})",
        (now, *_LEGACY_SEED_NAMES),
    )
    # 4. Clear any legacy learning_sessions table if present from v1.
    has_sessions = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_sessions'"
    ).fetchone()
    if has_sessions:
        conn.execute("DELETE FROM learning_sessions")


# --- Meta Helpers -----------------------------------------------------------

def get_meta(key: str, default: str = "", *, work_dir: Path | None = None) -> str:
    with _LOCK, _connect(work_dir) as conn:
        row = conn.execute("SELECT value FROM learning_meta WHERE key=?", (str(key),)).fetchone()
    return str(row["value"]) if row else default


def set_meta(key: str, value: str, *, work_dir: Path | None = None) -> None:
    with _LOCK, _connect(work_dir) as conn:
        conn.execute("INSERT OR REPLACE INTO learning_meta(key, value) VALUES(?, ?)", (str(key), str(value)))


# --- Topics / Tracks CRUD ---------------------------------------------------

def list_domains(*, include_inactive: bool = False, work_dir: Path | None = None) -> list[dict[str, Any]]:
    """List learning topics/tracks with article & due-review counts."""
    now = time.time()
    with _LOCK, _connect(work_dir) as conn:
        where = "" if include_inactive else "WHERE d.active=1 AND d.status != 'archived'"
        rows = conn.execute(
            f"""
            SELECT d.*,
                   COUNT(c.id) AS card_count,
                   SUM(CASE WHEN c.state = 'review' AND c.next_review_at <= ? THEN 1 ELSE 0 END) AS due_count
            FROM learning_domains d
            LEFT JOIN learning_cards c ON c.domain_id = d.id
            {where}
            GROUP BY d.id
            ORDER BY CASE WHEN d.kind = 'track' THEN 0 ELSE 1 END, d.id ASC
            """,
            (now,),
        ).fetchall()
    return [
        {**dict(r), "card_count": int(r["card_count"] or 0), "due_count": int(r["due_count"] or 0)}
        for r in rows
    ]


def find_domain(
    query: str,
    *,
    include_inactive: bool = False,
    work_dir: Path | None = None,
) -> dict[str, Any] | None:
    domains = list_domains(include_inactive=include_inactive, work_dir=work_dir)
    q = _normalize(query)
    if not q or not domains:
        return None
    for d in domains:
        if _normalize(d["name"]) == q:
            return d
    for d in domains:
        if q in _normalize(d["name"]) or _normalize(d["name"]) in q:
            return d
    tokens = [t for t in q.split() if len(t) >= 2]
    best, best_score = None, 0
    for d in domains:
        hay = _normalize(f"{d['name']} {d['notes']}")
        score = sum(1 for t in tokens if t in hay)
        if score > best_score:
            best, best_score = d, score
    return best


def upsert_domain(
    name: str,
    *,
    notes: str | None = None,
    kind: str = "track",
    level: int | None = None,
    source_path: str | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Create or reactivate a learning topic/track (general for any subject)."""
    clean_name = " ".join(str(name or "").strip().split())[:120]
    if not clean_name:
        return {"ok": False, "error": "اسم الموضوع مطلوب."}
    clean_kind = "discovery" if str(kind or "").strip().lower() == "discovery" else "track"
    now = time.time()
    existing = find_domain(clean_name, include_inactive=True, work_dir=work_dir)
    with _LOCK, _connect(work_dir) as conn:
        if existing:
            new_notes = str(notes).strip()[:600] if notes is not None else str(existing.get("notes") or "")
            new_level = max(1, min(5, int(level))) if level is not None else int(existing.get("level") or 2)
            new_src = str(source_path).strip()[:400] if source_path is not None else str(existing.get("source_path") or "")
            conn.execute(
                """
                UPDATE learning_domains
                SET notes=?, kind=?, status='active', active=1, level=?, source_path=?, updated_at=?
                WHERE id=?
                """,
                (new_notes, clean_kind, new_level, new_src, now, int(existing["id"])),
            )
            action = "domain_updated"
            domain_id = int(existing["id"])
            final_name = str(existing["name"])
        else:
            new_notes = str(notes or "").strip()[:600]
            new_level = max(1, min(5, int(level if level is not None else 2)))
            new_src = str(source_path or "").strip()[:400]
            cur = conn.execute(
                """
                INSERT INTO learning_domains(name, level, notes, source_path, kind, status, active, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, 'active', 1, ?, ?)
                """,
                (clean_name, new_level, new_notes, new_src, clean_kind, now, now),
            )
            action = "domain_added"
            domain_id = int(cur.lastrowid)
            final_name = clean_name
    log_background_event(
        "learning",
        action,
        ok=True,
        detail=f"topic={final_name} kind={clean_kind}",
        data={"domain_id": domain_id, "name": final_name, "kind": clean_kind},
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "action": action,
        "domain_id": domain_id,
        "name": final_name,
        "kind": clean_kind,
        "level": new_level,
        "notes": new_notes,
        "message": f"تم تفعيل موضوع «{final_name}» في مسار التعلّم.",
    }


def archive_domain(domain_query: str, *, work_dir: Path | None = None) -> dict[str, Any]:
    """Soft-archive a topic so it stops receiving articles and reviews while preserving history."""
    dom = find_domain(domain_query, work_dir=work_dir)
    if not dom:
        return {"ok": False, "error": f"لم أجد موضوعاً نشطاً باسم «{domain_query}»."}
    now = time.time()
    with _LOCK, _connect(work_dir) as conn:
        conn.execute(
            "UPDATE learning_domains SET active=0, status='archived', updated_at=? WHERE id=?",
            (now, int(dom["id"])),
        )
    log_background_event(
        "learning",
        "domain_archived",
        ok=True,
        detail=f"topic={dom['name']}",
        data={"domain_id": int(dom["id"]), "name": dom["name"]},
        work_dir=work_dir,
    )
    return {"ok": True, "domain_id": int(dom["id"]), "name": dom["name"], "message": f"تم إيقاف وأرشفة موضوع «{dom['name']}»."}


# --- Simple Leitner Memory-Refresh Scheduling -------------------------------

def next_leitner_schedule(
    *,
    box: int,
    understood: bool,
    now: float | None = None,
) -> dict[str, Any]:
    """5-step Leitner ladder: [2, 5, 14, 30, 60] days. Simple, predictable, zero bloat."""
    ts = time.time() if now is None else float(now)
    cur_box = max(0, min(len(LEITNER_DAYS) - 1, int(box or 0)))
    new_box = min(len(LEITNER_DAYS) - 1, cur_box + 1) if understood else 0
    interval_days = float(LEITNER_DAYS[new_box])
    return {
        "box": new_box,
        "interval_days": interval_days,
        "next_review_at": ts + interval_days * 86_400.0,
    }


def add_card(
    domain_name: str,
    title: str,
    content: str,
    *,
    takeaway: str = "",
    source_ref: str = "",
    quiz_delay_hours: float | None = None,
    state: str = "taught",
    initial_quiz_sent: int | None = None,
    kind: str = "track",
    now: float | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Persist one article/card under a topic (auto-creates topic if needed)."""
    ts = time.time() if now is None else float(now)
    dom = find_domain(domain_name, work_dir=work_dir)
    if not dom:
        created = upsert_domain(domain_name, kind=kind, work_dir=work_dir)
        if not created.get("ok"):
            return created
        dom = find_domain(created["name"], work_dir=work_dir)
    assert dom is not None

    clean_title = " ".join(str(title or "").strip().split())[:180]
    clean_content = str(content or "").strip()[:MAX_CONTENT_CHARS]
    clean_takeaway = " ".join(str(takeaway or "").strip().split())[:400]
    if not clean_title or not clean_content:
        return {"ok": False, "error": "عنوان ومحتوى المقال مطلوبان."}

    clean_state = "review" if state == "review" else "taught"
    sent_flag = int(initial_quiz_sent) if initial_quiz_sent is not None else (1 if clean_state == "review" else 0)
    if quiz_delay_hours is not None:
        delay = max(0.0, float(quiz_delay_hours))
    elif clean_state == "review":
        delay = float(LEITNER_DAYS[0] * 24)
    else:
        delay = max(0.0, float(os.getenv("JARVIS_LEARN_QUIZ_DELAY_HOURS", str(DEFAULT_QUIZ_DELAY_HOURS)) or DEFAULT_QUIZ_DELAY_HOURS))
    next_due = ts + delay * 3_600.0

    with _LOCK, _connect(work_dir) as conn:
        cur = conn.execute(
            """
            INSERT INTO learning_cards(
                domain_id, title, content, takeaway, source_ref, state, initial_quiz_sent,
                box, interval_days, ease, repetitions, lapses, last_quiz_mode, next_review_at,
                created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 0, 0.0, 2.5, 0, 0, 'open', ?, ?, ?)
            """,
            (
                int(dom["id"]),
                clean_title,
                clean_content,
                clean_takeaway,
                str(source_ref or "")[:240],
                clean_state,
                sent_flag,
                next_due,
                ts,
                ts,
            ),
        )
        card_id = int(cur.lastrowid)

    log_background_event(
        "learning",
        "card_added",
        ok=True,
        detail=f"card#{card_id} [{dom['name']}] {clean_title[:80]}",
        data={"card_id": card_id, "domain": dom["name"], "state": clean_state},
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "card_id": card_id,
        "domain": dom["name"],
        "kind": str(dom.get("kind") or "track"),
        "title": clean_title,
        "content": clean_content,
        "takeaway": clean_takeaway,
        "next_review_at": next_due,
        "message": f"حُفظ مقال «{clean_title}» ضمن «{dom['name']}».",
    }


def get_card(card_id: int, *, work_dir: Path | None = None) -> dict[str, Any] | None:
    with _LOCK, _connect(work_dir) as conn:
        row = conn.execute(
            """
            SELECT c.*, d.name AS domain_name, d.kind AS domain_kind, d.notes AS domain_notes
            FROM learning_cards c
            JOIN learning_domains d ON d.id = c.domain_id
            WHERE c.id = ?
            """,
            (int(card_id),),
        ).fetchone()
    return dict(row) if row else None


def mark_initial_quiz_consumed(
    card_id: int,
    *,
    now: float | None = None,
    work_dir: Path | None = None,
) -> None:
    """Hard Quiz-Once Invariant: once a new article is quizzed (button or delayed), never nag again."""
    ts = time.time() if now is None else float(now)
    next_due = ts + LEITNER_DAYS[0] * 86_400.0
    with _LOCK, _connect(work_dir) as conn:
        conn.execute(
            """
            UPDATE learning_cards
            SET state = 'review',
                initial_quiz_sent = 1,
                next_review_at = CASE WHEN next_review_at < ? THEN ? ELSE next_review_at END,
                updated_at = ?
            WHERE id = ?
            """,
            (next_due, next_due, ts, int(card_id)),
        )


def defer_card_check(
    card_id: int,
    delay_seconds: float,
    *,
    now: float | None = None,
    work_dir: Path | None = None,
) -> None:
    """Push next_review_at forward (e.g., 1h backoff after transient send failure)."""
    ts = time.time() if now is None else float(now)
    with _LOCK, _connect(work_dir) as conn:
        conn.execute(
            "UPDATE learning_cards SET next_review_at = ?, updated_at = ? WHERE id = ?",
            (ts + max(60.0, float(delay_seconds)), ts, int(card_id)),
        )


def select_due_initial_check(*, now: float | None = None, work_dir: Path | None = None) -> dict[str, Any] | None:
    """Return at most ONE newly-taught article whose single delayed check is due."""
    ts = time.time() if now is None else float(now)
    with _LOCK, _connect(work_dir) as conn:
        row = conn.execute(
            """
            SELECT c.*, d.name AS domain_name, d.kind AS domain_kind, d.notes AS domain_notes
            FROM learning_cards c
            JOIN learning_domains d ON d.id = c.domain_id
            WHERE d.active = 1 AND d.status != 'archived'
              AND c.state = 'taught' AND c.initial_quiz_sent = 0
              AND c.next_review_at <= ?
            ORDER BY c.created_at DESC
            LIMIT 1
            """,
            (ts,),
        ).fetchone()
    return dict(row) if row else None


def select_due_cards(
    limit: int = 1,
    *,
    now: float | None = None,
    min_age_hours: float = 0.0,
    include_taught: bool = False,
    work_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Select due past articles for memory refresh (oldest-due first)."""
    ts = time.time() if now is None else float(now)
    cap = max(1, min(int(limit or 1), 10))
    cutoff_created = ts - max(0.0, float(min_age_hours)) * 3_600.0
    state_clause = "" if include_taught else "AND c.state = 'review'"
    with _LOCK, _connect(work_dir) as conn:
        rows = conn.execute(
            f"""
            SELECT c.*, d.name AS domain_name, d.kind AS domain_kind, d.notes AS domain_notes
            FROM learning_cards c
            JOIN learning_domains d ON d.id = c.domain_id
            WHERE d.active = 1 AND d.status != 'archived'
              AND c.next_review_at <= ?
              AND c.created_at <= ?
              {state_clause}
            ORDER BY c.next_review_at ASC
            LIMIT ?
            """,
            (ts, cutoff_created, cap),
        ).fetchall()
    return [dict(r) for r in rows]


# --- LLM Generation (Two-Tier with JSON Validation & Failover) --------------

def _extract_json_object(raw: str) -> dict[str, Any]:
    text = str(raw or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            text = text[start:end + 1]
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("Expected JSON object")
    return obj


def _candidate_models(role: str) -> list[str]:
    from config import MODEL_ROLE_FAST_TOOLS, MODEL_ROLE_PRO, MODEL_ROLE_TASK_FALLBACKS

    if role == "fast":
        raw = [MODEL_ROLE_FAST_TOOLS, "gemini-2.5-flash", MODEL_ROLE_PRO]
    else:
        raw = [MODEL_ROLE_PRO, *MODEL_ROLE_TASK_FALLBACKS, "gemini-2.5-flash", MODEL_ROLE_FAST_TOOLS]
    return [m for m in dict.fromkeys(str(x).strip() for x in raw if str(x).strip())]


def default_generate(
    prompt: str,
    *,
    role: str = "article",
    expect_json: bool = False,
) -> str:
    """Call Gemini with role-appropriate model, key failover, and optional JSON validation."""
    from google import genai
    from google.genai import types
    from config import get_api_keys

    keys = get_api_keys()
    if not keys:
        raise RuntimeError("No Gemini API key configured.")

    models = _candidate_models(role)
    max_tokens = 1_024 if role == "fast" else 3_072
    temperature = 0.35 if role == "fast" else 0.65
    dead_keys: set[int] = set()
    last_exc: Exception | None = None

    for model in models:
        for idx, key in enumerate(keys):
            if idx in dead_keys:
                continue
            try:
                try:
                    client = genai.Client(api_key=key, http_options={"timeout": 25_000})
                except TypeError:
                    client = genai.Client(api_key=key)
                cfg_kwargs: dict[str, Any] = {
                    "temperature": temperature,
                    "max_output_tokens": max_tokens,
                }
                if expect_json:
                    cfg_kwargs["response_mime_type"] = "application/json"
                resp = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(**cfg_kwargs),
                )
                text = str(resp.text or "").strip()
                if not text:
                    continue
                if expect_json:
                    # Validate JSON inside failover loop so truncated outputs fall back cleanly.
                    _extract_json_object(text)
                return text
            except Exception as exc:
                last_exc = exc
                err_low = str(exc).lower()
                if any(tok in err_low for tok in ("api key not valid", "api_key_invalid", "unauthenticated", "permission")):
                    dead_keys.add(idx)
    raise RuntimeError(f"Learning model failed: {type(last_exc).__name__ if last_exc else 'empty'}")


def _call_json(
    prompt: str,
    *,
    role: str = "article",
    generate: TextGenerator | None = None,
) -> dict[str, Any]:
    raw = generate(prompt) if generate is not None else default_generate(prompt, role=role, expect_json=True)
    return _extract_json_object(raw)


# --- Topic Selection & Article Generation -----------------------------------

def _topic_history(domain_id: int, limit: int = 12, *, work_dir: Path | None = None) -> list[dict[str, str]]:
    with _LOCK, _connect(work_dir) as conn:
        rows = conn.execute(
            "SELECT title, takeaway FROM learning_cards WHERE domain_id=? ORDER BY id ASC LIMIT ?",
            (int(domain_id), int(limit)),
        ).fetchall()
    return [{"title": str(r["title"]), "takeaway": str(r["takeaway"] or "")} for r in rows]


def _recent_global_titles(limit: int = 60, *, work_dir: Path | None = None) -> list[str]:
    with _LOCK, _connect(work_dir) as conn:
        rows = conn.execute(
            "SELECT title FROM learning_cards ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [str(r["title"]) for r in rows]


def _next_discovery_category(*, work_dir: Path | None = None) -> str:
    raw = get_meta("discovery_cursor", "0", work_dir=work_dir)
    idx = int(raw) if raw.isdigit() else 0
    category = DISCOVERY_CATEGORIES[idx % len(DISCOVERY_CATEGORIES)]
    set_meta("discovery_cursor", str(idx + 1), work_dir=work_dir)
    return category


def _pick_next_target(
    domain_query: str = "",
    *,
    force_discovery: bool = False,
    work_dir: Path | None = None,
) -> tuple[str, str, dict[str, Any] | None]:
    """Return (mode: 'track'|'discovery', topic_name, existing_domain_or_None).

    - Explicit topic query -> progressive track on that topic (auto-creates if new).
    - force_discovery -> rotate broad discovery categories.
    - Auto mode -> mix active progressive tracks (2/3 days) with fresh discovery (1/3 days),
      or pure discovery when the user has 0 active tracks (never crashes!).
    """
    clean_q = str(domain_query or "").strip()
    if clean_q and not force_discovery:
        found = find_domain(clean_q, work_dir=work_dir)
        if not found:
            upsert_domain(clean_q, kind="track", work_dir=work_dir)
            found = find_domain(clean_q, work_dir=work_dir)
        assert found is not None
        return "track", str(found["name"]), found

    if force_discovery:
        cat = _next_discovery_category(work_dir=work_dir)
        return "discovery", cat, find_domain(cat, work_dir=work_dir)

    with _LOCK, _connect(work_dir) as conn:
        total_articles = int(conn.execute("SELECT COUNT(*) FROM learning_cards").fetchone()[0])
        track_row = conn.execute(
            """
            SELECT d.*, COALESCE(MAX(c.created_at), 0) AS last_card_at
            FROM learning_domains d
            LEFT JOIN learning_cards c ON c.domain_id = d.id
            WHERE d.active = 1 AND d.status = 'active' AND d.kind = 'track'
            GROUP BY d.id
            ORDER BY last_card_at ASC, d.id ASC
            LIMIT 1
            """
        ).fetchone()

    # Mix 2 track days + 1 discovery day when tracks exist; pure discovery when none exist.
    if track_row is not None and (total_articles % 3 != 2):
        dom = dict(track_row)
        return "track", str(dom["name"]), dom

    cat = _next_discovery_category(work_dir=work_dir)
    return "discovery", cat, find_domain(cat, work_dir=work_dir)


def generate_new_lesson(
    domain_query: str = "",
    *,
    force_discovery: bool = False,
    generate: TextGenerator | None = None,
    quiz_delay_hours: float | None = None,
    now: float | None = None,
    work_dir: Path | None = None,
    source_path: str = "",  # kept as ignored kwarg for caller compatibility
) -> dict[str, Any]:
    """Generate and persist ONE genuinely well-written progressive or discovery mini-article."""
    _ = source_path
    mode, topic_name, dom = _pick_next_target(domain_query, force_discovery=force_discovery, work_dir=work_dir)
    history = _topic_history(int(dom["id"]), work_dir=work_dir) if dom else []
    global_titles = _recent_global_titles(60, work_dir=work_dir)

    if mode == "track":
        step_num = len(history) + 1
        if step_num == 1:
            stage_guide = (
                "هذه هي **الحلقة الأولى (المدخل التأسيسي)** في هذا الموضوع: قدّم الصورة الكبيرة بوضوح، "
                "ما هو هذا المجال/المفهوم ولماذا يهم واقعياً، وكيف يبني القارئ تصوراً ذهنياً سليماً عنه، مع مثال حقيقي ملموس."
            )
        elif step_num <= 3:
            stage_guide = (
                f"هذه هي **الحلقة رقم {step_num}**: ابنِ مباشرةً فوق الحلقات السابقة لتشرح اللبنة العملية الأساسية التالية "
                "(آلية عمل حقيقية، أداة أو مفهوم محوري، وكيف يُستخدم فعلياً) دون إعادة شرح ما سبق."
            )
        else:
            stage_guide = (
                f"هذه هي **الحلقة رقم {step_num} (تعمّق عملي)**: انتقل إلى حالة واقعية أعمق، مقارنة عملية، "
                "أو خطأ شائع يقع فيه الناس، مع ربط ذكي بما تعلمه القارئ في الحلقات السابقة."
            )
        history_block = (
            "\n".join(
                f"{i}. {h['title']}" + (f" — الخلاصة: {h['takeaway']}" if h["takeaway"] else "")
                for i, h in enumerate(history, 1)
            )
            if history
            else "(لا توجد حلقات سابقة بعد — ابدأ من التأسيس)"
        )
        notes_line = f"ملاحظات إضافية: {dom['notes']}\n" if (dom and dom.get("notes")) else ""
        prompt = (
            "أنت كاتب ومعلّم ممتاز تكتب مقالاً صباحياً قصيراً وممتعاً للقراءة في تليجرام (قراءة دقيقتين).\n"
            f"الموضوع (مسار متدرّج): {topic_name}\n"
            f"{notes_line}"
            f"{stage_guide}\n"
            f"الحلقات السابقة في هذا المسار (لا تكررها، بل ابنِ فوقها):\n{history_block}\n\n"
            "قواعد الكتابة الصارمة:\n"
            "1. اكتب بالعربية الفصحى الحديثة السلسة والطبيعية (بدون خلط لهجات، وبدون قالب روبوتي متكرر).\n"
            "2. اجعل المقال متماسكاً وممتعاً كأنه فقرة من كتاب جيد أو نشرة معرفية راقية (حوالي 180 إلى 260 كلمة).\n"
            "3. اشرح الفكرة بوضوح مع مثال واقعي ملموس واحد، وأبقِ المصطلحات الإنجليزية الدقيقة كما هي مع توضيح معناها بسلاسة.\n"
            "4. إن احتاج المقال لكود أو أمر أو معادلة قصيرة، ضعها في سطر مستقل داخل كتلة ```.\n"
            'أعد JSON صالحاً فقط بهذا الشكل: {"title": "عنوان جذاب وواضح", "content": "نص المقال المنسّق بفقرات مريحة للعين", "takeaway": "خلاصة الفكرة الجوهرية في جملة واحدة مركّزة"}'
        )
    else:
        avoid_list = ", ".join(global_titles[:35]) if global_titles else "(لا يوجد بعد)"
        prompt = (
            "أنت كاتب نشرة معرفية يومية تكتب مقالاً صباحياً قصيراً وممتعاً للقراءة في تليجرام (قراءة دقيقتين).\n"
            f"المجال الواسع لليوم: {topic_name}\n"
            f"عناوين سابقة ممنوع تكرارها أو الاقتراب منها: {avoid_list}\n\n"
            "اختر زاوية واحدة محددة ومثيرة للاهتمام ومفيدة عملياً داخل هذا المجال (مفهوم مهم، ظاهرة، آلية، أو أداة يجهل تفاصيلها الكثيرون) — ابتعد عن الكلام العام المكرر.\n"
            "قواعد الكتابة الصارمة:\n"
            "1. اكتب بالعربية الفصحى الحديثة السلسة والممتعة (بدون خلط لهجات، وبدون قالب روبوتي).\n"
            "2. طول المقال حوالي 180 إلى 260 كلمة مقسّمة إلى 3–4 فقرات طبيعية مريحة للعين.\n"
            "3. ادعم الفكرة بمثال واقعي أو رقم حقيقي ملموس، وضع أي كود/معادلة (إن لزم) في كتلة ``` مستقلة.\n"
            'أعد JSON صالحاً فقط بهذا الشكل: {"title": "عنوان جذاب ومحدد", "content": "نص المقال", "takeaway": "خلاصة الفكرة الجوهرية في جملة واحدة مركّزة"}'
        )

    try:
        parsed = _call_json(prompt, role="article", generate=generate)
    except Exception as exc:
        log_background_event("learning", "lesson_generation_failed", ok=False, detail=str(exc), work_dir=work_dir)
        return {"ok": False, "error": f"تعذّر كتابة المقال الآن: {type(exc).__name__}"}

    title = str(parsed.get("title") or "").strip()
    content = str(parsed.get("content") or "").strip()
    takeaway = str(parsed.get("takeaway") or "").strip()
    saved = add_card(
        topic_name,
        title,
        content,
        takeaway=takeaway,
        quiz_delay_hours=quiz_delay_hours,
        state="taught",
        initial_quiz_sent=0,
        kind=mode,
        now=now,
        work_dir=work_dir,
    )
    if saved.get("ok"):
        saved["mode"] = mode
        saved["step_number"] = len(history) + 1 if mode == "track" else 0
    return saved


# --- Single Sharp Recall Question & 1-Shot Grading --------------------------

def create_quiz_for_card(
    card_id: int,
    *,
    chat_id: str,
    generate: TextGenerator | None = None,
    now: float | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate ONE practical scenario/recall question (voice or text answer)."""
    card = get_card(card_id, work_dir=work_dir)
    if not card:
        return {"ok": False, "error": "المقال غير موجود."}

    prompt = (
        "أنت تنعش ذاكرة قارئ قرأ المقال التالي وتختبر فهمه الحقيقي (لا حفظه الحرفي).\n"
        f"الموضوع: {card['domain_name']}\n"
        f"العنوان: {card['title']}\n"
        f"المقال:\n{card['content']}\n\n"
        "قواعد السؤال:\n"
        "1. اطرح سؤالاً تطبيقياً واحداً قصيراً وذكياً (سيناريو واقعي قصير، أو «ماذا يحدث لو...» أو «ما الفائدة/الفرق العملي...»).\n"
        "2. يجب أن يكون قابلاً للإجابة في جملة أو جملتين بالصوت أو الكتابة.\n"
        "3. ممنوع تكرار نص المقال داخل السؤال، وممنوع أسئلة الحفظ التافهة.\n"
        'أعد JSON صالحاً فقط: {"question": "نص السؤال بالعربية الواضحة", "correct_answer": "النقاط الجوهرية للجواب الصحيح"}'
    )
    try:
        parsed = _call_json(prompt, role="article", generate=generate)
    except Exception as exc:
        log_background_event("learning", "quiz_generation_failed", ok=False, detail=str(exc), work_dir=work_dir)
        return {"ok": False, "error": f"تعذّر توليد السؤال: {type(exc).__name__}"}

    question = str(parsed.get("question") or "").strip()
    correct_answer = str(parsed.get("correct_answer") or "").strip()
    if not question:
        return {"ok": False, "error": "أعاد النموذج سؤالاً فارغاً."}

    log_background_event(
        "learning",
        "quiz_started",
        ok=True,
        detail=f"card#{card_id} [{card['domain_name']}]",
        data={"card_id": int(card_id), "domain": card["domain_name"]},
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "card_id": int(card_id),
        "domain": card["domain_name"],
        "title": card["title"],
        "quiz_mode": "open",
        "question": question,
        "correct_answer": correct_answer,
    }


def register_quiz_message(
    chat_id: str,
    message_id: int | None,
    quiz: dict[str, Any],
    *,
    now: float | None = None,
    work_dir: Path | None = None,
) -> None:
    """Persist a sent Telegram question message so direct replies or swipe-replies grade accurately."""
    if not message_id:
        return
    ts = time.time() if now is None else float(now)
    with _LOCK, _connect(work_dir) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO learning_quiz_messages(
                message_id, chat_id, card_id, quiz_mode, question, options_json, correct_answer, answered, created_at
            ) VALUES(?, ?, ?, 'open', ?, '[]', ?, 0, ?)
            """,
            (
                int(message_id),
                str(chat_id),
                int(quiz["card_id"]),
                str(quiz["question"]),
                str(quiz.get("correct_answer") or ""),
                ts,
            ),
        )


def mark_quiz_message_answered(
    chat_id: str,
    card_id: int | None = None,
    *,
    message_id: int | None = None,
    work_dir: Path | None = None,
) -> None:
    with _LOCK, _connect(work_dir) as conn:
        if message_id is not None:
            conn.execute(
                "UPDATE learning_quiz_messages SET answered=1 WHERE message_id=? AND chat_id=?",
                (int(message_id), str(chat_id)),
            )
        elif card_id is not None:
            conn.execute(
                "UPDATE learning_quiz_messages SET answered=1 WHERE card_id=? AND chat_id=?",
                (int(card_id), str(chat_id)),
            )


def find_pending_question(
    chat_id: str,
    *,
    reply_to_message_id: int | None = None,
    now: float | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Find the unanswered question to grade (never expires!).

    - If the user swipe-replied to a specific message:
      * Unanswered quiz message -> grade THAT exact quiz regardless of age.
      * Already-answered quiz or any lesson/discussion message -> return None so
        the reply goes directly to per-card deep-dive discussion on that exact card!
    - If no swipe-reply was used -> return the most recent unanswered quiz (no 24h expiry).
    """
    _ = now
    with _LOCK, _connect(work_dir) as conn:
        if reply_to_message_id:
            q_row = conn.execute(
                "SELECT * FROM learning_quiz_messages WHERE message_id=? AND chat_id=?",
                (int(reply_to_message_id), str(chat_id)),
            ).fetchone()
            if q_row:
                return dict(q_row) if int(q_row["answered"] or 0) == 0 else None
            l_row = conn.execute(
                "SELECT card_id FROM learning_lesson_messages WHERE message_id=? AND chat_id=?",
                (int(reply_to_message_id), str(chat_id)),
            ).fetchone()
            if l_row:
                return None
        row = conn.execute(
            """
            SELECT * FROM learning_quiz_messages
            WHERE chat_id=? AND answered=0
            ORDER BY created_at DESC, message_id DESC
            LIMIT 1
            """,
            (str(chat_id),),
        ).fetchone()
    return dict(row) if row else None


def evaluate_answer(
    chat_id: str,
    user_answer: str,
    *,
    reply_to_message_id: int | None = None,
    generate: TextGenerator | None = None,
    now: float | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """1-shot grading for voice/text answers (Arabic/Darija/French/English) + Leitner update."""
    ts = time.time() if now is None else float(now)
    pending = find_pending_question(chat_id, reply_to_message_id=reply_to_message_id, now=ts, work_dir=work_dir)
    if not pending:
        return {"ok": False, "error": "لا يوجد سؤال نشط حالياً."}

    card = get_card(int(pending["card_id"]), work_dir=work_dir)
    if not card:
        mark_quiz_message_answered(chat_id, message_id=int(pending["message_id"]), work_dir=work_dir)
        return {"ok": False, "error": "المقال المرتبط بهذا السؤال غير موجود."}

    prompt = (
        "أنت تقيّم إجابة سريعة على سؤال إنعاش ذاكرة. قيّم الفهم الجوهري لا الحفظ الحرفي، "
        "وتفهّم أن الإجابة قد تكون بالدارجة أو خليط لغات أو مفرّغة من الصوت.\n"
        f"الموضوع: {card['domain_name']} | العنوان: {card['title']}\n"
        f"السؤال: {pending['question']}\n"
        f"النقاط الجوهرية للجواب: {pending['correct_answer']}\n"
        f"إجابة المستخدم: {user_answer}\n\n"
        "أعد JSON صالحاً فقط:\n"
        '{"understood": true/false, "feedback": "رد قصير ومشجّع بالعربية الواضحة (جملتان كحد أقصى) يثبّت الفكرة أو يوضّح الصواب بلطف"}'
    )
    try:
        parsed = _call_json(prompt, role="fast", generate=generate)
    except Exception as exc:
        log_background_event("learning", "eval_failed", ok=False, detail=str(exc), work_dir=work_dir)
        return {"ok": False, "error": f"تعذّر تقييم الإجابة حالياً: {type(exc).__name__}"}

    understood = bool(parsed.get("understood"))
    feedback = str(parsed.get("feedback") or "").strip() or (
        "أصبت الجوهر تماماً!" if understood else f"الفكرة الأساسية هي: {pending['correct_answer']}"
    )

    sched = next_leitner_schedule(box=int(card.get("box") or 0), understood=understood, now=ts)
    with _LOCK, _connect(work_dir) as conn:
        conn.execute(
            """
            UPDATE learning_cards
            SET state = 'review',
                initial_quiz_sent = 1,
                box = ?,
                interval_days = ?,
                repetitions = repetitions + ?,
                lapses = lapses + ?,
                next_review_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                sched["box"],
                sched["interval_days"],
                1 if understood else 0,
                0 if understood else 1,
                sched["next_review_at"],
                ts,
                int(card["id"]),
            ),
        )
        conn.execute(
            "UPDATE learning_quiz_messages SET answered = 1 WHERE message_id = ? AND chat_id = ?",
            (int(pending["message_id"]), str(chat_id)),
        )
        # Save the graded Q&A directly into this card's permanent discussion context
        conn.execute(
            "INSERT INTO learning_discussions(chat_id, card_id, role, content, message_id, created_at) VALUES(?, ?, 'quiz', ?, ?, ?)",
            (
                str(chat_id),
                int(card["id"]),
                f"سؤال الاختبار: {str(pending.get('question') or '')[:350]}\nإجابة المستخدم: {str(user_answer or '').strip()[:400]}\nالتقييم: {feedback[:500]}",
                int(pending["message_id"]),
                ts,
            ),
        )

    log_background_event(
        "learning",
        "review_recorded",
        ok=understood,
        detail=f"card#{card['id']} understood={understood} box={sched['box']} next_in={int(sched['interval_days'])}d",
        data={"card_id": int(card["id"]), "understood": understood, "box": sched["box"], "interval_days": sched["interval_days"]},
        work_dir=work_dir,
    )

    icon = "✅" if understood else "💡"
    days_int = int(sched["interval_days"])
    reply = (
        f"{icon} {feedback}\n"
        f"🗓️ سننعش ذاكرتك بهذه الفكرة مجدداً بعد {days_int} يوم.\n"
        "💬 لو أثارك الموضوع وتريد التعمّق أكثر، اسألني هنا مباشرة!"
    )
    return {
        "ok": True,
        "card_id": int(card["id"]),
        "message_id": int(pending["message_id"]),
        "understood": understood,
        "verdict": "mastered" if understood else "review",
        "finished": True,
        "next_interval_days": sched["interval_days"],
        "reply": reply,
    }


_PC_COMMAND_HINT_RE = re.compile(
    r"(?i)^\s*(?:"
    r"أغلق|اغلق|قفل|سكّر|سكر|افتح|شغّل|شغل|اطفئ|أطفئ|طفي|"
    r"ارفع الصوت|خفض الصوت|اكتم|كتم|صوّر الشاشة|صور الشاشة|لقطة شاشة|"
    r"أرسل رسالة|ارسل رسالة|حمّل فيلم|حمل فيلم|نزّل فيديو|نزل فيديو|"
    r"close|open|launch|shutdown|restart|mute|unmute|volume|screenshot"
    r")\b"
)


def is_pc_command_for_main_bot(text: str) -> bool:
    """Return True for short OS/PC control commands that belong in the main JARVIS bot."""
    clean = str(text or "").strip()
    if not clean:
        return True
    # Explicit question words always belong to the learning tutor even if mentioning an app/protocol
    if "?" in clean or "؟" in clean:
        return False
    if re.match(r"^(?:كيف|لماذا|ما |ماذا|هل|اشرح|وضّح|وضح|أعطني مثال|اعطني مثال|تعمق|تعمّق|زدني|ما الفرق)", clean):
        return False
    return bool(_PC_COMMAND_HINT_RE.search(clean)) and len(clean) <= 80


def register_lesson_message(
    chat_id: str,
    message_id: int | None,
    card_id: int,
    *,
    now: float | None = None,
    work_dir: Path | None = None,
) -> None:
    """Record a sent article or tutor-reply Telegram message_id so swipe-replies attach to that exact card."""
    if not message_id or not card_id:
        return
    ts = time.time() if now is None else float(now)
    with _LOCK, _connect(work_dir) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO learning_lesson_messages(message_id, chat_id, card_id, created_at) VALUES(?, ?, ?, ?)",
            (int(message_id), str(chat_id), int(card_id), ts),
        )


def _resolve_discussion_card(
    chat_id: str,
    *,
    reply_to_message_id: int | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Resolve the article card the user is asking to extend (exact swipe-reply first, else latest card)."""
    card_id: int | None = None
    with _LOCK, _connect(work_dir) as conn:
        if reply_to_message_id:
            row = conn.execute(
                "SELECT card_id FROM learning_lesson_messages WHERE message_id=? AND chat_id=?",
                (int(reply_to_message_id), str(chat_id)),
            ).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT card_id FROM learning_quiz_messages WHERE message_id=? AND chat_id=?",
                    (int(reply_to_message_id), str(chat_id)),
                ).fetchone()
            if row:
                card_id = int(row["card_id"])
        if card_id is None:
            row = conn.execute(
                "SELECT id FROM learning_cards ORDER BY updated_at DESC, id DESC LIMIT 1"
            ).fetchone()
            if row:
                card_id = int(row["id"])
    return get_card(card_id, work_dir=work_dir) if card_id is not None else None


def _load_card_discussions(
    chat_id: str,
    card_id: int,
    *,
    limit: int = 10,
    work_dir: Path | None = None,
) -> list[dict[str, Any]]:
    if not card_id:
        return []
    with _LOCK, _connect(work_dir) as conn:
        rows = conn.execute(
            """
            SELECT role, content, created_at FROM learning_discussions
            WHERE chat_id=? AND card_id=?
            ORDER BY id DESC
            LIMIT ?
            """,
            (str(chat_id), int(card_id), int(limit)),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def _append_card_discussion(
    chat_id: str,
    card_id: int,
    role: str,
    content: str,
    *,
    message_id: int | None = None,
    work_dir: Path | None = None,
) -> None:
    if not card_id or not str(content or "").strip():
        return
    with _LOCK, _connect(work_dir) as conn:
        conn.execute(
            "INSERT INTO learning_discussions(chat_id, card_id, role, content, message_id, created_at) VALUES(?, ?, ?, ?, ?, ?)",
            (str(chat_id), int(card_id), str(role), str(content).strip()[:1200], int(message_id) if message_id else None, time.time()),
        )


def answer_followup_question(
    chat_id: str,
    user_question: str,
    *,
    reply_to_message_id: int | None = None,
    generate: TextGenerator | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Answer an interactive deep-dive question bound permanently to the replied-to card_id."""
    question = str(user_question or "").strip()
    if not question:
        return {"ok": False, "error": "سؤال فارغ."}

    card = _resolve_discussion_card(chat_id, reply_to_message_id=reply_to_message_id, work_dir=work_dir)
    card_id = int(card["id"]) if card else 0
    prior_entries = _load_card_discussions(chat_id, card_id, limit=10, work_dir=work_dir)

    context_block = ""
    if card:
        title = str(card.get("title") or "")
        domain_name = str(card.get("domain_name") or "")
        body = str(card.get("content") or card.get("lesson_body") or "")[:1800]
        takeaway = str(card.get("takeaway") or "")
        context_block = (
            f"المقال الذي يتحدث عنه المستخدم (مربوط بـ Reply / card#{card_id}):\n"
            f"- المجال: {domain_name}\n"
            f"- العنوان: {title}\n"
            f"- الخلاصة: {takeaway}\n"
            f"- محتوى المقال:\n{body}\n"
        )

    history_block = ""
    if prior_entries:
        lines = []
        for entry in prior_entries:
            role_lbl = {"quiz": "سؤال وتقييم سابق", "user": "سؤال المستخدم", "assistant": "إجابتك السابقة"}.get(str(entry["role"]), str(entry["role"]))
            lines.append(f"[{role_lbl}]: {entry['content']}")
        history_block = "\n\nالسجل الكامل لنقاش المستخدم حول هذا المقال فقط:\n" + "\n---\n".join(lines)

    prompt = (
        "أنت مُعلّم تقني ومهندس خبير داخل بوت التعلّم اليومي لـ J.A.R.V.I.S على تليجرام.\n"
        "المستخدم يطرح سؤالاً للتعمّق أكثر (Follow-up) حول مقال محدد (بالـ Reply على الرسالة).\n"
        f"{context_block}{history_block}\n\n"
        f"سؤال المستخدم الجديد:\n{question}\n\n"
        "قواعد الإجابة:\n"
        "1. أجب بالعربية الواضحة والممتعة مع إبقاء المصطلحات التقنية بالإنجليزية داخل backticks مثل `BGP` أو `AS`.\n"
        "2. قدّم شرحاً ملموساً بمثال واقعي أو سيناريو حقيقي (تجنب الحشو النظري الممل).\n"
        "3. اجعل الإجابة مركّزة ومناسبة لشاشة الهاتف (120–240 كلمة تقريباً مع نقاط واضحة واستخدام **التعريض**).\n"
        "4. اختم بسطر قصير يقترح زاوية أعمق يمكنه سؤالك عنها بالـ Reply إن أراد الاستمرار.\n"
        "5. لا تستخدم وسوم HTML خام؛ اكتب نصاً نظيفاً مع **bold** و `code` فقط."
    )

    try:
        raw_reply = generate(prompt) if generate is not None else default_generate(prompt, role="article", expect_json=False)
    except Exception as exc:
        return {"ok": False, "error": f"تعذّر توليد الإجابة حالياً ({type(exc).__name__})."}

    clean_reply = str(raw_reply or "").strip()
    if not clean_reply:
        return {"ok": False, "error": "لم يُرجع النموذج إجابة."}

    # Persist permanently inside this card's own discussion thread (never overwritten by other articles!)
    _append_card_discussion(chat_id, card_id, "user", question, work_dir=work_dir)
    _append_card_discussion(chat_id, card_id, "assistant", clean_reply, work_dir=work_dir)

    header = f"🔍 **تعمّق · {str(card.get('title') or '').strip()}**\n\n" if card and card.get("title") else "🔍 **توضيح وتعمّق**\n\n"
    formatted = header + clean_reply
    return {
        "ok": True,
        "card_id": card_id,
        "reply": formatted,
        "raw_reply": clean_reply,
    }


# --- Summaries & Unified Tool Action ----------------------------------------

def format_topics_summary(*, work_dir: Path | None = None) -> str:
    domains = list_domains(work_dir=work_dir)
    tracks = [d for d in domains if d.get("kind") == "track"]
    discoveries = [d for d in domains if d.get("kind") != "track"]
    total_cards = sum(d["card_count"] for d in domains)
    total_due = sum(d["due_count"] for d in domains)

    lines = [f"📚 مكتبة التعلّم ({total_cards} مقال | {total_due} جاهز لإنعاش الذاكرة):"]
    if tracks:
        lines.append("\n🎯 المسارات المتدرجة النشطة:")
        for d in tracks:
            lines.append(f"• {d['name']} ({d['card_count']} حلقات)")
    else:
        lines.append("\n🌍 وضع الاكتشاف الحر مفعّل (لا توجد مسارات محددة؛ جارفيس يختار لك مقالات متنوعة كل صباح).")
    if discoveries:
        lines.append(f"\n✨ مقالات اكتشاف محفوظة في {len(discoveries)} مجالات.")
    lines.append("\nالأوامر: /learn [الموضوع] — /discover — /review — /topics — /archive [الموضوع]")
    return "\n".join(lines)


def manage_learning_action(
    action: str,
    *,
    domain: str = "",
    notes: str = "",
    content: str = "",
    title: str = "",
    level: int | None = None,
    source_path: str = "",
    send_to_telegram: bool = False,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Unified tool entry point for BOTH PC Voice and Telegram orchestrator."""
    _ = (level, source_path)
    act = str(action or "").strip().lower()
    if act in {"list_domains", "list_topics"}:
        return {"ok": True, "domains": list_domains(work_dir=work_dir), "message": format_topics_summary(work_dir=work_dir)}
    if act in {"add_domain", "add_topic", "start_track"}:
        return upsert_domain(domain, notes=notes or None, kind="track", work_dir=work_dir)
    if act in {"archive_domain", "remove_topic", "stop_track"}:
        return archive_domain(domain, work_dir=work_dir)
    if act == "add_card":
        return add_card(
            domain or "ملاحظات سريعة",
            title or content[:60],
            content,
            state="review",
            initial_quiz_sent=1,
            work_dir=work_dir,
        )
    if act in {"teach_now", "send_article_now", "discover_now"}:
        res = generate_new_lesson(
            domain,
            force_discovery=(act == "discover_now"),
            work_dir=work_dir,
        )
        if res.get("ok") and send_to_telegram:
            try:
                from modules.core.telegram_service import send_lesson_card_to_telegram
                send_lesson_card_to_telegram(res, work_dir=work_dir)
            except Exception:
                pass
        return res
    return {
        "ok": False,
        "error": f"Unknown manage_learning action: {act}. Supported: list_domains, add_domain, archive_domain, teach_now, discover_now, add_card.",
    }
