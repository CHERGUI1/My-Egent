"""Small, local record of successful Gemini Live voice sessions."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def log_live_session_connected(work_dir: Path, model: str, config: Any, audio: Any) -> None:
    """Append non-secret connection/model/audio settings for diagnosis."""
    transcription = getattr(config, "input_audio_transcription", None)
    speech = getattr(config, "speech_config", None)
    voice_config = getattr(speech, "voice_config", None)
    prebuilt_voice = getattr(voice_config, "prebuilt_voice_config", None)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": "connected",
        "model": model,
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
    path = work_dir / "live_voice_sessions.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[live-session-log] Could not append session record: {type(exc).__name__}")
