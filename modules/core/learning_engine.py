"""Active Learning & Spaced Repetition Engine (SM-2 + Interleaving) for JARVIS.

Design invariants:
- Pure deterministic SQLite scheduling (`work/jarvis-learning.sqlite3`): handles 1,000+ cards
  across 50+ domains in < 5 ms with zero LLM tokens spent on selection.
- LLM (cheap fast Gemini model, pluggable for offline tests) is called ONLY to:
  (1) craft one focused micro-lesson respecting domain level, prior titles, and optional PDF/code source,
  (2) generate a varied quiz (mcq / fill_blank / open),
  (3) evaluate the user's answer dynamically and generate a simpler explanation + follow-up when needed.
- Every lifecycle event is recorded in `work/background_events.jsonl` under component="learning".
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from modules.core.background_log import log_background_event

_ROOT_DIR = Path(__file__).resolve().parent.parent.parent
_LOCK = threading.RLock()

# Pluggable text generator for offline unit tests: prompt -> raw_text
TextGenerator = Callable[[str], str]

DEFAULT_DOMAINS: tuple[dict[str, Any], ...] = (
    {
        "name": "قراءة كود بايثون وجارفيس",
        "level": 1,
        "notes": "الهدف قراءة الكود وفهم البنية والقدرة على التعديل، لا حفظ السنتاكس من الصفر. اشرح أولاً بتشبيه يومي بسيط ثم مثال قصير في سطر مستقل.",
    },
    {
        "name": "ميكانيك الأجسام الصلبة",
        "level": 1,
        "notes": "Mécanique du Solide (المتجهات، السرعة، التسارع، العزوم، التورسور، التوازن). ليست ميكانيك محركات. ركّز على فكرة امتحانية دقيقة واحدة بوضوح.",
    },
    {
        "name": "الاستيراد والتجارة من علي بابا",
        "level": 1,
        "notes": "تفاصيل عملية دقيقة للاستيراد من الصين إلى المغرب (Incoterms DDP/FOB/EXW، التجميع groupage، الديوانة، MOQ، حساب هامش الربح، فحص الموردين) بأرقام ومثال واضح.",
    },
)

QUIZ_MODES = ("mcq", "fill_blank", "open")
MAX_QUIZ_ATTEMPTS = 2
DEFAULT_QUIZ_DELAY_HOURS = 4.0
DEFAULT_SNOOZE_HOURS = 4.0
DEFAULT_DAILY_REVIEW_CAP = 3
DEFAULT_SESSION_TTL_MINUTES = 15.0


def _work_dir(work_dir: Path | None = None) -> Path:
    if work_dir is not None:
        return Path(work_dir).expanduser().resolve()
    env_dir = os.environ.get("JARVIS_WORK_DIR")
    return Path(env_dir).expanduser().resolve() if env_dir else (_ROOT_DIR / "work").resolve()


def db_path(work_dir: Path | None = None) -> Path:
    return _work_dir(work_dir) / "jarvis-learning.sqlite3"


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
            active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS learning_cards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            source_ref TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'taught',  -- taught | learning | review
            interval_days REAL NOT NULL DEFAULT 0.0,
            ease REAL NOT NULL DEFAULT 2.5,
            repetitions INTEGER NOT NULL DEFAULT 0,
            lapses INTEGER NOT NULL DEFAULT 0,
            last_quiz_mode TEXT NOT NULL DEFAULT '',
            next_review_at REAL NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            FOREIGN KEY(domain_id) REFERENCES learning_domains(id)
        );
        CREATE INDEX IF NOT EXISTS idx_cards_due ON learning_cards(next_review_at);
        CREATE INDEX IF NOT EXISTS idx_cards_domain ON learning_cards(domain_id);
        CREATE TABLE IF NOT EXISTS learning_sessions (
            chat_id TEXT PRIMARY KEY,
            card_id INTEGER NOT NULL,
            quiz_mode TEXT NOT NULL,
            question TEXT NOT NULL,
            options_json TEXT NOT NULL DEFAULT '[]',
            correct_answer TEXT NOT NULL DEFAULT '',
            attempt INTEGER NOT NULL DEFAULT 1,
            expires_at REAL NOT NULL DEFAULT 0.0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS learning_quiz_messages (
            message_id INTEGER PRIMARY KEY,
            chat_id TEXT NOT NULL,
            card_id INTEGER NOT NULL,
            quiz_mode TEXT NOT NULL,
            question TEXT NOT NULL,
            options_json TEXT NOT NULL DEFAULT '[]',
            correct_answer TEXT NOT NULL DEFAULT '',
            answered INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS learning_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(learning_sessions)")}
    if "expires_at" not in cols:
        conn.execute("ALTER TABLE learning_sessions ADD COLUMN expires_at REAL NOT NULL DEFAULT 0.0")
    qcols = {row["name"] for row in conn.execute("PRAGMA table_info(learning_quiz_messages)")}
    if "answered" not in qcols:
        conn.execute("ALTER TABLE learning_quiz_messages ADD COLUMN answered INTEGER NOT NULL DEFAULT 0")
    return conn


def ensure_default_domains(work_dir: Path | None = None) -> list[dict[str, Any]]:
    """Seed the initial 3 user domains once when the table is empty."""
    now = time.time()
    with _LOCK, _connect(work_dir) as conn:
        count = int(conn.execute("SELECT COUNT(*) FROM learning_domains").fetchone()[0])
        if count == 0:
            for item in DEFAULT_DOMAINS:
                conn.execute(
                    "INSERT OR IGNORE INTO learning_domains(name, level, notes, source_path, active, created_at, updated_at) VALUES(?, ?, ?, '', 1, ?, ?)",
                    (item["name"], int(item["level"]), item["notes"], now, now),
                )
        rows = conn.execute("SELECT * FROM learning_domains WHERE active=1 ORDER BY id ASC").fetchall()
    return [dict(r) for r in rows]


def list_domains(*, include_inactive: bool = False, work_dir: Path | None = None) -> list[dict[str, Any]]:
    ensure_default_domains(work_dir)
    now = time.time()
    with _LOCK, _connect(work_dir) as conn:
        where = "" if include_inactive else "WHERE d.active=1"
        rows = conn.execute(
            f"""
            SELECT d.*,
                   COUNT(c.id) AS card_count,
                   SUM(CASE WHEN c.next_review_at <= ? THEN 1 ELSE 0 END) AS due_count
            FROM learning_domains d
            LEFT JOIN learning_cards c ON c.domain_id = d.id
            {where}
            GROUP BY d.id
            ORDER BY d.id ASC
            """,
            (now,),
        ).fetchall()
    return [
        {**dict(r), "card_count": int(r["card_count"] or 0), "due_count": int(r["due_count"] or 0)}
        for r in rows
    ]


def _normalize(value: str) -> str:
    text = re.sub(r"[\u064b-\u065f\u0670\u0640]", "", str(value or "")).casefold()
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ى", "ي"), ("ة", "ه")):
        text = text.replace(a, b)
    return " ".join(text.split())


def find_domain(query: str, *, work_dir: Path | None = None) -> dict[str, Any] | None:
    domains = list_domains(work_dir=work_dir)
    if not domains:
        return None
    q = _normalize(query)
    if not q:
        return None
    for d in domains:
        if _normalize(d["name"]) == q:
            return d
    for d in domains:
        if q in _normalize(d["name"]) or _normalize(d["name"]) in q:
            return d
    tokens = [t for t in q.split() if len(t) >= 2]
    best = None
    best_score = 0
    for d in domains:
        hay = _normalize(f"{d['name']} {d['notes']}")
        score = sum(1 for t in tokens if t in hay)
        if score > best_score:
            best_score = score
            best = d
    return best


def upsert_domain(
    name: str,
    *,
    level: int | None = None,
    notes: str | None = None,
    source_path: str | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Add a new learning domain or update its level/notes/source_path."""
    ensure_default_domains(work_dir)
    clean_name = " ".join(str(name or "").strip().split())[:120]
    if not clean_name:
        return {"ok": False, "error": "اسم المجال مطلوب."}
    now = time.time()
    existing = find_domain(clean_name, work_dir=work_dir)
    with _LOCK, _connect(work_dir) as conn:
        if existing:
            new_level = max(1, min(5, int(level))) if level is not None else int(existing["level"])
            new_notes = str(notes).strip()[:600] if notes is not None else str(existing["notes"])
            new_src = str(source_path).strip()[:400] if source_path is not None else str(existing["source_path"])
            conn.execute(
                "UPDATE learning_domains SET level=?, notes=?, source_path=?, active=1, updated_at=? WHERE id=?",
                (new_level, new_notes, new_src, now, int(existing["id"])),
            )
            action = "domain_updated"
            domain_id = int(existing["id"])
            final_name = str(existing["name"])
        else:
            new_level = max(1, min(5, int(level if level is not None else 2)))
            new_notes = str(notes or "").strip()[:600]
            new_src = str(source_path or "").strip()[:400]
            cur = conn.execute(
                "INSERT INTO learning_domains(name, level, notes, source_path, active, created_at, updated_at) VALUES(?, ?, ?, ?, 1, ?, ?)",
                (clean_name, new_level, new_notes, new_src, now, now),
            )
            action = "domain_added"
            domain_id = int(cur.lastrowid)
            final_name = clean_name
    log_background_event(
        "learning",
        action,
        ok=True,
        detail=f"domain={final_name} level={new_level}",
        data={"domain_id": domain_id, "name": final_name, "level": new_level},
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "action": action,
        "domain_id": domain_id,
        "name": final_name,
        "level": new_level,
        "notes": new_notes,
        "message": f"تم حفظ المجال «{final_name}» (المستوى {new_level}/5).",
    }


