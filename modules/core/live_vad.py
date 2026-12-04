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


def build_input_audio_transcription_config(model: str) -> types.AudioTranscriptionConfig:
    """Hint the primary Live model toward the user's Arabic/French/English mix."""
    if model == "gemini-3.8-live":
        return types.AudioTranscriptionConfig(language_codes=["ar-MA", "fr-FR", "en-US"])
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
