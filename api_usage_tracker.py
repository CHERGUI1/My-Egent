"""Track API and model usage, request counts, rate-limit occurrences, and health status."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
WORK_DIR = Path(os.environ.get("JARVIS_WORK_DIR") or ROOT / "work").expanduser().resolve()
USAGE_FILE = WORK_DIR / "api_usage.json"
_LOCK = threading.Lock()


def _empty_usage_state() -> dict[str, Any]:
    return {
        "updated_at": time.time(),
        "providers": {
            "Gemini": {
                "total_requests": 0,
                "successful_requests": 0,
                "failed_requests": 0,
                "rate_limit_errors": 0,
                "last_used": 0,
                "last_error": "",
                "status": "healthy",
            },
            "OpenRouter": {
                "total_requests": 0,
                "successful_requests": 0,
                "failed_requests": 0,
                "rate_limit_errors": 0,
                "last_used": 0,
                "last_error": "",
                "status": "healthy",
            },
        },
        "models": {},
    }


def _load_usage_unlocked() -> dict[str, Any]:
    try:
        if USAGE_FILE.is_file():
            data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "providers" in data and "models" in data:
                return data
    except (OSError, ValueError, TypeError):
        pass
    return _empty_usage_state()


def record_api_call(
    provider: str,
    model: str,
    success: bool = True,
    is_rate_limit: bool = False,
    tokens: int = 0,
    error: str = "",
) -> None:
    """Record an API/model invocation with status, token count, and rate limit tracking."""
    provider_clean = (provider or "Gemini").strip()
    model_clean = (model or "unknown").strip()
    now = time.time()

    with _LOCK:
        data = _load_usage_unlocked()
        providers = data.setdefault("providers", {})
        models = data.setdefault("models", {})

        # Update provider stats
        prov = providers.setdefault(
            provider_clean,
            {
                "total_requests": 0,
                "successful_requests": 0,
                "failed_requests": 0,
                "rate_limit_errors": 0,
                "last_used": 0,
                "last_error": "",
                "status": "healthy",
            },
        )
        prov["total_requests"] += 1
        prov["last_used"] = now
        if success:
            prov["successful_requests"] += 1
            prov["status"] = "healthy"
        else:
            prov["failed_requests"] += 1
            if error:
                prov["last_error"] = str(error)[:200]
            if is_rate_limit:
                prov["rate_limit_errors"] += 1
                prov["status"] = "rate_limited"
            else:
                prov["status"] = "error" if prov["status"] != "rate_limited" else prov["status"]

        # Update model stats
        mod = models.setdefault(
            model_clean,
            {
                "provider": provider_clean,
                "total_requests": 0,
                "successful_requests": 0,
                "failed_requests": 0,
                "rate_limit_errors": 0,
                "estimated_tokens": 0,
                "last_used": 0,
                "last_error": "",
                "status": "healthy",
            },
        )
        mod["total_requests"] += 1
        mod["last_used"] = now
        if tokens > 0:
            mod["estimated_tokens"] += tokens

        if success:
            mod["successful_requests"] += 1
            mod["status"] = "healthy"
        else:
            mod["failed_requests"] += 1
            if error:
                mod["last_error"] = str(error)[:200]
            if is_rate_limit:
                mod["rate_limit_errors"] += 1
                mod["status"] = "rate_limited"
            else:
                mod["status"] = "error" if mod["status"] != "rate_limited" else mod["status"]

        data["updated_at"] = now

        try:
            USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = USAGE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, USAGE_FILE)
        except OSError:
            pass


def get_api_usage() -> dict[str, Any]:
    """Return the current API and model usage summary."""
    with _LOCK:
        return _load_usage_unlocked()


def reset_api_usage() -> None:
    """Clear usage history."""
    with _LOCK:
        data = _empty_usage_state()
        try:
            USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
            USAGE_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
