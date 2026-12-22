"""Live mic / speaker level shared between the voice process and the panel.

The voice process (AudioManager callbacks) and the dashboard process are
separate, so the level travels through a 40-byte named shared-memory block
(no disk writes, no sockets).  Layout, little-endian doubles:

    [0] mic level 0..1      [1] mic timestamp
    [2] speaker level 0..1  [3] speaker timestamp
    [4] wanted_until        (wall-clock; set by the panel reader)

The writer publishes ONLY while ``wanted_until`` is in the future, so the
cost with the panel closed is one timestamp compare per audio callback.
Levels older than ``STALE_SECONDS`` read as silence.
"""
from __future__ import annotations

import struct
import threading
import time
from multiprocessing import shared_memory

_NAME = "jarvis_audio_level_v1"
_SIZE = 40
_MIC, _MIC_TS, _SPK, _SPK_TS, _WANTED = (i * 8 for i in range(5))
STALE_SECONDS = 0.3
WANT_SECONDS = 3.0

_lock = threading.Lock()
_shm: shared_memory.SharedMemory | None = None
_next_retry = 0.0


def _buffer() -> memoryview | None:
    """Attach to (or create) the block. Never raises; retries at most once a second."""
    global _shm, _next_retry
    if _shm is not None:
        return _shm.buf
    now = time.monotonic()
    if now < _next_retry:
        return None
    with _lock:
        if _shm is not None:
            return _shm.buf
        try:
            try:
                _shm = shared_memory.SharedMemory(name=_NAME, create=True, size=_SIZE)
                _shm.buf[:_SIZE] = b"\0" * _SIZE
            except FileExistsError:
                _shm = shared_memory.SharedMemory(name=_NAME, create=False)
        except (OSError, ValueError):
            _next_retry = now + 1.0
            return None
        return _shm.buf


def level_from_rms(rms: float, full_scale: float = 6000.0) -> float:
    """Map a 16-bit RMS to 0..1 with a perceptual (compressive) curve."""
    if rms <= 0:
        return 0.0
    return min(1.0, (rms / full_scale) ** 0.6)


def is_wanted() -> bool:
    buf = _buffer()
    if buf is None:
        return False
    try:
        return struct.unpack_from("<d", buf, _WANTED)[0] > time.time()
    except (struct.error, ValueError):
        return False


def publish(source: str, level: float) -> None:
    """Writer side (audio callback thread). ``source`` is 'mic' or 'speaker'."""
    try:
        buf = _buffer()
        if buf is None:
            return
        now = time.time()
        if struct.unpack_from("<d", buf, _WANTED)[0] <= now:
            return
        offset, stamp = (_MIC, _MIC_TS) if source == "mic" else (_SPK, _SPK_TS)
        struct.pack_into("<d", buf, offset, float(level))
        struct.pack_into("<d", buf, stamp, now)
    except Exception:  # an audio callback must never raise
        pass


def request(seconds: float = WANT_SECONDS) -> None:
    """Reader side: ask the voice process to keep publishing for a few seconds."""
    buf = _buffer()
    if buf is not None:
        try:
            struct.pack_into("<d", buf, _WANTED, time.time() + seconds)
        except (struct.error, ValueError):
            pass


def read_levels() -> tuple[float, float]:
    """Reader side: (mic, speaker) in 0..1; stale values read as 0."""
    buf = _buffer()
    if buf is None:
        return 0.0, 0.0
    try:
        mic, mic_ts, spk, spk_ts, _ = struct.unpack_from("<5d", buf, 0)
    except (struct.error, ValueError):
        return 0.0, 0.0
    now = time.time()
    return (
        mic if now - mic_ts < STALE_SECONDS else 0.0,
        spk if now - spk_ts < STALE_SECONDS else 0.0,
    )
