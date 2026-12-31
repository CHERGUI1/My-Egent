"""Official Telegram Bot API bridge for JARVIS (bidirectional text + voice, Long Polling).

Design invariants:
- Outbound HTTPS Long Polling (`getUpdates`) only: no open ports, no webhook server.
- Locked strictly to `TELEGRAM_ALLOWED_CHAT_ID` (from env/config). If unset, refuses to
  execute commands and replies only with the sender's chat_id for one-time pairing.
- Single execution path: normal requests run through `modules.core.task_orchestrator.run_task`
  and are recorded in `conversation_history` so voice and Telegram share one memory.
- Every lifecycle event, blocked chat, voice transcription, task outcome, and verified
  outbound message_id is recorded in `work/background_events.jsonl` with secret redaction.
"""
from __future__ import annotations

import html
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

import conversation_history as history
from config import (
    MODEL_ROLE_FAST_TOOLS,
    get_api_keys,
    get_telegram_allowed_chat_ids,
    get_telegram_bot_token,
    get_telegram_file_pin,
    get_telegram_learn_bot_token,
)
from modules.core.background_log import log_background_event, read_recent_background_events

_ROOT_DIR = Path(__file__).resolve().parent.parent.parent
_API_BASE = "https://api.telegram.org"
_MAX_MESSAGE_CHARS = 3_800
_MAX_VOICE_BYTES = 10 * 1024 * 1024  # 10 MB safety cap
_MAX_DOCUMENT_BYTES = 20 * 1024 * 1024  # 20 MB Telegram/local safety cap
_POLL_TIMEOUT_SECONDS = 25
_PIN_CHALLENGE_TTL_SECONDS = 120.0
_PIN_MAX_ATTEMPTS = 3
_PIN_LOCKOUT_SECONDS = 900.0
_PIN_CANCEL_WORDS = {"/cancel", "cancel", "إلغاء", "الغاء"}

_STATE_LOCK = threading.RLock()
_LEARN_TICK_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_THREAD: threading.Thread | None = None
_RUNNING = False
_LEARN_THREAD: threading.Thread | None = None
_LEARN_RUNNING = False
_PENDING_PIN_ACTIONS: dict[str, dict[str, Any]] = {}
_PIN_LOCKED_UNTIL: dict[str, float] = {}


def _work_dir(work_dir: Path | None = None) -> Path:
    if work_dir is not None:
        return Path(work_dir).expanduser().resolve()
    env_dir = os.environ.get("JARVIS_WORK_DIR")
    return Path(env_dir).expanduser().resolve() if env_dir else (_ROOT_DIR / "work").resolve()


def _offset_file(work_dir: Path | None = None, *, role: str = "combined") -> Path:
    filename = "telegram_learn_state.json" if role == "learning" else "telegram_state.json"
    return _work_dir(work_dir) / filename


def load_offset(work_dir: Path | None = None, *, role: str = "combined") -> int:
    path = _offset_file(work_dir, role=role)
    if not path.is_file():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return max(0, int(data.get("last_update_id", 0)))
    except Exception:
        return 0


