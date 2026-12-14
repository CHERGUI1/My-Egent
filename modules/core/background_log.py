"""Unified, secret-redacted JSONL logger for JARVIS background work and file/rule events.

Every background loop or guard writes one compact JSON line to `work/background_events.jsonl`
so the user can inspect what actually happened without guessing.
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_ROOT_DIR = Path(__file__).resolve().parent.parent.parent
_LOCK = threading.RLock()

_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_-]{16,}"),
    re.compile(r"gsk_[0-9A-Za-z_-]{16,}"),
    re.compile(r"sk-or-[0-9A-Za-z_-]{12,}"),
    re.compile(r"sk-[0-9A-Za-z_-]{16,}"),
    re.compile(r"\b\d{7,12}:[A-Za-z0-9_-]{25,}\b"),  # Telegram bot tokens
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"(?i)\b(api[_ -]?key|token|secret|password)\s*[:=]\s*[^\s,;}]+"),
)


def _work_dir(work_dir: Path | None = None) -> Path:
    if work_dir is not None:
        return Path(work_dir).expanduser().resolve()
    env_dir = os.environ.get("JARVIS_WORK_DIR")
    return Path(env_dir).expanduser().resolve() if env_dir else (_ROOT_DIR / "work").resolve()


def background_log_path(work_dir: Path | None = None) -> Path:
    return _work_dir(work_dir) / "background_events.jsonl"


def redact_text(value: Any, max_len: int = 500) -> str:
    text = " ".join(str(value or "").split())
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text[:max_len]


def _sanitize_value(value: Any, *, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value, max_len=400)
    if depth >= 3:
        return redact_text(value, max_len=200)
    if isinstance(value, dict):
        return {
            redact_text(k, max_len=80): _sanitize_value(v, depth=depth + 1)
            for k, v in list(value.items())[:25]
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, depth=depth + 1) for item in value[:20]]
    return redact_text(value, max_len=240)


def log_background_event(
    component: str,
    event: str,
    *,
    ok: bool = True,
    detail: str = "",
    data: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> None:
    """Append one structured, redacted background event line. Never raises."""
    record: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "component": redact_text(component or "unknown", max_len=60),
        "event": redact_text(event or "event", max_len=80),
        "ok": bool(ok),
    }
    clean_detail = redact_text(detail, max_len=400)
    if clean_detail:
        record["detail"] = clean_detail
    if data:
        record["data"] = _sanitize_value(data)

    path = background_log_path(work_dir)
    try:
        with _LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_recent_background_events(
    limit: int = 50,
    *,
    component: str = "",
    work_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Read the newest background events, optionally filtered by component."""
    path = background_log_path(work_dir)
    if not path.is_file():
        return []
    want = str(component or "").strip().casefold()
    cap = max(1, min(int(limit or 50), 500))
    rows: list[dict[str, Any]] = []
    try:
        with _LOCK:
            lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        if want and str(item.get("component", "")).casefold() != want:
            continue
        rows.append(item)
        if len(rows) >= cap:
            break
    rows.reverse()
    return rows
