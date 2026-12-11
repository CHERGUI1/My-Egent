from __future__ import annotations

import json
from types import SimpleNamespace

import config as app_config
from modules.core.live_session_log import (
    is_healthy_session_disconnect,
    log_live_session_connected,
    log_live_session_disconnected,
    log_live_usage_metadata,
)


def test_live_session_log_records_connected_model_and_settings(tmp_path):
    config = SimpleNamespace(
        input_audio_transcription=SimpleNamespace(language_codes=["ar-MA", "fr-FR", "en-US"]),
        speech_config=SimpleNamespace(
            voice_config=SimpleNamespace(prebuilt_voice_config=SimpleNamespace(voice_name="Charon"))
        ),
        response_modalities=["AUDIO"],
        realtime_input_config=None,
    )
    audio = SimpleNamespace(
        INPUT_RATE=16_000,
        OUTPUT_RATE=24_000,
        CHANNELS=1,
        _input_gain=1.5,
        _local_barge_in_enabled=False,
        _barge_in_threshold=4500,
    )

    log_live_session_connected(tmp_path, "gemini-3.8-live", config, audio)

    log_path = tmp_path / "live_voice_sessions.jsonl"
    record = json.loads(log_path.read_text(encoding="utf-8"))
    assert record["event"] == "connected"
    assert record["model"] == "gemini-3.8-live"
    assert record["input_transcription_language_codes"] == ["ar-MA", "fr-FR", "en-US"]
    assert record["voice"] == "Charon"
    assert record["resume_handle_sent"] is False
    assert record["resume_succeeded"] is None
    assert record["input_sample_rate"] == 16_000
    assert "api_key" not in record
    assert record["timestamp"].endswith("+00:00")


def test_gemini_38_live_is_last_in_default_voice_fallbacks():
    fallbacks = app_config.MODEL_ROLE_LIVE_VOICE_FALLBACKS
    assert "gemini-3.8-live" in fallbacks
    assert fallbacks[-1] == "gemini-3.8-live"
    assert fallbacks[0] == "gemini-2.5-flash-native-audio-preview-12-2025"


def test_client_inactivity_and_long_sessions_are_healthy_disconnects():
    idle_exc = RuntimeError("received 1008 (policy violation) None. Session closed due to client inactivity.")
    assert is_healthy_session_disconnect(idle_exc, session_duration_seconds=2.0) is True
    assert is_healthy_session_disconnect(ConnectionError("Gemini Live session ended."), session_duration_seconds=120.0) is True

    fast_err = RuntimeError("1011 internal error during handshake")
    assert is_healthy_session_disconnect(fast_err, session_duration_seconds=1.5) is False

    quota_err = RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")
    assert is_healthy_session_disconnect(quota_err, session_duration_seconds=90.0) is False


def test_disconnect_log_records_reason_switch_and_redacts_secrets(tmp_path):
    exc = RuntimeError("1008 failed with key AQ.Ab8RN6Jn0uMnqIDX9QIFw0WR9bkhw7rAlKlJAoLRAmS4s0KmGw")
    log_live_session_disconnected(
        tmp_path,
        "gemini-3.1-flash-live-preview",
        exc,
        session_duration_seconds=3.456,
        healthy_disconnect=False,
        switched_to_model="gemini-2.5-flash-native-audio-preview-12-2025",
        resume_handle_sent=True,
        resume_succeeded=False,
    )

    record = json.loads((tmp_path / "live_voice_sessions.jsonl").read_text(encoding="utf-8"))
    assert record["event"] == "disconnected"
    assert record["model"] == "gemini-3.1-flash-live-preview"
    assert record["healthy_disconnect"] is False
    assert record["duration_s"] == 3.46
    assert record["switched_to_model"] == "gemini-2.5-flash-native-audio-preview-12-2025"
    assert record["resume_handle_sent"] is True
    assert record["resume_succeeded"] is False
    assert "AQ.Ab8" not in record["reason"]
    assert "[REDACTED]" in record["reason"]


def test_live_usage_metadata_is_logged_without_transcript_data(tmp_path):
    usage = SimpleNamespace(
        prompt_token_count=120,
        response_token_count=45,
        total_token_count=165,
        thoughts_token_count=10,
        private_transcript="must not be logged",
    )

    log_live_usage_metadata(
        tmp_path,
        "gemini-3.1-flash-live-preview",
        usage,
        resume_handle_sent=True,
        resume_succeeded=True,
    )

    record = json.loads((tmp_path / "live_voice_sessions.jsonl").read_text(encoding="utf-8"))
    assert record["event"] == "usage_metadata"
    assert record["resume_handle_sent"] is True
    assert record["resume_succeeded"] is True
    assert record["usage_metadata"] == {
        "prompt_token_count": 120,
        "response_token_count": 45,
        "total_token_count": 165,
        "thoughts_token_count": 10,
    }
    assert "private_transcript" not in record["usage_metadata"]
