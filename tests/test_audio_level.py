from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from modules.core import audio_level

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def private_block(monkeypatch):
    """Use a private shared-memory name so a running Jarvis is never touched."""
    monkeypatch.setattr(audio_level, "_NAME", f"jarvis_test_level_{os.getpid()}_{time.time_ns()}")
    monkeypatch.setattr(audio_level, "_shm", None)
    monkeypatch.setattr(audio_level, "_next_retry", 0.0)
    yield
    if audio_level._shm is not None:
        audio_level._shm.close()
        try:
            audio_level._shm.unlink()
        except (FileNotFoundError, OSError):
            pass


def test_level_curve_is_bounded_and_monotonic():
    assert audio_level.level_from_rms(0) == 0.0
    assert audio_level.level_from_rms(-5) == 0.0
    assert 0 < audio_level.level_from_rms(300) < audio_level.level_from_rms(3000) <= 1.0
    assert audio_level.level_from_rms(60000) == 1.0


def test_publish_is_ignored_until_panel_requests_it():
    audio_level.publish("mic", 0.9)  # nobody is watching: must be a no-op
    assert audio_level.read_levels() == (0.0, 0.0)
    assert audio_level.is_wanted() is False


def test_publish_and_read_roundtrip_after_request():
    audio_level.request(5)
    assert audio_level.is_wanted() is True
    audio_level.publish("mic", 0.5)
    audio_level.publish("speaker", 0.25)
    mic, speaker = audio_level.read_levels()
    assert mic == pytest.approx(0.5) and speaker == pytest.approx(0.25)


def test_stale_levels_read_as_silence(monkeypatch):
    audio_level.request(5)
    audio_level.publish("mic", 0.8)
    monkeypatch.setattr(audio_level, "STALE_SECONDS", -1.0)
    assert audio_level.read_levels() == (0.0, 0.0)


def test_request_expires():
    audio_level.request(-1)
    assert audio_level.is_wanted() is False


def test_audio_callbacks_gate_speaker_work_and_never_raise():
    src = (ROOT / "audio_manager.py").read_text(encoding="utf-8")
    assert "if level_wanted():" in src  # speaker RMS only computed when the panel watches
    # Mic level is published only for audio actually streamed to the model
    # (PTT released / muted / VAD idle => flat wave), never from the raw callback.
    assert src.count('publish_level("mic"') == 1
    mark_sent = src.split("def mark_sent", 1)[1].split("def ", 1)[0]
    assert 'publish_level("mic"' in mark_sent


def test_panel_wave_is_wired_end_to_end():
    html = (ROOT / "desktop_pc_next.html").read_text(encoding="utf-8")
    assert 'id="voiceWave"' in html and "/api/audio/level-stream" in html
    assert "syncVoiceWave" in html and "visibilitychange" in html  # closes the stream when hidden
    assert "/api/audio/level-stream" in (ROOT / "dashboard" / "routes.py").read_text(encoding="utf-8")