def save_offset(last_update_id: int, work_dir: Path | None = None, *, role: str = "combined") -> None:
    path = _offset_file(work_dir, role=role)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"last_update_id": int(last_update_id), "updated_at": time.time()}), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def chunk_telegram_text(text: str, limit: int = _MAX_MESSAGE_CHARS) -> list[str]:
    """Split long replies at newline/space boundaries under Telegram's 4096-char limit."""
    clean = str(text or "").strip()
    if not clean:
        return []
    cap = max(200, min(int(limit), 4_000))
    chunks: list[str] = []
    remaining = clean
    while len(remaining) > cap:
        cut = remaining.rfind("\n", 0, cap)
        if cut < cap // 2:
            cut = remaining.rfind(" ", 0, cap)
        if cut < cap // 3:
            cut = cap
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _api_call(
    token: str,
    method: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Call one Telegram Bot API method without ever leaking the bot token in errors."""
    url = f"{_API_BASE}/bot{token}/{method}"
    try:
        if client is not None:
            response = client.post(url, json=payload or {}, timeout=timeout)
        else:
            with httpx.Client(timeout=timeout) as temp_client:
                response = temp_client.post(url, json=payload or {})
        data = response.json()
    except Exception as exc:
        # Never expose the URL (which contains the bot token) in exception text.
        return {"ok": False, "error": f"Telegram {method} failed: {type(exc).__name__}"}
    if not isinstance(data, dict) or not data.get("ok"):
        desc = str(data.get("description") or f"HTTP {response.status_code}") if isinstance(data, dict) else "Invalid Telegram response"
        return {"ok": False, "error": f"Telegram {method} rejected: {desc}"}
    return {"ok": True, "result": data.get("result")}


def _download_telegram_file(
    token: str,
    file_id: str,
    *,
    client: httpx.Client | None = None,
) -> tuple[bytes | None, str, str]:
    """Download a Telegram voice/audio file by file_id. Returns (bytes, mime_hint, error)."""
    meta = _api_call(token, "getFile", {"file_id": file_id}, timeout=15.0, client=client)
    if not meta.get("ok"):
        return None, "", str(meta.get("error") or "getFile failed")
    result = meta.get("result") or {}
    file_path = str(result.get("file_path") or "").strip().lstrip("/")
    file_size = int(result.get("file_size") or 0)
    if not file_path:
        return None, "", "Telegram returned no file_path"
    if file_size > _MAX_VOICE_BYTES:
        return None, "", f"Voice file too large ({file_size} bytes; max {_MAX_VOICE_BYTES})."
    url = f"{_API_BASE}/file/bot{token}/{file_path}"
    try:
        if client is not None:
            resp = client.get(url, timeout=30.0)
        else:
            with httpx.Client(timeout=30.0) as temp_client:
                resp = temp_client.get(url)
        if resp.status_code != 200:
            return None, "", f"Telegram file download failed: HTTP {resp.status_code}"
        content = resp.content
    except Exception as exc:
        return None, "", f"Telegram file download failed: {type(exc).__name__}"
    if len(content) > _MAX_VOICE_BYTES:
        return None, "", "Downloaded voice file exceeded size cap."
    ext = Path(file_path).suffix.casefold()
    mime = {".oga": "audio/ogg", ".ogg": "audio/ogg", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav"}.get(ext, "audio/ogg")
    return content, mime, ""


def transcribe_voice_bytes(audio_bytes: bytes, mime_type: str = "audio/ogg") -> dict[str, Any]:
    """Transcribe a Telegram voice note with Gemini (supports Arabic/Darija/French/English)."""
    keys = get_api_keys()
    if not keys:
        return {"ok": False, "error": "No Gemini API key configured for voice transcription."}
    from google import genai
    from google.genai import types

    prompt = (
        "Transcribe this voice message accurately in its original language "
        "(Arabic, Moroccan Darija, French, or English; keep mixed terms as spoken). "
        "Return ONLY the exact transcription text with no commentary or prefix."
    )
    last_error = "unknown error"
    models = list(dict.fromkeys([MODEL_ROLE_FAST_TOOLS, "gemini-3.1-flash-lite", "gemini-2.5-flash"]))
    dead_keys: set[int] = set()
    for model in models:
        for idx, key in enumerate(keys):
            if idx in dead_keys:
                continue
            try:
                client = genai.Client(api_key=key)
                response = client.models.generate_content(
                    model=model,
                    contents=[types.Part.from_bytes(data=audio_bytes, mime_type=mime_type), prompt],
                )
                text = " ".join(str(response.text or "").strip().split())
                if text:
                    return {"ok": True, "text": text, "model": model}
                last_error = "empty transcription"
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {str(exc)[:140]}"
                err_low = str(exc).lower()
                if any(tok in err_low for tok in ("api key not valid", "api_key_invalid", "unauthenticated", "permission")):
                    dead_keys.add(idx)
    return {"ok": False, "error": f"Voice transcription failed ({last_error})"}


_FENCED_CODE_RE = re.compile(r"```(?:[a-zA-Z0-9_+-]+)?\s*\n?(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")


def markdown_to_telegram_html(text: str) -> str:
    """Convert common Markdown code/bold blocks into safe Telegram HTML so RTL/LTR stays readable."""
    placeholders: list[tuple[str, str]] = []

    def _hold(rendered: str) -> str:
        key = f"\x00TGPH{len(placeholders)}\x00"
        placeholders.append((key, rendered))
        return key

    raw = str(text or "")
    # 1. Extract fenced code blocks first so inner characters are escaped cleanly inside <pre>
    raw = _FENCED_CODE_RE.sub(lambda m: _hold(f"<pre>{html.escape(m.group(1).strip())}</pre>"), raw)
    # 2. Extract inline code spans
    raw = _INLINE_CODE_RE.sub(lambda m: _hold(f"<code>{html.escape(m.group(1))}</code>"), raw)
    # 3. Escape the remaining prose
    escaped = html.escape(raw)
    # 4. Bold spans
    escaped = _BOLD_RE.sub(r"<b>\1</b>", escaped)
    # 5. Restore placeholders
    for key, rendered in placeholders:
        escaped = escaped.replace(key, rendered)
    return escaped


_GROUPS_LOCK = threading.RLock()


def _groups_file(work_dir: Path | None = None) -> Path:
    return _work_dir(work_dir) / "telegram_groups.json"


def _parse_env_allowed_groups() -> dict[str, dict[str, Any]]:
    raw = os.getenv("TELEGRAM_ALLOWED_GROUPS", "").strip()
    out: dict[str, dict[str, Any]] = {}
    if not raw:
        return out
    for part in re.split(r"[,;\n]+", raw):
        token = part.strip()
        if not token:
            continue
        if ":" in token:
            title, cid = token.rsplit(":", 1)
            cid = cid.strip()
            title = title.strip() or cid
        else:
            cid = token
            title = token
        if cid:
            out[cid] = {"chat_id": cid, "title": title, "type": "group", "source": "env"}
    return out


def list_telegram_groups(*, work_dir: Path | None = None) -> list[dict[str, Any]]:
    """List owner-approved Telegram groups known to JARVIS (safe outbound targets only)."""
    groups = _parse_env_allowed_groups()
    path = _groups_file(work_dir)
    with _GROUPS_LOCK:
        if path.is_file():
            try:
                stored = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(stored, dict):
                    for cid, rec in stored.items():
                        if isinstance(rec, dict) and str(cid).strip():
                            groups[str(cid).strip()] = {
                                "chat_id": str(rec.get("chat_id") or cid).strip(),
                                "title": str(rec.get("title") or cid).strip(),
                                "type": str(rec.get("type") or "group"),
                                "source": str(rec.get("source") or "indexed"),
                                "updated_at": rec.get("updated_at"),
                            }
            except (OSError, json.JSONDecodeError):
                pass
    return sorted(groups.values(), key=lambda g: str(g.get("title") or "").casefold())


def record_telegram_group(
    chat_id: str | int,
    title: str,
    *,
    chat_type: str = "group",
    source: str = "owner_added",
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Persist an owner-verified Telegram group for outbound messaging (never grants inbound PC control)."""
    cid = str(chat_id or "").strip()
    clean_title = " ".join(str(title or "").strip().split())[:120] or cid
    if not cid or not cid.lstrip("-").isdigit():
        return {"ok": False, "error": "Invalid group chat_id."}
    path = _groups_file(work_dir)
    with _GROUPS_LOCK:
        stored: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    stored = loaded
            except (OSError, json.JSONDecodeError):
                stored = {}
        rec = {
            "chat_id": cid,
            "title": clean_title,
            "type": str(chat_type or "group"),
            "source": source,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        stored[cid] = rec
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    log_background_event(
        "telegram",
        "group_indexed",
        ok=True,
        detail=f"Indexed Telegram group '{clean_title}' (chat_id={cid})",
        data={"chat_id": cid, "title": clean_title, "type": chat_type},
        work_dir=work_dir,
    )
    return {"ok": True, "group": rec}


def resolve_telegram_target(
    target: str | int | None,
    *,
    allowed_chat_ids: set[str] | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Resolve an outbound Telegram target (empty -> owner DM; group name or chat_id -> registered group)."""
    import context_store

    allowed = allowed_chat_ids if allowed_chat_ids is not None else set(get_telegram_allowed_chat_ids())
    raw = str(target or "").strip()
    if not raw or raw.casefold() in {"me", "myself", "private", "dm", "owner", "نفسي", "الخاص", "محادثتي"}:
        owner_id = next(iter(sorted(allowed)), "") if allowed else ""
        if not owner_id:
            return {"ok": False, "error": "TELEGRAM_ALLOWED_CHAT_ID is not configured."}
        return {"ok": True, "chat_id": owner_id, "label": "Owner DM", "is_group": False}

    if raw in allowed:
        return {"ok": True, "chat_id": raw, "label": "Owner DM", "is_group": False}

    groups = list_telegram_groups(work_dir=work_dir)
    for g in groups:
        if g["chat_id"] == raw:
            return {"ok": True, "chat_id": g["chat_id"], "label": g["title"], "is_group": True}

    q_norm = context_store._normalize_rule_text(raw)
    # Strip generic Arabic/English group words so "مجموعة الدراسة" matches "الدراسة"
    q_clean = re.sub(r"^(?:مجموعه|مجموعة|كروب|جروب|قروب|group|chat)\s+", "", q_norm).strip() or q_norm
    matches: list[dict[str, Any]] = []
    for g in groups:
        t_norm = context_store._normalize_rule_text(g["title"])
        if q_clean == t_norm or (len(q_clean) >= 2 and (q_clean in t_norm or t_norm in q_clean)):
            matches.append(g)

    if len(matches) == 1:
        g = matches[0]
        return {"ok": True, "chat_id": g["chat_id"], "label": g["title"], "is_group": True}
    if len(matches) > 1:
        names = ", ".join(f"{g['title']} ({g['chat_id']})" for g in matches[:5])
        return {"ok": False, "error": f"Multiple Telegram groups match '{raw}': {names}. Specify the exact name or chat_id."}
    if len(groups) == 1 and q_norm in {"مجموعه", "المجموعه", "كروب", "الكروب", "جروب", "الجروب", "قروب", "القروب", "group", "the group"}:
        g = groups[0]
        return {"ok": True, "chat_id": g["chat_id"], "label": g["title"], "is_group": True}

    known = ", ".join(f"{g['title']} ({g['chat_id']})" for g in groups[:5])
    hint = f" Known groups: {known}." if known else " Add the bot to your Telegram group and send one message there so JARVIS indexes it."
    return {"ok": False, "error": f"Refused to send Telegram message to unknown target '{raw}' (outside TELEGRAM_ALLOWED_CHAT_ID and indexed groups).{hint}"}


def send_telegram_message(
    text: str,
    chat_id: str | int | None = None,
    *,
    target: str | int | None = None,
    token: str | None = None,
    allowed_chat_ids: set[str] | None = None,
    client: httpx.Client | None = None,
    work_dir: Path | None = None,
    allow_pairing_reply: bool = False,
    reply_markup: dict[str, Any] | None = None,
    parse_html: bool = False,
) -> dict[str, Any]:
    """Send a verified message to the owner's locked Telegram chat or an owner-indexed Telegram group."""
    bot_token = (token if token is not None else get_telegram_bot_token()).strip()
    if not bot_token:
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN is not configured."}
    allowed = allowed_chat_ids if allowed_chat_ids is not None else set(get_telegram_allowed_chat_ids())
    group_ids = {g["chat_id"] for g in list_telegram_groups(work_dir=work_dir)}
    resolved_label = ""
    if target is not None and str(target).strip():
        res_t = resolve_telegram_target(target, allowed_chat_ids=allowed, work_dir=work_dir)
        if not res_t.get("ok"):
            log_background_event(
                "telegram",
                "outbound_chat_blocked",
                ok=False,
                detail=str(res_t.get("error") or f"Refused outbound target={target}"),
                work_dir=work_dir,
            )
            return res_t
        resolved_chat = str(res_t["chat_id"])
        resolved_label = str(res_t.get("label") or resolved_chat)
    else:
        resolved_chat = str(chat_id).strip() if chat_id is not None and str(chat_id).strip() else (next(iter(sorted(allowed)), "") if allowed else "")
        if not resolved_chat:
            return {"ok": False, "error": "TELEGRAM_ALLOWED_CHAT_ID is not configured."}
        if not allow_pairing_reply and resolved_chat not in allowed and resolved_chat not in group_ids:
            log_background_event(
                "telegram",
                "outbound_chat_blocked",
                ok=False,
                detail=f"Refused outbound message to unapproved chat_id={resolved_chat}",
                work_dir=work_dir,
            )
            return {"ok": False, "error": "Refused to send Telegram message to a chat_id outside TELEGRAM_ALLOWED_CHAT_ID."}
    target = resolved_chat

    chunks = chunk_telegram_text(text)
    if not chunks:
        return {"ok": False, "error": "Message text is empty."}

    message_ids: list[int] = []
    for idx, chunk in enumerate(chunks):
        rendered = markdown_to_telegram_html(chunk) if parse_html else chunk
        payload: dict[str, Any] = {"chat_id": target, "text": rendered}
        if parse_html:
            payload["parse_mode"] = "HTML"
        if reply_markup and idx == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        res = _api_call(bot_token, "sendMessage", payload, timeout=15.0, client=client)
        if not res.get("ok") and parse_html:
            # Automatic fallback to plain text so HTML edge cases never drop a message.
            fallback_payload: dict[str, Any] = {"chat_id": target, "text": chunk}
            if reply_markup and idx == len(chunks) - 1:
                fallback_payload["reply_markup"] = reply_markup
            res = _api_call(bot_token, "sendMessage", fallback_payload, timeout=15.0, client=client)
        if not res.get("ok"):
            log_background_event(
                "telegram",
                "send_failed",
                ok=False,
                detail=str(res.get("error") or "sendMessage failed"),
                data={"chat_id": target},
                work_dir=work_dir,
            )
            return {"ok": False, "error": str(res.get("error") or "sendMessage failed"), "sent_ids": message_ids}
        msg_id = (res.get("result") or {}).get("message_id")
        if msg_id is not None:
            message_ids.append(int(msg_id))

    if not message_ids:
        return {"ok": False, "error": "Telegram did not return a message_id to verify delivery."}

    log_background_event(
        "telegram",
        "message_sent",
        ok=True,
        detail=f"Delivered {len(message_ids)} part(s) to chat_id={target}",
        data={"chat_id": target, "message_ids": message_ids, "chars": len(text)},
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "chat_id": target,
        "message_id": message_ids[-1],
        "message_ids": message_ids,
        "message": f"Telegram message sent and verified (message_id={message_ids[-1]}).",
    }


def reset_pin_gate_state() -> None:
    """Clear in-memory pending PIN challenges and lockouts (primarily for tests/reset)."""
    with _STATE_LOCK:
        _PENDING_PIN_ACTIONS.clear()
        _PIN_LOCKED_UNTIL.clear()


def _format_file_size(size_bytes: int) -> str:
    size = max(0, int(size_bytes))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.2f} MB"


def _delete_telegram_message(
    token: str,
    chat_id: str,
    message_id: int | None,
    *,
    client: httpx.Client | None = None,
) -> bool:
    """Best-effort delete a Telegram message (used immediately after receiving a PIN)."""
    if not token or not chat_id or not message_id:
        return False
    res = _api_call(
        token,
        "deleteMessage",
        {"chat_id": str(chat_id), "message_id": int(message_id)},
        timeout=8.0,
        client=client,
    )
    return bool(res.get("ok"))


def _is_path_permanently_blocked(path: Path) -> bool:
    import folder_policy
    import tools_files

    try:
        resolved = path.resolve()
    except OSError:
        return True
    if folder_policy._protected(resolved):
        return True
    if any(part.lower() in tools_files.EXCLUDED_DIRECTORIES for part in resolved.parts):
        return True
    if resolved.name.lower() in tools_files.EXCLUDED_FILENAMES:
        return True
    return False


def _resolve_authorized_file_for_telegram(raw_path: str) -> dict[str, Any]:
    """Wall 1: allow ONLY existing files inside folders already granted in folder_policy."""
    import difflib
    import folder_policy
    import tools_files

    requested = str(raw_path or "").strip().strip('"').strip("'")
    if not requested:
        return {"ok": False, "error": "يرجى تحديد اسم الملف أو مساره."}

    target = tools_files._ungranted_target(requested)
    if _is_path_permanently_blocked(target):
        return {
            "ok": False,
            "protected_path": True,
            "error": "هذا المسار محمي بشكل دائم (ملفات أسرار أو إعدادات النظام) ولا يمكن إرساله عبر تيليجرام.",
        }

    resolved = tools_files._resolve_approved_path(requested, must_be_file=True, permission="read")

    # If the user gave a stem without extension (e.g. "دعاء" -> "دعاء.txt"), look ONLY inside
    # already-authorized parent folders / approved roots. Never widen folder permissions.
    if resolved is None:
        stem_matches: list[Path] = []
        seen_keys: set[str] = set()
        raw_p = Path(os.path.expandvars(requested)).expanduser()
        search_dirs: list[Path] = []
        if folder_policy.authorize(target.parent, "read") is not None and target.parent.is_dir():
            search_dirs.append(target.parent)
        if not raw_p.is_absolute() and len(raw_p.parts) == 1:
            for root in tools_files._approved_roots():
                if root.is_dir() and root not in search_dirs:
                    search_dirs.append(root)
        wanted = target.name.casefold()
        for folder in search_dirs:
            try:
                for entry in folder.iterdir():
                    if not entry.is_file() or _is_path_permanently_blocked(entry):
                        continue
                    if entry.name.casefold() == wanted or entry.stem.casefold() == wanted:
                        if folder_policy.authorize(entry, "read") is not None:
                            key = str(entry.resolve()).casefold()
                            if key not in seen_keys:
                                seen_keys.add(key)
                                stem_matches.append(entry.resolve())
            except OSError:
                continue
        if len(stem_matches) == 1:
            resolved = stem_matches[0]
        elif len(stem_matches) > 1:
            labels = [f"{item.parent.name}/{item.name}" for item in stem_matches[:6]]
            return {
                "ok": False,
                "needs_disambiguation": True,
                "matches": [str(item) for item in stem_matches[:6]],
                "error": f"وُجد أكثر من ملف بنفس الاسم ({', '.join(labels)}). حدّد المسار أو الاسم الدقيق.",
            }

    if resolved is None:
        if folder_policy.authorize(target.parent, "read") is not None:
            if target.exists() and target.is_dir():
                return {"ok": False, "error": f"«{target.name}» مجلد وليس ملفاً. حدّد ملفاً محدداً لإرساله."}
            similar: list[str] = []
            try:
                if target.parent.is_dir():
                    entries = [
                        entry.name
                        for entry in target.parent.iterdir()
                        if entry.is_file() and not _is_path_permanently_blocked(entry)
                    ]
                    similar = difflib.get_close_matches(target.name, entries, n=5, cutoff=0.35)
            except OSError:
                similar = []
            hint = f" ملفات مشابهة في «{target.parent.name}»: {', '.join(similar)}." if similar else ""
            return {
                "ok": False,
                "file_not_found": True,
                "similar_files": similar,
                "error": f"لم أجد الملف «{target.name}» داخل «{target.parent.name}».{hint}",
            }
        # Wall 1 strict refusal: never grant or request new folders remotely from Telegram.
        folder_label = target.parent.name or str(target.parent)
        return {
            "ok": False,
            "folder_not_granted": True,
            "error": (
                f"مجلد «{folder_label}» غير ممنوح في صلاحيات الملفات. "
                "لحمايتك، لا تُفتح مجلدات جديدة عن بُعد من تيليجرام — امنح المجلد أولاً من لوحة JARVIS على الحاسوب."
            ),
        }

    if _is_path_permanently_blocked(resolved) or folder_policy.authorize(resolved, "read") is None:
        return {
            "ok": False,
            "protected_path": True,
            "error": "تعذّر التحقق من صلاحية قراءة هذا الملف.",
        }
    if not resolved.is_file():
        return {"ok": False, "error": f"«{resolved.name}» ليس ملفاً قابلاً للإرسال."}
    try:
        size_bytes = resolved.stat().st_size
    except OSError as exc:
        return {"ok": False, "error": f"تعذّرت قراءة معلومات الملف: {exc}"}
    if size_bytes <= 0:
        return {"ok": False, "error": f"الملف «{resolved.name}» فارغ (0 بايت) ولا يمكن إرساله عبر تيليجرام."}
    if size_bytes > _MAX_DOCUMENT_BYTES:
        return {
            "ok": False,
            "error": f"حجم الملف «{resolved.name}» ({_format_file_size(size_bytes)}) يتجاوز الحد الأقصى المسموح (20 MB).",
        }
    return {
        "ok": True,
        "path": resolved,
        "filename": resolved.name,
        "size_bytes": size_bytes,
    }


def _send_telegram_document(
    file_path: Path,
    chat_id: str | int | None = None,
    *,
    caption: str = "",
    token: str | None = None,
    allowed_chat_ids: set[str] | None = None,
    client: httpx.Client | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Upload a verified file to the owner's locked Telegram chat via Bot API sendDocument."""
    import folder_policy

    bot_token = (token if token is not None else get_telegram_bot_token()).strip()
    if not bot_token:
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN is not configured."}
    allowed = allowed_chat_ids if allowed_chat_ids is not None else set(get_telegram_allowed_chat_ids())
    target = str(chat_id).strip() if chat_id is not None and str(chat_id).strip() else (next(iter(sorted(allowed)), "") if allowed else "")
    if not target or target not in allowed:
        return {"ok": False, "error": "Refused to send Telegram document outside TELEGRAM_ALLOWED_CHAT_ID."}

    resolved = Path(file_path).resolve()
    # Re-verify Wall 1 right before reading bytes (prevents TOCTOU / revoked grant).
    if _is_path_permanently_blocked(resolved) or folder_policy.authorize(resolved, "read") is None:
        return {"ok": False, "error": "صلاحية قراءة هذا الملف غير متاحة أو تم سحبها."}
    if not resolved.is_file():
        return {"ok": False, "error": f"الملف «{resolved.name}» لم يعد موجوداً."}
    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        return {"ok": False, "error": f"تعذّرت قراءة الملف: {exc}"}
    if not raw_bytes:
        return {"ok": False, "error": f"الملف «{resolved.name}» فارغ."}
    if len(raw_bytes) > _MAX_DOCUMENT_BYTES:
        return {"ok": False, "error": f"حجم الملف يتجاوز 20 MB."}

    url = f"{_API_BASE}/bot{bot_token}/sendDocument"
    data: dict[str, str] = {"chat_id": target}
    if str(caption or "").strip():
        data["caption"] = str(caption).strip()[:900]
    files = {"document": (resolved.name, raw_bytes)}
    try:
        if client is not None:
            response = client.post(url, data=data, files=files, timeout=45.0)
        else:
            with httpx.Client(timeout=45.0) as local:
                response = local.post(url, data=data, files=files)
        payload = response.json()
    except Exception as exc:
        safe_err = _redact_token(f"{type(exc).__name__}: {exc}", bot_token)
        log_background_event(
            "telegram",
            "document_send_failed",
            ok=False,
            detail=f"file={resolved.name} err={safe_err[:180]}",
            data={"filename": resolved.name, "size_bytes": len(raw_bytes)},
            work_dir=work_dir,
        )
        return {"ok": False, "error": safe_err}

    if not isinstance(payload, dict) or not payload.get("ok"):
        desc = _redact_token(str((payload or {}).get("description") or "sendDocument failed"), bot_token)
        log_background_event(
            "telegram",
            "document_send_failed",
            ok=False,
            detail=f"file={resolved.name} err={desc[:180]}",
            data={"filename": resolved.name, "size_bytes": len(raw_bytes)},
            work_dir=work_dir,
        )
        return {"ok": False, "error": desc}

    msg_id = (payload.get("result") or {}).get("message_id")
    if msg_id is None:
        return {"ok": False, "error": "Telegram did not return a message_id for sendDocument."}

    log_background_event(
        "telegram",
        "document_sent",
        ok=True,
        detail=f"file={resolved.name} size={len(raw_bytes)} msg_id={msg_id}",
        data={"chat_id": target, "filename": resolved.name, "size_bytes": len(raw_bytes), "message_id": int(msg_id)},
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "chat_id": target,
        "message_id": int(msg_id),
        "filename": resolved.name,
        "size_bytes": len(raw_bytes),
        "message": f"تم إرسال الملف «{resolved.name}» ({_format_file_size(len(raw_bytes))}) والتحقق من وصوله (message_id={msg_id}).",
    }


def request_telegram_file_send(
    path: str,
    caption: str = "",
    chat_id: str | int | None = None,
    *,
    token: str | None = None,
    allowed_chat_ids: set[str] | None = None,
    client: httpx.Client | None = None,
    now: float | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Two-wall PIN-protected remote file delivery: Wall 1 (folder_policy) + Wall 2 (PIN challenge)."""
    expected_pin = get_telegram_file_pin()
    if not expected_pin:
        log_background_event(
            "telegram",
            "file_send_blocked",
            ok=False,
            detail="JARVIS_FILE_SEND_PIN is not configured (fail-closed)",
            work_dir=work_dir,
        )
        return {
            "ok": False,
            "pin_not_configured": True,
            "error": (
                "إرسال الملفات عبر تيليجرام مقفول تلقائياً لحمايتك لأن رمز PIN غير مضبوط بعد. "
                "أضف السطر JARVIS_FILE_SEND_PIN=رمزك_السري داخل ملف .env على الحاسوب ثم أعد تشغيل جارفيس."
            ),
        }

    bot_token = (token if token is not None else get_telegram_bot_token()).strip()
    if not bot_token:
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN is not configured."}
    allowed = allowed_chat_ids if allowed_chat_ids is not None else set(get_telegram_allowed_chat_ids())
    target = str(chat_id).strip() if chat_id is not None and str(chat_id).strip() else (next(iter(sorted(allowed)), "") if allowed else "")
    if not target or target not in allowed:
        return {"ok": False, "error": "TELEGRAM_ALLOWED_CHAT_ID is not configured or does not allow this chat."}

    current_ts = float(now) if now is not None else time.time()
    with _STATE_LOCK:
        locked_until = _PIN_LOCKED_UNTIL.get(target, 0.0)
        if current_ts < locked_until:
            remaining_min = max(1, int((locked_until - current_ts + 59) // 60))
            log_background_event(
                "telegram",
                "file_send_blocked",
                ok=False,
                detail=f"PIN lockout active ({remaining_min}m remaining)",
                data={"chat_id": target, "remaining_minutes": remaining_min},
                work_dir=work_dir,
            )
            return {
                "ok": False,
                "pin_locked": True,
                "error": f"إرسال الملفات مقفول مؤقتاً بعد 3 محاولات PIN خاطئة. حاول مجدداً بعد {remaining_min} دقيقة.",
            }

    # Wall 1: verify file is inside an already-granted folder (never open ungranted folders remotely).
    checked = _resolve_authorized_file_for_telegram(path)
    if not checked.get("ok"):
        log_background_event(
            "telegram",
            "file_send_blocked",
            ok=False,
            detail=f"wall1_refused reason={checked.get('error', '')[:160]}",
            data={
                "folder_not_granted": bool(checked.get("folder_not_granted")),
                "protected_path": bool(checked.get("protected_path")),
                "file_not_found": bool(checked.get("file_not_found")),
            },
            work_dir=work_dir,
        )
        return checked

    resolved: Path = checked["path"]
    filename = str(checked["filename"])
    size_bytes = int(checked["size_bytes"])
    size_label = _format_file_size(size_bytes)

    challenge_text = (
        "🔐 **تأكيد إرسال ملف من حاسوبك**\n"
        f"• الملف: `{filename}`\n"
        f"• الحجم: {size_label}\n"
        f"• المسار: `{resolved}`\n\n"
        "أرسل **الرمز السري (PIN)** الآن خلال دقيقتين لإتمام الإرسال (سأحذف رسالتك فوراً بعد التحقق)، أو اضغط إلغاء."
    )
    challenge_markup = {"inline_keyboard": [[{"text": "❌ إلغاء الإرسال", "callback_data": "pin:cancel"}]]}
    sent = send_telegram_message(
        challenge_text,
        target,
        token=bot_token,
        allowed_chat_ids=allowed,
        client=client,
        work_dir=work_dir,
        reply_markup=challenge_markup,
        parse_html=True,
    )
    if not sent.get("ok"):
        return {"ok": False, "error": f"تعذّر إرسال بطاقة تأكيد PIN على تيليجرام: {sent.get('error', '')}"}

    action_entry: dict[str, Any] = {
        "action_type": "send_file",
        "path": str(resolved),
        "filename": filename,
        "size_bytes": size_bytes,
        "caption": str(caption or "").strip()[:900],
        "created_at": current_ts,
        "expires_at": current_ts + _PIN_CHALLENGE_TTL_SECONDS,
        "attempts": 0,
        "challenge_message_id": sent.get("message_id"),
    }
    with _STATE_LOCK:
        _PENDING_PIN_ACTIONS[target] = action_entry

    log_background_event(
        "telegram",
        "pin_challenge_created",
        ok=True,
        detail=f"action=send_file file={filename} size={size_bytes}",
        data={"chat_id": target, "action_type": "send_file", "filename": filename, "size_bytes": size_bytes},
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "awaiting_pin": True,
        "filename": filename,
        "size_bytes": size_bytes,
        "path": str(resolved),
        "expires_in_seconds": int(_PIN_CHALLENGE_TTL_SECONDS),
        "message": (
            f"تم إرسال بطاقة تأكيد PIN إلى تيليجرام للملف «{filename}» ({size_label}). "
            "أجب بسطر واحد قصير يذكّر المستخدم بإرسال الرمز السري خلال دقيقتين أو الضغط على إلغاء."
        ),
    }


def _execute_verified_pin_action(
    action: dict[str, Any],
    *,
    chat_id: str,
    token: str,
    allowed_chat_ids: set[str],
    client: httpx.Client | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Generic executor for any PIN-verified remote action."""
    action_type = str(action.get("action_type") or "")
    if action_type == "send_file":
        return _send_telegram_document(
            Path(str(action["path"])),
            chat_id,
            caption=str(action.get("caption") or ""),
            token=token,
            allowed_chat_ids=allowed_chat_ids,
            client=client,
            work_dir=work_dir,
        )
    return {"ok": False, "error": f"Unsupported PIN action type: {action_type}"}


def _handle_pending_pin_reply(
    chat_id: str,
    text: str,
    *,
    kind: str,
    message_id: int | None,
    token: str,
    allowed_chat_ids: set[str],
    sender: Callable[..., dict[str, Any]],
    client: httpx.Client | None = None,
    work_dir: Path | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Intercept replies when a PIN challenge is active for chat_id. Returns None if no active challenge."""
    current_ts = float(now) if now is not None else time.time()
    with _STATE_LOCK:
        pending = _PENDING_PIN_ACTIONS.get(chat_id)
        if not pending:
            return None
        if current_ts > float(pending.get("expires_at", 0.0)):
            expired = _PENDING_PIN_ACTIONS.pop(chat_id, None)
            expired_msg_id = (expired or {}).get("challenge_message_id")
            expired_file = (expired or {}).get("filename", "")
        else:
            expired = None
            expired_msg_id = None
            expired_file = ""

    if expired is not None:
        if expired_msg_id:
            _clear_inline_keyboard(token, chat_id, int(expired_msg_id), client=client)
        log_background_event(
            "telegram",
            "pin_challenge_expired",
            ok=True,
            detail=f"file={expired_file}",
            data={"chat_id": chat_id, "filename": expired_file},
            work_dir=work_dir,
        )
        return None

    stripped = str(text or "").strip()
    if stripped.casefold() in _PIN_CANCEL_WORDS:
        with _STATE_LOCK:
            cancelled = _PENDING_PIN_ACTIONS.pop(chat_id, None)
        c_msg_id = (cancelled or {}).get("challenge_message_id")
        if c_msg_id:
            _clear_inline_keyboard(token, chat_id, int(c_msg_id), client=client)
        log_background_event(
            "telegram",
            "pin_challenge_cancelled",
            ok=True,
            detail=f"via=text file={(cancelled or {}).get('filename', '')}",
            work_dir=work_dir,
        )
        sent = sender("❌ تم إلغاء إرسال الملف.", chat_id)
        return {"ok": True, "action": "pin_cancelled", "sent": sent}

    if kind == "voice":
        sent = sender(
            "🔐 يوجد طلب ملف بانتظار الرمز السري (PIN). اكتب الرمز نصياً (سأحذفه فوراً للأمان) أو اضغط «إلغاء».",
            chat_id,
        )
        return {"ok": True, "action": "pin_text_required", "sent": sent}

    # Immediately delete the user's PIN message from chat history regardless of whether it's right or wrong.
    deleted = _delete_telegram_message(token, chat_id, message_id, client=client)

    expected_pin = get_telegram_file_pin()
    if not expected_pin:
        with _STATE_LOCK:
            _PENDING_PIN_ACTIONS.pop(chat_id, None)
        sent = sender("❌ تم إلغاء الطلب لأن رمز PIN لم يعد مضبوطاً في .env.", chat_id)
        return {"ok": False, "action": "pin_not_configured", "pin_message_deleted": deleted, "sent": sent}

    if secrets.compare_digest(stripped, expected_pin):
        with _STATE_LOCK:
            approved = _PENDING_PIN_ACTIONS.pop(chat_id, None)
        if not approved:
            return None
        c_msg_id = approved.get("challenge_message_id")
        if c_msg_id:
            _clear_inline_keyboard(token, chat_id, int(c_msg_id), client=client)
        _api_call(token, "sendChatAction", {"chat_id": chat_id, "action": "upload_document"}, timeout=8.0, client=client)
        outcome = _execute_verified_pin_action(
            approved,
            chat_id=chat_id,
            token=token,
            allowed_chat_ids=allowed_chat_ids,
            client=client,
            work_dir=work_dir,
        )
        if outcome.get("ok"):
            log_background_event(
                "telegram",
                "file_sent_via_pin",
                ok=True,
                detail=f"file={approved.get('filename', '')} msg_id={outcome.get('message_id')}",
                data={
                    "chat_id": chat_id,
                    "filename": approved.get("filename"),
                    "message_id": outcome.get("message_id"),
                    "pin_message_deleted": deleted,
                },
                work_dir=work_dir,
            )
            return {
                "ok": True,
                "action": "pin_approved_file_sent",
                "pin_message_deleted": deleted,
                "result": outcome,
            }
        err = str(outcome.get("error") or "فشل إرسال الملف.")
        log_background_event(
            "telegram",
            "file_sent_via_pin",
            ok=False,
            detail=f"file={approved.get('filename', '')} err={err[:160]}",
            work_dir=work_dir,
        )
        sent = sender(f"❌ تم التحقق من الرمز، لكن تعذّر إرسال الملف: {err}", chat_id)
        return {"ok": False, "action": "pin_action_failed", "error": err, "pin_message_deleted": deleted, "sent": sent}

    # Wrong PIN -> increment attempts and lock out for 15 minutes after 3 failures.
    with _STATE_LOCK:
        active = _PENDING_PIN_ACTIONS.get(chat_id)
        if not active:
            return None
        attempts = int(active.get("attempts", 0)) + 1
        active["attempts"] = attempts
        locked_now = attempts >= _PIN_MAX_ATTEMPTS
        c_msg_id = active.get("challenge_message_id")
        filename = str(active.get("filename") or "")
        if locked_now:
            _PENDING_PIN_ACTIONS.pop(chat_id, None)
            _PIN_LOCKED_UNTIL[chat_id] = current_ts + _PIN_LOCKOUT_SECONDS

    if locked_now:
        if c_msg_id:
            _clear_inline_keyboard(token, chat_id, int(c_msg_id), client=client)
        log_background_event(
            "telegram",
            "pin_lockout_triggered",
            ok=False,
            detail=f"file={filename} attempts={attempts} lockout_min={int(_PIN_LOCKOUT_SECONDS // 60)}",
            data={"chat_id": chat_id, "filename": filename, "attempts": attempts, "pin_message_deleted": deleted},
            work_dir=work_dir,
        )
        try:
            from notifier import notify
            notify(
                "🔴 تنبيه أمني — JARVIS",
                f"تم قفل إرسال الملفات عبر تيليجرام لمدة 15 دقيقة بعد {_PIN_MAX_ATTEMPTS} محاولات PIN خاطئة.",
            )
        except Exception:
            pass
        sent = sender(
            f"🚫 رمز PIN غير صحيح ({attempts}/{_PIN_MAX_ATTEMPTS}). "
            "تم إلغاء الطلب وقفل إرسال الملفات عن بُعد لمدة 15 دقيقة وإرسال تنبيه للحاسوب.",
            chat_id,
        )
        return {
            "ok": False,
            "action": "pin_lockout_triggered",
            "attempts": attempts,
            "pin_message_deleted": deleted,
            "sent": sent,
        }

    remaining = _PIN_MAX_ATTEMPTS - attempts
    log_background_event(
        "telegram",
        "pin_attempt_failed",
        ok=False,
        detail=f"file={filename} attempts={attempts} remaining={remaining}",
        data={"chat_id": chat_id, "attempts": attempts, "remaining": remaining, "pin_message_deleted": deleted},
        work_dir=work_dir,
    )
    sent = sender(f"❌ رمز PIN غير صحيح. المحاولات المتبقية: {remaining}.", chat_id)
    return {
        "ok": False,
        "action": "pin_wrong_attempt",
        "attempts": attempts,
        "remaining": remaining,
        "pin_message_deleted": deleted,
        "sent": sent,
    }


def _format_task_reply(result: dict[str, Any]) -> tuple[str, str]:
    """Return (reply_text, turn_status) from a task_orchestrator.run_task result."""
    if not isinstance(result, dict):
        return "تعذّر تنفيذ الطلب (استجابة غير صالحة).", "failed"
    if result.get("awaiting_confirmation") or result.get("awaiting_approval"):
        detail = str(result.get("message") or result.get("error") or "هذا الإجراء ينتظر موافقتك في لوحة JARVIS على الحاسوب.").strip()
        return f"⏳ بانتظار موافقتك على لوحة الحاسوب:\n{detail}", "awaiting_confirmation"
    if result.get("ok"):
        text = str(result.get("message") or result.get("result") or result.get("_user_visible_outcome") or "تمّ التنفيذ.").strip()
        return text, "completed"
    err = str(result.get("error") or result.get("message") or "فشل التنفيذ لسبب غير معروف.").strip()
    return f"❌ تعذّر التنفيذ: {err}", "failed"


def _current_code_version(root: Path = _ROOT_DIR) -> str:
    """Read the short git commit SHA directly from .git without spawning a subprocess."""
    try:
        head = (root / ".git" / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref_path = root / ".git" / head[5:].strip()
            if ref_path.is_file():
                return ref_path.read_text(encoding="utf-8").strip()[:7]
            packed = root / ".git" / "packed-refs"
            if packed.is_file():
                target = head[5:].strip()
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if line.endswith(f" {target}"):
                        return line.split()[0][:7]
        elif len(head) >= 7:
            return head[:7]
    except OSError:
        pass
    return "unknown"


def _format_lesson_payload(lesson: dict[str, Any], *, work_dir: Path | None = None) -> tuple[str, dict[str, Any]]:
    _ = work_dir
    card_id = int(lesson["card_id"])
    step_num = int(lesson.get("step_number") or 0)
    mode = str(lesson.get("mode") or lesson.get("kind") or "track")
    if mode == "track" and step_num > 0:
        header = f"📖 **{lesson['domain']} · الحلقة {step_num}**"
    else:
        header = f"🌍 **مقال اليوم — {lesson['domain']}**"
    text = (
        f"{header}\n"
        f"**{lesson['title']}**\n\n"
        f"{lesson['content']}\n\n"
        "⏰ سأختبرك بسؤال واحد لاحقاً لتثبيت الفكرة، أو اضغط الزر إذا أنهيت القراءة الآن:"
    )
    rows: list[list[dict[str, str]]] = [
        [{"text": "🧠 اختبرني الآن", "callback_data": f"lrn:quiz:{card_id}"}]
    ]
    return text, {"inline_keyboard": rows}


def _format_quiz_payload(quiz: dict[str, Any], *, is_memory_refresh: bool = False) -> tuple[str, dict[str, Any]]:
    heading = f"🔁 **إنعاش ذاكرة — {quiz['domain']}**" if is_memory_refresh else f"🧠 **سؤال سريع — {quiz['domain']}**"
    text = (
        f"{heading}\n"
        f"({quiz.get('title', '')})\n\n"
        f"{quiz['question']}\n\n"
        "💬 أجب بالصوت أو الكتابة في جملة أو جملتين."
    )
    rows = [[{"text": "⏭️ تخطي", "callback_data": "lrn:skip"}]]
    return text, {"inline_keyboard": rows}


def _default_learning_bot_token() -> str:
    return get_telegram_learn_bot_token() or get_telegram_bot_token()


def _clear_inline_keyboard(
    token: str,
    chat_id: str,
    message_id: int | None,
    *,
    client: httpx.Client | None = None,
) -> None:
    if not token or not chat_id or not message_id:
        return
    try:
        _api_call(
            token,
            "editMessageReplyMarkup",
            {"chat_id": chat_id, "message_id": int(message_id), "reply_markup": {"inline_keyboard": []}},
            timeout=8.0,
            client=client,
        )
    except Exception:
        pass


def send_lesson_card_to_telegram(
    lesson: dict[str, Any],
    chat_id: str | int | None = None,
    *,
    token: str | None = None,
    allowed_chat_ids: set[str] | None = None,
    client: httpx.Client | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    effective_token = token if token is not None else _default_learning_bot_token()
    text, markup = _format_lesson_payload(lesson, work_dir=work_dir)
    sent = send_telegram_message(
        text,
        chat_id,
        token=effective_token,
        allowed_chat_ids=allowed_chat_ids,
        client=client,
        work_dir=work_dir,
        reply_markup=markup,
        parse_html=True,
    )
    if sent.get("ok") and sent.get("message_id") and lesson.get("card_id"):
        try:
            from modules.core import learning_engine as le

            le.register_lesson_message(str(chat_id or ""), int(sent["message_id"]), int(lesson["card_id"]), work_dir=work_dir)
        except Exception:
            pass
    return sent


def send_quiz_to_telegram(
    quiz: dict[str, Any],
    chat_id: str | int | None = None,
    *,
    is_memory_refresh: bool = False,
    token: str | None = None,
    allowed_chat_ids: set[str] | None = None,
    client: httpx.Client | None = None,
    now: float | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    from modules.core import learning_engine as le

    effective_token = token if token is not None else _default_learning_bot_token()
    text, markup = _format_quiz_payload(quiz, is_memory_refresh=is_memory_refresh)
    sent = send_telegram_message(
        text,
        chat_id,
        token=effective_token,
        allowed_chat_ids=allowed_chat_ids,
        client=client,
        work_dir=work_dir,
        reply_markup=markup,
        parse_html=True,
    )
    if sent.get("ok") and sent.get("message_id") and sent.get("chat_id"):
        le.register_quiz_message(str(sent["chat_id"]), int(sent["message_id"]), quiz, now=now, work_dir=work_dir)
    return sent


def _handle_slash_command(command: str, *, work_dir: Path | None = None, role: str = "combined") -> str | None:
    cmd = command.strip().split()[0].casefold()
    if cmd in {"/start", "/help"}:
        if role == "learning":
            return (
                "📚 مرحباً! أنا بوت المقالات اليومية وإنعاش الذاكرة في جارفيس.\n"
                "• /learn [الموضوع] — مقال متدرّج جديد (أو فتح مسار في أي موضوع)\n"
                "• /discover — مقال اكتشاف حر جديد الآن\n"
                "• /review — سؤال إنعاش ذاكرة من مقالاتك السابقة\n"
                "• /topics — عرض مساراتك النشطة والمكتبة\n"
                "• /archive [الموضوع] — إيقاف وأرشفة مسار\n"
                "• /status — حالة الاتصال ونسخة الكود"
            )
        if role == "assistant":
            return (
                "مرحباً! أنا جارفيس على حاسوبك (محادثة الأوامر فقط).\n"
                "• أرسل أي رسالة نصية أو صوتية وسأنفّذها على الحاسوب وأردّ عليك هنا.\n"
                "• القواعد والنظام: /rules — /delrule <رقم> — /status — /logs\n"
                "• (المقالات اليومية وإنعاش الذاكرة تعمل في بوت التعلّم المستقل.)"
            )
        return (
            "مرحباً! أنا جارفيس على حاسوبك.\n"
            "• أرسل أي رسالة نصية أو صوتية وسأنفّذها على الحاسوب وأردّ عليك هنا.\n"
            "• أوامر المقالات وإنعاش الذاكرة:\n"
            "  /learn [الموضوع] — مقال متدرّج جديد\n"
            "  /discover — مقال اكتشاف حر الآن\n"
            "  /review — سؤال إنعاش ذاكرة من مقالاتك السابقة\n"
            "  /topics — عرض المسارات النشطة\n"
            "  /archive [الموضوع] — إيقاف وأرشفة مسار\n"
            "• القواعد والنظام: /rules — /delrule <رقم> — /status — /logs"
        )
    if cmd == "/status":
        try:
            from tools import list_pending_confirmations
            pending_count = len(list_pending_confirmations())
        except Exception:
            pending_count = 0
        recent = read_recent_background_events(limit=50, work_dir=work_dir)
        version = _current_code_version()
        role_label = {"learning": "بوت التعلّم", "assistant": "بوت جارفيس (أوامر)", "combined": "جارفيس"}[role] if role in {"learning", "assistant", "combined"} else role
        learn_bot_line = f"\n• بوت التعلّم المستقل: {'متصل ✅' if _LEARN_RUNNING else 'غير مفعّل'}" if role != "learning" else ""
        return (
            f"✅ {role_label} متصل من حاسوبك (نسخة الكود: {version}).\n"
            f"• طلبات موافقة معلّقة في اللوحة: {pending_count}\n"
            f"• آخر أحداث الخلفية المسجَّلة: {len(recent)}{learn_bot_line}"
        )
    if cmd == "/logs":
        events = read_recent_background_events(limit=8, work_dir=work_dir)
        if not events:
            return "لا توجد أحداث مسجَّلة بعد في background_events.jsonl."
        lines = []
        for ev in events:
            ts = str(ev.get("timestamp", ""))[11:19]
            mark = "✅" if ev.get("ok") else "❌"
            detail = f" — {ev['detail']}" if ev.get("detail") else ""
            lines.append(f"{mark} [{ts}] {ev.get('component')}/{ev.get('event')}{detail}")
        return "آخر أحداث الخلفية:\n" + "\n".join(lines)
    if cmd == "/topics":
        from modules.core import learning_engine as le
        return le.format_topics_summary(work_dir=work_dir)
    if cmd == "/rules":
        import context_store as store
        rules = store.list_learned_rules(limit=20)
        if not rules:
            return "📋 لا توجد قواعد سلوكية محفوظة بعد.\nعلّمني بالصوت: «عند كذا افعل كذا» وسأؤكد معك قبل الحفظ."
        lines = [f"📋 القواعد السلوكية المحفوظة ({len(rules)}):"]
        for r in rules:
            mark = "✓" if r.get("status") == "verified" else "•"
            lines.append(f"{mark} #{r['id']} [{r['scope']}] متى: {r['when_trigger']} ← افعل: {r['do_action']} (مرات:{r['hits']})")
        lines.append("\nلحذف قاعدة: /delrule <الرقم>")
        return "\n".join(lines)
    return None


def _process_callback_query(
    callback: dict[str, Any],
    *,
    update_id: int,
    token: str,
    allowed_chat_ids: set[str],
    sender: Callable[..., dict[str, Any]],
    client: httpx.Client | None = None,
    work_dir: Path | None = None,
    learn_generate_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    from modules.core import learning_engine as le

    cb_id = str(callback.get("id") or "")
    msg = callback.get("message") or {}
    msg_id = msg.get("message_id")
    chat_id = str((msg.get("chat") or {}).get("id") or (callback.get("from") or {}).get("id") or "").strip()
    data = str(callback.get("data") or "").strip()
    if cb_id:
        _api_call(token, "answerCallbackQuery", {"callback_query_id": cb_id}, timeout=8.0, client=client)
    if not allowed_chat_ids or chat_id not in allowed_chat_ids:
        log_background_event("telegram", "unauthorized_callback_blocked", ok=False, detail=f"chat_id={chat_id}", work_dir=work_dir)
        return {"ok": False, "action": "unauthorized_blocked", "chat_id": chat_id, "update_id": update_id}

    log_background_event(
        "telegram",
        "callback_received",
        ok=True,
        detail=f"data={data[:40]} msg_id={msg_id}",
        data={"chat_id": chat_id, "update_id": update_id, "data": data[:60], "message_id": msg_id},
        work_dir=work_dir,
    )

    if data == "pin:cancel":
        with _STATE_LOCK:
            cancelled = _PENDING_PIN_ACTIONS.pop(chat_id, None)
        if msg_id:
            _clear_inline_keyboard(token, chat_id, int(msg_id), client=client)
        log_background_event(
            "telegram",
            "pin_challenge_cancelled",
            ok=True,
            detail=f"via=button file={(cancelled or {}).get('filename', '')}",
            work_dir=work_dir,
        )
        sender("❌ تم إلغاء إرسال الملف.", chat_id)
        return {"ok": True, "action": "pin_cancelled", "update_id": update_id}

    if data == "lrn:skip":
        if msg_id:
            le.mark_quiz_message_answered(chat_id, message_id=int(msg_id), work_dir=work_dir)
            _clear_inline_keyboard(token, chat_id, int(msg_id), client=client)
        sender("⏭️ تم تخطي السؤال. يمكنك استخدام /review متى شئت.", chat_id)
        return {"ok": True, "action": "learning_skipped", "update_id": update_id}

    if data.startswith("lrn:quiz:"):
        card_id = int(data.split(":", 2)[2])
        _api_call(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=8.0, client=client)
        quiz = le.create_quiz_for_card(card_id, chat_id=chat_id, generate=learn_generate_fn, work_dir=work_dir)
        if not quiz.get("ok"):
            sender(f"❌ {quiz.get('error', 'تعذّر بدء الاختبار')}", chat_id)
            return {"ok": False, "action": "learning_quiz_failed"}
        q_text, q_markup = _format_quiz_payload(quiz)
        sent = sender(q_text, chat_id, reply_markup=q_markup, parse_html=True)
        if sent.get("ok"):
            le.mark_initial_quiz_consumed(card_id, work_dir=work_dir)
            if sent.get("message_id"):
                le.register_quiz_message(chat_id, int(sent["message_id"]), quiz, work_dir=work_dir)
            if msg_id:
                _clear_inline_keyboard(token, chat_id, int(msg_id), client=client)
        return {"ok": bool(sent.get("ok")), "action": "learning_quiz_started", "card_id": card_id, "sent": sent}

    if data.startswith(("lrn:up:", "lrn:down:", "lrn:simpler:", "lrn:opt:")):
        if msg_id:
            _clear_inline_keyboard(token, chat_id, int(msg_id), client=client)
        sender("✨ تم تحديث نظام المقالات والأسئلة — استخدم /learn لمقال جديد أو /review لسؤال إنعاش ذاكرة.", chat_id)
        return {"ok": True, "action": "learning_legacy_button", "update_id": update_id}

    return {"ok": True, "action": "ignored_callback", "update_id": update_id}


def process_update(
    update: dict[str, Any],
    *,
    token: str,
    allowed_chat_ids: set[str],
    role: str = "combined",
    run_task_fn: Callable[[str], dict[str, Any]] | None = None,
    transcribe_fn: Callable[[bytes, str], dict[str, Any]] | None = None,
    download_fn: Callable[[str, str], tuple[bytes | None, str, str]] | None = None,
    send_fn: Callable[..., dict[str, Any]] | None = None,
    learn_generate_fn: Callable[[str], str] | None = None,
    client: httpx.Client | None = None,
    work_dir: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Process one Telegram update deterministically. Easy to test offline."""
    update_id = int(update.get("update_id") or 0)

    def _default_sender(
        txt: str,
        cid: str,
        allow_pairing: bool = False,
        reply_markup: dict[str, Any] | None = None,
        parse_html: bool = False,
    ) -> dict[str, Any]:
        return send_telegram_message(
            txt,
            cid,
            token=token,
            allowed_chat_ids=allowed_chat_ids,
            client=client,
            work_dir=work_dir,
            allow_pairing_reply=allow_pairing,
            reply_markup=reply_markup,
            parse_html=parse_html,
        )

    def _sender(
        txt: str,
        cid: str,
        allow_pairing: bool = False,
        reply_markup: dict[str, Any] | None = None,
        parse_html: bool = False,
    ) -> dict[str, Any]:
        if send_fn is None:
            return _default_sender(txt, cid, allow_pairing=allow_pairing, reply_markup=reply_markup, parse_html=parse_html)
        try:
            return send_fn(txt, cid, allow_pairing=allow_pairing, reply_markup=reply_markup, parse_html=parse_html)
        except TypeError:
            try:
                return send_fn(txt, cid, allow_pairing=allow_pairing, reply_markup=reply_markup)
            except TypeError:
                return send_fn(txt, cid, allow_pairing=allow_pairing)

    if isinstance(update.get("my_chat_member"), dict):
        mcm = update["my_chat_member"]
        m_chat = mcm.get("chat") or {}
        m_from = mcm.get("from") or {}
        m_cid = str(m_chat.get("id", "")).strip()
        m_type = str(m_chat.get("type", "")).strip()
        m_title = str(m_chat.get("title") or m_cid).strip()
        actor_id = str(m_from.get("id", "")).strip()
        if m_cid and m_type in {"group", "supergroup", "channel"} and actor_id in allowed_chat_ids:
            record_telegram_group(m_cid, m_title, chat_type=m_type, source="my_chat_member", work_dir=work_dir)
            return {"ok": True, "action": "group_indexed", "chat_id": m_cid, "title": m_title, "update_id": update_id}
        return {"ok": True, "action": "ignored_chat_member", "update_id": update_id}

    if isinstance(update.get("callback_query"), dict):
        return _process_callback_query(
            update["callback_query"],
            update_id=update_id,
            token=token,
            allowed_chat_ids=allowed_chat_ids,
            sender=_sender,
            client=client,
            work_dir=work_dir,
            learn_generate_fn=learn_generate_fn,
        )

    message = update.get("message") or update.get("edited_message")
    if not isinstance(message, dict):
        return {"ok": True, "action": "ignored_non_message", "update_id": update_id}

    chat = message.get("chat") or {}
    chat_id = str(chat.get("id", "")).strip()
    if not chat_id:
        return {"ok": True, "action": "ignored_no_chat_id", "update_id": update_id}

    sender = _sender

    # First-time safe pairing mode: never execute anything until TELEGRAM_ALLOWED_CHAT_ID is locked in .env.
    if not allowed_chat_ids:
        log_background_event(
            "telegram",
            "pairing_hint",
            ok=True,
            detail=f"TELEGRAM_ALLOWED_CHAT_ID unset; replied with chat_id={chat_id}",
            data={"chat_id": chat_id, "update_id": update_id},
            work_dir=work_dir,
        )
        sender(
            f"🔐 جارفيس في وضع الربط الآمن (لن ينفّذ أي أمر قبل تثبيت حسابك).\n"
            f"معرّف محادثتك هو:\n{chat_id}\n\n"
            f"أضف هذا السطر إلى ملف .env ثم أعد تشغيل جارفيس:\nTELEGRAM_ALLOWED_CHAT_ID={chat_id}",
            chat_id,
            allow_pairing=True,
        )
        return {"ok": True, "action": "pairing_hint", "chat_id": chat_id, "update_id": update_id}

    if chat_id not in allowed_chat_ids:
        chat_type = str(chat.get("type") or "").strip()
        sender_user_id = str((message.get("from") or {}).get("id", "")).strip()
        if chat_type in {"group", "supergroup"} and sender_user_id in allowed_chat_ids:
            # Index owner's group for safe outbound sending, while still refusing inbound PC commands from groups.
            record_telegram_group(
                chat_id,
                str(chat.get("title") or chat_id),
                chat_type=chat_type,
                source="owner_message",
                work_dir=work_dir,
            )
        log_background_event(
            "telegram",
            "unauthorized_chat_blocked",
            ok=False,
            detail=f"Blocked message from unauthorized chat_id={chat_id}",
            data={"chat_id": chat_id, "update_id": update_id},
            work_dir=work_dir,
        )
        return {"ok": False, "action": "unauthorized_blocked", "chat_id": chat_id, "update_id": update_id}

    text = str(message.get("text") or message.get("caption") or "").strip()
    voice_obj = message.get("voice") or message.get("audio")
    heard_prefix = ""
    kind = "text"

    if not text and isinstance(voice_obj, dict) and voice_obj.get("file_id"):
        kind = "voice"
        log_background_event(
            "telegram",
            "message_received",
            ok=True,
            detail=f"voice update_id={update_id}",
            data={"kind": "voice", "chat_id": chat_id, "update_id": update_id},
            work_dir=work_dir,
        )
        _api_call(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=8.0, client=client)
        dl = download_fn or (lambda tok, fid: _download_telegram_file(tok, fid, client=client))
        raw_audio, mime_hint, dl_err = dl(token, str(voice_obj["file_id"]))
        if not raw_audio:
            log_background_event("telegram", "voice_transcription_failed", ok=False, detail=dl_err, work_dir=work_dir)
            sender(f"❌ تعذّر تنزيل الرسالة الصوتية: {dl_err}", chat_id)
            return {"ok": False, "action": "voice_download_failed", "error": dl_err}
        tr = transcribe_fn or transcribe_voice_bytes
        transcribed = tr(raw_audio, str(voice_obj.get("mime_type") or mime_hint or "audio/ogg"))
        if not transcribed.get("ok") or not str(transcribed.get("text") or "").strip():
            err = str(transcribed.get("error") or "تعذّر تفريغ الصوت")
            log_background_event("telegram", "voice_transcription_failed", ok=False, detail=err, work_dir=work_dir)
            sender(f"❌ تعذّر تفريغ الرسالة الصوتية: {err}", chat_id)
            return {"ok": False, "action": "voice_transcription_failed", "error": err}
        text = str(transcribed["text"]).strip()
        heard_prefix = f"🎙️ «{text}»\n\n"
        log_background_event(
            "telegram",
            "voice_transcribed",
            ok=True,
            detail=f"chars={len(text)} model={transcribed.get('model', '')}",
            data={"model": transcribed.get("model"), "chars": len(text)},
            work_dir=work_dir,
        )
    elif text:
        log_background_event(
            "telegram",
            "message_received",
            ok=True,
            detail=f"text update_id={update_id} chars={len(text)}",
            data={"kind": "text", "chat_id": chat_id, "update_id": update_id, "chars": len(text)},
            work_dir=work_dir,
        )
    else:
        sender("أستقبل حالياً الرسائل النصية والصوتية فقط.", chat_id)
        return {"ok": True, "action": "unsupported_media", "update_id": update_id}

    if role in {"assistant", "combined"}:
        pin_res = _handle_pending_pin_reply(
            chat_id,
            text,
            kind=kind,
            message_id=message.get("message_id"),
            token=token,
            allowed_chat_ids=allowed_chat_ids,
            sender=sender,
            client=client,
            work_dir=work_dir,
            now=now,
        )
        if pin_res is not None:
            return pin_res

    if text.startswith("/"):
        cmd = text.strip().split()[0].casefold()
        arg = text.strip()[len(cmd):].strip()
        learning_enabled = role in {"learning", "combined"}
        assistant_enabled = role in {"assistant", "combined"}

        if cmd == "/delrule" and assistant_enabled:
            import context_store as store
            if not arg:
                sent = sender("صيغة الحذف: /delrule <رقم القاعدة>", chat_id)
                return {"ok": False, "action": "rule_delete_usage", "sent": sent}
            res = store.delete_learned_rule(arg)
            sent = sender(f"🗑️ {res['message']}" if res.get("ok") else f"❌ {res.get('error')}", chat_id)
            return {"ok": bool(res.get("ok")), "action": "rule_deleted", "sent": sent}
        if cmd in {"/learn", "/discover", "/review", "/topics", "/archive"} and not learning_enabled:
            sent = sender("📚 المقالات اليومية وإنعاش الذاكرة تعمل الآن في بوت التعلّم المستقل حتى تبقى محادثة جارفيس نقية لأوامر الحاسوب فقط.", chat_id)
            return {"ok": True, "action": "redirected_to_learning_bot", "command": cmd, "sent": sent}
        if cmd in {"/learn", "/discover"} and learning_enabled:
            from modules.core import learning_engine as le
            _api_call(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=8.0, client=client)
            lesson = le.generate_new_lesson(
                "" if cmd == "/discover" else arg,
                force_discovery=(cmd == "/discover"),
                generate=learn_generate_fn,
                work_dir=work_dir,
            )
            if not lesson.get("ok"):
                sent = sender(f"❌ {lesson.get('error', 'تعذّر كتابة المقال')}", chat_id)
                return {"ok": False, "action": "learning_lesson_failed", "sent": sent}
            l_text, l_markup = _format_lesson_payload(lesson, work_dir=work_dir)
            sent = sender(l_text, chat_id, reply_markup=l_markup, parse_html=True)
            if sent.get("ok") and sent.get("message_id"):
                le.register_lesson_message(chat_id, int(sent["message_id"]), int(lesson["card_id"]), work_dir=work_dir)
            return {"ok": bool(sent.get("ok")), "action": "learning_lesson_sent", "card_id": lesson["card_id"], "sent": sent}
        if cmd == "/review" and learning_enabled:
            from modules.core import learning_engine as le
            _api_call(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=8.0, client=client)
            due = le.select_due_cards(limit=1, include_taught=True, work_dir=work_dir)
            if not due:
                sent = sender("🎉 لا توجد مقالات مستحقة لإنعاش الذاكرة الآن! استخدم /learn أو /discover لمقال جديد.", chat_id)
                return {"ok": True, "action": "learning_no_due", "sent": sent}
            quiz = le.create_quiz_for_card(int(due[0]["id"]), chat_id=chat_id, generate=learn_generate_fn, work_dir=work_dir)
            if not quiz.get("ok"):
                sent = sender(f"❌ {quiz.get('error', 'تعذّر بدء المراجعة')}", chat_id)
                return {"ok": False, "action": "learning_quiz_failed", "sent": sent}
            q_text, q_markup = _format_quiz_payload(quiz, is_memory_refresh=True)
            sent = sender(q_text, chat_id, reply_markup=q_markup, parse_html=True)
            if sent.get("ok"):
                le.mark_initial_quiz_consumed(int(due[0]["id"]), work_dir=work_dir)
                if sent.get("message_id"):
                    le.register_quiz_message(chat_id, int(sent["message_id"]), quiz, work_dir=work_dir)
            return {"ok": bool(sent.get("ok")), "action": "learning_quiz_started", "card_id": quiz["card_id"], "sent": sent}
        if cmd == "/archive" and learning_enabled:
            from modules.core import learning_engine as le
            if not arg:
                sent = sender("صيغة الأرشفة:\n/archive اسم الموضوع", chat_id)
                return {"ok": False, "action": "learning_archive_usage", "sent": sent}
            res = le.archive_domain(arg, work_dir=work_dir)
            sent = sender(f"📦 {res['message']}" if res.get("ok") else f"❌ {res.get('error')}", chat_id)
            return {"ok": bool(res.get("ok")), "action": "learning_archived", "sent": sent}
        slash_reply = _handle_slash_command(text, work_dir=work_dir, role=role)
        if slash_reply is not None:
            sent = sender(slash_reply, chat_id)
            return {"ok": bool(sent.get("ok")), "action": "slash_command", "command": cmd, "sent": sent}

    if role in {"learning", "combined"}:
        from modules.core import learning_engine as le
        reply_to_id = (message.get("reply_to_message") or {}).get("message_id")
        pending_q = le.find_pending_question(
            chat_id,
            reply_to_message_id=int(reply_to_id) if reply_to_id else None,
            work_dir=work_dir,
        )
        if pending_q is not None:
            _api_call(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=8.0, client=client)
            ev = le.evaluate_answer(
                chat_id,
                text,
                reply_to_message_id=int(reply_to_id) if reply_to_id else None,
                generate=learn_generate_fn,
                work_dir=work_dir,
            )
            if ev.get("ok") and ev.get("message_id"):
                _clear_inline_keyboard(token, chat_id, int(ev["message_id"]), client=client)
            reply = ev.get("reply") if ev.get("ok") else f"❌ {ev.get('error', 'تعذّر التقييم')}"
            sent = sender(heard_prefix + str(reply), chat_id, parse_html=True)
            if sent.get("ok") and sent.get("message_id") and ev.get("card_id"):
                le.register_lesson_message(chat_id, int(sent["message_id"]), int(ev["card_id"]), work_dir=work_dir)
            return {"ok": bool(ev.get("ok")), "action": "learning_evaluated", "verdict": ev.get("verdict"), "finished": True, "sent": sent}

    if role == "learning":
        from modules.core import learning_engine as le

        if le.is_pc_command_for_main_bot(text):
            sent = sender(
                heard_prefix
                + "📚 هذه محادثة المقالات اليومية وإنعاش الذاكرة (لأوامر الحاسوب استخدم محادثة جارفيس الرئيسية).\n"
                + "جرّب: /learn [الموضوع] — /discover — /review — /topics — أو اسألني أي سؤال للتعمّق في آخر مقال!",
                chat_id,
            )
            return {"ok": bool(sent.get("ok")), "action": "learning_idle_hint", "sent": sent}

        _api_call(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=8.0, client=client)
        reply_to_id = (message.get("reply_to_message") or {}).get("message_id")
        fu = le.answer_followup_question(
            chat_id,
            text,
            reply_to_message_id=int(reply_to_id) if reply_to_id else None,
            generate=learn_generate_fn,
            work_dir=work_dir,
        )
        reply_body = fu.get("reply") if fu.get("ok") else f"❌ {fu.get('error', 'تعذّر التعمّق في السؤال حالياً.')}"
        sent = sender(heard_prefix + str(reply_body), chat_id, parse_html=True)
        if sent.get("ok") and sent.get("message_id") and fu.get("card_id"):
            le.register_lesson_message(chat_id, int(sent["message_id"]), int(fu["card_id"]), work_dir=work_dir)
        return {"ok": bool(fu.get("ok")), "action": "learning_followup_answered", "card_id": fu.get("card_id", 0), "sent": sent}

    _api_call(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=8.0, client=client)

    turn_id = history.begin_turn(text, channel="telegram", source="user")
    if run_task_fn is None:
        from modules.core.task_orchestrator import run_task as default_run_task
        runner = default_run_task
    else:
        runner = run_task_fn

    try:
        result = runner(text)
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:220]}"}

    reply_body, turn_status = _format_task_reply(result)
    history.finish_turn(turn_id, reply_body, status=turn_status)
    log_background_event(
        "telegram",
        f"task_{turn_status}",
        ok=turn_status in {"completed", "awaiting_confirmation"},
        detail=f"kind={kind} provider={result.get('provider', '')} model={result.get('model', '')}",
        data={
            "turn_id": turn_id,
            "kind": kind,
            "status": turn_status,
            "provider": result.get("provider"),
            "model": result.get("model"),
        },
        work_dir=work_dir,
    )
    sent = sender(heard_prefix + reply_body, chat_id)
    return {"ok": bool(sent.get("ok")), "action": "task_executed", "turn_id": turn_id, "status": turn_status, "sent": sent}


def run_learning_scheduler_tick(
    *,
    token: str,
    allowed_chat_ids: set[str],
    now: float | None = None,
    client: httpx.Client | None = None,
    work_dir: Path | None = None,
    learn_generate_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Periodic zero-nag tick: 1 morning article, at most 1 daytime check, 1 evening memory refresh."""
    if os.getenv("JARVIS_LEARN_AUTOPILOT", "1").strip().lower() in {"0", "false", "no", "off"}:
        return {"ok": True, "action": "autopilot_disabled"}
    if not allowed_chat_ids:
        return {"ok": True, "action": "no_allowed_chat"}
    from datetime import datetime
    from modules.core import learning_engine as le

    chat_id = sorted(allowed_chat_ids)[0]
    ts = time.time() if now is None else float(now)
    local_dt = datetime.fromtimestamp(ts)
    today_key = local_dt.strftime("%Y-%m-%d")
    in_daytime = 9 <= local_dt.hour < 22

    # 0. Outbox retry with poison-pill guard (max 6 attempts or 24h so a broken send never deadlocks future days).
    pending_raw = le.get_meta("pending_daily_lesson_card_id", work_dir=work_dir).strip()
    pending_card_id = int(pending_raw) if pending_raw.isdigit() else 0
    if pending_card_id:
        attempts_raw = le.get_meta("pending_daily_lesson_attempts", "0", work_dir=work_dir).strip()
        attempts = int(attempts_raw) if attempts_raw.isdigit() else 0
        queued_at_raw = le.get_meta("pending_daily_lesson_at", "0", work_dir=work_dir).strip()
        try:
            queued_at = float(queued_at_raw or 0.0)
        except ValueError:
            queued_at = 0.0
        card = le.get_card(pending_card_id, work_dir=work_dir)
        expired_outbox = (not card) or attempts >= 6 or (queued_at > 0 and (ts - queued_at) > 86_400.0)
        if expired_outbox:
            le.set_meta("pending_daily_lesson_card_id", "", work_dir=work_dir)
            le.set_meta("pending_daily_lesson_attempts", "0", work_dir=work_dir)
            le.set_meta("pending_daily_lesson_at", "", work_dir=work_dir)
            if card:
                le.mark_initial_quiz_consumed(pending_card_id, now=ts, work_dir=work_dir)
            log_background_event("learning", "daily_lesson_abandoned", ok=False, detail=f"card#{pending_card_id} attempts={attempts}", work_dir=work_dir)
            pending_card_id = 0
        else:
            lesson_payload = {
                "card_id": int(card["id"]),
                "domain": str(card.get("domain_name") or ""),
                "kind": str(card.get("domain_kind") or "track"),
                "title": str(card.get("title") or ""),
                "content": str(card.get("content") or ""),
            }
            sent = send_lesson_card_to_telegram(
                lesson_payload,
                chat_id,
                token=token,
                allowed_chat_ids=allowed_chat_ids,
                client=client,
                work_dir=work_dir,
            )
            if sent.get("ok"):
                le.set_meta("pending_daily_lesson_card_id", "", work_dir=work_dir)
                le.set_meta("pending_daily_lesson_attempts", "0", work_dir=work_dir)
                le.set_meta("pending_daily_lesson_at", "", work_dir=work_dir)
                le.set_meta("last_daily_lesson_date", today_key, work_dir=work_dir)
                delay_h = float(os.getenv("JARVIS_LEARN_QUIZ_DELAY_HOURS", str(le.DEFAULT_QUIZ_DELAY_HOURS)) or le.DEFAULT_QUIZ_DELAY_HOURS)
                le.defer_card_check(pending_card_id, delay_h * 3_600.0, now=ts, work_dir=work_dir)
                log_background_event("learning", "daily_lesson_sent", ok=True, detail=f"card#{pending_card_id} (outbox_retry)", work_dir=work_dir)
                return {"ok": True, "action": "daily_lesson_sent", "card_id": pending_card_id, "retried": True}
            le.set_meta("pending_daily_lesson_attempts", str(attempts + 1), work_dir=work_dir)
            log_background_event("learning", "daily_lesson_delivery_retry_failed", ok=False, detail=f"card#{pending_card_id} attempt={attempts + 1}", work_dir=work_dir)
            return {"ok": False, "action": "daily_lesson_delivery_failed", "card_id": pending_card_id}

    # 1. Single gentle delayed check for today's newly-taught article (daytime 09:00-22:00 only, NEVER nags).
    due_new = le.select_due_initial_check(now=ts, work_dir=work_dir)
    if due_new and int(due_new["id"]) != pending_card_id:
        card_id = int(due_new["id"])
        if local_dt.hour >= 22:
            # Too late tonight — skip straight to calm 2-day memory refresh instead of pinging at midnight.
            le.mark_initial_quiz_consumed(card_id, now=ts, work_dir=work_dir)
        elif in_daytime:
            quiz = le.create_quiz_for_card(card_id, chat_id=chat_id, generate=learn_generate_fn, now=ts, work_dir=work_dir)
            if quiz.get("ok"):
                sent = send_quiz_to_telegram(
                    quiz,
                    chat_id,
                    token=token,
                    allowed_chat_ids=allowed_chat_ids,
                    client=client,
                    now=ts,
                    work_dir=work_dir,
                )
                if sent.get("ok"):
                    # Hard Quiz-Once Invariant: transition to 'review' immediately on delivery.
                    le.mark_initial_quiz_consumed(card_id, now=ts, work_dir=work_dir)
                else:
                    # 1h backoff on transient delivery failure (never burn tokens every 5 minutes).
                    le.defer_card_check(card_id, 3_600.0, now=ts, work_dir=work_dir)
                log_background_event("learning", "scheduled_quiz_sent", ok=bool(sent.get("ok")), detail=f"card#{card_id}", work_dir=work_dir)
                return {"ok": bool(sent.get("ok")), "action": "scheduled_quiz_sent", "card_id": card_id}
            le.defer_card_check(card_id, 3_600.0, now=ts, work_dir=work_dir)
            return {"ok": False, "action": "scheduled_quiz_failed", "card_id": card_id}

    # 2. Morning/daytime daily mini-article (once per day within [morning_hour, 22:00)).
    morning_hour = int(os.getenv("JARVIS_LEARN_MORNING_HOUR", "10") or "10")
    if morning_hour <= local_dt.hour < 22 and le.get_meta("last_daily_lesson_date", work_dir=work_dir) != today_key:
        lesson = le.generate_new_lesson("", generate=learn_generate_fn, now=ts, work_dir=work_dir)
        if lesson.get("ok"):
            sent = send_lesson_card_to_telegram(lesson, chat_id, token=token, allowed_chat_ids=allowed_chat_ids, client=client, work_dir=work_dir)
            if sent.get("ok"):
                le.set_meta("pending_daily_lesson_card_id", "", work_dir=work_dir)
                le.set_meta("pending_daily_lesson_attempts", "0", work_dir=work_dir)
                le.set_meta("pending_daily_lesson_at", "", work_dir=work_dir)
                le.set_meta("last_daily_lesson_date", today_key, work_dir=work_dir)
                log_background_event("learning", "daily_lesson_sent", ok=True, detail=f"card#{lesson['card_id']}", work_dir=work_dir)
                return {"ok": True, "action": "daily_lesson_sent", "card_id": lesson["card_id"]}
            le.set_meta("pending_daily_lesson_card_id", str(lesson["card_id"]), work_dir=work_dir)
            le.set_meta("pending_daily_lesson_attempts", "1", work_dir=work_dir)
            le.set_meta("pending_daily_lesson_at", str(ts), work_dir=work_dir)
            log_background_event("learning", "daily_lesson_queued_for_retry", ok=False, detail=f"card#{lesson['card_id']}", work_dir=work_dir)
            return {"ok": False, "action": "daily_lesson_queued_for_retry", "card_id": lesson["card_id"]}

    # 3. Evening memory-refresh question from an OLDER article (once per day within [evening_hour, 22:00)).
    evening_hour = int(os.getenv("JARVIS_LEARN_EVENING_HOUR", "20") or "20")
    if evening_hour <= local_dt.hour < 22 and le.get_meta("last_evening_review_date", work_dir=work_dir) != today_key:
        due_older = le.select_due_cards(limit=1, now=ts, min_age_hours=12.0, include_taught=False, work_dir=work_dir)
        if due_older:
            card_id = int(due_older[0]["id"])
            quiz = le.create_quiz_for_card(card_id, chat_id=chat_id, generate=learn_generate_fn, now=ts, work_dir=work_dir)
            if quiz.get("ok"):
                sent = send_quiz_to_telegram(
                    quiz,
                    chat_id,
                    is_memory_refresh=True,
                    token=token,
                    allowed_chat_ids=allowed_chat_ids,
                    client=client,
                    now=ts,
                    work_dir=work_dir,
                )
                if sent.get("ok"):
                    le.set_meta("last_evening_review_date", today_key, work_dir=work_dir)
                    # Advance calmly by +2 days on send so even an ignored evening refresh never nags tomorrow.
                    le.defer_card_check(card_id, le.LEITNER_DAYS[0] * 86_400.0, now=ts, work_dir=work_dir)
                log_background_event("learning", "evening_review_sent", ok=bool(sent.get("ok")), detail=f"card#{card_id}", work_dir=work_dir)
                return {"ok": bool(sent.get("ok")), "action": "evening_review_sent", "card_id": card_id}

    return {"ok": True, "action": "idle"}


def _poll_loop(token: str, *, role: str = "combined") -> None:
    global _RUNNING, _LEARN_RUNNING
    if role == "learning":
        _LEARN_RUNNING = True
    else:
        _RUNNING = True
    offset = load_offset(role=role)
    backoff = 2.0
    last_learn_tick = 0.0
    allowed = set(get_telegram_allowed_chat_ids())
    version = _current_code_version()
    run_scheduler = role in {"learning", "combined"}
    log_background_event(
        "telegram",
        "service_started",
        ok=True,
        detail=f"Long polling active (role={role}, version={version}, allowed_chats={len(allowed)}, offset={offset})",
        data={"role": role, "version": version, "allowed_chat_count": len(allowed), "offset": offset},
    )
    print(f"[telegram] Bot polling started (role={role}, version={version}, allowed_chats={len(allowed)}).")
    try:
        with httpx.Client(timeout=float(_POLL_TIMEOUT_SECONDS + 10)) as client:
            while not _STOP_EVENT.is_set():
                # Reload allowed chat IDs so updating .env/settings is reflected if desired.
                allowed = set(get_telegram_allowed_chat_ids())
                now_mono = time.monotonic()
                if run_scheduler and allowed and (now_mono - last_learn_tick) >= 300.0:
                    last_learn_tick = now_mono
                    if _LEARN_TICK_LOCK.acquire(blocking=False):
                        def _run_tick_bg(tok: str = token, chats: set[str] = set(allowed)) -> None:
                            try:
                                run_learning_scheduler_tick(token=tok, allowed_chat_ids=chats)
                            except Exception as exc:
                                log_background_event("learning", "scheduler_error", ok=False, detail=f"{type(exc).__name__}: {exc}")
                            finally:
                                _LEARN_TICK_LOCK.release()
                        threading.Thread(target=_run_tick_bg, daemon=True, name="JarvisLearnTick").start()
                payload: dict[str, Any] = {
                    "timeout": _POLL_TIMEOUT_SECONDS,
                    "allowed_updates": ["message", "edited_message", "callback_query", "my_chat_member"],
                }
                if offset > 0:
                    payload["offset"] = offset + 1
                res = _api_call(token, "getUpdates", payload, timeout=float(_POLL_TIMEOUT_SECONDS + 8), client=client)
                if not res.get("ok"):
                    log_background_event("telegram", "poll_error", ok=False, detail=f"role={role} {res.get('error') or 'poll error'}")
                    _STOP_EVENT.wait(backoff)
                    backoff = min(60.0, backoff * 2.0)
                    continue
                backoff = 2.0
                updates = res.get("result") or []
                if not isinstance(updates, list):
                    continue
                for update in updates:
                    if _STOP_EVENT.is_set():
                        break
                    if not isinstance(update, dict):
                        continue
                    uid = int(update.get("update_id") or 0)
                    if uid > offset:
                        offset = uid
                        save_offset(offset, role=role)
                    try:
                        process_update(update, token=token, allowed_chat_ids=allowed, role=role, client=client)
                    except Exception as exc:
                        log_background_event(
                            "telegram",
                            "update_error",
                            ok=False,
                            detail=f"role={role} update_id={uid} {type(exc).__name__}: {exc}",
                        )
    finally:
        if role == "learning":
            _LEARN_RUNNING = False
        else:
            _RUNNING = False
        log_background_event("telegram", "service_stopped", ok=True, detail=f"Telegram polling stopped (role={role})")
        print(f"[telegram] Bot polling stopped (role={role}).")


def start_telegram_service() -> bool:
    """Start the Telegram Long-Polling background thread(s) for main JARVIS and optional Learning bot."""
    global _THREAD, _LEARN_THREAD
    main_token = get_telegram_bot_token()
    learn_token = get_telegram_learn_bot_token()
    has_separate_learn_bot = bool(learn_token) and (learn_token != main_token)

    if not main_token and not learn_token:
        log_background_event("telegram", "service_skipped", ok=True, detail="TELEGRAM_BOT_TOKEN not configured")
        print("[telegram] TELEGRAM_BOT_TOKEN is not configured in .env; skipping Telegram bot.")
        return False

    started_any = False
    with _STATE_LOCK:
        _STOP_EVENT.clear()
        if main_token:
            if _THREAD is None or not _THREAD.is_alive():
                main_role = "assistant" if has_separate_learn_bot else "combined"
                _THREAD = threading.Thread(
                    target=_poll_loop,
                    args=(main_token,),
                    kwargs={"role": main_role},
                    name="jarvis-telegram-bot",
                    daemon=True,
                )
                _THREAD.start()
            started_any = True
        if has_separate_learn_bot or (learn_token and not main_token):
            if _LEARN_THREAD is None or not _LEARN_THREAD.is_alive():
                _LEARN_THREAD = threading.Thread(
                    target=_poll_loop,
                    args=(learn_token,),
                    kwargs={"role": "learning"},
                    name="jarvis-telegram-learn-bot",
                    daemon=True,
                )
                _LEARN_THREAD.start()
            started_any = True
    return started_any


def stop_telegram_service() -> None:
    """Signal all Telegram background polling threads to stop gracefully."""
    global _THREAD, _LEARN_THREAD
    _STOP_EVENT.set()
    with _STATE_LOCK:
        threads = [t for t in (_THREAD, _LEARN_THREAD) if t is not None]
        _THREAD = None
        _LEARN_THREAD = None
    for thread in threads:
        if thread.is_alive():
            thread.join(timeout=3.0)


def get_telegram_status() -> dict[str, Any]:
    token = get_telegram_bot_token()
    learn_token = get_telegram_learn_bot_token()
    allowed = get_telegram_allowed_chat_ids()
    return {
        "ok": True,
        "configured": bool(token),
        "running": bool(_RUNNING and _THREAD is not None and _THREAD.is_alive()),
        "learning_bot_configured": bool(learn_token and learn_token != token),
        "learning_bot_running": bool(_LEARN_RUNNING and _LEARN_THREAD is not None and _LEARN_THREAD.is_alive()),
        "allowed_chat_count": len(allowed),
        "pairing_mode": bool(token or learn_token) and not bool(allowed),
    }
