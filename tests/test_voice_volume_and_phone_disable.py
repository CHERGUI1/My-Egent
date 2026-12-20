from __future__ import annotations

import numpy as np
import pytest

from audio_manager import AudioManager
from dashboard import settings as dash_settings
from modules.core import task_orchestrator as orchestrator


def test_audio_manager_output_volume_scales_and_mutes_pcm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JARVIS_OUTPUT_VOLUME", raising=False)
    audio = AudioManager()
    assert audio.output_volume_percent == 100

    # 10 samples at amplitude 10000
    pcm = np.full(10, 10000, dtype=np.int16).tobytes()

    # 50% volume -> ~5000
    assert audio.set_output_volume(50) == 50
    audio.play(pcm)
    out = bytearray(len(pcm))
    audio._output_callback(out, 10, None, None)  # type: ignore[arg-type]
    arr = np.frombuffer(bytes(out), dtype=np.int16)
    assert np.all(arr == 5000)

    # 0% volume -> silence
    assert audio.set_output_volume(0) == 0
    audio.play(pcm)
    out_mute = bytearray(len(pcm))
    audio._output_callback(out_mute, 10, None, None)  # type: ignore[arg-type]
    assert np.all(np.frombuffer(bytes(out_mute), dtype=np.int16) == 0)

    # 150% volume -> clipped cleanly to int16 bounds
    assert audio.set_output_volume(200) == 150  # clamped at 150%
    loud = np.full(10, 30000, dtype=np.int16).tobytes()
    audio.play(loud)
    out_loud = bytearray(len(loud))
    audio._output_callback(out_loud, 10, None, None)  # type: ignore[arg-type]
    assert np.all(np.frombuffer(bytes(out_loud), dtype=np.int16) == 32767)

    # Input gain clamping
    assert audio.set_input_gain(0.2) == 1.0
    assert audio.set_input_gain(12.0) == 8.0
    assert audio.set_input_gain(3.5) == 3.5


def test_settings_defaults_include_voice_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVIS_OUTPUT_VOLUME", "75")
    defaults = dash_settings._customization_defaults()
    assert defaults["voice_volume"] == 75


def test_phone_companion_tools_disabled_by_default_whatsapp_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JARVIS_PHONE_COMPANION_ENABLED", raising=False)
    _decls, allowed = orchestrator._selected_tool_declarations("send a message on whatsapp and check phone inbox")
    assert "send_phone_chat_message" not in allowed
    assert "check_phone_inbox" not in allowed
    assert "send_whatsapp_message" in allowed
