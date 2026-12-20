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
_SECRET_PATTERN = re.compile(
    r"(?:AIza[0-9A-Za-z_-]{12,}|AQ\.[0-9A-Za-z_-]{12,}|sk-or-[0-9A-Za-z_-]{12,}|gsk_[0-9A-Za-z_-]{12,}|"
    r"\d{8,12}:AA[0-9A-Za-z_-]{20,}|password\s*=|api[_-]?key\s*=|app[_-]?password\s*=|file_send_pin\s*=)",
    re.IGNORECASE,
)
# Core identity keys that become locked (100% verified) once populated, preventing accidental STT/extractor overwrites.
CORE_LOCKED_KEYS: frozenset[str] = frozenset({
    "user_name",
    "full_name",
    "academic_profile",
    "user_academic_info",
    "home_city",
    "university",
    "major",
})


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
      locked INTEGER NOT NULL DEFAULT 0,
      source TEXT NOT NULL DEFAULT 'legacy',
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
    CREATE TABLE IF NOT EXISTS learned_rules (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      scope TEXT NOT NULL,
      when_trigger TEXT NOT NULL,
      do_action TEXT NOT NULL,
      verify_check TEXT NOT NULL DEFAULT '',
      trigger_norm TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'candidate',
      hits INTEGER NOT NULL DEFAULT 1,
      injections INTEGER NOT NULL DEFAULT 0,
      created_at REAL NOT NULL,
      updated_at REAL NOT NULL,
      UNIQUE(scope, trigger_norm)
    );
    CREATE INDEX IF NOT EXISTS idx_learned_rules_scope ON learned_rules(scope, status);
    CREATE TABLE IF NOT EXISTS memory_entities (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL,
      name_norm TEXT NOT NULL UNIQUE,
      entity_type TEXT NOT NULL DEFAULT 'other',
      updated_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS memory_relations (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      subject_id INTEGER NOT NULL,
      predicate TEXT NOT NULL,
      object_id INTEGER NOT NULL,
      predicate_norm TEXT NOT NULL,
      evidence TEXT NOT NULL DEFAULT '',
      source TEXT NOT NULL DEFAULT 'extractor',
      confidence INTEGER NOT NULL DEFAULT 70,
      updated_at REAL NOT NULL,
      UNIQUE(subject_id, predicate_norm, object_id),
      FOREIGN KEY(subject_id) REFERENCES memory_entities(id) ON DELETE CASCADE,
      FOREIGN KEY(object_id) REFERENCES memory_entities(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS idx_memory_relations_subj ON memory_relations(subject_id);
    CREATE INDEX IF NOT EXISTS idx_memory_relations_obj ON memory_relations(object_id);
    """)
    # Safe in-place migration for existing databases lacking locked/source columns.
    existing_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
    if "locked" not in existing_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN locked INTEGER NOT NULL DEFAULT 0")
    if "source" not in existing_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN source TEXT NOT NULL DEFAULT 'legacy'")
    # Auto-lock already-established core identity rows (and importance=100 profile facts) so STT noise cannot overwrite them.
    placeholders = ",".join("?" for _ in CORE_LOCKED_KEYS)
    conn.execute(
        f"UPDATE memories SET locked = 1 WHERE locked = 0 AND TRIM(value) != '' AND (LOWER(key) IN ({placeholders}) OR (kind = 'profile' AND importance >= 100))",
        tuple(sorted(CORE_LOCKED_KEYS)),
    )
    return conn


def remember(
    key: str,
    value: Any,
    *,
    kind: str = "preference",
    importance: int = 50,
    locked: bool | None = None,
    source: str = "system",
) -> None:
    encoded = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    clean_imp = max(0, min(100, int(importance)))
    clean_key = str(key or "").strip()
    is_core = clean_key.casefold() in CORE_LOCKED_KEYS
    lock_int = int(bool(locked)) if locked is not None else (1 if (is_core and encoded.strip()) else 0)
    with _LOCK, _connect() as conn:
        conn.execute(
            """INSERT INTO memories(kind,key,value,importance,locked,source,updated_at)
               VALUES(?,?,?,?,?,?,?) ON CONFLICT(kind,key) DO UPDATE SET value=excluded.value,
               importance=excluded.importance,
               locked=CASE WHEN excluded.locked=1 THEN 1 ELSE memories.locked END,
               source=excluded.source,
               updated_at=excluded.updated_at""",
            (kind, clean_key, encoded, clean_imp, lock_int, str(source or "system")[:40], time.time()),
        )


def remember_guarded(
    key: str,
    value: Any,
    *,
    kind: str = "fact",
    importance: int = 60,
    source: str = "voice_tool",
    confirm_overwrite: bool = False,
    lock: bool | None = None,
) -> dict[str, Any]:
    """Write a durable memory with strict epistemic locking, secret filtering, and audit logging.

    Locking rules (what makes a fact 100% known / locked):
    - Core identity keys (`user_name`, `academic_profile`, etc.) lock automatically once stored by a direct user action.
    - Explicit `lock=True` (only from direct user/confirmed calls, NEVER from `source='extractor'`).
    - Locked rows CANNOT be overwritten silently by STT glitches or background extractors; they require
      `confirm_overwrite=True` from a direct user-confirmed call.
    """
    from modules.core.background_log import log_background_event

    clean_key = str(key or "").strip()
    clean_kind = str(kind or "fact").strip().lower() or "fact"
    encoded = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value.strip()
    clean_source = str(source or "voice_tool").strip().lower()

    if not clean_key or not encoded:
        return {"ok": False, "error": "Memory key and value are required."}
    if _SECRET_PATTERN.search(f"{clean_key}={encoded}"):
        log_background_event("memory", "secret_write_blocked", ok=False, detail=f"key={clean_key} source={clean_source}")
        return {"ok": False, "secret_blocked": True, "error": "Refusing to store secrets, passwords, tokens, or API keys in memory."}

    is_core = clean_key.casefold() in CORE_LOCKED_KEYS
    is_extractor = clean_source == "extractor"

    # Background extractor can NEVER touch core identity keys, lock facts, or exceed importance 78.
    if is_extractor and is_core:
        log_background_event("memory", "extractor_core_key_blocked", ok=False, detail=f"key={clean_key}")
        return {"ok": False, "overwrite_blocked": True, "locked": True, "error": f"Extractor cannot modify core identity key '{clean_key}'."}

    clean_imp = max(0, min(78 if is_extractor else 100, int(importance)))

    with _LOCK, _connect() as conn:
        existing = conn.execute(
            "SELECT id, kind, key, value, importance, locked, source FROM memories WHERE LOWER(key)=LOWER(?) AND (kind=? OR locked=1) ORDER BY locked DESC, importance DESC LIMIT 1",
            (clean_key, clean_kind),
        ).fetchone()

        if existing is not None:
            old_val = str(existing["value"])
            is_locked = bool(existing["locked"]) or (str(existing["key"]).casefold() in CORE_LOCKED_KEYS and bool(old_val.strip()))
            same_value = old_val.strip().casefold() == encoded.strip().casefold()

            if is_locked and not same_value and (is_extractor or not confirm_overwrite):
                log_background_event(
                    "memory",
                    "locked_memory_overwrite_blocked",
                    ok=False,
                    detail=f"key={existing['key']} source={clean_source} blocked_new={encoded[:60]}",
                    data={"key": existing["key"], "kind": existing["kind"], "source": clean_source},
                )
                return {
                    "ok": False,
                    "overwrite_blocked": True,
                    "locked": True,
                    "key": existing["key"],
                    "current_value": old_val,
                    "error": (
                        f"المعلومة الأساسية «{existing['key']}» مقفلة حالياً على القيمة «{old_val}». "
                        "لا تستبدلها من جملة عابرة أو خطأ تفريغ صوتي — اسأل المستخدم صراحةً أولاً، ثم مرّر confirm_overwrite=true فقط بعد تأكيده."
                    ),
                }

        should_lock = False
        if not is_extractor:
            if lock is not None:
                should_lock = bool(lock)
            elif is_core or (existing is not None and bool(existing["locked"])):
                should_lock = True

        now_ts = time.time()
        conn.execute(
            """INSERT INTO memories(kind,key,value,importance,locked,source,updated_at)
               VALUES(?,?,?,?,?,?,?) ON CONFLICT(kind,key) DO UPDATE SET value=excluded.value,
               importance=excluded.importance,
               locked=CASE WHEN excluded.locked=1 THEN 1 ELSE memories.locked END,
               source=excluded.source,
               updated_at=excluded.updated_at""",
            (clean_kind, clean_key, encoded, clean_imp, int(should_lock), clean_source[:40], now_ts),
        )

    log_background_event(
        "memory",
        "memory_saved",
        ok=True,
        detail=f"[{clean_kind}] {clean_key} (source={clean_source}, locked={should_lock})",
        data={"kind": clean_kind, "key": clean_key, "source": clean_source, "locked": should_lock, "importance": clean_imp},
    )
    return {
        "ok": True,
        "kind": clean_kind,
        "key": clean_key,
        "value": encoded,
        "importance": clean_imp,
        "locked": should_lock,
        "source": clean_source,
        "message": f"Saved memory [{clean_kind}] {clean_key} = {encoded}" + (" (locked)" if should_lock else ""),
    }


def normalize_alias_key(raw: str) -> str:
    cleaned = re.sub(r"^(?:تطبيق|برنامج|لعبة|مشغل|مجلد|ملف|روم|قناة)\s+", "", str(raw or "").strip().casefold())
    cleaned = re.sub(r"\s+(?:app|application|game|folder)$", "", cleaned)
    cleaned = re.sub(r"[^\w\u0600-\u06ff]+", " ", cleaned, flags=re.UNICODE)
    return " ".join(cleaned.split())


_RULE_SCOPES = {"files", "discord", "whatsapp", "apps", "telegram", "schedule", "browser", "general"}
_SCOPE_ALIASES = {
    "file": "files", "folder": "files", "folders": "files", "pdf": "files",
    "app": "apps", "application": "apps", "game": "apps", "windows": "apps",
    "whatsapp_group": "whatsapp", "wa": "whatsapp",
    "tg": "telegram",
    "routine": "schedule", "calendar": "schedule", "time": "schedule", "commitment": "schedule",
    "web": "browser",
    "behavior": "general", "contact": "general", "preference": "general",
}
_RAW_RULE_STOP_WORDS = (
    "في", "من", "على", "الى", "إلى", "عن", "مع", "هذا", "هذه", "ان", "أن", "اذا", "إذا", "عند", "عندما",
    "لو", "ما", "ماذا", "هل", "هو", "هي", "انا", "أنا", "انت", "أنت", "لي", "لك", "لا", "نعم", "او", "أو",
    "افتح", "اغلق", "ارسل", "اكتب", "اقرا", "اعمل", "فعل", "ملف", "رساله", "طلب", "تطبيق", "برنامج",
    "جارفيس", "jarvis", "the", "and", "for", "with", "when", "if", "then", "that", "this", "from", "into",
    "open", "close", "send", "write", "read", "file", "message", "app", "please", "want", "need",
)
_ARABIC_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_TOKEN_RE = re.compile(r"[\w\u0600-\u06ff]+", re.UNICODE)


def _normalize_rule_scope(scope: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]", "", str(scope or "general").strip().lower()) or "general"
    cleaned = _SCOPE_ALIASES.get(cleaned, cleaned)
    return cleaned if cleaned in _RULE_SCOPES else "general"


def _normalize_rule_text(value: str) -> str:
    text = _ARABIC_DIACRITICS_RE.sub("", str(value or "")).casefold()
    for src, dst in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ى", "ي"), ("ة", "ه"), ("ؤ", "و"), ("ئ", "ي")):
        text = text.replace(src, dst)
    return " ".join(text.split())


_RULE_STOP_WORDS = {_normalize_rule_text(word) for word in _RAW_RULE_STOP_WORDS}


def _distinctive_tokens(value: str) -> list[str]:
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(_normalize_rule_text(value)):
        if len(raw) < 2 or raw in _RULE_STOP_WORDS:
            continue
        stem = raw[2:] if raw.startswith("ال") and len(raw) > 4 else raw
        if stem in _RULE_STOP_WORDS or len(stem) < 2:
            continue
        if stem not in tokens:
            tokens.append(stem)
    return tokens


def _detect_request_scopes(query: str, selected_tools: set[str] | None = None) -> set[str]:
    """Deterministic scope detection (Gate 2) so rules never leak across unrelated domains."""
    scopes: set[str] = {"general"}
    tools_set = set(selected_tools or ())
    text = _normalize_rule_text(query)

    if any(t in tools_set for t in ("manage_file", "manage_file_batch", "read_text_file", "list_files", "search_files", "read_pdf_document")):
        scopes.add("files")
    if any("discord" in t for t in tools_set):
        scopes.add("discord")
    if any("whatsapp" in t for t in tools_set):
        scopes.add("whatsapp")
    if any("telegram" in t for t in tools_set):
        scopes.add("telegram")
    if any(t in tools_set for t in ("launch_application", "close_application", "find_open_desktop_windows", "steam_control")):
        scopes.add("apps")
    if any(t in tools_set for t in ("browser_control", "open_url", "search_web")):
        scopes.add("browser")
    if any(t in tools_set for t in ("local_timer_reminder", "save_commitment", "save_routine", "run_routine")):
        scopes.add("schedule")

    scope_markers = {
        "files": ("ملف", "مجلد", "pdf", "سطح المكتب", "file", "folder", "txt", "document"),
        "discord": ("ديسكورد", "تيكت", "تكت", "سيرفر", "روم", "discord", "ticket", "channel"),
        "whatsapp": ("واتساب", "واتس", "كروب", "مجموعه", "whatsapp"),
        "telegram": ("تليجرام", "تيليجرام", "تلغرام", "telegram"),
        "apps": ("تطبيق", "برنامج", "لعبه", "فالورانت", "ستيم", "رايوت", "valorant", "riot", "steam", "notepad", "capcut"),
        "browser": ("متصفح", "موقع", "يوتيوب", "صفحه", "رابط", "browser", "youtube", "website", "chrome", "brave"),
        "schedule": ("اربعاء", "سبت", "احد", "اثنين", "ثلاثاء", "خميس", "جمعه", "دعوه", "موعد", "مشغول", "روتين", "تذكير", "schedule", "busy", "meeting", "routine"),
    }
    for scope, markers in scope_markers.items():
        if any(m in text for m in markers):
            scopes.add(scope)
    return scopes


def learn_rule(
    scope: str,
    when_trigger: str,
    do_action: str,
    verify_check: str = "",
) -> dict[str, Any]:
    """Store a user-confirmed behavioral rule (when / do / check) with promotion after 3 hits."""
    clean_scope = _normalize_rule_scope(scope)
    clean_when = " ".join(str(when_trigger or "").strip().split())[:220]
    clean_do = " ".join(str(do_action or "").strip().split())[:320]
    clean_check = " ".join(str(verify_check or "").strip().split())[:200]
    if not clean_when or not clean_do:
        return {"ok": False, "error": "Both when_trigger and do_action are required to save a behavioral rule."}
    if _SECRET_PATTERN.search(f"{clean_when} {clean_do} {clean_check}"):
        return {"ok": False, "error": "Refusing to store credentials or secret tokens in learned rules."}
    trigger_tokens = _distinctive_tokens(clean_when)
    if not trigger_tokens:
        return {"ok": False, "error": "The 'when' condition is too vague; include at least one specific keyword or situation."}
    trigger_norm = " ".join(trigger_tokens)[:160]
    now = time.time()
    promoted = False
    with _LOCK, _connect() as conn:
        existing = conn.execute(
            "SELECT id, hits, status FROM learned_rules WHERE scope=? AND trigger_norm=?",
            (clean_scope, trigger_norm),
        ).fetchone()
        if existing:
            new_hits = int(existing["hits"]) + 1
            new_status = "verified" if (new_hits >= 3 or existing["status"] == "verified") else "candidate"
            promoted = existing["status"] != "verified" and new_status == "verified"
            conn.execute(
                "UPDATE learned_rules SET when_trigger=?, do_action=?, verify_check=?, hits=?, status=?, updated_at=? WHERE id=?",
                (clean_when, clean_do, clean_check, new_hits, new_status, now, int(existing["id"])),
            )
            rule_id = int(existing["id"])
        else:
            new_hits = 1
            new_status = "candidate"
            cur = conn.execute(
                """
                INSERT INTO learned_rules(scope, when_trigger, do_action, verify_check, trigger_norm, status, hits, injections, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, 'candidate', 1, 0, ?, ?)
                """,
                (clean_scope, clean_when, clean_do, clean_check, trigger_norm, now, now),
            )
            rule_id = int(cur.lastrowid)
    try:
        from modules.core.background_log import log_background_event
        log_background_event(
            "learned_rules",
            "rule_promoted" if promoted else "rule_saved",
            ok=True,
            detail=f"rule#{rule_id} [{clean_scope}] ({new_status}, hits={new_hits}) when={clean_when[:80]}",
            data={"rule_id": rule_id, "scope": clean_scope, "status": new_status, "hits": new_hits},
        )
    except Exception:
        pass
    promo_note = " (ترقّت تلقائياً إلى قاعدة مؤكَّدة verified!)" if promoted else ""
    return {
        "ok": True,
        "rule_id": rule_id,
        "scope": clean_scope,
        "status": new_status,
        "hits": new_hits,
        "when_trigger": clean_when,
        "do_action": clean_do,
        "verify_check": clean_check,
        "message": f"حُفظت القاعدة #{rule_id} [{clean_scope}]: عند «{clean_when}» ← «{clean_do}»{promo_note}.",
    }


def list_learned_rules(scope: str = "", limit: int = 30) -> list[dict[str, Any]]:
    clean_scope = _normalize_rule_scope(scope) if str(scope or "").strip() else ""
    cap = max(1, min(int(limit or 30), 100))
    with _LOCK, _connect() as conn:
        if clean_scope:
            rows = conn.execute(
                "SELECT * FROM learned_rules WHERE scope=? ORDER BY CASE WHEN status='verified' THEN 0 ELSE 1 END, hits DESC, updated_at DESC LIMIT ?",
                (clean_scope, cap),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM learned_rules ORDER BY CASE WHEN status='verified' THEN 0 ELSE 1 END, hits DESC, updated_at DESC LIMIT ?",
                (cap,),
            ).fetchall()
    return [dict(r) for r in rows]


def promote_learned_rule(rule_id: int) -> dict[str, Any]:
    """Explicitly approve/promote a candidate behavioral rule to verified from the review panel."""
    try:
        rid = int(rule_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Invalid rule id."}
    now = time.time()
    with _LOCK, _connect() as conn:
        row = conn.execute("SELECT id, scope, when_trigger, status FROM learned_rules WHERE id=?", (rid,)).fetchone()
        if row is None:
            return {"ok": False, "error": f"Rule #{rid} not found."}
        conn.execute("UPDATE learned_rules SET status='verified', hits=MAX(hits, 3), updated_at=? WHERE id=?", (now, rid))
    try:
        from modules.core.background_log import log_background_event

        log_background_event(
            "learned_rules",
            "rule_approved",
            ok=True,
            detail=f"Approved rule#{rid} [{row['scope']}]: {str(row['when_trigger'])[:80]}",
            data={"rule_id": rid},
        )
    except Exception:
        pass
    return {"ok": True, "rule_id": rid, "status": "verified", "message": f"تم اعتماد القاعدة #{rid} كقاعدة مؤكّدة (verified)."}


def delete_learned_rule(rule_id_or_query: str | int) -> dict[str, Any]:
    raw = str(rule_id_or_query or "").strip()
    if not raw:
        return {"ok": False, "error": "حدّد رقم القاعدة أو جزءاً من نصها لحذفها."}
    with _LOCK, _connect() as conn:
        deleted_id: int | None = None
        if raw.isdigit():
            cur = conn.execute("DELETE FROM learned_rules WHERE id=?", (int(raw),))
            if cur.rowcount > 0:
                deleted_id = int(raw)
        else:
            norm = _normalize_rule_text(raw)
            rows = conn.execute("SELECT id, when_trigger, do_action FROM learned_rules ORDER BY id DESC").fetchall()
            for r in rows:
                hay = _normalize_rule_text(f"{r['when_trigger']} {r['do_action']}")
                if norm in hay:
                    conn.execute("DELETE FROM learned_rules WHERE id=?", (int(r["id"]),))
                    deleted_id = int(r["id"])
                    break
    if deleted_id is None:
        return {"ok": False, "error": f"لم أجد قاعدة تطابق «{raw}»."}
    try:
        from modules.core.background_log import log_background_event
        log_background_event("learned_rules", "rule_deleted", ok=True, detail=f"Deleted rule#{deleted_id}", data={"rule_id": deleted_id})
    except Exception:
        pass
    return {"ok": True, "deleted_id": deleted_id, "message": f"تم حذف القاعدة #{deleted_id}."}


def match_learned_rules(
    query: str,
    *,
    selected_tools: set[str] | None = None,
    limit: int = 3,
    max_chars: int = 650,
    record_usage: bool = True,
) -> list[dict[str, Any]]:
    """Deterministic 4-gate matcher: strict scope gate + token-overlap threshold + hard budget cap."""
    q_tokens = set(_distinctive_tokens(query))
    if not q_tokens:
        return []
    allowed_scopes = _detect_request_scopes(query, selected_tools)
    placeholders = ",".join("?" for _ in allowed_scopes)
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM learned_rules WHERE scope IN ({placeholders}) ORDER BY updated_at DESC LIMIT 200",
            tuple(sorted(allowed_scopes)),
        ).fetchall()

    scored: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        item = dict(row)
        t_tokens = _distinctive_tokens(item["when_trigger"])
        if not t_tokens:
            continue
        overlap = sum(1 for tok in t_tokens if tok in q_tokens)
        if overlap == 0:
            continue
        ratio = overlap / len(t_tokens)
        # Gate 3 (anti-false-positive threshold):
        # - For multi-token triggers: require >= 2 distinctive hits (or 100% match if 1 token).
        # - For single-token triggers: NEVER match inside 'general' scope (too broad), only inside an explicit domain scope.
        if len(t_tokens) >= 2:
            if overlap < 2 or ratio < 0.4:
                continue
        else:
            if item["scope"] == "general":
                continue
        score = (20.0 if item["status"] == "verified" else 0.0) + (overlap * 10.0) + (ratio * 10.0) + min(float(item["hits"]), 5.0)
        scored.append((score, item))

    scored.sort(key=lambda pair: (pair[0], pair[1]["id"]), reverse=True)
    selected: list[dict[str, Any]] = []
    used_chars = 0
    for score, item in scored:
        if len(selected) >= max(1, int(limit)):
            break
        line_len = len(item["when_trigger"]) + len(item["do_action"]) + len(item["verify_check"]) + 36
        if selected and used_chars + line_len > max_chars:
            break
        item["match_score"] = round(score, 1)
        selected.append(item)
        used_chars += line_len

    if selected and record_usage:
        now = time.time()
        with _LOCK, _connect() as conn:
            for item in selected:
                conn.execute("UPDATE learned_rules SET injections = injections + 1, updated_at = ? WHERE id = ?", (now, int(item["id"])))
        try:
            from modules.core.background_log import log_background_event
            log_background_event(
                "learned_rules",
                "rule_injected",
                ok=True,
                detail=f"Injected {len(selected)} rule(s): {[r['id'] for r in selected]}",
                data={
                    "rule_ids": [int(r["id"]) for r in selected],
                    "scopes": [r["scope"] for r in selected],
                    "scores": [r["match_score"] for r in selected],
                },
            )
        except Exception:
            pass
    return selected


def format_rules_for_prompt(rules: list[dict[str, Any]]) -> str:
    """Gate 4 conditional framing: explicitly tells the model to apply ONLY when 'when' truly matches."""
    if not rules:
        return ""
    lines = [
        'LEARNED USER RULES (شرطية — طبّق القاعدة فقط إذا انطبق شرط "متى" فعلاً على طلب المستخدم الآن، وإلا تجاهلها تماماً):'
    ]
    for r in rules:
        tag = "✓" if r.get("status") == "verified" else "•"
        check_part = f" | تحقق: {r['verify_check']}" if r.get("verify_check") else ""
        lines.append(f"- {tag} [#{r['id']} {r['scope']}] متى: {r['when_trigger']} ← افعل: {r['do_action']}{check_part}")
    return "\n".join(lines)


def learn_correction(
    domain: str,
    heard_or_alias: str = "",
    canonical: str = "",
    note: str = "",
    *,
    when_trigger: str = "",
    do_action: str = "",
    verify_check: str = "",
    action: str = "",
) -> dict[str, Any]:
    """Persist a user-confirmed phonetic alias OR scoped behavioral rule (when/do/check)."""
    act = str(action or "").strip().lower()
    if act == "list_rules":
        rules = list_learned_rules(scope=domain if domain and domain != "general" else "")
        if not rules:
            return {"ok": True, "rules": [], "message": "لا توجد قواعد سلوكية محفوظة بعد."}
        summary = "\n".join(f"#{r['id']} [{r['scope']}] ({r['status']}) متى: {r['when_trigger']} ← افعل: {r['do_action']}" for r in rules[:15])
        return {"ok": True, "rules": rules, "message": summary}
    if act == "delete_rule":
        return delete_learned_rule(when_trigger or heard_or_alias or canonical)
    if act == "save_rule" or (str(when_trigger or "").strip() and str(do_action or "").strip()):
        return learn_rule(domain, when_trigger, do_action, verify_check)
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


def _topic_memory_rows(query: str, limit: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Topic-relevant (corrections, memories) for `query`, or None to use the importance fallback."""
    from modules.core.memory_retrieval import retrieve_memories

    relevant = retrieve_memories(query, limit=limit, exclude_kinds={"learned_correction"}, exclude_locked=True)
    corrections = retrieve_memories(query, limit=6, kinds={"learned_correction"})
    if relevant is None or corrections is None:
        return None
    return corrections, relevant


def recent_context(limit: int = 12, query: str = "") -> str:
    """Build the persistent-memory block injected into a session / task.

    Without `query` (nothing known about the topic yet) it falls back to the importance ranking.
    With `query` it injects: locked core identity (always) + the memories most relevant to the
    topic + a few high-importance anchors, instead of a fixed top-N that crowds out relevant facts.
    """
    topical = _topic_memory_rows(query, limit) if str(query or "").strip() else None
    with _LOCK, _connect() as conn:
        if topical is None:
            corrections = conn.execute(
                "SELECT key, value FROM memories WHERE kind='learned_correction' ORDER BY updated_at DESC LIMIT 12"
            ).fetchall()
            rows = conn.execute(
                "SELECT kind, key, value FROM memories WHERE kind != 'learned_correction' ORDER BY importance DESC, updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            topic_corrections, topic_rows = topical
            corrections = topic_corrections
            core = [
                dict(r) for r in conn.execute(
                    "SELECT kind, key, value FROM memories WHERE locked=1 AND kind != 'learned_correction' "
                    "ORDER BY importance DESC, updated_at DESC LIMIT 8"
                ).fetchall()
            ]
            chosen = core + topic_rows
            seen = {(r["kind"], r["key"]) for r in chosen}
            anchors = [
                dict(r) for r in conn.execute(
                    "SELECT kind, key, value FROM memories WHERE locked=0 AND kind != 'learned_correction' "
                    "ORDER BY importance DESC, updated_at DESC LIMIT 12"
                ).fetchall()
                if (r["kind"], r["key"]) not in seen
            ][:3]
            rows = chosen + anchors
            try:
                from modules.core.background_log import log_background_event

                log_background_event(
                    "memory",
                    "memory_retrieved",
                    ok=True,
                    detail=f"topic={len(topic_rows)} core={len(core)} anchors={len(anchors)} corrections={len(corrections)}",
                    data={"topic_keys": [r["key"] for r in topic_rows], "scores": [r.get("score") for r in topic_rows]},
                )
            except Exception:
                pass
        events = conn.execute("SELECT kind,summary,ok FROM events ORDER BY id DESC LIMIT 8").fetchall()
        tasks = conn.execute("SELECT title,status FROM tasks WHERE status IN ('active','waiting') ORDER BY updated_at DESC LIMIT 8").fetchall()
        top_rules = conn.execute(
            "SELECT id, scope, when_trigger, do_action, verify_check, status FROM learned_rules "
            "ORDER BY CASE WHEN status='verified' THEN 0 ELSE 1 END, hits DESC, updated_at DESC LIMIT 8"
        ).fetchall()
    lines = [f"- learned_correction: {c['value']}" for c in corrections]
    lines += [f"- {r['kind']} {r['key']}: {r['value']}" for r in rows]
    lines += [f"- recent {e['kind']} ({'success' if e['ok'] else 'failure' if e['ok'] is not None else 'pending'}): {e['summary']}" for e in reversed(events)]
    lines += [f"- active task ({t['status']}): {t['title']}" for t in tasks]
    if top_rules:
        lines.append(format_rules_for_prompt([dict(r) for r in top_rules]))
    rel_rows: list[dict[str, Any]] = []
    try:
        if str(query or "").strip():
            from modules.core.memory_retrieval import retrieve_relations

            rel_rows = retrieve_relations(query, limit=5)
        else:
            rel_rows = list_relations(limit=5)
    except Exception:
        rel_rows = []
    if rel_rows:
        lines.append("ENTITY RELATIONS:")
        for rel in rel_rows:
            lines.append(f"- ({rel['subject']}) —[{rel['predicate']}]→ ({rel['object']})")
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
    """Search stored long-term memories (FTS5 hybrid ranking; substring scan only if FTS is unavailable)."""
    from modules.core.memory_retrieval import query_tokens, retrieve_memories

    ranked = retrieve_memories(query, limit=limit)
    if ranked:
        return [{k: v for k, v in r.items() if k not in {"id", "text_rel"}} for r in ranked]
    if ranked == [] and query_tokens(query):
        return []  # a real topical search found nothing
    tokens = [t.strip().lower() for t in query.split() if len(t.strip()) > 2]
    if not tokens:
        tokens = [query.strip().lower()]
    
    with _LOCK, _connect() as conn:
        all_rows = conn.execute("SELECT kind, key, value, importance, locked, source, updated_at FROM memories ORDER BY locked DESC, importance DESC, updated_at DESC").fetchall()
    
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
            rows = conn.execute("SELECT kind, key, value, importance, locked, source, updated_at FROM memories WHERE kind=? ORDER BY locked DESC, importance DESC, updated_at DESC LIMIT ?", (kind, limit)).fetchall()
        else:
            rows = conn.execute("SELECT kind, key, value, importance, locked, source, updated_at FROM memories ORDER BY locked DESC, importance DESC, updated_at DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def set_memory_locked(key: str, kind: str, locked: bool) -> dict[str, Any]:
    """Lock or unlock a stored memory explicitly from the user review panel."""
    clean_key = str(key or "").strip()
    clean_kind = str(kind or "fact").strip().lower() or "fact"
    if not clean_key:
        return {"ok": False, "error": "Memory key is required."}
    lock_int = 1 if locked else 0
    now_ts = time.time()
    with _LOCK, _connect() as conn:
        row = conn.execute("SELECT id, key, kind, value FROM memories WHERE key=? AND kind=?", (clean_key, clean_kind)).fetchone()
        if row is None:
            return {"ok": False, "error": f"Memory [{clean_kind}] {clean_key} not found."}
        conn.execute("UPDATE memories SET locked=?, updated_at=? WHERE id=?", (lock_int, now_ts, int(row["id"])))
    try:
        from modules.core.background_log import log_background_event

        log_background_event(
            "memory",
            "memory_lock_updated",
            ok=True,
            detail=f"[{clean_kind}] {clean_key} locked={bool(lock_int)}",
            data={"kind": clean_kind, "key": clean_key, "locked": bool(lock_int)},
        )
    except Exception:
        pass
    return {
        "ok": True,
        "key": clean_key,
        "kind": clean_kind,
        "locked": bool(lock_int),
        "message": f"{'تم قفل' if lock_int else 'تم فتح قفل'} الذكرى «{clean_key}».",
    }


def delete_memory(key: str, kind: str = "fact", *, confirm_delete: bool = False) -> bool:
    """Delete a memory by key, refusing locked core memories unless confirm_delete=True."""
    with _LOCK, _connect() as conn:
        row = conn.execute("SELECT locked FROM memories WHERE key=? AND kind=?", (key, kind)).fetchone()
        if row is None:
            return False
        if bool(row["locked"]) and not confirm_delete:
            return False
        cur = conn.execute("DELETE FROM memories WHERE key=? AND kind=?", (key, kind))
        return cur.rowcount > 0


_ENTITY_TYPES = frozenset({"person", "project", "device", "place", "topic", "app", "other"})


def upsert_relation(
    subject: str,
    predicate: str,
    obj: str,
    *,
    subject_type: str = "other",
    object_type: str = "other",
    evidence: str = "",
    source: str = "extractor",
    confidence: int = 70,
) -> dict[str, Any]:
    """Store a lightweight directed relation (subject —[predicate]→ object) inside SQLite."""
    clean_subj = " ".join(str(subject or "").strip().split())[:100]
    clean_pred = " ".join(str(predicate or "").strip().split())[:80]
    clean_obj = " ".join(str(obj or "").strip().split())[:140]
    clean_ev = " ".join(str(evidence or "").strip().split())[:180]
    if len(clean_subj) < 2 or len(clean_pred) < 2 or len(clean_obj) < 2:
        return {"ok": False, "error": "Subject, predicate, and object are required."}
    if _SECRET_PATTERN.search(f"{clean_subj} {clean_pred} {clean_obj} {clean_ev}"):
        return {"ok": False, "secret_blocked": True, "error": "Refusing to store secrets in relations."}
    subj_norm = _normalize_rule_text(clean_subj)
    pred_norm = _normalize_rule_text(clean_pred)
    obj_norm = _normalize_rule_text(clean_obj)
    if not subj_norm or not pred_norm or not obj_norm or subj_norm == obj_norm:
        return {"ok": False, "error": "Invalid or self-referential relation."}

    s_type = str(subject_type or "other").strip().lower()
    o_type = str(object_type or "other").strip().lower()
    if s_type not in _ENTITY_TYPES:
        s_type = "other"
    if o_type not in _ENTITY_TYPES:
        o_type = "other"
    conf = max(40, min(100, int(confidence)))
    now_ts = time.time()

    with _LOCK, _connect() as conn:
        def _upsert_entity(name: str, norm: str, etype: str) -> int:
            conn.execute(
                """INSERT INTO memory_entities(name, name_norm, entity_type, updated_at)
                   VALUES(?, ?, ?, ?)
                   ON CONFLICT(name_norm) DO UPDATE SET
                     name=excluded.name,
                     entity_type=CASE WHEN excluded.entity_type != 'other' THEN excluded.entity_type ELSE memory_entities.entity_type END,
                     updated_at=excluded.updated_at""",
                (name, norm, etype, now_ts),
            )
            row = conn.execute("SELECT id FROM memory_entities WHERE name_norm=?", (norm,)).fetchone()
            return int(row["id"])

        sid = _upsert_entity(clean_subj, subj_norm, s_type)
        oid = _upsert_entity(clean_obj, obj_norm, o_type)
        conn.execute(
            """INSERT INTO memory_relations(subject_id, predicate, object_id, predicate_norm, evidence, source, confidence, updated_at)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(subject_id, predicate_norm, object_id) DO UPDATE SET
                 predicate=excluded.predicate,
                 evidence=CASE WHEN excluded.evidence != '' THEN excluded.evidence ELSE memory_relations.evidence END,
                 confidence=MAX(memory_relations.confidence, excluded.confidence),
                 updated_at=excluded.updated_at""",
            (sid, clean_pred, oid, pred_norm, clean_ev, str(source or "extractor")[:40], conf, now_ts),
        )
        rel_row = conn.execute(
            "SELECT id FROM memory_relations WHERE subject_id=? AND predicate_norm=? AND object_id=?",
            (sid, pred_norm, oid),
        ).fetchone()
        rel_id = int(rel_row["id"])

    try:
        from modules.core.background_log import log_background_event

        log_background_event(
            "memory_graph",
            "relation_saved",
            ok=True,
            detail=f"({clean_subj}) —[{clean_pred}]→ ({clean_obj})",
            data={"relation_id": rel_id, "source": source, "confidence": conf},
        )
    except Exception:
        pass
    return {
        "ok": True,
        "id": rel_id,
        "subject": clean_subj,
        "predicate": clean_pred,
        "object": clean_obj,
        "confidence": conf,
    }


def list_relations(entity_query: str = "", limit: int = 20) -> list[dict[str, Any]]:
    """List directed entity relations, newest/highest-confidence first."""
    cap = max(1, min(int(limit or 20), 100))
    q_norm = _normalize_rule_text(entity_query) if str(entity_query or "").strip() else ""
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            """SELECT r.id, s.name AS subject, s.entity_type AS subject_type,
                      r.predicate, o.name AS object, o.entity_type AS object_type,
                      r.evidence, r.source, r.confidence, r.updated_at
               FROM memory_relations r
               JOIN memory_entities s ON s.id = r.subject_id
               JOIN memory_entities o ON o.id = r.object_id
               ORDER BY r.confidence DESC, r.updated_at DESC
               LIMIT 200"""
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        if q_norm:
            hay = _normalize_rule_text(f"{item['subject']} {item['predicate']} {item['object']}")
            if q_norm not in hay:
                continue
        out.append(item)
        if len(out) >= cap:
            break
    return out


def delete_relation(relation_id: int) -> bool:
    """Delete a stored entity relation by its numeric ID."""
    with _LOCK, _connect() as conn:
        cur = conn.execute("DELETE FROM memory_relations WHERE id=?", (int(relation_id),))
        deleted = cur.rowcount > 0
    if deleted:
        try:
            from modules.core.background_log import log_background_event

            log_background_event("memory_graph", "relation_deleted", ok=True, detail=f"Deleted relation#{relation_id}")
        except Exception:
            pass
    return deleted


def initialise() -> None:
    with _LOCK:
        conn = _connect()
        conn.close()


def remember_defaults(values: dict[str, Any]) -> None:
    """Persist non-secret runtime preferences for continuity across restarts."""
    for key, value in values.items():
        if value not in (None, ""):
            remember(key, value, kind="preference", importance=70)
