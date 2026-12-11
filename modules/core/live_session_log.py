"""Small, local record of Gemini Live connections, disconnects, and token usage."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SECRET_TOKEN_RE = re.compile(r"(AIza[0-9A-Za-z_-]{10,}|AQ\.[0-9A-Za-z._-]{10,}|sk-or-[0-9A-Za-z_-]{10,})")
_IDLE_DISCONNECT_MARKERS = (
    "client inactivity",
    "session closed due to client inactivity",
    "goaway",
)


def _sanitize_reason(text: str, max_len: int = 240) -> str:
    cleaned = _SECRET_TOKEN_RE.sub("[REDACTED]", " ".join(str(text or "").split()))
    return cleaned[:max_len]


def is_healthy_session_disconnect(
    exc: BaseException,
    session_duration_seconds: float,
    *,
    min_healthy_seconds: float = 30.0,
) -> bool:
    """Return True when a Live session closed after working normally (e.g. idle timeout).

    Healthy disconnects should reconnect cleanly to the same model rather than
    incrementing the failure counter and rotating to a worse fallback model.
    """
    lowered = str(exc or "").lower()
    if any(k in lowered for k in ("quota", "resource_exhausted", "429", "rate limit", "permission", "unauthenticated", "forbidden", "api key", "invalid_argument")):
        return False
    if any(marker in lowered for marker in _IDLE_DISCONNECT_MARKERS):
        return True
    return float(session_duration_seconds) >= float(min_healthy_seconds)


def _append_record(work_dir: Path, record: dict[str, Any]) -> None:
    path = work_dir / "live_voice_sessions.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[live-session-log] Could not append session record: {type(exc).__name__}")


def log_live_session_connected(
    work_dir: Path,
    model: str,
    config: Any,
    audio: Any,
    *,
    resume_handle_sent: bool = False,
    resume_succeeded: bool | None = None,
) -> None:
    """Append non-secret connection/model/audio settings for diagnosis."""
    transcription = getattr(config, "input_audio_transcription", None)
    speech = getattr(config, "speech_config", None)
    voice_config = getattr(speech, "voice_config", None)
    prebuilt_voice = getattr(voice_config, "prebuilt_voice_config", None)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": "connected",
        "model": model,
        "resume_handle_sent": bool(resume_handle_sent),
        "resume_succeeded": resume_succeeded,
        "response_modalities": list(getattr(config, "response_modalities", None) or []),
        "input_transcription_language_codes": list(getattr(transcription, "language_codes", None) or []),
        "voice": getattr(prebuilt_voice, "voice_name", None),
        "ptt_manual": bool(getattr(config, "realtime_input_config", None)),
        "input_sample_rate": getattr(audio, "INPUT_RATE", None),
        "output_sample_rate": getattr(audio, "OUTPUT_RATE", None),
        "channels": getattr(audio, "CHANNELS", None),
        "input_gain": getattr(audio, "_input_gain", None),
        "local_barge_in": getattr(audio, "_local_barge_in_enabled", None),
        "barge_in_threshold": getattr(audio, "_barge_in_threshold", None),
    }
    _append_record(work_dir, record)


def log_live_usage_metadata(
    work_dir: Path,
    model: str,
    usage_metadata: Any,
    *,
    resume_handle_sent: bool = False,
    resume_succeeded: bool | None = None,
) -> None:
    """Append Gemini Live token usage without logging request or transcript content."""
    if usage_metadata is None:
        return
    try:
        if hasattr(usage_metadata, "model_dump"):
            usage = usage_metadata.model_dump(mode="json", exclude_none=True)
        elif isinstance(usage_metadata, dict):
            usage = usage_metadata
        else:
            usage = {
                key: getattr(usage_metadata, key)
                for key in (
                    "prompt_token_count",
                    "cached_content_token_count",
                    "response_token_count",
                    "tool_use_prompt_token_count",
                    "thoughts_token_count",
                    "total_token_count",
                    "prompt_tokens_details",
                    "cache_tokens_details",
                    "response_tokens_details",
                    "tool_use_prompt_tokens_details",
                    "traffic_type",
                )
                if getattr(usage_metadata, key, None) is not None
            }
        if not isinstance(usage, dict):
            return
        allowed = {
            "prompt_token_count",
            "cached_content_token_count",
            "response_token_count",
            "tool_use_prompt_token_count",
            "thoughts_token_count",
            "total_token_count",
            "prompt_tokens_details",
            "cache_tokens_details",
            "response_tokens_details",
            "tool_use_prompt_tokens_details",
            "traffic_type",
        }
        usage = {key: value for key, value in usage.items() if key in allowed and value is not None}
    except Exception:
        return
    _append_record(work_dir, {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": "usage_metadata",
        "model": model,
        "resume_handle_sent": bool(resume_handle_sent),
        "resume_succeeded": resume_succeeded,
        "usage_metadata": usage,
    })


def log_live_session_disconnected(
    work_dir: Path,
    model: str,
    exc: BaseException,
    *,
    session_duration_seconds: float,
    healthy_disconnect: bool,
    switched_to_model: str | None = None,
    resume_handle_sent: bool = False,
    resume_succeeded: bool | None = None,
) -> None:
    """Append non-secret disconnect reason and any fallback switch to session log."""
    record: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": "disconnected",
        "model": model,
        "error_type": type(exc).__name__,
        "reason": _sanitize_reason(str(exc)),
        "duration_s": round(max(0.0, float(session_duration_seconds)), 2),
        "healthy_disconnect": bool(healthy_disconnect),
        "resume_handle_sent": bool(resume_handle_sent),
        "resume_succeeded": resume_succeeded,
    }
    if switched_to_model:
        record["switched_to_model"] = switched_to_model
    _append_record(work_dir, record)
