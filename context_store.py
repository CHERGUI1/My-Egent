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
        top_rules = conn.execute(
            "SELECT id, scope, when_trigger, do_action, verify_check, status FROM learned_rules "
            "ORDER BY CASE WHEN status='verified' THEN 0 ELSE 1 END, hits DESC, updated_at DESC LIMIT 5"
        ).fetchall()
    lines = [f"- learned_correction: {c['value']}" for c in corrections]
    lines += [f"- {r['kind']} {r['key']}: {r['value']}" for r in rows]
    lines += [f"- recent {e['kind']} ({'success' if e['ok'] else 'failure' if e['ok'] is not None else 'pending'}): {e['summary']}" for e in reversed(events)]
    lines += [f"- active task ({t['status']}): {t['title']}" for t in tasks]
    if top_rules:
        lines.append(format_rules_for_prompt([dict(r) for r in top_rules]))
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
