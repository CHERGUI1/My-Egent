"""Read-only IMAP Email Security & Priority Watcher for JARVIS.

Design invariants:
- 100% READ-ONLY (`IMAP4_SSL` with `select('INBOX', readonly=True)`): never marks
  emails read, never deletes, never moves, never sends email.
- Zero LLM tokens on idle: uses deterministic keyword/sender heuristics to flag
  critical account security alerts (e.g. Microsoft/Google/GitHub/Steam unusual
  sign-in, password reset, unknown device) and high-priority academic/sourcing mail.
- Immediate dual alert: sends urgent alerts to your main JARVIS Telegram bot AND
  queues a spoken notification for PC voice — while redacting OTP/verification codes
  and never logging passwords or message bodies.
- SQLite deduplication (`work/jarvis-email-watcher.sqlite3`) ensures each email UID
  triggers at most one alert.
"""
from __future__ import annotations

import email
import email.header
import email.utils
import imaplib
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from config import get_email_watcher_config
from modules.core.background_log import log_background_event

_ROOT_DIR = Path(__file__).resolve().parent.parent.parent
_STATE_LOCK = threading.RLock()
_STOP_EVENT = threading.Event()
_THREAD: threading.Thread | None = None
_RUNNING = False
_LAST_CHECK_AT = 0.0
_LAST_ERROR = ""
_ALERTS_SENT = 0

_IMAP_HOSTS_BY_DOMAIN: dict[str, str] = {
    "gmail.com": "imap.gmail.com",
    "googlemail.com": "imap.gmail.com",
    "outlook.com": "outlook.office365.com",
    "hotmail.com": "outlook.office365.com",
    "live.com": "outlook.office365.com",
    "msn.com": "outlook.office365.com",
    "yahoo.com": "imap.mail.yahoo.com",
    "yahoo.fr": "imap.mail.yahoo.com",
    "icloud.com": "imap.mail.me.com",
    "me.com": "imap.mail.me.com",
}

_SECURITY_SUBJECT_TERMS: tuple[str, ...] = (
    # English
    "unusual sign-in", "unusual signin", "suspicious login", "suspicious sign-in",
    "security alert", "critical security alert", "unauthorized access",
    "new sign-in", "new login", "password changed", "password was changed",
    "password reset", "account compromised", "someone signed in",
    "unknown device", "new device signed in", "unrecognized login",
    "account security", "security info was replaced", "security info was changed",
    "two-step verification", "2fa disabled", "recovery email changed",
    "login attempt", "sign-in attempt", "verify your identity",
    "account recovery", "microsoft account unusual", "microsoft account security",
    # French
    "connexion inhabituelle", "alerte de sécurité", "alerte de securite",
    "activité suspecte", "activite suspecte", "mot de passe modifié",
    "mot de passe modifie", "nouvelle connexion", "tentative de connexion",
    "appareil inconnu", "informations de sécurité", "compte compromis",
    # Arabic
    "تسجيل دخول غير معتاد", "تنبيه أمان", "تنبيه أمني", "نشاط مشبوه",
    "تغيير كلمة المرور", "تم تغيير كلمة المرور", "جهاز غير معروف",
    "محاولة تسجيل دخول", "اختراق", "أمان الحساب", "تسجيل دخول جديد",
)

_SECURITY_SENDER_MARKERS: tuple[str, ...] = (
    "accountprotection.microsoft.com",
    "account-security-noreply@accountprotection.microsoft.com",
    "no-reply@accounts.google.com",
    "noreply@github.com",
    "noreply@steampowered.com",
    "noreply@discord.com",
    "mail.accounts.riotgames.com",
    "security@mail.instagram.com",
    "security@",
    "account-security",
    "accountsecurity",
)

_SECURITY_SECONDARY_SIGNALS: tuple[str, ...] = (
    "sign-in", "signin", "login", "log in", "password", "security", "alert",
    "verify", "device", "location", "connexion", "sécurité", "securite",
    "mot de passe", "تسجيل دخول", "أمان", "كلمة المرور", "جهاز",
)