def adjust_domain_level(
    domain_query: str,
    *,
    delta: int | None = None,
    level: int | None = None,
    note_append: str = "",
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Raise/lower a domain's difficulty level (e.g. when user says 'أعرف الأساسيات، ارفع المستوى')."""
    dom = find_domain(domain_query, work_dir=work_dir)
    if not dom:
        return {"ok": False, "error": f"لم أجد مجالاً باسم «{domain_query}». المجالات الحالية: " + ", ".join(d["name"] for d in list_domains(work_dir=work_dir))}
    cur_level = int(dom["level"])
    target_level = max(1, min(5, int(level) if level is not None else cur_level + int(delta or 1)))
    notes = str(dom["notes"] or "")
    extra = str(note_append or "").strip()
    if extra and extra not in notes:
        notes = (notes + " | " + extra).strip(" |")[:600]
    return upsert_domain(dom["name"], level=target_level, notes=notes, work_dir=work_dir)


# --- SM-2 Spaced Repetition & Interleaved Selection -------------------------

def sm2_next_schedule(
    *,
    quality: int,  # 0..5 (0-2 = fail/lapse, 3 = hard/partial, 4 = good, 5 = mastered)
    interval_days: float,
    ease: float,
    repetitions: int,
    lapses: int,
    now: float | None = None,
) -> dict[str, Any]:
    """Pure SM-2 scheduler. Keeps intervals growing smoothly and resets on lapses."""
    ts = time.time() if now is None else float(now)
    q = max(0, min(5, int(quality)))
    ef = max(1.3, float(ease or 2.5))
    reps = max(0, int(repetitions))
    cur_interval = max(0.0, float(interval_days))
    new_lapses = max(0, int(lapses))

    if q < 3:
        new_reps = 0
        new_interval = 1.0  # revisit tomorrow
        new_lapses += 1
        ef = max(1.3, ef - 0.2)
        state = "learning"
    else:
        if reps == 0:
            new_interval = 1.0
        elif reps == 1:
            new_interval = 3.0
        else:
            new_interval = round(cur_interval * ef, 2)
        if q == 3:
            new_interval = max(1.0, round(new_interval * 0.75, 2))
        new_interval = min(new_interval, 180.0)
        new_reps = reps + 1
        ef = max(1.3, round(ef + (0.1 - (5 - q) * (0.08 + (5 - q) * 0.02)), 3))
        state = "review"

    return {
        "state": state,
        "interval_days": new_interval,
        "ease": ef,
        "repetitions": new_reps,
        "lapses": new_lapses,
        "next_review_at": ts + new_interval * 86_400.0,
    }


def select_due_cards(
    limit: int = DEFAULT_DAILY_REVIEW_CAP,
    *,
    now: float | None = None,
    work_dir: Path | None = None,
    include_taught: bool = True,
) -> list[dict[str, Any]]:
    """Select due cards efficiently across any scale (1,000+ cards / 50+ domains) with domain interleaving.

    Priority score favors:
    1. Unquizzed newly-taught cards whose delay expired (state='taught'),
    2. Harder / previously forgotten cards (`lapses`),
    3. More overdue cards (`(now - next_review_at) / max(1, interval_days)`).
    Interleaving guarantees we pick at most one card per domain before taking a second card
    from any domain, so the user rotates across topics instead of drilling one domain.
    """
    ts = time.time() if now is None else float(now)
    cap = max(1, min(int(limit or DEFAULT_DAILY_REVIEW_CAP), 20))
    state_filter = "" if include_taught else "AND c.state != 'taught'"
    with _LOCK, _connect(work_dir) as conn:
        rows = conn.execute(
            f"""
            SELECT c.*, d.name AS domain_name, d.level AS domain_level, d.notes AS domain_notes
            FROM learning_cards c
            JOIN learning_domains d ON d.id = c.domain_id
            WHERE d.active = 1 AND c.next_review_at <= ? {state_filter}
            ORDER BY c.next_review_at ASC
            LIMIT 500
            """,
            (ts,),
        ).fetchall()

    candidates: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        item = dict(row)
        overdue_days = max(0.0, (ts - float(item["next_review_at"])) / 86_400.0)
        rel_overdue = overdue_days / max(1.0, float(item["interval_days"] or 1.0))
        taught_boost = 50.0 if item["state"] == "taught" else 0.0
        difficulty_boost = min(20.0, float(item["lapses"] or 0) * 3.0) + max(0.0, (2.5 - float(item["ease"] or 2.5)) * 5.0)
        score = taught_boost + difficulty_boost + min(30.0, rel_overdue * 4.0)
        candidates.append((score, item))

    candidates.sort(key=lambda pair: (pair[0], -float(pair[1]["next_review_at"])), reverse=True)

    # Interleaving pass: take highest-priority card from distinct domains first, then backfill if needed.
    selected: list[dict[str, Any]] = []
    seen_domains: set[int] = set()
    deferred: list[dict[str, Any]] = []
    for _score, card in candidates:
        dom_id = int(card["domain_id"])
        if dom_id not in seen_domains:
            selected.append(card)
            seen_domains.add(dom_id)
            if len(selected) >= cap:
                break
        else:
            deferred.append(card)
    for card in deferred:
        if len(selected) >= cap:
            break
        selected.append(card)
    return selected


def add_card(
    domain_name: str,
    title: str,
    content: str,
    *,
    source_ref: str = "",
    quiz_delay_hours: float | None = None,
    state: str = "taught",
    now: float | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Persist one focused learning card under a domain (auto-creates domain if needed)."""
    ts = time.time() if now is None else float(now)
    dom = find_domain(domain_name, work_dir=work_dir)
    if not dom:
        created = upsert_domain(domain_name, work_dir=work_dir)
        if not created.get("ok"):
            return created
        dom = find_domain(created["name"], work_dir=work_dir)
    assert dom is not None
    clean_title = " ".join(str(title or "").strip().split())[:160]
    clean_content = str(content or "").strip()[:2_500]
    if not clean_title or not clean_content:
        return {"ok": False, "error": "عنوان ومحتوى البطاقة مطلوبان."}
    delay = (
        float(quiz_delay_hours)
        if quiz_delay_hours is not None
        else float(os.getenv("JARVIS_LEARN_QUIZ_DELAY_HOURS", str(DEFAULT_QUIZ_DELAY_HOURS)))
    )
    next_due = ts + max(0.0, delay) * 3_600.0
    with _LOCK, _connect(work_dir) as conn:
        cur = conn.execute(
            """
            INSERT INTO learning_cards(
                domain_id, title, content, source_ref, state, interval_days, ease,
                repetitions, lapses, last_quiz_mode, next_review_at, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, 0.0, 2.5, 0, 0, '', ?, ?, ?)
            """,
            (int(dom["id"]), clean_title, clean_content, str(source_ref or "")[:240], state, next_due, ts, ts),
        )
        card_id = int(cur.lastrowid)
    log_background_event(
        "learning",
        "card_added",
        ok=True,
        detail=f"card#{card_id} [{dom['name']}] {clean_title[:80]}",
        data={"card_id": card_id, "domain": dom["name"], "delay_hours": delay},
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "card_id": card_id,
        "domain": dom["name"],
        "title": clean_title,
        "content": clean_content,
        "next_review_at": next_due,
        "message": f"حُفظت بطاقة «{clean_title}» في مجال «{dom['name']}».",
    }


def get_card(card_id: int, *, work_dir: Path | None = None) -> dict[str, Any] | None:
    with _LOCK, _connect(work_dir) as conn:
        row = conn.execute(
            """
            SELECT c.*, d.name AS domain_name, d.level AS domain_level, d.notes AS domain_notes
            FROM learning_cards c
            JOIN learning_domains d ON d.id = c.domain_id
            WHERE c.id = ?
            """,
            (int(card_id),),
        ).fetchone()
    return dict(row) if row else None


def pick_next_domain_for_new_lesson(
    domain_query: str = "",
    *,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Pick the explicitly requested domain, or rotate cleanly to the least-recently-taught domain."""
    ensure_default_domains(work_dir)
    if str(domain_query or "").strip():
        found = find_domain(domain_query, work_dir=work_dir)
        if found:
            return found
    with _LOCK, _connect(work_dir) as conn:
        row = conn.execute(
            """
            SELECT d.*, COALESCE(MAX(c.created_at), 0) AS last_card_at
            FROM learning_domains d
            LEFT JOIN learning_cards c ON c.domain_id = d.id
            WHERE d.active = 1
            GROUP BY d.id
            ORDER BY last_card_at ASC, d.id ASC
            LIMIT 1
            """
        ).fetchone()
    return dict(row)


def _recent_titles_for_domain(domain_id: int, limit: int = 25, *, work_dir: Path | None = None) -> list[str]:
    with _LOCK, _connect(work_dir) as conn:
        rows = conn.execute(
            "SELECT title FROM learning_cards WHERE domain_id=? ORDER BY id DESC LIMIT ?",
            (int(domain_id), int(limit)),
        ).fetchall()
    return [str(r["title"]) for r in rows]


# --- Source Excerpt Reader (PDF / Python code) ------------------------------

def _read_source_excerpt(source_path: str, *, max_chars: int = 2_400) -> tuple[str, str]:
    """Extract a safe excerpt from a PDF (via read_pdf_document) or local code/text file."""
    raw = str(source_path or "").strip()
    if not raw:
        return "", ""
    path = Path(raw).expanduser()
    if path.suffix.casefold() == ".pdf":
        try:
            from tools_files import read_pdf_document
            res = read_pdf_document(str(path), mode="overview")
            if res.get("ok"):
                excerpt = str(res.get("content") or res.get("summary") or res.get("text") or "")[:max_chars]
                return excerpt, path.name
        except Exception:
            pass
        return "", ""
    # Allow reading project Python files (like main.py / modules/) for the JARVIS code-reading domain.
    try:
        resolved = path.resolve()
        if resolved.is_file() and resolved.suffix.casefold() in {".py", ".txt", ".md"}:
            # Never read secrets
            if resolved.name.casefold() in {".env", ".env.local"} or "work" in resolved.parts:
                return "", ""
            text = resolved.read_text(encoding="utf-8", errors="replace")
            return text[:max_chars], resolved.name
    except OSError:
        pass
    return "", ""


# --- LLM Calls (Pluggable) --------------------------------------------------

def default_generate(prompt: str) -> str:
    """Call Gemini fast model for lesson/quiz/evaluation. Raises on failure."""
    from google import genai
    from google.genai import types
    from config import MODEL_ROLE_FAST_TOOLS, get_api_keys

    keys = get_api_keys()
    if not keys:
        raise RuntimeError("No Gemini API key configured.")
    last_exc: Exception | None = None
    models = list(dict.fromkeys([MODEL_ROLE_FAST_TOOLS, "gemini-3.1-flash-lite", "gemini-2.5-flash"]))
    dead_keys: set[int] = set()
    for model in models:
        for idx, key in enumerate(keys):
            if idx in dead_keys:
                continue
            try:
                client = genai.Client(api_key=key)
                resp = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=0.4, max_output_tokens=1_000),
                )
                text = str(resp.text or "").strip()
                if text:
                    return text
            except Exception as exc:
                last_exc = exc
                err_low = str(exc).lower()
                if any(tok in err_low for tok in ("api key not valid", "api_key_invalid", "unauthenticated", "permission")):
                    dead_keys.add(idx)
    raise RuntimeError(f"Learning model failed: {type(last_exc).__name__ if last_exc else 'empty'}")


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


