"""Manual vs automatic Live VAD helpers for JARVIS_PTT_MANUAL."""
from __future__ import annotations

import os
from typing import Any

from google.genai import types


def is_manual_ptt_enabled() -> bool:
    return os.getenv("JARVIS_PTT_MANUAL", "0").strip() in {"1", "true", "yes"}


def build_realtime_input_config() -> types.RealtimeInputConfig | None:
    if not is_manual_ptt_enabled():
        return None
    return types.RealtimeInputConfig(
        automatic_activity_detection=types.AutomaticActivityDetection(disabled=True)
    )


def build_input_audio_transcription_config() -> types.AudioTranscriptionConfig:
    """Use automatic language detection; the installed Gemini SDK rejects language_codes."""
    return types.AudioTranscriptionConfig()


async def send_live_event(session: Any, text: str) -> None:
    await session.send_client_content(
        turns=[types.Content(role="user", parts=[types.Part.from_text(text=text)])],
        turn_complete=True,
    )


async def send_utterance_start(session: Any, audio: Any) -> None:
    if is_manual_ptt_enabled():
        if getattr(audio, "is_playing", False):
            audio.clear_playback()
        await session.send_realtime_input(activity_start=types.ActivityStart())


async def send_utterance_end(session: Any) -> None:
    if is_manual_ptt_enabled():
        await session.send_realtime_input(activity_end=types.ActivityEnd())
    else:
        await session.send_realtime_input(audio_stream_end=True)
