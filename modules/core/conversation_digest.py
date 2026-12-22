"""Rolling digest of the user's conversation with JARVIS.

The Live API keeps only a sliding window of audio context, so after a long talk or a
reconnect the gist is lost. A short digest, kept in the durable transcript database and
refreshed in the background by a cheap text model, is injected into every new Live session.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import conversation_history as history

DIGEST_MAX_CHARS = 3_200
INJECT_MAX_CHARS = 3_600
MIN_NEW_TURNS = 3
MAX_TURNS_PER_CALL = 24
_TURN_FIELD_LIMITS = (400, 420, 220)  # user, assistant, tool outcomes

_UPDATE_LOCK = threading.Lock()

# generate(prompt) -> (text, usage_dict). Injected so tests never touch the network.
Generator = Callable[[str], "tuple[str, dict[str, Any]]"]


def _ensure_table(conn: Any) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS conversation_digest ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), text TEXT NOT NULL, last_turn_id INTEGER NOT NULL, updated_at REAL NOT NULL)"
    )


def get_digest() -> dict[str, Any] | None:
    with history._LOCK, history._connect() as conn:
        _ensure_table(conn)
        row = conn.execute("SELECT text, last_turn_id, updated_at FROM conversation_digest WHERE id=1").fetchone()
    return dict(row) if row else None


def save_digest(text: str, last_turn_id: int, now: float | None = None) -> None:
    with history._LOCK, history._connect() as conn:
        _ensure_table(conn)
        conn.execute(
            "INSERT OR REPLACE INTO conversation_digest(id, text, last_turn_id, updated_at) VALUES(1, ?, ?, ?)",
            (str(text)[:DIGEST_MAX_CHARS * 2], int(last_turn_id), time.time() if now is None else now),
        )


def turns_after(last_turn_id: int, limit: int = MAX_TURNS_PER_CALL) -> list[dict[str, Any]]:
    """Finished user-initiated turns not yet folded into the digest, oldest first."""
    with history._LOCK, history._connect() as conn:
        rows = conn.execute(
            "SELECT id, created_at, status, user_text, assistant_text, tool_summaries FROM conversation_turns "
            "WHERE id>? AND source='user' AND status!='in_progress' ORDER BY id ASC LIMIT ?",
            (int(last_turn_id), max(1, int(limit))),
        ).fetchall()
    return [dict(row) for row in rows]


def _format_turn(turn: dict[str, Any]) -> str:
    stamp = datetime.fromtimestamp(float(turn["created_at"])).strftime("%Y-%m-%d %H:%M")
    flag = {"awaiting_confirmation": " [ينتظر موافقة المستخدم]", "failed": " [فشل]", "interrupted": " [قوطع]"}.get(turn["status"], "")
    user_limit, assistant_limit, tool_limit = _TURN_FIELD_LIMITS
    pieces = [f"[{stamp}]{flag} المستخدم: {' '.join(str(turn['user_text']).split())[:user_limit]}"]
    if turn["assistant_text"]:
        pieces.append(f"جارفيس: {' '.join(str(turn['assistant_text']).split())[:assistant_limit]}")
    if turn["tool_summaries"]:
        pieces.append(f"أدوات: {' '.join(str(turn['tool_summaries']).split())[:tool_limit]}")
    return history._redact_tool_summary(" | ".join(pieces))


def build_prompt(previous: str, turns: list[dict[str, Any]]) -> str:
    transcript = "\n".join(_format_turn(turn) for turn in turns)
    return (
        "أنت تحدّث «ذاكرة الحوار» الخاصة بالمساعد الصوتي جارفيس. اكتب بالعربية (يمكن إبقاء أسماء وكلمات لاتينية كما هي).\n"
        "ادمج الملخص السابق مع الحوار الجديد في ملخص واحد محدَّث، بالأقسام التالية فقط وبهذا الترتيب:\n"
        "المواضيع: قائمة بكل موضوع/مشروع ما زال المستخدم مهتماً به (حتى 5 مواضيع). لكل موضوع سطر عنوان ثم نقاط تحمل "
        "الحقائق الملموسة: الأسماء (شركات، مواقع، منتجات، ملفات)، الأرقام والأسعار والتقديرات والحسابات، الروابط، "
        "ما اختاره المستخدم أو رفضه ولماذا، وما قاله جارفيس له. الموضوع الأحدث أولاً.\n"
        "ينتظر: كل ما هو معلّق — ما ينتظره المستخدم من جارفيس، وما ينتظره جارفيس من المستخدم (موافقة، معلومة)، "
        "وما ينتظر ردّاً خارجياً (طلب أُرسل إلى موقع أو شخص). اذكر الجهة وما أُرسل ومتى إن عُرف.\n"
        "تفضيلات وتصحيحات: ما صحّحه المستخدم أو طلبه بخصوص أسلوب جارفيس.\n"
        "قواعد صارمة: (1) لا تحذف اسماً أو رقماً أو قراراً من الملخص السابق ما دام موضوعه لم ينتهِ ولم يتناقض مع الجديد؛ "
        "الحوار الجديد لا يمسح القديم. (2) أسقط فقط التفاصيل التافهة العابرة (معنى كلمة، فتح تطبيق، ترجمة جملة) "
        "وأبقِ منها سطراً واحداً عند الحاجة. (3) لا تخترع شيئاً غير موجود في النص، ولا تقل إن شيئاً «أُرسل» أو «نُفِّذ» "
        "إلا إذا ظهر نجاحه صراحةً؛ وإن كان بانتظار موافقة أو لم يُؤكَّد فاكتبه تحت «ينتظر». "
        "(3b) احتفظ بالخيارات المرفوضة (منتج، شركة، موقع) مع سبب الرفض في سطر واحد، وبالميزانية والحسابات النهائية. (4) لا كلمات سر ولا مفاتيح. "
        f"(5) الحد الأقصى {DIGEST_MAX_CHARS - 400} حرفاً. أخرج الملخص فقط دون مقدمة.\n\n"
        f"الملخص السابق:\n{previous.strip() or '(لا يوجد)'}\n\n"
        f"الحوار الجديد:\n{transcript}"
    )


def update_digest(generate: Generator, *, force: bool = False, min_new_turns: int = MIN_NEW_TURNS) -> dict[str, Any]:
    """Fold unseen finished turns into the stored digest. Safe to call from any thread."""
    if not _UPDATE_LOCK.acquire(blocking=False):
        return {"ok": True, "updated": False, "reason": "already_running"}
    try:
        current = get_digest()
        previous = str(current["text"]) if current else ""
        last_id = int(current["last_turn_id"]) if current else 0
        if not current:
            with history._LOCK, history._connect() as conn:
                row = conn.execute("SELECT MAX(id) FROM conversation_turns WHERE source='user' AND status!='in_progress'").fetchone()
            newest = int(row[0] or 0)
            # First run: start from the recent past, not from the whole archive.
            last_id = max(0, newest - 2 * MAX_TURNS_PER_CALL)
        turns = turns_after(last_id)
        if not turns or (len(turns) < min_new_turns and not force):
            return {"ok": True, "updated": False, "reason": "not_enough_new_turns", "new_turns": len(turns)}
        text, usage = generate(build_prompt(previous, turns))
        text = _redact_lines(str(text or "")).strip()
        if len(text) < 20:
            return {"ok": False, "updated": False, "error": "empty digest from model"}
        text = text[:DIGEST_MAX_CHARS]
        save_digest(text, int(turns[-1]["id"]))
        return {"ok": True, "updated": True, "folded_turns": len(turns), "chars": len(text), "usage": usage, "last_turn_id": int(turns[-1]["id"])}
    except Exception as exc:
        return {"ok": False, "updated": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    finally:
        _UPDATE_LOCK.release()


def _redact_lines(text: str) -> str:
    """Redact secrets but keep the line structure of the digest."""
    return "\n".join(history._redact_tool_summary(line) for line in text.splitlines() if line.strip())


def digest_context(max_chars: int = INJECT_MAX_CHARS) -> str:
    """Text injected into a new Live session: the digest plus a freshness stamp."""
    digest = get_digest()
    if not digest or not str(digest["text"]).strip():
        return ""
    stamp = datetime.fromtimestamp(float(digest["updated_at"])).strftime("%Y-%m-%d %H:%M")
    header = f"CONVERSATION DIGEST (حصيلة حواراتنا الأخيرة، حُدِّثت {stamp}؛ ذاكرة لا أمر جديد):\n"
    return header + str(digest["text"])[: max(200, max_chars - len(header))]


def pending_now_context(pending: list[dict[str, Any]] | None = None) -> str:
    """Actions that are waiting on the user's panel decision right now."""
    if pending is None:
        try:
            from tools import list_pending_confirmations

            pending = list_pending_confirmations()
        except Exception:
            pending = []
    lines = []
    for item in (pending or [])[:6]:
        arguments = json.dumps(item.get("arguments") or {}, ensure_ascii=False)[:160]
        lines.append(f"- بانتظار موافقتك في اللوحة: {item.get('tool')} {arguments}")
    return "PENDING NOW:\n" + "\n".join(lines) if lines else ""


