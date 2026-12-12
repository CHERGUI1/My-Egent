"""Secure credential-backed API key pool management and health summaries."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from google import genai
from google.genai import types

import secret_store
from config import (
    MODEL_ROLE_FAST_TOOLS,
    OPENROUTER_TASK_MODELS,
    get_api_keys,
    get_groq_api_keys,
    get_openrouter_api_keys,
)

_EMPTY_POOL = "__EMPTY_POOL__"
_STATUS_PRIORITY = {
    "ready": 0,
    "cooldown_minute": 1,
    "exhausted_today": 2,
    "invalid_401": 3,
}
_POOL_LOCK = threading.RLock()
_ROOT_DIR = Path(__file__).resolve().parents[2]
_WORK_DIR = Path(os.environ.get("JARVIS_WORK_DIR") or _ROOT_DIR / "work").expanduser().resolve()
_GROQ_MODEL_CACHE = _WORK_DIR / "groq_models_cache.json"
_GROQ_MODEL_CACHE_TTL = 15 * 60
_GROQ_UNSUPPORTED_TASK_MODEL_MARKERS = ("audio", "whisper", "orpheus", "allam-2-7b", "guard", "tts", "embed", "transcribe")


def mask_key(raw: str) -> str:
    return f"{raw[:4]}••••{raw[-4:]}"


def key_id_for(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _provider_config(provider: str) -> tuple[str, str, tuple[str, ...], list[str]]:
    normalized = provider.strip().lower()
    if normalized == "gemini":
        return "GEMINI_API_KEYS", "Gemini", ("AIza", "AQ."), get_api_keys()
    if normalized == "openrouter":
        return "OPENROUTER_API_KEYS", "OpenRouter", ("sk-or-",), get_openrouter_api_keys()
    if normalized == "groq":
        return "GROQ_API_KEYS", "Groq", ("gsk_",), get_groq_api_keys()
    raise ValueError("Provider must be 'gemini', 'openrouter', or 'groq'.")


def _active_keys_for(provider: str) -> list[str]:
    getter = {
        "gemini": get_api_keys,
        "openrouter": get_openrouter_api_keys,
        "groq": get_groq_api_keys,
    }.get(provider)
    if getter is None:
        raise ValueError(f"Unknown API key provider: {provider}")
    return getter()


def _valid_key(raw: str, prefixes: tuple[str, ...]) -> bool:
    return len(raw) >= 16 and raw.startswith(prefixes) and not any(char.isspace() for char in raw)


def _get_quota_manager() -> Any:
    from modules.core.routing_manager import get_quota_manager

    return get_quota_manager()


def _refresh_runtime_pools(provider: str) -> None:
    if provider == "gemini":
        from modules.core.model_router import ModelRouter

        ModelRouter.get_instance()._reload_keys()


def _safe_key_entry(
    provider: str,
    raw: str,
    index: int,
    health_rows: list[dict[str, Any]],
    gemini_key_count: int,
) -> dict[str, Any]:
    matches = [
        row for row in health_rows
        if str(row.get("provider", "")).lower() == provider.lower()
        and int(row.get("key_index", -1)) == index
    ]
    models = [
        {
            "model": str(row.get("model", "")),
            "requests": int(row.get("requests", 0)),
            "errors": int(row.get("errors", 0)),
            "status": str(row.get("status", "ready")),
            "cooldown_remaining_s": int(row.get("cooldown_remaining_s", 0)),
        }
        for row in matches
    ]
    total_requests = sum(model["requests"] for model in models)
    total_errors = sum(model["errors"] for model in models)
    status = max(
        (model["status"] for model in models),
        key=lambda item: _STATUS_PRIORITY.get(item, 0),
        default="ready",
    )
    cooldowns = [model["cooldown_remaining_s"] for model in models]
    return {
        "key_id": key_id_for(raw),
        "index": index,
        "provider": provider,
        "masked": mask_key(raw),
        "role_hint": (
            ("Live Voice Primary + Fallback" if index == 0 else "Task Planner Priority")
            if provider == "Gemini" and gemini_key_count >= 2
            else "Live Voice + Tasks" if provider == "Gemini"
            else "High-Speed LPU Tasks & MCP" if provider == "Groq"
            else "Routine & Approved Emergency"
        ),
        "requests": total_requests,
        "errors": total_errors,
        "status": status,
        "cooldown_remaining_s": -1 if any(value < 0 for value in cooldowns) else max(cooldowns, default=0),
        "models": models,
    }


def list_key_pool_status() -> dict[str, Any]:
    health_rows = _get_quota_manager().get_quota_snapshot()
    gemini_keys = get_api_keys()
    openrouter_keys = get_openrouter_api_keys()
    groq_keys = get_groq_api_keys()
    return {
        "ok": True,
        "storage_available": bool(secret_store.is_writable()),
        "gemini": [
            _safe_key_entry("Gemini", key, index, health_rows, len(gemini_keys))
            for index, key in enumerate(gemini_keys)
        ],
        "openrouter": [
            _safe_key_entry("OpenRouter", key, index, health_rows, len(gemini_keys))
            for index, key in enumerate(openrouter_keys)
        ],
        "groq": [
            _safe_key_entry("Groq", key, index, health_rows, len(gemini_keys))
            for index, key in enumerate(groq_keys)
        ],
    }


def add_provider_key(provider: str, raw_key: str) -> dict[str, Any]:
    normalized = provider.strip().lower()
    try:
        secret_name, _, prefixes, _ = _provider_config(normalized)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    candidates = [part.strip() for part in re.split(r"[,;\n]+", raw_key) if part.strip()]
    if not candidates or any(not _valid_key(candidate, prefixes) for candidate in candidates):
        return {"ok": False, "error": "One or more API keys have an invalid format."}
    with _POOL_LOCK:
        active_keys = _active_keys_for(normalized)
        updated = list(dict.fromkeys([*active_keys, *candidates]))
        if not secret_store.set_secret(secret_name, ",".join(updated)):
            return {"ok": False, "error": "Secure credential storage is unavailable."}
        _refresh_runtime_pools(normalized)
    return {"ok": True, **list_key_pool_status()}


def remove_provider_key(provider: str, key_id: str) -> dict[str, Any]:
    normalized = provider.strip().lower()
    try:
        secret_name, _, _, _ = _provider_config(normalized)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    with _POOL_LOCK:
        active_keys = _active_keys_for(normalized)
        updated = [key for key in active_keys if key_id_for(key) != key_id]
        if len(updated) == len(active_keys):
            return {"ok": False, "error": "API key not found."}
        if not secret_store.set_secret(secret_name, ",".join(updated) if updated else _EMPTY_POOL):
            return {"ok": False, "error": "Secure credential storage is unavailable."}
        _refresh_runtime_pools(normalized)
    return {"ok": True, **list_key_pool_status()}


def _redact_error(raw_key: str, message: str) -> str:
    cleaned = message.replace(raw_key, "[REDACTED]")
    return re.sub(r"(?:AIza|AQ\.|sk-or-|gsk_)[A-Za-z0-9_-]+", "[REDACTED]", cleaned)[:240]


def _read_cached_groq_models() -> tuple[bool, list[str], str | None]:
    try:
        cached = json.loads(_GROQ_MODEL_CACHE.read_text(encoding="utf-8"))
        if time.time() - float(cached.get("fetched_at", 0)) < _GROQ_MODEL_CACHE_TTL:
            models = cached.get("models")
            if isinstance(models, list):
                error = cached.get("error")
                chat_models = [
                    str(model) for model in models
                    if isinstance(model, str)
                    and not any(marker in model.casefold() for marker in _GROQ_UNSUPPORTED_TASK_MODEL_MARKERS)
                ]
                if not chat_models and not error:
                    error = "no_chat_models"
                return True, chat_models, str(error) if error else None
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return False, [], None


def get_cached_groq_models() -> list[str]:
    return _read_cached_groq_models()[1]


def discover_groq_models(raw_key: str, *, force_refresh: bool = False) -> tuple[list[str], str | None]:
    """Discover models exposed to this Groq account and cache them for 15 minutes."""
    now = time.time()
    if not force_refresh:
        fresh, cached, cached_error = _read_cached_groq_models()
        if fresh:
            return cached, cached_error

    discovered: list[str] = []
    discovery_error: str | None = None
    try:
        response = httpx.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {raw_key}"},
            timeout=8.0,
        )
        response.raise_for_status()
        payload = response.json()
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        candidates = [
            str(row.get("id", "")).strip()
            for row in rows
            if isinstance(row, dict) and row.get("id")
        ]
        discovered = list(dict.fromkeys(
            model for model in candidates
            if not any(term in model.casefold() for term in _GROQ_UNSUPPORTED_TASK_MODEL_MARKERS)
        ))
    except httpx.HTTPStatusError as exc:
        discovery_error = f"http_{exc.response.status_code}"
    except httpx.TimeoutException:
        discovery_error = "timeout"
    except httpx.RequestError:
        discovery_error = "network_error"
    except (ValueError, TypeError, KeyError):
        discovery_error = "invalid_model_list"

    if not discovered and discovery_error is None:
        discovery_error = "no_chat_models"

    models = discovered
    try:
        _GROQ_MODEL_CACHE.parent.mkdir(parents=True, exist_ok=True)
        temporary = _GROQ_MODEL_CACHE.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"fetched_at": now, "models": models, "error": discovery_error}),
            encoding="utf-8",
        )
        temporary.replace(_GROQ_MODEL_CACHE)
    except OSError:
        pass
    return models, discovery_error


def test_provider_key(provider: str, key_id: str) -> dict[str, Any]:
    started = time.monotonic()
    try:
        _, provider_label, _, active_keys = _provider_config(provider)
    except ValueError as exc:
        return {"ok": False, "status": "invalid", "latency_ms": 0, "message": str(exc)}
    key_index = next((index for index, key in enumerate(active_keys) if key_id_for(key) == key_id), None)
    if key_index is None:
        return {"ok": False, "status": "not_found", "latency_ms": 0, "message": "API key not found."}

    raw_key = active_keys[key_index]
    quota_manager = _get_quota_manager()
    discovered_models: list[str] = []
    try:
        if provider_label == "Gemini":
            model = MODEL_ROLE_FAST_TOOLS
            client = genai.Client(
                api_key=raw_key,
                http_options=types.HttpOptions(timeout=10_000),
            )
            client.models.generate_content(
                model=model,
                contents="Reply OK",
                config=types.GenerateContentConfig(max_output_tokens=6),
            )
        elif provider_label == "Groq":
            discovered_models, discovery_error = discover_groq_models(raw_key, force_refresh=True)
            if discovery_error and not discovered_models:
                return {
                    "ok": False,
                    "status": "unavailable",
                    "latency_ms": round((time.monotonic() - started) * 1000),
                    "message": f"Groq key is valid, but model discovery failed: {discovery_error}.",
                    "discovered_models": [],
                }
            model = discovered_models[0]
            response = httpx.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {raw_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "Reply OK"}],
                    "max_tokens": 6,
                },
                timeout=10.0,
            )
            response.raise_for_status()
            quota_manager.record_success(provider_label, model, key_index)
            return {
                "ok": True,
                "status": "ready",
                "latency_ms": round((time.monotonic() - started) * 1000),
                "message": "Connection succeeded.",
                "discovered_models": discovered_models,
            }
        else:
            model = OPENROUTER_TASK_MODELS[0] if OPENROUTER_TASK_MODELS else "openai/gpt-4o-mini"
            response = httpx.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {raw_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "Reply OK"}],
                    "max_tokens": 6,
                },
                timeout=10.0,
            )
            if response.status_code < 200 or response.status_code >= 300:
                raise httpx.HTTPStatusError(
                    f"OpenRouter returned HTTP {response.status_code}: {response.text}",
                    request=getattr(response, "request", None),
                    response=response,
                )
        quota_manager.record_success(provider_label, model, key_index)
        return {
            "ok": True,
            "status": "ready",
            "latency_ms": round((time.monotonic() - started) * 1000),
            "message": "Connection succeeded.",
        }
    except Exception as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        if status_code is None:
            candidate_code = getattr(exc, "code", None)
            status_code = candidate_code if isinstance(candidate_code, int) else None
        error_text = _redact_error(raw_key, str(exc))
        kind = quota_manager.record_failure(
            provider_label,
            model,
            key_index,
            error_text,
            status_code=status_code,
        )
        return {
            "ok": False,
            "status": kind.value,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "message": f"Connection failed ({kind.value}).",
            **({"discovered_models": discovered_models} if provider_label == "Groq" else {}),
        }
