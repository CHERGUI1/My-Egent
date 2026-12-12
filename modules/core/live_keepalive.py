"""Keep an idle Gemini Live session open.

Measured against the live API: a session that receives nothing from the client is closed after
~120 s with 1008 "client inactivity", while the same session survived 300 s when the client sent a
small `audio_stream_end` signal every 40 s (no audio tokens are produced by that signal).
"""
from __future__ import annotations

import os

DEFAULT_INTERVAL_SECONDS = 45.0


def keepalive_interval() -> float:
    """Seconds between keepalive signals; 0 disables. Kept well under the ~120 s server timeout."""
    try:
        value = float(os.getenv("JARVIS_LIVE_KEEPALIVE_SECONDS", str(DEFAULT_INTERVAL_SECONDS)))
    except ValueError:
        return DEFAULT_INTERVAL_SECONDS
    return 0.0 if value <= 0 else max(10.0, min(value, 90.0))


class IdleKeepAlive:
    """Tracks the last time anything was sent to the server and says when a signal is due."""

    def __init__(self, interval: float, now: float) -> None:
        self.interval = float(interval)
        self.last_sent = float(now)
        self.disabled = self.interval <= 0

    def note_sent(self, now: float) -> None:
        self.last_sent = float(now)

    def due(self, now: float, *, streaming: bool) -> bool:
        return (not self.disabled) and (not streaming) and (float(now) - self.last_sent >= self.interval)

    def disable(self) -> None:
        self.disabled = True
