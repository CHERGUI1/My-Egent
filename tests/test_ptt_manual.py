"""Tests for JARVIS_PTT_MANUAL manual activity detection and interruption."""
from __future__ import annotations

import asyncio

from google.genai import types

from modules.core import live_vad


class _FakeSession:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def send_realtime_input(self, **kwargs) -> None:
        self.calls.append(kwargs)


class _FakeAudio:
    def __init__(self, *, is_playing: bool = False) -> None:
        self.is_playing = is_playing
        self.cleared = False

    def clear_playback(self) -> None:
        self.cleared = True
        self.is_playing = False


def test_ptt_manual_disabled_by_default(monkeypatch):
    monkeypatch.delenv("JARVIS_PTT_MANUAL", raising=False)
    assert live_vad.is_manual_ptt_enabled() is False
    assert live_vad.build_realtime_input_config() is None

    session = _FakeSession()
    audio = _FakeAudio(is_playing=True)
    asyncio.run(live_vad.send_utterance_start(session, audio))
    asyncio.run(live_vad.send_utterance_end(session))

    assert audio.cleared is False
    assert session.calls == [{"audio_stream_end": True}]


def test_ptt_manual_enabled_disables_auto_vad_and_sends_activity_signals(monkeypatch):
    monkeypatch.setenv("JARVIS_PTT_MANUAL", "1")
    assert live_vad.is_manual_ptt_enabled() is True

    cfg = live_vad.build_realtime_input_config()
    assert isinstance(cfg, types.RealtimeInputConfig)
    assert cfg.automatic_activity_detection is not None
    assert cfg.automatic_activity_detection.disabled is True

    session = _FakeSession()
    audio = _FakeAudio(is_playing=False)
    asyncio.run(live_vad.send_utterance_start(session, audio))
    asyncio.run(live_vad.send_utterance_end(session))

    assert len(session.calls) == 2
    assert isinstance(session.calls[0].get("activity_start"), types.ActivityStart)
    assert isinstance(session.calls[1].get("activity_end"), types.ActivityEnd)
    assert "audio_stream_end" not in session.calls[1]


def test_ptt_manual_interrupts_playback_on_barge_in(monkeypatch):
    monkeypatch.setenv("JARVIS_PTT_MANUAL", "1")
    session = _FakeSession()
    audio = _FakeAudio(is_playing=True)

    asyncio.run(live_vad.send_utterance_start(session, audio))
    assert audio.cleared is True
    assert audio.is_playing is False
    assert isinstance(session.calls[0].get("activity_start"), types.ActivityStart)


def test_primary_live_transcription_gets_arabic_french_english_hints():
    cfg = live_vad.build_input_audio_transcription_config("gemini-3.8-live")
    assert cfg.language_codes == ["ar-MA", "fr-FR", "en-US"]


def test_live_fallback_transcription_keeps_model_default():
    cfg = live_vad.build_input_audio_transcription_config("gemini-3.1-flash-live-preview")
    assert cfg.language_codes is None


def test_system_event_is_injected_as_a_complete_live_turn_on_primary_model():
    class _LiveEventSession:
        def __init__(self):
            self.turns = []

        async def send_client_content(self, **kwargs):
            self.turns.append(kwargs)

    session = _LiveEventSession()
    announcement = "System Event: An approved task finished."
    config = live_vad.build_input_audio_transcription_config("gemini-3.8-live")

    asyncio.run(live_vad.send_live_event(session, announcement))

    assert config.language_codes == ["ar-MA", "fr-FR", "en-US"]
    assert session.turns[0]["turn_complete"] is True
    content = session.turns[0]["turns"][0]
    assert content.role == "user"
    assert content.parts[0].text == announcement
