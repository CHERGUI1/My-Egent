"""Non-blocking microphone capture and speaker playback for Jarvis."""

from __future__ import annotations

import asyncio
import contextlib
import os
import queue
import threading
import time
from collections.abc import AsyncIterator

import numpy as np
import sounddevice as sd

from modules.core.audio_level import is_wanted as level_wanted, level_from_rms, publish as publish_level


class AudioManager:
    """Bridges sounddevice's callback threads to an asyncio application.

    Input is 16 kHz mono 16-bit PCM, as required by Gemini Live. Output is
    24 kHz mono 16-bit PCM, the format used by Gemini native-audio responses.
    """

    INPUT_RATE = 16_000
    OUTPUT_RATE = 24_000
    CHANNELS = 1
    SAMPLE_WIDTH = 2
    BLOCK_MS = 20

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._mic_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=100)
        self._speaker_queue: queue.Queue[tuple[int, bytes]] = queue.Queue(maxsize=500)
        self._generation = 0
        self._generation_lock = threading.Lock()
        self._current = b""
        self._current_generation = 0
        self._playing = threading.Event()
        self._last_barge_in = 0.0
        self._last_rms = 0.0
        self._last_peak = 0
        self._microphone_chunks = 0
        self._sent_chunks = 0
        self._received_audio_chunks = 0
        self._utterances_started = 0
        self._utterances_completed = 0
        self._input_gain = max(1.0, min(8.0, float(os.getenv("JARVIS_INPUT_GAIN", "1.5"))))
        self._output_volume = max(0.0, min(1.5, float(os.getenv("JARVIS_OUTPUT_VOLUME", "100")) / 100.0))
        self._local_barge_in_enabled = os.getenv("JARVIS_LOCAL_BARGE_IN", "0").lower() in {"1", "true", "yes"}
        self._barge_in_threshold = float(os.getenv("JARVIS_BARGE_IN_THRESHOLD", "4500"))
        self._input_device = self._device_from_env("JARVIS_INPUT_DEVICE")
        self._output_device = self._device_from_env("JARVIS_OUTPUT_DEVICE")
        self._closed = threading.Event()
        self._input: sd.RawInputStream | None = None
        self._output: sd.RawOutputStream | None = None

    @staticmethod
    def _device_from_env(name: str) -> int | str | None:
        """Accept a sounddevice index or a device-name substring from .env."""
        value = os.getenv(name, "").strip()
        if not value:
            return None
        return int(value) if value.isdigit() else value

    @property
    def is_playing(self) -> bool:
        return self._playing.is_set()

    @property
    def output_volume_percent(self) -> int:
        return int(round(self._output_volume * 100.0))

    def set_output_volume(self, percent: float) -> int:
        """Set JARVIS speaker output volume live (0..150%), independent of Windows master volume."""
        clamped = max(0.0, min(150.0, float(percent)))
        self._output_volume = clamped / 100.0
        return int(round(clamped))

    def set_input_gain(self, gain: float) -> float:
        """Set microphone digital gain live (1.0..8.0x)."""
        clamped = round(max(1.0, min(8.0, float(gain))), 1)
        self._input_gain = clamped
        return clamped

    def diagnostics(self) -> dict[str, float | int | bool]:
        """A lock-free snapshot for periodic, non-real-time diagnostics."""
        return {
            "rms": round(self._last_rms, 1),
            "peak": self._last_peak,
            "captured": self._microphone_chunks,
            "sent": self._sent_chunks,
            "received": self._received_audio_chunks,
            "utterances_started": self._utterances_started,
            "utterances_completed": self._utterances_completed,
            "playing": self.is_playing,
        }

    def mark_sent(self) -> None:
        self._sent_chunks += 1
        # The panel wave shows only audio actually streamed to the model, so it
        # stays flat while PTT is released, the mic is muted, or VAD is idle.
        publish_level("mic", level_from_rms(self._last_rms))

    def mark_model_audio_received(self) -> None:
        self._received_audio_chunks += 1

    def mark_utterance_started(self) -> None:
        self._utterances_started += 1

    def mark_utterance_completed(self) -> None:
        self._utterances_completed += 1

    def start(self) -> None:
        """Open the default microphone and speaker. Raises PortAudioError on failure."""
        self._loop = asyncio.get_running_loop()
        self._closed.clear()
        input_frames = self.INPUT_RATE * self.BLOCK_MS // 1000
        output_frames = self.OUTPUT_RATE * self.BLOCK_MS // 1000
        try:
            self._input = sd.RawInputStream(
                device=self._input_device,
                samplerate=self.INPUT_RATE,
                blocksize=input_frames,
                channels=self.CHANNELS,
                dtype="int16",
                callback=self._input_callback,
            )
            self._output = sd.RawOutputStream(
                device=self._output_device,
                samplerate=self.OUTPUT_RATE,
                blocksize=output_frames,
                channels=self.CHANNELS,
                dtype="int16",
                callback=self._output_callback,
            )
            self._input.start()
            self._output.start()
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        self._closed.set()
        self.clear_playback()
        for stream in (self._input, self._output):
            if stream is not None:
                stream.stop(ignore_errors=True)
                stream.close(ignore_errors=True)
        self._input = None
        self._output = None

    async def microphone_chunks(self) -> AsyncIterator[bytes]:
        while True:
            yield await self._mic_queue.get()

    def play(self, pcm_24khz: bytes) -> None:
        if not pcm_24khz:
            return
        with self._generation_lock:
            generation = self._generation
        try:
            self._speaker_queue.put_nowait((generation, pcm_24khz))
        except queue.Full:
            # Prefer the newest speech if a slow device cannot keep up.
            with contextlib.suppress(queue.Empty):
                self._speaker_queue.get_nowait()
            with contextlib.suppress(queue.Full):
                self._speaker_queue.put_nowait((generation, pcm_24khz))
        self._playing.set()

    def clear_playback(self) -> None:
        """Immediately invalidate queued and partially played model audio."""
        with self._generation_lock:
            self._generation += 1
        self._current = b""
        while True:
            try:
                self._speaker_queue.get_nowait()
            except queue.Empty:
                break
        self._playing.clear()

    def _input_callback(self, indata: bytes, frames: int, time_info: object, status: sd.CallbackFlags) -> None:
        if self._closed.is_set():
            return
        if status:
            print(f"[audio input] {status}")
        samples = np.frombuffer(indata, dtype=np.int16)
        # Some Windows microphone drivers expose a very low capture level. A
        # modest digital gain gives the server VAD enough signal to detect speech.
        if self._input_gain != 1.0:
            samples = np.clip(samples.astype(np.float32) * self._input_gain, -32768, 32767).astype(np.int16)
        chunk = samples.tobytes()
        # A small local energy gate makes interruption feel instant. Headphones are
        # recommended, otherwise speaker output can be mistaken for speech.
        rms = float(np.sqrt(np.mean(np.frombuffer(chunk, dtype=np.int16).astype(np.float32) ** 2)))
        self._last_rms = rms
        self._last_peak = int(np.abs(np.frombuffer(chunk, dtype=np.int16).astype(np.int32)).max())
        self._microphone_chunks += 1
        now = time.monotonic()
        if self._local_barge_in_enabled and self.is_playing and rms > self._barge_in_threshold and now - self._last_barge_in > 0.25:
            self._last_barge_in = now
            self.clear_playback()
        if self._loop and not self._closed.is_set():
            self._loop.call_soon_threadsafe(self._put_mic_chunk, chunk)

    def _put_mic_chunk(self, chunk: bytes) -> None:
        if self._mic_queue.full():
            try:
                self._mic_queue.get_nowait()  # Favor newest audio over latency.
            except asyncio.QueueEmpty:
                pass
        self._mic_queue.put_nowait(chunk)

    def _output_callback(self, outdata: bytearray, frames: int, time_info: object, status: sd.CallbackFlags) -> None:
        if self._closed.is_set():
            outdata[:] = b"\0" * (frames * self.SAMPLE_WIDTH)
            return
        if status:
            print(f"[audio output] {status}")
        required = frames * self.SAMPLE_WIDTH
        written = bytearray()
        while len(written) < required:
            if not self._current:
                try:
                    generation, data = self._speaker_queue.get_nowait()
                except queue.Empty:
                    break
                with self._generation_lock:
                    if generation != self._generation:
                        continue
                self._current_generation, self._current = generation, data
            with self._generation_lock:
                valid = self._current_generation == self._generation
            if not valid:
                self._current = b""
                continue
            take = min(required - len(written), len(self._current))
            written.extend(self._current[:take])
            self._current = self._current[take:]
        vol = self._output_volume
        if written and vol <= 0.001:
            outdata[:] = b"\0" * required
        elif written and abs(vol - 1.0) > 0.005:
            pcm = np.frombuffer(bytes(written), dtype=np.int16).astype(np.float32)
            scaled = np.clip(pcm * vol, -32768, 32767).astype(np.int16).tobytes()
            outdata[:] = scaled.ljust(required, b"\0")
        else:
            outdata[:] = bytes(written).ljust(required, b"\0")
        if level_wanted():
            if written:
                spk = np.frombuffer(bytes(written), dtype=np.int16).astype(np.float32)
                publish_level("speaker", level_from_rms(float(np.sqrt(np.mean(spk ** 2)))))
            else:
                publish_level("speaker", 0.0)
        if not written and not self._current:
            self._playing.clear()
