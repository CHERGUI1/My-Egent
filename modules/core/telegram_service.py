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

import json
import os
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
)
from modules.core.background_log import log_background_event, read_recent_background_events

_ROOT_DIR = Path(__file__).resolve().parent.parent.parent
_API_BASE = "https://api.telegram.org"
_MAX_MESSAGE_CHARS = 3_800
_MAX_VOICE_BYTES = 10 * 1024 * 1024  # 10 MB safety cap
_POLL_TIMEOUT_SECONDS = 25

_STATE_LOCK = threading.RLock()
_STOP_EVENT = threading.Event()
_THREAD: threading.Thread | None = None
_RUNNING = False


def _work_dir(work_dir: Path | None = None) -> Path:
    if work_dir is not None:
        return Path(work_dir).expanduser().resolve()
    env_dir = os.environ.get("JARVIS_WORK_DIR")
    return Path(env_dir).expanduser().resolve() if env_dir else (_ROOT_DIR / "work").resolve()


def _offset_file(work_dir: Path | None = None) -> Path:
    return _work_dir(work_dir) / "telegram_state.json"


def load_offset(work_dir: Path | None = None) -> int:
    path = _offset_file(work_dir)
    if not path.is_file():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return max(0, int(data.get("last_update_id", 0)))
    except Exception:
        return 0


def save_offset(last_update_id: int, work_dir: Path | None = None) -> None:
    path = _offset_file(work_dir)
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

    client = genai.Client(api_key=keys[0])
    prompt = (
        "Transcribe this voice message accurately in its original language "
        "(Arabic, Moroccan Darija, French, or English; keep mixed terms as spoken). "
        "Return ONLY the exact transcription text with no commentary or prefix."
    )
    last_error = "unknown error"
    for model in dict.fromkeys([MODEL_ROLE_FAST_TOOLS, "gemini-3.1-flash-lite", "gemini-2.5-flash"]):
        try:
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
    return {"ok": False, "error": f"Voice transcription failed ({last_error})"}


def send_telegram_message(
    text: str,
    chat_id: str | int | None = None,
    *,
    token: str | None = None,
    allowed_chat_ids: set[str] | None = None,
    client: httpx.Client | None = None,
    work_dir: Path | None = None,
    allow_pairing_reply: bool = False,
) -> dict[str, Any]:
    """Send a verified message to the owner's configured Telegram chat_id only."""
    bot_token = (token if token is not None else get_telegram_bot_token()).strip()
    if not bot_token:
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN is not configured."}
    allowed = allowed_chat_ids if allowed_chat_ids is not None else set(get_telegram_allowed_chat_ids())
    target = str(chat_id).strip() if chat_id is not None and str(chat_id).strip() else (next(iter(sorted(allowed)), "") if allowed else "")
    if not target:
        return {"ok": False, "error": "TELEGRAM_ALLOWED_CHAT_ID is not configured."}
    if not allow_pairing_reply and target not in allowed:
        log_background_event(
            "telegram",
            "outbound_chat_blocked",
            ok=False,
            detail=f"Refused outbound message to unapproved chat_id={target}",
            work_dir=work_dir,
        )
        return {"ok": False, "error": "Refused to send Telegram message to a chat_id outside TELEGRAM_ALLOWED_CHAT_ID."}

    chunks = chunk_telegram_text(text)
    if not chunks:
        return {"ok": False, "error": "Message text is empty."}

    message_ids: list[int] = []
    for chunk in chunks:
        res = _api_call(bot_token, "sendMessage", {"chat_id": target, "text": chunk}, timeout=15.0, client=client)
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