_HIGH_PRIORITY_TERMS: tuple[str, ...] = (
    "examen", "exam", "rattrapage", "contrôle", "controle", "emploi du temps",
    "fst", "université", "universite", "امتحان", "مباراة", "منحة", "مقابلة",
    "interview", "entretien", "stage", "offre d'emploi", "job offer",
    "deadline", "due date", "date limite", "آخر أجل", "اخر اجل", "موعد نهائي",
    "alibaba", "invoice", "facture", "customs", "douane", "dhl", "fedex",
    "tracking", "shipment", "payment received", "virement", "banque",
    "جمارك", "شحنة", "فاتورة",
)

_OTP_CODE_RE = re.compile(r"\b\d{5,8}\b")


def _work_dir(work_dir: Path | None = None) -> Path:
    if work_dir is not None:
        return Path(work_dir).expanduser().resolve()
    env_dir = os.environ.get("JARVIS_WORK_DIR")
    return Path(env_dir).expanduser().resolve() if env_dir else (_ROOT_DIR / "work").resolve()


def _db_path(work_dir: Path | None = None) -> Path:
    return _work_dir(work_dir) / "jarvis-email-watcher.sqlite3"


def _connect(work_dir: Path | None = None) -> sqlite3.Connection:
    path = _db_path(work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS seen_emails (
            account TEXT NOT NULL,
            uid TEXT NOT NULL,
            sender TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            priority TEXT NOT NULL DEFAULT 'normal',
            alerted INTEGER NOT NULL DEFAULT 0,
            seen_at REAL NOT NULL,
            PRIMARY KEY (account, uid)
        );
        CREATE TABLE IF NOT EXISTS watcher_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    return conn


def infer_imap_host(email_address: str, configured_host: str = "") -> str:
    host = str(configured_host or "").strip()
    if host:
        return host
    addr = str(email_address or "").strip().lower()
    if "@" not in addr:
        return ""
    domain = addr.split("@", 1)[1].strip()
    return _IMAP_HOSTS_BY_DOMAIN.get(domain, "")


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts: list[str] = []
    for raw_part, charset in email.header.decode_header(str(value)):
        if isinstance(raw_part, bytes):
            try:
                parts.append(raw_part.decode(charset or "utf-8", errors="replace"))
            except LookupError:
                parts.append(raw_part.decode("utf-8", errors="replace"))
        else:
            parts.append(str(raw_part))
    return " ".join("".join(parts).split())


def redact_codes_in_subject(text: str) -> str:
    """Avoid echoing 5–8 digit verification/OTP codes into alerts or logs."""
    return _OTP_CODE_RE.sub("[CODE]", str(text or ""))


def classify_email_priority(sender: str, subject: str, *, list_unsubscribe: str = "") -> dict[str, Any]:
    """Deterministic zero-token priority & security classifier."""
    sender_low = str(sender or "").casefold()
    subject_low = str(subject or "").casefold()
    combined = f"{sender_low} {subject_low}"

    for term in _SECURITY_SUBJECT_TERMS:
        if term in subject_low:
            return {"priority": "critical_security", "reason": f"security_keyword:{term}"}

    is_security_sender = any(marker in sender_low for marker in _SECURITY_SENDER_MARKERS)
    if is_security_sender and any(sig in combined for sig in _SECURITY_SECONDARY_SIGNALS):
        return {"priority": "critical_security", "reason": "trusted_security_sender"}

    # Newsletters / promotional emails with List-Unsubscribe are downgraded unless security-critical
    if str(list_unsubscribe or "").strip():
        return {"priority": "normal", "reason": "newsletter_or_bulk"}

    for term in _HIGH_PRIORITY_TERMS:
        if term in subject_low:
            return {"priority": "high_priority", "reason": f"priority_keyword:{term}"}

    return {"priority": "normal", "reason": "standard"}


def fetch_recent_emails(
    *,
    limit: int = 12,
    unread_only: bool = True,
    email_address: str | None = None,
    app_password: str | None = None,
    imap_host: str | None = None,
    imap_port: int | None = None,
) -> dict[str, Any]:
    """Connect read-only over IMAP4_SSL and return recent message headers (never marks read)."""
    cfg = get_email_watcher_config()
    addr = str(email_address if email_address is not None else cfg["address"]).strip()
    pwd = str(app_password if app_password is not None else cfg["app_password"]).strip()
    host = infer_imap_host(addr, imap_host if imap_host is not None else cfg["imap_host"])
    port = int(imap_port if imap_port is not None else cfg["imap_port"])

    if not addr or not pwd:
        return {
            "ok": False,
            "configured": False,
            "error": "Email watcher is not configured yet. Set JARVIS_EMAIL_ADDRESS and JARVIS_EMAIL_APP_PASSWORD in .env.",
        }
    if not host:
        return {
            "ok": False,
            "configured": False,
            "error": "Could not infer IMAP host from email domain. Set JARVIS_EMAIL_IMAP_HOST in .env.",
        }

    cap = max(1, min(int(limit), 30))
    imap_conn: imaplib.IMAP4_SSL | None = None
    try:
        imap_conn = imaplib.IMAP4_SSL(host, port, timeout=15)
        imap_conn.login(addr, pwd)
        # Strictly read-only: guarantees UNSEEN flags are never modified.
        typ, _ = imap_conn.select("INBOX", readonly=True)
        if typ != "OK":
            return {"ok": False, "configured": True, "error": "Could not open INBOX in read-only mode."}

        criteria = "UNSEEN" if unread_only else "ALL"
        typ, search_data = imap_conn.uid("SEARCH", None, criteria)
        if typ != "OK":
            return {"ok": False, "configured": True, "error": "IMAP UID search failed."}

        raw_uids = search_data[0].split() if search_data and search_data[0] else []
        recent_uids = raw_uids[-cap:]
        messages: list[dict[str, Any]] = []
        for raw_uid in reversed(recent_uids):
            uid_str = raw_uid.decode("ascii", errors="ignore")
            ftyp, msg_data = imap_conn.uid(
                "FETCH",
                raw_uid,
                "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE LIST-UNSUBSCRIBE)])",
            )
            if ftyp != "OK" or not msg_data:
                continue
            header_bytes = b""
            for part in msg_data:
                if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                    header_bytes = bytes(part[1])
                    break
            if not header_bytes:
                continue
            parsed = email.message_from_bytes(header_bytes)
            sender = _decode_mime_header(parsed.get("From"))
            subject = _decode_mime_header(parsed.get("Subject")) or "(بدون عنوان)"
            date_raw = _decode_mime_header(parsed.get("Date"))
            unsub = _decode_mime_header(parsed.get("List-Unsubscribe"))
            cls = classify_email_priority(sender, subject, list_unsubscribe=unsub)
            received_ts: float | None = None
            if date_raw:
                try:
                    dt_obj = email.utils.parsedate_to_datetime(date_raw)
                    if dt_obj is not None:
                        received_ts = dt_obj.timestamp()
                except Exception:
                    received_ts = None
            messages.append({
                "uid": uid_str,
                "from": sender[:180],
                "subject": redact_codes_in_subject(subject)[:220],
                "date": date_raw[:80],
                "received_ts": received_ts,
                "priority": cls["priority"],
                "reason": cls["reason"],
            })

        return {
            "ok": True,
            "configured": True,
            "account": addr,
            "host": host,
            "unread_only": unread_only,
            "count": len(messages),
            "emails": messages,
        }
    except imaplib.IMAP4.error as exc:
        return {"ok": False, "configured": True, "error": f"IMAP authentication or protocol error: {str(exc)[:180]}"}
    except Exception as exc:
        return {"ok": False, "configured": True, "error": f"IMAP connection failed: {type(exc).__name__}"}
    finally:
        if imap_conn is not None:
            try:
                imap_conn.logout()
            except Exception:
                pass


def _format_alert_message(item: dict[str, Any]) -> str:
    is_sec = item.get("priority") == "critical_security"
    header = "🔴 تنبيه أمان عاجل في بريدك الإلكتروني!" if is_sec else "🟠 إيميل مهم وصل الآن:"
    footer = "\n⚠️ راجع الحساب فوراً وغيّر كلمة المرور / أخرج الجلسات الغريبة إن لم تكن أنت." if is_sec else ""
    date_line = f"\n🕒 الوقت: {item['date']}" if item.get("date") else ""
    return (
        f"{header}\n"
        f"• المرسل: {item.get('from', 'غير معروف')}\n"
        f"• العنوان: {item.get('subject', '(بدون عنوان)')}"
        f"{date_line}"
        f"{footer}"
    )


def run_email_watcher_tick(
    *,
    fetch_fn: Callable[..., dict[str, Any]] | None = None,
    send_telegram_fn: Callable[[str], dict[str, Any]] | None = None,
    enqueue_voice_fn: Callable[[str], Any] | None = None,
    now: float | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Run one read-only inbox check, deduplicate by UID, and push immediate alerts for urgent mail."""
    global _LAST_CHECK_AT, _LAST_ERROR, _ALERTS_SENT
    ts = time.time() if now is None else float(now)
    cfg = get_email_watcher_config()
    if fetch_fn is None and (not cfg["address"] or not cfg["app_password"]):
        return {"ok": True, "action": "not_configured"}

    fetcher = fetch_fn or (lambda: fetch_recent_emails(limit=15, unread_only=True))
    fetched = fetcher()
    _LAST_CHECK_AT = ts
    if not fetched.get("ok"):
        _LAST_ERROR = str(fetched.get("error") or "unknown error")
        log_background_event(
            "email_watcher",
            "poll_failed",
            ok=False,
            detail=_LAST_ERROR[:200],
            work_dir=work_dir,
        )
        return {"ok": False, "action": "poll_failed", "error": _LAST_ERROR}

    _LAST_ERROR = ""
    account = str(fetched.get("account") or cfg["address"] or "default").strip().lower()
    emails = list(fetched.get("emails") or [])

    alerts_to_send: list[dict[str, Any]] = []
    new_count = 0
    with _STATE_LOCK, _connect(work_dir) as conn:
        seeded_row = conn.execute(
            "SELECT value FROM watcher_meta WHERE key=?",
            (f"seeded:{account}",),
        ).fetchone()
        first_run = seeded_row is None

        for item in emails:
            uid = str(item.get("uid") or "").strip()
            if not uid:
                continue
            exists = conn.execute(
                "SELECT 1 FROM seen_emails WHERE account=? AND uid=?",
                (account, uid),
            ).fetchone()
            if exists:
                continue
            new_count += 1
            priority = str(item.get("priority") or "normal")
            should_alert = False
            if priority == "critical_security":
                # Even on first connect, alert on critical security mail from the last 12 hours!
                rec_ts = item.get("received_ts")
                if not first_run or rec_ts is None or (ts - float(rec_ts)) <= 12 * 3_600:
                    should_alert = True
            elif priority == "high_priority" and not first_run:
                should_alert = True

            conn.execute(
                """
                INSERT OR IGNORE INTO seen_emails(account, uid, sender, subject, priority, alerted, seen_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account,
                    uid,
                    str(item.get("from") or "")[:180],
                    str(item.get("subject") or "")[:220],
                    priority,
                    1 if should_alert else 0,
                    ts,
                ),
            )
            if should_alert:
                alerts_to_send.append(item)

        if first_run:
            conn.execute(
                "INSERT OR REPLACE INTO watcher_meta(key, value) VALUES(?, ?)",
                (f"seeded:{account}", str(int(ts))),
            )

    delivered = 0
    for item in alerts_to_send:
        is_critical = item.get("priority") == "critical_security"
        msg = _format_alert_message(item)
        tg_ok = False
        voice_ok = False
        try:
            if send_telegram_fn is not None:
                res = send_telegram_fn(msg)
                tg_ok = bool(res.get("ok")) if isinstance(res, dict) else bool(res)
            else:
                from modules.core.telegram_service import send_telegram_message
                res = send_telegram_message(msg, work_dir=work_dir)
                tg_ok = bool(res.get("ok"))
        except Exception:
            tg_ok = False

        # Only CRITICAL security threats interrupt on PC voice + desktop toast;
        # medium/high priority mail (deadlines, invoices, exams) goes quietly to Telegram only.
        if is_critical:
            spoken = (
                f"تنبيه أمان عاجل في بريدك الإلكتروني من {str(item.get('from') or 'جهة غير معروفة')[:60]}: "
                f"{str(item.get('subject') or '')[:140]}. راجع حسابك فوراً!"
            )
            try:
                if enqueue_voice_fn is not None:
                    enqueue_voice_fn(spoken)
                else:
                    import proactive_engine
                    proactive_engine.enqueue_suggestion(spoken)
                voice_ok = True
            except Exception:
                voice_ok = False
            try:
                from notifier import notify
                notify("🔴 تنبيه أمان عاجل — JARVIS", f"{str(item.get('from') or '')[:50]}: {str(item.get('subject') or '')[:120]}")
            except Exception:
                pass

        delivered += 1
        _ALERTS_SENT += 1
        log_background_event(
            "email_watcher",
            "urgent_email_alert",
            ok=True,
            detail=f"priority={item.get('priority')} telegram={tg_ok} voice={voice_ok} from={str(item.get('from', ''))[:60]}",
            data={
                "priority": item.get("priority"),
                "reason": item.get("reason"),
                "telegram_delivered": tg_ok,
                "voice_alerted": voice_ok,
            },
            work_dir=work_dir,
        )

    return {
        "ok": True,
        "action": "alerted" if delivered else ("seeded" if first_run else "checked"),
        "checked": len(emails),
        "new": new_count,
        "alerts_sent": delivered,
        "alerts": alerts_to_send,
    }


def _poll_loop() -> None:
    global _RUNNING
    _RUNNING = True
    cfg = get_email_watcher_config()
    interval = max(30, int(cfg["poll_seconds"]))
    log_background_event(
        "email_watcher",
        "service_started",
        ok=True,
        detail=f"Read-only IMAP watcher active (host={infer_imap_host(cfg['address'], cfg['imap_host'])}, interval={interval}s)",
    )
    print(f"[email_watcher] Read-only IMAP security watcher started (every {interval}s).")
    try:
        while not _STOP_EVENT.is_set():
            try:
                run_email_watcher_tick()
            except Exception as exc:
                log_background_event("email_watcher", "tick_error", ok=False, detail=f"{type(exc).__name__}: {str(exc)[:180]}")
            _STOP_EVENT.wait(interval)
    finally:
        _RUNNING = False
        log_background_event("email_watcher", "service_stopped", ok=True, detail="Email watcher stopped")


def start_email_watcher() -> bool:
    """Start the background read-only email watcher thread if configured in .env."""
    global _THREAD
    cfg = get_email_watcher_config()
    if not cfg["address"] or not cfg["app_password"] or int(cfg["poll_seconds"]) <= 0:
        log_background_event("email_watcher", "service_skipped", ok=True, detail="JARVIS_EMAIL_ADDRESS / APP_PASSWORD not configured")
        return False
    with _STATE_LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return True
        _STOP_EVENT.clear()
        _THREAD = threading.Thread(target=_poll_loop, name="jarvis-email-watcher", daemon=True)
        _THREAD.start()
        return True


def stop_email_watcher() -> None:
    global _THREAD
    _STOP_EVENT.set()
    with _STATE_LOCK:
        thread = _THREAD
        _THREAD = None
    if thread is not None and thread.is_alive():
        thread.join(timeout=3.0)


def get_email_watcher_status() -> dict[str, Any]:
    cfg = get_email_watcher_config()
    addr = cfg["address"]
    host = infer_imap_host(addr, cfg["imap_host"])
    masked = ""
    if "@" in addr:
        user, dom = addr.split("@", 1)
        masked = f"{user[:2]}***@{dom}"
    return {
        "ok": True,
        "configured": bool(addr and cfg["app_password"] and host),
        "running": bool(_RUNNING and _THREAD is not None and _THREAD.is_alive()),
        "account_masked": masked,
        "imap_host": host,
        "poll_seconds": int(cfg["poll_seconds"]),
        "alerts_sent": _ALERTS_SENT,
        "last_check_at": _LAST_CHECK_AT,
        "last_error": _LAST_ERROR,
        "mode": "read_only_imap",
    }
