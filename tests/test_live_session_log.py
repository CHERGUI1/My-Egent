from __future__ import annotations

import json
from types import SimpleNamespace

from modules.core.live_session_log import log_live_session_connected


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
    assert record["input_sample_rate"] == 16_000
    assert "api_key" not in record
    assert record["timestamp"].endswith("+00:00")