def _handle_slash_command(command: str, *, work_dir: Path | None = None) -> str | None:
    cmd = command.strip().split()[0].casefold()
    if cmd in {"/start", "/help"}:
        return (
            "مرحباً! أنا جارفيس على حاسوبك.\n"
            "• أرسل أي رسالة نصية أو صوتية وسأنفّذها على الحاسوب وأردّ عليك هنا.\n"
            "• الأوامر السريعة: /status (حالة الجهاز) — /logs (آخر أحداث الخلفية)."
        )
    if cmd == "/status":
        try:
            from tools import list_pending_confirmations
            pending_count = len(list_pending_confirmations())
        except Exception:
            pending_count = 0
        recent = read_recent_background_events(limit=50, work_dir=work_dir)
        version = _current_code_version()
        return (
            f"✅ جارفيس متصل من حاسوبك (نسخة الكود: {version}).\n"
            f"• طلبات موافقة معلّقة في اللوحة: {pending_count}\n"
            f"• آخر أحداث الخلفية المسجَّلة: {len(recent)}"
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
    return None


def process_update(
    update: dict[str, Any],
    *,
    token: str,
    allowed_chat_ids: set[str],
    run_task_fn: Callable[[str], dict[str, Any]] | None = None,
    transcribe_fn: Callable[[bytes, str], dict[str, Any]] | None = None,
    download_fn: Callable[[str, str], tuple[bytes | None, str, str]] | None = None,
    send_fn: Callable[..., dict[str, Any]] | None = None,
    client: httpx.Client | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Process one Telegram update deterministically. Easy to test offline."""
    update_id = int(update.get("update_id") or 0)
    message = update.get("message") or update.get("edited_message")
    if not isinstance(message, dict):
        return {"ok": True, "action": "ignored_non_message", "update_id": update_id}

    chat = message.get("chat") or {}
    chat_id = str(chat.get("id", "")).strip()
    if not chat_id:
        return {"ok": True, "action": "ignored_no_chat_id", "update_id": update_id}

    sender = send_fn or (
        lambda txt, cid, allow_pairing=False: send_telegram_message(
            txt,
            cid,
            token=token,
            allowed_chat_ids=allowed_chat_ids,
            client=client,
            work_dir=work_dir,
            allow_pairing_reply=allow_pairing,
        )
    )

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

    if text.startswith("/"):
        slash_reply = _handle_slash_command(text, work_dir=work_dir)
        if slash_reply is not None:
            sent = sender(slash_reply, chat_id)
            return {"ok": bool(sent.get("ok")), "action": "slash_command", "command": text.split()[0], "sent": sent}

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


def _poll_loop(token: str) -> None:
    global _RUNNING
    _RUNNING = True
    offset = load_offset()
    backoff = 2.0
    allowed = set(get_telegram_allowed_chat_ids())
    version = _current_code_version()
    log_background_event(
        "telegram",
        "service_started",
        ok=True,
        detail=f"Long polling active (version={version}, allowed_chats={len(allowed)}, offset={offset})",
        data={"version": version, "allowed_chat_count": len(allowed), "offset": offset},
    )
    print(f"[telegram] Bot polling started (version={version}, allowed_chats={len(allowed)}).")
    try:
        with httpx.Client(timeout=float(_POLL_TIMEOUT_SECONDS + 10)) as client:
            while not _STOP_EVENT.is_set():
                # Reload allowed chat IDs so updating .env/settings is reflected if desired.
                allowed = set(get_telegram_allowed_chat_ids())
                payload: dict[str, Any] = {
                    "timeout": _POLL_TIMEOUT_SECONDS,
                    "allowed_updates": ["message", "edited_message"],
                }
                if offset > 0:
                    payload["offset"] = offset + 1
                res = _api_call(token, "getUpdates", payload, timeout=float(_POLL_TIMEOUT_SECONDS + 8), client=client)
                if not res.get("ok"):
                    log_background_event("telegram", "poll_error", ok=False, detail=str(res.get("error") or "poll error"))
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
                        save_offset(offset)
                    try:
                        process_update(update, token=token, allowed_chat_ids=allowed, client=client)
                    except Exception as exc:
                        log_background_event(
                            "telegram",
                            "update_error",
                            ok=False,
                            detail=f"update_id={uid} {type(exc).__name__}: {exc}",
                        )
    finally:
        _RUNNING = False
        log_background_event("telegram", "service_stopped", ok=True, detail="Telegram polling stopped")
        print("[telegram] Bot polling stopped.")


def start_telegram_service() -> bool:
    """Start the Telegram Long-Polling background thread if TELEGRAM_BOT_TOKEN is configured."""
    global _THREAD
    token = get_telegram_bot_token()
    if not token or token == "your_telegram_bot_token_here":
        log_background_event("telegram", "service_skipped", ok=True, detail="TELEGRAM_BOT_TOKEN not configured")
        print("[telegram] TELEGRAM_BOT_TOKEN is not configured in .env; skipping Telegram bot.")
        return False
    with _STATE_LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return True
        _STOP_EVENT.clear()
        _THREAD = threading.Thread(target=_poll_loop, args=(token,), name="jarvis-telegram-bot", daemon=True)
        _THREAD.start()
        return True


def stop_telegram_service() -> None:
    """Signal the Telegram background thread to stop gracefully."""
    global _THREAD
    _STOP_EVENT.set()
    with _STATE_LOCK:
        thread = _THREAD
        _THREAD = None
    if thread is not None and thread.is_alive():
        thread.join(timeout=3.0)


def get_telegram_status() -> dict[str, Any]:
    token = get_telegram_bot_token()
    allowed = get_telegram_allowed_chat_ids()
    return {
        "ok": True,
        "configured": bool(token and token != "your_telegram_bot_token_here"),
        "running": bool(_RUNNING and _THREAD is not None and _THREAD.is_alive()),
        "allowed_chat_count": len(allowed),
        "pairing_mode": bool(token) and not bool(allowed),
    }
