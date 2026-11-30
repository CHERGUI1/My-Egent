"""Stark Industries high-tech HUD sound synthesizer for Jarvis.

Generates sleek, futuristic in-memory holographic audio cues using pure NumPy
sine and harmonic synthesis. Zero external audio file dependencies.
"""

from __future__ import annotations

import os
from functools import lru_cache
import numpy as np


SAMPLE_RATE = 24000  # 24 kHz 16-bit mono PCM matching Gemini native-audio


@lru_cache(maxsize=8)
def get_sfx(kind: str) -> bytes:
    """Generate high-fidelity futuristic Stark HUD sound cues."""
    sr = SAMPLE_RATE
    if kind == "startup":
        # Multi-stage bootup sweep (440Hz -> 880Hz -> 1320Hz chord, 350ms)
        t = np.linspace(0, 0.35, int(sr * 0.35), endpoint=False)
        env = np.sin(np.pi * np.clip(t / 0.35, 0, 1)) ** 0.5 * np.exp(-t * 8)
        sweep = 440 + 440 * (t / 0.35) ** 1.5
        wave = (
            np.sin(2 * np.pi * sweep * t) * 0.25
            + np.sin(2 * np.pi * 880 * t) * 0.15
            + np.sin(2 * np.pi * 1320 * t) * 0.1
        )
        signal = wave * env

    elif kind == "activate":
        # Ascending holographic chirp (580Hz -> 1160Hz, 100ms)
        t = np.linspace(0, 0.10, int(sr * 0.10), endpoint=False)
        env = np.sin(np.pi * (t / 0.10)) ** 0.4 * np.exp(-t * 18)
        freq = np.linspace(580, 1160, len(t))
        wave = (
            np.sin(2 * np.pi * freq * t) * 0.28
            + np.sin(4 * np.pi * freq * t) * 0.08
        )
        signal = wave * env

    elif kind == "tool_start":
        # Futuristic processing pulse (980Hz, 45ms)
        t = np.linspace(0, 0.045, int(sr * 0.045), endpoint=False)
        env = np.exp(-t * 40)
        signal = (
            np.sin(2 * np.pi * 980 * t) * 0.22
            + np.sin(2 * np.pi * 1960 * t) * 0.06
        ) * env

    elif kind == "thinking":
        # Quiet two-note processing breath, repeated while a long tool runs.
        t = np.linspace(0, 0.16, int(sr * 0.16), endpoint=False)
        fade = np.minimum(1.0, t / 0.02) * np.minimum(1.0, (0.16 - t) / 0.06)
        signal = (np.sin(2 * np.pi * 520 * t) * 0.075 + np.sin(2 * np.pi * 780 * t) * 0.045) * np.maximum(0.0, fade)

    elif kind == "complete":
        # Harmonious confirmation chime (F#5 + C#6 chord, 200ms)
        t = np.linspace(0, 0.20, int(sr * 0.20), endpoint=False)
        env = np.exp(-t * 12)
        wave = (
            np.sin(2 * np.pi * 740 * t) * 0.25
            + np.sin(2 * np.pi * 1108 * t) * 0.20
            + np.sin(2 * np.pi * 1480 * t) * 0.08
        )
        signal = wave * env

    elif kind == "error":
        # Low warning blip (280Hz -> 200Hz, 120ms)
        t = np.linspace(0, 0.12, int(sr * 0.12), endpoint=False)
        env = np.exp(-t * 15)
        freq = np.linspace(280, 200, len(t))
        signal = np.sin(2 * np.pi * freq * t) * 0.25 * env

    else:
        return b""

    # Convert to 16-bit signed PCM
    pcm = (np.clip(signal, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
    return pcm


class SoundFX:
    def __init__(self, audio_manager: object | None = None) -> None:
        self.audio = audio_manager
        self.enabled = os.getenv("JARVIS_SFX", "1").lower() in {"1", "true", "yes"}

    def play(self, kind: str) -> None:
        if not self.enabled or self.audio is None:
            return
        pcm = get_sfx(kind)
        if pcm:
            self.audio.play(pcm)
