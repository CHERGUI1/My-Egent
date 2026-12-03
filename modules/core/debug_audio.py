"""Diagnostic WAV + transcript recorder for outgoing microphone audio (JARVIS_DEBUG_AUDIO=1)."""
from __future__ import annotations

import datetime as dt
import os
import threading
import time
import wave
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DEBUG_AUDIO_DIR = ROOT_DIR / "work" / "debug_audio"


def is_debug_audio_enabled() -> bool:
    return os.getenv("JARVIS_DEBUG_AUDIO", "0").strip() == "1"


class DebugAudioRecorder:
    """Save outgoing microphone utterances as WAV + metadata/transcript TXT when enabled."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        max_clips: int = 10,
        max_age_seconds: float = 86_400.0,
    ) -> None:
        self.base_dir = base_dir or DEBUG_AUDIO_DIR
        self.max_clips = max(1, int(max_clips))
        self.max_age_seconds = max(1.0, float(max_age_seconds))
        self._lock = threading.Lock()
        self._last_txt_path: Path | None = None
        self._transcripts: list[str] = []

    def save_utterance(
        self,
        pcm_bytes: bytes,
        *,
        mode: str,
        sample_rate: int = 16_000,
        channels: int = 1,
        sample_width: int = 2,
        now: float | None = None,
        force: bool = False,
    ) -> Path | None:
        """Persist one PCM utterance as .wav + .txt and enforce 10-clip / 24h retention."""
        if not force and not is_debug_audio_enabled():
            return None
        if not pcm_bytes:
            return None

        ts = time.time() if now is None else now
        stamp = dt.datetime.fromtimestamp(ts).strftime("%Y%m%d_%H%M%S_%f")
        wav_path = self.base_dir / f"utt_{stamp}.wav"
        txt_path = self.base_dir / f"utt_{stamp}.txt"
        duration_s = len(pcm_bytes) / float(sample_rate * channels * sample_width)

        with self._lock:
            self.base_dir.mkdir(parents=True, exist_ok=True)
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(channels)
                wf.setsampwidth(sample_width)
                wf.setframerate(sample_rate)
                wf.writeframes(pcm_bytes)

            self._transcripts = []
            self._last_txt_path = txt_path
            self._write_txt_unlocked(
                txt_path,
                timestamp=dt.datetime.fromtimestamp(ts).isoformat(timespec="seconds"),
                mode=mode,
                sample_rate=sample_rate,
                channels=channels,
                sample_width=sample_width,
                num_bytes=len(pcm_bytes),
                duration_s=duration_s,
                transcript="(pending)",
            )
            self._prune_unlocked(now=ts)
            return wav_path

    def record_transcript(self, text: str, *, force: bool = False) -> None:
        """Attach the returning Gemini input_transcription text to the latest utterance TXT."""
        if not force and not is_debug_audio_enabled():
            return
        clean = str(text or "").strip()
        if not clean:
            return
        with self._lock:
            if self._last_txt_path is None or not self._last_txt_path.is_file():
                return
            self._transcripts.append(clean)
            joined = " ".join(self._transcripts)
            lines = self._last_txt_path.read_text(encoding="utf-8").splitlines()
            updated = [ln for ln in lines if not ln.startswith("transcript:")]
            updated.append(f"transcript: {joined}")
            self._last_txt_path.write_text("\n".join(updated) + "\n", encoding="utf-8")

    @staticmethod
    def _write_txt_unlocked(
        path: Path,
        *,
        timestamp: str,
        mode: str,
        sample_rate: int,
        channels: int,
        sample_width: int,
        num_bytes: int,
        duration_s: float,
        transcript: str,
    ) -> None:
        ch_label = "mono" if channels == 1 else f"{channels}ch"
        fmt = f"{sample_rate} Hz, {sample_width * 8}-bit, {ch_label} PCM"
        body = (
            f"timestamp: {timestamp}\n"
            f"mode: {mode}\n"
            f"format: {fmt}\n"
            f"bytes: {num_bytes}\n"
            f"duration_seconds: {duration_s:.2f}\n"
            f"transcript: {transcript}\n"
        )
        path.write_text(body, encoding="utf-8")

    def _prune_unlocked(self, *, now: float) -> None:
        if not self.base_dir.is_dir():
            return
        # 1. Remove files older than 24 hours
        for path in list(self.base_dir.iterdir()):
            if path.suffix.lower() not in {".wav", ".txt"}:
                continue
            try:
                if (now - path.stat().st_mtime) > self.max_age_seconds:
                    path.unlink(missing_ok=True)
            except OSError:
                pass

        # 2. Keep at most last `max_clips` WAVs and their companion TXTs
        wavs = sorted(self.base_dir.glob("utt_*.wav"), key=lambda p: p.name)
        excess = len(wavs) - self.max_clips
        if excess > 0:
            for old_wav in wavs[:excess]:
                old_txt = old_wav.with_suffix(".txt")
                try:
                    old_wav.unlink(missing_ok=True)
                    old_txt.unlink(missing_ok=True)
                except OSError:
                    pass


_RECORDER = DebugAudioRecorder()


def get_debug_audio_recorder() -> DebugAudioRecorder:
    return _RECORDER
