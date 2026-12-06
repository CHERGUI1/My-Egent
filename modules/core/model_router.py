"""Smart Model Router & Multi-Key Pool Manager for JARVIS.

Handles:
1. Dynamic model selection per task (Fast, Creative, Reasoning, Vision).
2. Automatic API Key failover on rate-limits (429) with persistence.
3. Runtime key additions and quota health tracking.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any

from google import genai
from google.genai import types as gtypes
from config import (
    MODEL_ROLE_FAST_TOOLS,
    MODEL_ROLE_LIVE_VOICE,
    MODEL_ROLE_TASK,
    MODEL_ROLE_VISION,
    get_api_keys,
    get_setting,
)

logger = logging.getLogger("jarvis.router")


class TaskCategory(str, Enum):
    FAST = "fast"            # Routine tasks, quick chats, short notifications (lightweight model)
    CREATIVE = "creative"    # AI video scripts, hooks, storytelling, social posts
    REASONING = "reasoning"  # Complex coding, project architecture, deep problem solving
    VISION = "vision"        # Screen / image analysis
    LIVE_VOICE = "live"      # Real-time bidirectional streaming audio


# Model Mappings with efficient token economy defaults
DEFAULT_MODELS: dict[TaskCategory, str] = {
    TaskCategory.FAST: MODEL_ROLE_FAST_TOOLS,
    TaskCategory.CREATIVE: get_setting("JARVIS_CREATIVE_MODEL", MODEL_ROLE_TASK),
    TaskCategory.REASONING: MODEL_ROLE_TASK,
    TaskCategory.VISION: MODEL_ROLE_VISION,
    TaskCategory.LIVE_VOICE: MODEL_ROLE_LIVE_VOICE,
}


@dataclass
class KeyState:
    key: str
    active: bool = True
    requests_count: int = 0
    errors_count: int = 0
    last_error_time: float = 0.0
    last_error_msg: str = ""


class ModelRouter:
    """Singleton model router and API key failover manager."""

    _instance: ModelRouter | None = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        self._keys: list[KeyState] = []
        self._current_key_idx = 0
        self._reload_keys()

    @classmethod
    def get_instance(cls) -> ModelRouter:
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def _reload_keys(self) -> None:
        """Reload keys from the credential-backed configuration pool."""
        unique_keys = get_api_keys()
        existing_map = {ks.key: ks for ks in self._keys}
        self._keys = [existing_map.get(k, KeyState(key=k)) for k in unique_keys]
        self._current_key_idx = 0

    def add_key(self, new_key: str) -> bool:
        """Add a key through the OS credential-backed key-pool manager."""
        from modules.core.key_pool_manager import add_provider_key

        result = add_provider_key("gemini", new_key)
        return bool(result.get("ok"))

    def delete_key(self, target_key: str) -> bool:
        """Remove a key by its raw value or a legacy masked dashboard value."""
        clean = target_key.strip()
        from config import get_api_keys
        from modules.core.key_pool_manager import key_id_for, remove_provider_key

        for key in get_api_keys():
            old_mask = key[:6] + "..." + key[-4:] if len(key) > 10 else "***"
            if clean in {key, old_mask}:
                result = remove_provider_key("gemini", key_id_for(key))
                return bool(result.get("ok"))
        return False

    def set_model_for_task(self, task: TaskCategory, model_name: str) -> None:
        """Update active model mapping for a category."""
        clean = model_name.strip()
        if clean:
            DEFAULT_MODELS[task] = clean


    def get_keys_status(self) -> list[dict[str, Any]]:
        """Return masked key status for dashboard."""
        status = []
        now = time.time()
        for idx, ks in enumerate(self._keys):
            masked = ks.key[:6] + "..." + ks.key[-4:] if len(ks.key) > 10 else "***"
            is_cooling_down = (now - ks.last_error_time) < 60.0 and ks.errors_count > 0
            status.append({
                "index": idx + 1,
                "masked_key": masked,
                "active": ks.active and not is_cooling_down,
                "requests": ks.requests_count,
                "errors": ks.errors_count,
                "is_current": (idx == self._current_key_idx),
                "status": "Rate Limited (Cooling)" if is_cooling_down else "Ready",
            })
        return status

    def get_model_for_task(self, task: TaskCategory) -> str:
        return DEFAULT_MODELS.get(task, "gemini-2.5-flash")

    def _get_active_client(self) -> tuple[genai.Client, KeyState]:
        """Get client for the next healthy key in the pool with round-robin."""
        if not self._keys:
            self._reload_keys()
        if not self._keys:
            raise ValueError("No Gemini API keys configured. Please add an API key.")

        with self._lock:
            total = len(self._keys)
            now = time.time()
            for i in range(total):
                idx = (self._current_key_idx + i) % total
                ks = self._keys[idx]
                if (now - ks.last_error_time) >= 60.0:
                    self._current_key_idx = idx
                    return genai.Client(api_key=ks.key), ks

            ks = min(self._keys, key=lambda k: k.last_error_time)
            return genai.Client(api_key=ks.key), ks

    def generate_text(
        self,
        prompt: str,
        task: TaskCategory = TaskCategory.FAST,
        system_instruction: str = "",
        max_output_tokens: int | None = None,
    ) -> str:
        """Execute text generation with unified QuotaManager failover."""
        from modules.core.routing_manager import ErrorKind, get_quota_manager

        if not self._keys:
            self._reload_keys()
        if not self._keys:
            raise ValueError("No Gemini API keys configured. Please add an API key.")

        model = self.get_model_for_task(task)
        qm = get_quota_manager()
        total = len(self._keys)
        start_idx = 1 if total >= 2 else 0
        ordered_indices = [(start_idx + offset) % total for offset in range(total)]

        last_exc: Exception | None = None
        for idx in ordered_indices:
            if not qm.is_available("Gemini", model, idx):
                continue
            key_state = self._keys[idx]
            client = genai.Client(api_key=key_state.key)
            config = gtypes.GenerateContentConfig()
            if system_instruction:
                config.system_instruction = system_instruction
            if max_output_tokens:
                config.max_output_tokens = max_output_tokens

            try:
                key_state.requests_count += 1
                resp = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=config,
                )
                qm.record_success("Gemini", model, idx)
                return resp.text or ""
            except Exception as exc:
                last_exc = exc
                key_state.errors_count += 1
                key_state.last_error_time = time.time()
                key_state.last_error_msg = str(exc)
                kind = qm.record_failure("Gemini", model, idx, str(exc))

                if kind in (ErrorKind.RATE_LIMIT_MINUTE, ErrorKind.RATE_LIMIT_DAY, ErrorKind.INVALID_KEY):
                    logger.warning(f"Gemini key #{idx} hit {kind.value} on {model}; trying next key...")
                    continue
                if kind == ErrorKind.MODEL_UNAVAILABLE:
                    fallbacks = ["gemini-3.1-flash-lite", "gemini-3-flash-preview", "gemini-3.1-flash-lite-preview"]
                    for fb in fallbacks:
                        if fb == model or not qm.is_available("Gemini", fb, idx):
                            continue
                        try:
                            resp = client.models.generate_content(
                                model=fb,
                                contents=prompt,
                                config=config,
                            )
                            qm.record_success("Gemini", fb, idx)
                            return resp.text or ""
                        except Exception as fb_exc:
                            qm.record_failure("Gemini", fb, idx, str(fb_exc))
                            continue
                raise exc

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("All Gemini API keys in the pool failed or hit rate limits.")


# Global helper functions
def generate_text(prompt: str, task: TaskCategory = TaskCategory.FAST, system_instruction: str = "") -> str:
    return ModelRouter.get_instance().generate_text(prompt, task=task, system_instruction=system_instruction)


def get_router() -> ModelRouter:
    return ModelRouter.get_instance()