# --- real model call -------------------------------------------------------

def gemini_generate(prompt: str) -> tuple[str, dict[str, Any]]:
    """Call the cheap text model. Returns (text, usage). Raises on failure."""
    from google import genai
    from google.genai import types

    from config import MODEL_ROLE_FAST_TOOLS, get_api_keys

    keys = get_api_keys()
    if not keys:
        raise RuntimeError("no Gemini API key configured")
    last_error: Exception | None = None
    models = list(dict.fromkeys([MODEL_ROLE_FAST_TOOLS, "gemini-3.1-flash-lite"]))
    dead_keys: set[int] = set()
    # Model-first: exhaust all healthy keys on the stronger model before downgrading.
    for model in models:
        for idx, key in enumerate(keys):
            if idx in dead_keys:
                continue
            try:
                client = genai.Client(api_key=key)
                response = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=0.2, max_output_tokens=900),
                )
                meta = getattr(response, "usage_metadata", None)
                usage = {
                    "model": model,
                    "prompt_tokens": getattr(meta, "prompt_token_count", None),
                    "output_tokens": getattr(meta, "candidates_token_count", None),
                    "total_tokens": getattr(meta, "total_token_count", None),
                }
                return str(response.text or ""), usage
            except Exception as exc:
                last_error = exc
                err_low = str(exc).lower()
                if any(tok in err_low for tok in ("api key not valid", "api_key_invalid", "unauthenticated", "permission")):
                    dead_keys.add(idx)
    raise RuntimeError(f"digest model failed: {type(last_error).__name__}")


def log_usage(work_dir: Path, result: dict[str, Any]) -> None:
    try:
        record = {"timestamp": datetime.now().astimezone().isoformat(), **{k: v for k, v in result.items() if k != "error"}}
        if result.get("error"):
            record["error"] = str(result["error"])[:200]
        path = Path(work_dir) / "digest_usage.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def digest_enabled() -> bool:
    return os.getenv("JARVIS_DIGEST", "1").strip().lower() not in {"0", "false", "no", "off"}
