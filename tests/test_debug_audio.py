"""Tests for JARVIS_DEBUG_AUDIO=1 WAV + transcript diagnostic recorder."""
from __future__ import annotations

import os
import time
import wave

from modules.core.debug_audio import DebugAudioRecorder


def test_debug_audio_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("JARVIS_DEBUG_AUDIO", raising=False)
    rec = DebugAudioRecorder(base_dir=tmp_path / "debug_audio")
    res = rec.save_utterance(b"\x00\x01" * 1600, mode="ptt")
    assert res is None
    assert not (tmp_path / "debug_audio").exists()


def test_debug_audio_saves_wav_and_updates_transcript(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DEBUG_AUDIO", "1")
    rec = DebugAudioRecorder(base_dir=tmp_path / "debug_audio")
    pcm = b"\x01\x00" * 16_000  # 1.0s at 16kHz 16-bit mono
    wav_path = rec.save_utterance(pcm, mode="ptt", now=1_700_000_000.0)
    assert wav_path is not None and wav_path.is_file()

    with wave.open(str(wav_path), "rb") as wf:
        assert wf.getframerate() == 16_000
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.readframes(16_000) == pcm

    txt_path = wav_path.with_suffix(".txt")
    assert txt_path.is_file()
    assert "16000 Hz, 16-bit, mono PCM" in txt_path.read_text(encoding="utf-8")

    rec.record_transcript("افتح فالورانت")
    txt_content = txt_path.read_text(encoding="utf-8")
    assert "transcript: افتح فالورانت" in txt_content


def test_debug_audio_rotates_to_last_10_clips(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DEBUG_AUDIO", "1")
    rec = DebugAudioRecorder(base_dir=tmp_path / "debug_audio", max_clips=10)
    base_ts = 1_700_000_000.0
    saved = []
    for i in range(12):
        p = rec.save_utterance(b"\x02\x00" * 800, mode="voice", now=base_ts + i)
        saved.append(p)

    wavs = sorted((tmp_path / "debug_audio").glob("utt_*.wav"))
    txts = sorted((tmp_path / "debug_audio").glob("utt_*.txt"))
    assert len(wavs) == 10
    assert len(txts) == 10
    assert not saved[0].exists()
    assert not saved[1].exists()
    assert saved[-1].exists()


def test_debug_audio_prunes_files_older_than_24_hours(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DEBUG_AUDIO", "1")
    dbg = tmp_path / "debug_audio"
    dbg.mkdir(parents=True)
    stale_wav = dbg / "utt_20200101_000000_000000.wav"
    stale_txt = dbg / "utt_20200101_000000_000000.txt"
    stale_wav.write_bytes(b"old")
    stale_txt.write_text("old", encoding="utf-8")
    old_mtime = time.time() - 90_000.0
    os.utime(stale_wav, (old_mtime, old_mtime))
    os.utime(stale_txt, (old_mtime, old_mtime))

    rec = DebugAudioRecorder(base_dir=dbg, max_clips=10, max_age_seconds=86_400.0)
    fresh_wav = rec.save_utterance(b"\x03\x00" * 800, mode="ptt")
    assert fresh_wav is not None and fresh_wav.exists()
    assert not stale_wav.exists()
    assert not stale_txt.exists()