def generate_new_lesson(
    domain_query: str = "",
    *,
    source_path: str = "",
    generate: TextGenerator | None = None,
    quiz_delay_hours: float | None = None,
    now: float | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate and persist ONE deep, concrete micro-lesson (never generic fluff)."""
    dom = pick_next_domain_for_new_lesson(domain_query, work_dir=work_dir)
    prior_titles = _recent_titles_for_domain(int(dom["id"]), work_dir=work_dir)
    effective_source = source_path or str(dom.get("source_path") or "")
    excerpt, source_label = _read_source_excerpt(effective_source)
    level_desc = {
        1: "1/5 (مبتدئ — أساسيات واضحة بأمثلة ملموسة)",
        2: "2/5 (متوسط أول — تفاصيل عملية تتجاوز الكلام العام)",
        3: "3/5 (متوسط متقدم — حالات واقعية وفخاخ شائعة وأرقام/معادلات)",
        4: "4/5 (متقدم — تحليل عميق ومقارنات تقنية دقيقة)",
        5: "5/5 (خبير — حالات حدّية وتفاصيل هندسية/تجارية دقيقة جداً)",
    }.get(int(dom["level"]), "2/5")

    prompt = (
        "أنت مدرّب شخصي ممتاز يشرح بأسلوب واضح جداً ومريح للعين، بدون جمل أكاديمية معقدة.\n"
        f"المجال: {dom['name']}\n"
        f"المستوى الحالي للمستخدم: {level_desc}\n"
        f"ملاحظات التوجيه لهذا المجال: {dom.get('notes') or 'لا توجد'}\n"
        f"مواضيع سابقة لا تكررها: {', '.join(prior_titles) if prior_titles else '(لا يوجد بعد)'}\n"
        + (f"\nمقتطف من ملف المستخدم ({source_label}) — اعتمد عليه مباشرة:\n{excerpt}\n" if excerpt else "")
        + "\nقواعد صارمة للأسلوب والتنسيق:\n"
        "1. اختر **نقطة واحدة صغيرة ومحددة** تناسب المستوى الحالي تماماً.\n"
        "2. **ممنوع** خلط أسطر الكود أو عبارات إنجليزية طويلة داخل الجمل العربية (لأن ذلك يفسد القراءة في تليجرام). "
        "اكتب الشرح بالعربية السلسة، وضع أي كود أو معادلة في **سطر مستقل داخل كتلة ```**.\n"
        "3. قسّم حقل content إلى 4 فقرات قصيرة مفصولة بسطر فارغ بالضبط بهذا الشكل:\n"
        "   - 💡 التشبيه البسيط: جملة أو جملتان من الحياة اليومية تقرّب الفكرة فوراً.\n"
        "   - 📌 الفكرة: سطران واضحان بدون مصطلحات غامضة (وإن ذكرت مصطلحاً إنجليزياً اشرحه ببساطة).\n"
        "   - 🔎 مثال عملي: مثال قصير جداً (سطران إلى 4 أسطر كحد أقصى في سطر مستقل أو كتلة ```).\n"
        "   - ⚠️ انتبه: خطأ شائع واحد في سطر واحد.\n"
        'أعد JSON صالحاً فقط بهذا الشكل: {"title": "عنوان واضح وقصير", "content": "النص المنسّق بالفقرات الأربع"}'
    )
    gen = generate or default_generate
    try:
        parsed = _extract_json_object(gen(prompt))
    except Exception as exc:
        log_background_event("learning", "lesson_generation_failed", ok=False, detail=str(exc), work_dir=work_dir)
        return {"ok": False, "error": f"تعذّر توليد المعلومة: {type(exc).__name__}"}

    title = str(parsed.get("title") or "").strip()
    content = str(parsed.get("content") or "").strip()
    saved = add_card(
        dom["name"],
        title,
        content,
        source_ref=source_label,
        quiz_delay_hours=quiz_delay_hours,
        state="taught",
        now=now,
        work_dir=work_dir,
    )
    if not saved.get("ok"):
        return saved
    saved["domain_level"] = int(dom["level"])
    return saved


def explain_card_simpler(
    card_id: int,
    *,
    generate: TextGenerator | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Re-explain an existing card at an ultra-simple everyday-analogy level when the user taps 'لم أفهم'."""
    card = get_card(card_id, work_dir=work_dir)
    if not card:
        return {"ok": False, "error": "لم أجد هذه البطاقة لإعادة شرحها."}
    prompt = (
        "المستخدم ضغط زر «لم أفهم» على المعلومة التالية. أعد شرحها له بأبسط طريقة ممكنة كأنك تشرح لصديقك في دقيقة:\n"
        f"المجال: {card['domain_name']} | العنوان: {card['title']}\n"
        f"النص السابق الذي كان صعباً:\n{card['content']}\n\n"
        "قواعد صارمة:\n"
        "1. ابدأ بتشبيه من الحياة اليومية (مطبخ، مطعم، حقيبة، سيارة...) يفهمه أي إنسان فوراً.\n"
        "2. اشرح الفكرة بالعربية السلسة بدون مصطلحات معقدة.\n"
        "3. لا تخلط الكود داخل الجمل العربية — ضع أي مثال كود (سطرين فقط!) في كتلة ``` مستقلة.\n"
        "4. أجب في 5–7 أسطر قصيرة مفصولة بأسطر فارغة، دون مقدمة.\n"
        "أخرج الشرح المبسط مباشرة كنص عادي."
    )
    gen = generate or default_generate
    try:
        simpler = str(gen(prompt) or "").strip()
    except Exception as exc:
        log_background_event("learning", "simpler_explain_failed", ok=False, detail=str(exc), work_dir=work_dir)
        return {"ok": False, "error": f"تعذّرت إعادة الشرح: {type(exc).__name__}"}
    if not simpler:
        return {"ok": False, "error": "أعاد النموذج شرحاً فارغاً."}
    log_background_event(
        "learning",
        "card_reexplained_simpler",
        ok=True,
        detail=f"card#{card_id} [{card['domain_name']}]",
        data={"card_id": int(card_id), "chars": len(simpler)},
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "card_id": int(card_id),
        "domain": card["domain_name"],
        "title": card["title"],
        "content": simpler,
    }


def _session_ttl_seconds() -> float:
    try:
        mins = float(os.getenv("JARVIS_LEARN_SESSION_TTL_MINUTES", str(DEFAULT_SESSION_TTL_MINUTES)))
    except ValueError:
        mins = DEFAULT_SESSION_TTL_MINUTES
    return max(60.0, min(mins * 60.0, 24 * 3600.0))


def _choose_quiz_mode(last_mode: str, repetitions: int) -> str:
    idx = (QUIZ_MODES.index(last_mode) + 1) % len(QUIZ_MODES) if last_mode in QUIZ_MODES else (repetitions % len(QUIZ_MODES))
    return QUIZ_MODES[idx]


def create_quiz_for_card(
    card_id: int,
    *,
    chat_id: str,
    mode: str | None = None,
    generate: TextGenerator | None = None,
    now: float | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate a quiz (mcq / fill_blank / open) for a card and open an active session."""
    card = get_card(card_id, work_dir=work_dir)
    if not card:
        return {"ok": False, "error": "البطاقة غير موجودة."}
    quiz_mode = mode if mode in QUIZ_MODES else _choose_quiz_mode(str(card.get("last_quiz_mode") or ""), int(card.get("repetitions") or 0))
    mode_instruction = {
        "mcq": 'صيغة السؤال: اختيار من متعدد بـ 4 خيارات قصيرة ومميزة (خيار واحد صحيح فقط). أعد JSON: {"question": "...", "options": ["...", "...", "...", "..."], "correct_index": 0, "correct_answer": "نص الجواب الصحيح"}',
        "fill_blank": 'صيغة السؤال: أكمل الفراغ (ضع ____ مكان المصطلح أو المفهوم الأساسي). أعد JSON: {"question": "...", "options": [], "correct_answer": "الكلمة أو الفكرة المطلوبة"}',
        "open": 'صيغة السؤال: سؤال فهم تطبيقي قصير يجيب عنه المستخدم بصوته أو كتابةً في جملتين. أعد JSON: {"question": "...", "options": [], "correct_answer": "النقاط الجوهرية للجواب الصحيح"}',
    }[quiz_mode]

    prompt = (
        "أنت تختبر فهم المستخدم لمعلومة تعلمها سابقاً. لا تكرر نص المعلومة حرفياً داخل السؤال؛ اختبر الفهم والتطبيق.\n"
        f"المجال: {card['domain_name']} (المستوى {card['domain_level']}/5)\n"
        f"العنوان: {card['title']}\n"
        f"المعلومة:\n{card['content']}\n\n"
        f"{mode_instruction}\n"
        "أعد JSON صالحاً فقط بدون أي نص إضافي."
    )
    gen = generate or default_generate
    try:
        parsed = _extract_json_object(gen(prompt))
    except Exception as exc:
        log_background_event("learning", "quiz_generation_failed", ok=False, detail=str(exc), work_dir=work_dir)
        return {"ok": False, "error": f"تعذّر توليد السؤال: {type(exc).__name__}"}

    question = str(parsed.get("question") or "").strip()
    options = [str(o).strip() for o in (parsed.get("options") or []) if str(o).strip()][:4]
    correct_answer = str(parsed.get("correct_answer") or "").strip()
    if quiz_mode == "mcq":
        if len(options) < 2:
            quiz_mode = "open"
            options = []
        else:
            idx = int(parsed.get("correct_index", 0) or 0)
            idx = max(0, min(len(options) - 1, idx))
            correct_answer = f"{idx}|{options[idx]}"

    if not question:
        return {"ok": False, "error": "أعاد النموذج سؤالاً فارغاً."}

    ts = time.time() if now is None else float(now)
    expires_at = ts + _session_ttl_seconds()
    with _LOCK, _connect(work_dir) as conn:
        conn.execute("UPDATE learning_cards SET last_quiz_mode=?, updated_at=? WHERE id=?", (quiz_mode, ts, int(card_id)))
        conn.execute(
            """
            INSERT OR REPLACE INTO learning_sessions(
                chat_id, card_id, quiz_mode, question, options_json, correct_answer, attempt, expires_at, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (str(chat_id), int(card_id), quiz_mode, question, json.dumps(options, ensure_ascii=False), correct_answer, expires_at, ts, ts),
        )

    log_background_event(
        "learning",
        "quiz_started",
        ok=True,
        detail=f"card#{card_id} mode={quiz_mode} [{card['domain_name']}]",
        data={"card_id": int(card_id), "mode": quiz_mode, "domain": card["domain_name"]},
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "card_id": int(card_id),
        "domain": card["domain_name"],
        "title": card["title"],
        "quiz_mode": quiz_mode,
        "question": question,
        "options": options,
    }


def _snooze_seconds() -> float:
    try:
        hours = float(os.getenv("JARVIS_LEARN_SNOOZE_HOURS", str(DEFAULT_SNOOZE_HOURS)))
    except ValueError:
        hours = DEFAULT_SNOOZE_HOURS
    return max(0.25, hours) * 3_600.0


def get_active_session(chat_id: str, *, now: float | None = None, work_dir: Path | None = None) -> dict[str, Any] | None:
    ts = time.time() if now is None else float(now)
    with _LOCK, _connect(work_dir) as conn:
        row = conn.execute("SELECT * FROM learning_sessions WHERE chat_id=?", (str(chat_id),)).fetchone()
        if not row:
            return None
        item = dict(row)
        expires_at = float(item.get("expires_at") or 0.0)
        if expires_at <= 0.0:
            expires_at = float(item.get("updated_at") or 0.0) + _session_ttl_seconds()
        if ts >= expires_at:
            snooze_s = _snooze_seconds()
            snoozed_until = ts + snooze_s
            conn.execute("DELETE FROM learning_sessions WHERE chat_id=?", (str(chat_id),))
            conn.execute(
                "UPDATE learning_cards SET next_review_at = MAX(next_review_at, ?), updated_at = ? WHERE id = ?",
                (snoozed_until, ts, int(item["card_id"])),
            )
            log_background_event(
                "learning",
                "session_expired",
                ok=True,
                detail=f"Auto-closed unanswered quiz for card#{item['card_id']} after TTL (snoozed {snooze_s / 3600.0:.1f}h)",
                data={
                    "chat_id": str(chat_id),
                    "card_id": int(item["card_id"]),
                    "snooze_hours": round(snooze_s / 3600.0, 2),
                },
                work_dir=work_dir,
            )
            return None
    try:
        item["options"] = json.loads(item.get("options_json") or "[]")
    except json.JSONDecodeError:
        item["options"] = []
    return item


def register_quiz_message(chat_id: str, message_id: int | None, *, work_dir: Path | None = None) -> None:
    """Remember a sent Telegram quiz message_id so swiping Reply or clicking buttons always binds to that exact quiz."""
    if not message_id:
        return
    session = get_active_session(chat_id, work_dir=work_dir)
    if not session:
        return
    with _LOCK, _connect(work_dir) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO learning_quiz_messages(
                message_id, chat_id, card_id, quiz_mode, question, options_json, correct_answer, answered, created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                int(message_id),
                str(chat_id),
                int(session["card_id"]),
                str(session["quiz_mode"]),
                str(session["question"]),
                str(session["options_json"]),
                str(session["correct_answer"]),
                time.time(),
            ),
        )


def mark_quiz_message_answered(
    chat_id: str,
    card_id: int | None = None,
    *,
    message_id: int | None = None,
    work_dir: Path | None = None,
) -> None:
    """Mark quiz message(s) as answered so stale inline buttons cannot be re-evaluated."""
    with _LOCK, _connect(work_dir) as conn:
        if message_id is not None:
            conn.execute(
                "UPDATE learning_quiz_messages SET answered=1 WHERE message_id=? AND chat_id=?",
                (int(message_id), str(chat_id)),
            )
        if card_id is not None:
            conn.execute(
                "UPDATE learning_quiz_messages SET answered=1 WHERE card_id=? AND chat_id=?",
                (int(card_id), str(chat_id)),
            )


def resolve_callback_quiz_session(
    chat_id: str,
    message_id: int | None,
    *,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Bind an MCQ button click to the exact quiz message it belongs to, rejecting already-answered buttons."""
    if message_id:
        with _LOCK, _connect(work_dir) as conn:
            row = conn.execute(
                "SELECT * FROM learning_quiz_messages WHERE message_id=? AND chat_id=?",
                (int(message_id), str(chat_id)),
            ).fetchone()
            if row:
                if int(row["answered"] or 0) == 1:
                    return {
                        "ok": False,
                        "already_answered": True,
                        "card_id": int(row["card_id"]),
                        "error": "تمت الإجابة على هذا السؤال مسبقاً ✅",
                    }
                existing = conn.execute(
                    "SELECT * FROM learning_sessions WHERE chat_id=?",
                    (str(chat_id),),
                ).fetchone()
                attempt = (
                    int(existing["attempt"] or 1)
                    if existing and int(existing["card_id"]) == int(row["card_id"]) and str(existing["question"]) == str(row["question"])
                    else 1
                )
                now = time.time()
                expires_at = now + _session_ttl_seconds()
                conn.execute(
                    """
                    INSERT OR REPLACE INTO learning_sessions(
                        chat_id, card_id, quiz_mode, question, options_json, correct_answer, attempt, expires_at, created_at, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(chat_id),
                        int(row["card_id"]),
                        str(row["quiz_mode"]),
                        str(row["question"]),
                        str(row["options_json"]),
                        str(row["correct_answer"]),
                        attempt,
                        expires_at,
                        now,
                        now,
                    ),
                )
        session = get_active_session(chat_id, work_dir=work_dir)
        if session:
            return {"ok": True, "session": session}

    active = get_active_session(chat_id, work_dir=work_dir)
    if active:
        return {"ok": True, "session": active}
    return {"ok": False, "error": "انتهت صلاحية هذا السؤال. استخدم /review لسؤال جديد."}


def restore_session_from_reply(chat_id: str, reply_to_message_id: int | None, *, work_dir: Path | None = None) -> dict[str, Any] | None:
    """If the user replied directly to an earlier unanswered quiz message, restore that quiz session to grade their answer."""
    if not reply_to_message_id:
        return None
    with _LOCK, _connect(work_dir) as conn:
        row = conn.execute(
            "SELECT * FROM learning_quiz_messages WHERE message_id=? AND chat_id=?",
            (int(reply_to_message_id), str(chat_id)),
        ).fetchone()
        if not row or int(row["answered"] or 0) == 1:
            return None
        now = time.time()
        expires_at = now + _session_ttl_seconds()
        conn.execute(
            """
            INSERT OR REPLACE INTO learning_sessions(
                chat_id, card_id, quiz_mode, question, options_json, correct_answer, attempt, expires_at, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (
                str(chat_id),
                int(row["card_id"]),
                str(row["quiz_mode"]),
                str(row["question"]),
                str(row["options_json"]),
                str(row["correct_answer"]),
                expires_at,
                now,
                now,
            ),
        )
    return get_active_session(chat_id, work_dir=work_dir)


def clear_active_session(chat_id: str, *, work_dir: Path | None = None) -> None:
    with _LOCK, _connect(work_dir) as conn:
        conn.execute("DELETE FROM learning_sessions WHERE chat_id=?", (str(chat_id),))


def _apply_review_outcome(card: dict[str, Any], quality: int, *, work_dir: Path | None = None) -> dict[str, Any]:
    sched = sm2_next_schedule(
        quality=quality,
        interval_days=float(card["interval_days"]),
        ease=float(card["ease"]),
        repetitions=int(card["repetitions"]),
        lapses=int(card["lapses"]),
    )
    now = time.time()
    with _LOCK, _connect(work_dir) as conn:
        conn.execute(
            """
            UPDATE learning_cards
            SET state=?, interval_days=?, ease=?, repetitions=?, lapses=?, next_review_at=?, updated_at=?
            WHERE id=?
            """,
            (
                sched["state"],
                sched["interval_days"],
                sched["ease"],
                sched["repetitions"],
                sched["lapses"],
                sched["next_review_at"],
                now,
                int(card["id"]),
            ),
        )
    log_background_event(
        "learning",
        "review_recorded",
        ok=quality >= 3,
        detail=f"card#{card['id']} quality={quality} next_in={sched['interval_days']}d",
        data={"card_id": int(card["id"]), "quality": quality, "interval_days": sched["interval_days"], "lapses": sched["lapses"]},
        work_dir=work_dir,
    )
    return sched


def evaluate_answer(
    chat_id: str,
    user_answer: str,
    *,
    selected_option_index: int | None = None,
    generate: TextGenerator | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Grade the user's answer dynamically. If wrong on attempt 1, explain simply and ask a follow-up!"""
    session = get_active_session(chat_id, work_dir=work_dir)
    if not session:
        return {"ok": False, "error": "لا يوجد سؤال نشط حالياً."}
    card = get_card(int(session["card_id"]), work_dir=work_dir)
    if not card:
        clear_active_session(chat_id, work_dir=work_dir)
        return {"ok": False, "error": "البطاقة غير موجودة."}

    attempt = int(session["attempt"] or 1)
    quiz_mode = str(session["quiz_mode"])

    if selected_option_index is not None and quiz_mode != "mcq":
        return {
            "ok": False,
            "error": "هذا الزر يخص سؤالاً قديماً. أجب على السؤال الحالي بالكتابة أو الصوت، أو ابدأ سؤالاً جديداً بـ /review.",
        }

    # Fast deterministic path for MCQ inline button clicks when the answer is right!
    if quiz_mode == "mcq" and selected_option_index is not None and "|" in str(session["correct_answer"]):
        correct_idx_str, correct_text = str(session["correct_answer"]).split("|", 1)
        correct_idx = int(correct_idx_str)
        if int(selected_option_index) == correct_idx:
            sched = _apply_review_outcome(card, quality=5 if attempt == 1 else 4, work_dir=work_dir)
            clear_active_session(chat_id, work_dir=work_dir)
            mark_quiz_message_answered(chat_id, int(card["id"]), work_dir=work_dir)
            return {
                "ok": True,
                "card_id": int(card["id"]),
                "verdict": "mastered",
                "finished": True,
                "next_interval_days": sched["interval_days"],
                "reply": f"✅ إجابة صحيحة ممتازة! («{correct_text}»)\n🗓️ المراجعة القادمة لهذه الفكرة بعد {sched['interval_days']:g} يوم.",
            }
        # Wrong MCQ choice -> fall through to dynamic explanation + follow-up question!
        chosen = session["options"][selected_option_index] if 0 <= selected_option_index < len(session["options"]) else str(selected_option_index)
        user_answer = f"اخترتُ: {chosen} (والجواب الصحيح هو: {correct_text})"

    # Dynamic LLM evaluation (handles Arabic/Darija/French/English voice/text answers)
    can_followup = attempt < MAX_QUIZ_ATTEMPTS
    prompt = (
        "أنت تقيّم إجابة طالب على سؤال مراجعة. كن مشجّعاً وواضحاً وبالعربية المبسطة.\n"
        f"المجال: {card['domain_name']} | العنوان: {card['title']}\n"
        f"المعلومة الأصلية:\n{card['content']}\n"
        f"السؤال المطروح: {session['question']}\n"
        f"الجواب المرجعي: {session['correct_answer']}\n"
        f"إجابة المستخدم (قد تكون مفرّغة من الصوت بالدارجة أو خليط لغات): {user_answer}\n"
        f"رقم المحاولة: {attempt} من {MAX_QUIZ_ATTEMPTS}\n\n"
        "قيّم الفهم الحقيقي لا الحفظ الحرفي:\n"
        "- verdict = 'mastered' إذا فهم الجوهر بشكل صحيح.\n"
        "- verdict = 'partial' إذا فهم جزءاً ونسي نقطة مهمة.\n"
        "- verdict = 'wrong' إذا أخطأ أو قال لا أعرف.\n"
        + (
            "إذا كان التقييم partial أو wrong، اكتب شرحاً أبسط بمثال ملموس في field feedback، "
            "ثم اطرح سؤالاً متابعاً قصيراً ومباشراً في field followup_question لتتأكد أنه فهم الآن.\n"
            if can_followup
            else "هذه المحاولة الأخيرة؛ اكتب الخلاصة الواضحة في feedback واترك followup_question فارغاً.\n"
        )
        + 'أعد JSON صالحاً فقط: {"verdict": "mastered|partial|wrong", "feedback": "...", "followup_question": "..."}'
    )
    gen = generate or default_generate
    try:
        parsed = _extract_json_object(gen(prompt))
    except Exception as exc:
        log_background_event("learning", "eval_failed", ok=False, detail=str(exc), work_dir=work_dir)
        return {"ok": False, "error": f"تعذّر تقييم الإجابة حالياً: {type(exc).__name__}"}

    verdict = str(parsed.get("verdict") or "wrong").strip().lower()
    if verdict not in {"mastered", "partial", "wrong"}:
        verdict = "partial"
    feedback = str(parsed.get("feedback") or "").strip()
    followup = str(parsed.get("followup_question") or "").strip()

    if verdict == "mastered":
        quality = 5 if attempt == 1 else 4
        sched = _apply_review_outcome(card, quality=quality, work_dir=work_dir)
        clear_active_session(chat_id, work_dir=work_dir)
        mark_quiz_message_answered(chat_id, int(card["id"]), work_dir=work_dir)
        return {
            "ok": True,
            "card_id": int(card["id"]),
            "verdict": "mastered",
            "finished": True,
            "next_interval_days": sched["interval_days"],
            "reply": f"✅ ممتاز! {feedback}\n🗓️ المراجعة القادمة بعد {sched['interval_days']:g} يوم.",
        }

    if can_followup and followup:
        now = time.time()
        expires_at = now + _session_ttl_seconds()
        with _LOCK, _connect(work_dir) as conn:
            conn.execute(
                "UPDATE learning_sessions SET quiz_mode='open', question=?, options_json='[]', attempt=?, expires_at=?, updated_at=? WHERE chat_id=?",
                (followup, attempt + 1, expires_at, now, str(chat_id)),
            )
        return {
            "ok": True,
            "card_id": int(card["id"]),
            "verdict": verdict,
            "finished": False,
            "followup_question": followup,
            "reply": f"💡 {feedback}\n\n🔄 للتأكد أن الفكرة ثبتت (أجب بالصوت أو الكتابة):\n{followup}",
        }

    # Final attempt failed or partial -> update SM-2 accordingly and close session
    quality = 3 if verdict == "partial" else 1
    sched = _apply_review_outcome(card, quality=quality, work_dir=work_dir)
    clear_active_session(chat_id, work_dir=work_dir)
    mark_quiz_message_answered(chat_id, int(card["id"]), work_dir=work_dir)
    prefix = "👍 قريب جداً!" if verdict == "partial" else "📌 لا بأس، هذه خلاصة الفكرة:"
    return {
        "ok": True,
        "card_id": int(card["id"]),
        "verdict": verdict,
        "finished": True,
        "next_interval_days": sched["interval_days"],
        "reply": f"{prefix} {feedback}\n🗓️ سنراجعها معاً بعد {sched['interval_days']:g} يوم لتثبيتها.",
    }


def get_meta(key: str, default: str = "", *, work_dir: Path | None = None) -> str:
    with _LOCK, _connect(work_dir) as conn:
        row = conn.execute("SELECT value FROM learning_meta WHERE key=?", (str(key),)).fetchone()
    return str(row["value"]) if row else default


def set_meta(key: str, value: str, *, work_dir: Path | None = None) -> None:
    with _LOCK, _connect(work_dir) as conn:
        conn.execute("INSERT OR REPLACE INTO learning_meta(key, value) VALUES(?, ?)", (str(key), str(value)))


def reschedule_card_next_review(
    card_id: int,
    delay_hours: float | None = None,
    *,
    now: float | None = None,
    work_dir: Path | None = None,
) -> None:
    """Shift a card's next_review_at relative to actual delivery time."""
    ts = time.time() if now is None else float(now)
    hours = float(
        delay_hours
        if delay_hours is not None
        else float(os.getenv("JARVIS_LEARN_QUIZ_DELAY_HOURS", str(DEFAULT_QUIZ_DELAY_HOURS)) or DEFAULT_QUIZ_DELAY_HOURS)
    )
    with _LOCK, _connect(work_dir) as conn:
        conn.execute("UPDATE learning_cards SET next_review_at=? WHERE id=?", (ts + max(0.0, hours) * 3600.0, int(card_id)))


def format_topics_summary(*, work_dir: Path | None = None) -> str:
    domains = list_domains(work_dir=work_dir)
    total_cards = sum(d["card_count"] for d in domains)
    total_due = sum(d["due_count"] for d in domains)
    lines = [f"📚 مجالات التعلّم ({len(domains)} مجالات | {total_cards} بطاقة | {total_due} مستحقة اليوم):"]
    for d in domains:
        lines.append(f"• {d['name']} — المستوى {d['level']}/5 ({d['card_count']} بطاقة، مستحق: {d['due_count']})")
    lines.append("\nالأوامر: /learn [المجال] — /review — /add المجال | المعلومة")
    lines.append("أو اطلب بصوتك: «أضف مجال X» أو «ارفع المستوى في مجال Y».")
    return "\n".join(lines)


def manage_learning_action(
    action: str,
    *,
    domain: str = "",
    level: int | None = None,
    notes: str = "",
    content: str = "",
    title: str = "",
    source_path: str = "",
    send_to_telegram: bool = False,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Unified tool entry point for BOTH PC Voice and Telegram orchestrator."""
    act = str(action or "").strip().lower()
    if act == "list_domains":
        return {"ok": True, "domains": list_domains(work_dir=work_dir), "message": format_topics_summary(work_dir=work_dir)}
    if act == "add_domain":
        return upsert_domain(domain, level=level, notes=notes or None, source_path=source_path or None, work_dir=work_dir)
    if act == "raise_level":
        return adjust_domain_level(domain, delta=1, level=level, note_append=notes or "المستخدم يعرف الأساسيات — قدّم مستوى أعمق", work_dir=work_dir)
    if act == "lower_level":
        return adjust_domain_level(domain, delta=-1, level=level, note_append=notes, work_dir=work_dir)
    if act == "add_card":
        return add_card(domain or "عام", title or content[:60], content, source_ref=source_path, work_dir=work_dir)
    if act == "teach_now":
        res = generate_new_lesson(domain, source_path=source_path, work_dir=work_dir)
        if res.get("ok") and send_to_telegram:
            try:
                from modules.core.telegram_service import send_lesson_card_to_telegram
                send_lesson_card_to_telegram(res)
            except Exception:
                pass
        return res
    return {
        "ok": False,
        "error": f"Unknown manage_learning action: {act}. Supported: list_domains, add_domain, raise_level, lower_level, add_card, teach_now.",
    }
