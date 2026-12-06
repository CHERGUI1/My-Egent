"""Gemini client pool and request limiter for the phone dashboard."""
from __future__ import annotations

import threading
import time
from collections import deque

from google import genai
from google.genai import types

from config import get_api_keys as get_config_api_keys

def get_api_keys() -> list[str]:

    """Retrieve Gemini API keys from the OS credential store or environment."""

    return get_config_api_keys()





class ClientPool:

    """Thread-safe Gemini client pool with automated round-robin failover on quota exhaustion."""



    def __init__(self, api_keys: list[str]) -> None:

        self.keys = api_keys

        self.current_idx = 0

        self.lock = threading.Lock()

        # Construct Gemini clients lazily so Windows/network setup cannot block
        # the dashboard and the Start Jarvis action during boot.
        self.clients: list[genai.Client | None] = [None for _ in api_keys]

        self.failures = [0 for _ in api_keys]

        self.cooldown_until = [0.0 for _ in api_keys]

    def reload_keys(self, api_keys: list[str]) -> None:
        """Replace the active credentials and reset per-key transient state."""
        with self.lock:
            self.keys = list(api_keys)
            self.clients = [None for _ in self.keys]
            self.failures = [0 for _ in self.keys]
            self.cooldown_until = [0.0 for _ in self.keys]
            self.current_idx = 0


    def _client_at(self, idx: int) -> genai.Client:

        with self.lock:
            if idx >= len(self.keys):
                raise ValueError("Gemini key pool changed while selecting a client.")
            if self.clients[idx] is None:
                self.clients[idx] = genai.Client(
                    api_key=self.keys[idx],
                    http_options=types.HttpOptions(timeout=120_000),
                )
            return self.clients[idx]  # type: ignore[return-value]


    def get_client(self) -> tuple[genai.Client, int]:

        with self.lock:
            if not self.clients:
                raise ValueError("No Gemini API keys configured.")
            now = time.monotonic()

            idx = next((
                (self.current_idx + offset) % len(self.clients)
                for offset in range(len(self.clients))
                if self.cooldown_until[(self.current_idx + offset) % len(self.clients)] <= now
            ), min(range(len(self.clients)), key=lambda i: self.cooldown_until[i]))

            self.current_idx = idx

        return self._client_at(idx), idx



    def mark_success(self, idx: int) -> None:

        with self.lock:
            if idx >= len(self.failures):
                return
            self.failures[idx] = 0

            self.cooldown_until[idx] = 0.0



    def health(self) -> dict[str, Any]:

        with self.lock:

            now = time.monotonic()

            return {

                "total": len(self.clients),

                "ready": sum(1 for value in self.cooldown_until if value <= now),

                "cooling_down": sum(1 for value in self.cooldown_until if value > now),

                "current": self.current_idx + 1 if self.clients else None,

                "failures": list(self.failures),

            }



    def rotate_on_error(self, failed_idx: int) -> genai.Client:

        with self.lock:
            if failed_idx >= len(self.failures):
                raise ValueError("Gemini key pool changed while handling a failed request.")
            self.failures[failed_idx] += 1

            self.cooldown_until[failed_idx] = time.monotonic() + min(300.0, 15.0 * (2 ** min(self.failures[failed_idx] - 1, 4)))

            if self.current_idx == failed_idx and len(self.clients) > 1:

                self.current_idx = (self.current_idx + 1) % len(self.clients)

                print(f"[phone] API key #{failed_idx + 1} exhausted. Rotated to key #{self.current_idx + 1} of {len(self.clients)}.")

            idx = self.current_idx

        return self._client_at(idx)





class RequestLimiter:

    def __init__(self, maximum: int, period_seconds: float = 60) -> None:

        self.maximum = maximum

        self.period_seconds = period_seconds

        self.timestamps: deque[float] = deque()

        self.lock = threading.Lock()



    def allow(self) -> bool:

        now = time.monotonic()

        with self.lock:

            while self.timestamps and now - self.timestamps[0] >= self.period_seconds:

                self.timestamps.popleft()

            if len(self.timestamps) >= self.maximum:

                return False

            self.timestamps.append(now)

            return True





