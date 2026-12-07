"""Unified two-level model routing, privacy gating, and persistent per-(provider, model, key) quota manager."""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from config import (
    MODEL_ROLE_FAST_TOOLS,
    MODEL_ROLE_FAST_TOOLS_FALLBACKS,
    MODEL_ROLE_TASK,
    MODEL_ROLE_TASK_FALLBACKS,
    GROQ_TASK_MODELS,
    OPENROUTER_TASK_MODELS,
    TASK_PROVIDER_ORDER,
    get_api_keys,
    get_groq_api_keys,
    get_openrouter_api_keys,
)

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
WORK_DIR = Path(os.environ.get("JARVIS_WORK_DIR") or ROOT_DIR / "work").expanduser().resolve()
ROUTING_LOG_FILE = WORK_DIR / "routing_log.jsonl"
QUOTA_STATE_FILE = WORK_DIR / "quota_state.json"
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


class TaskTier(str, Enum):
    ROUTINE = "routine"
    GENERAL = "general"
    CODE = "code"


class ErrorKind(str, Enum):
    INVALID_KEY = "invalid_401"
    RATE_LIMIT_DAY = "rate_limit_day"
    RATE_LIMIT_MINUTE = "rate_limit_minute"
    MODEL_UNAVAILABLE = "model_unavailable"
    TRANSIENT = "transient"


@dataclass(frozen=True)
class TaskClassification:
    tier: TaskTier
    privacy_sensitive: bool
    allow_openrouter: bool
    reason: str
    allow_groq: bool = True


@dataclass(frozen=True)
class PlannedRoute:
    provider: str
    model: str
    key: str
    key_index: int
    tier: TaskTier
    reason: str


@dataclass
class KeyModelHealth:
    provider: str
    model: str
    key_index: int
    status: str = "ready"  # ready | cooldown_minute | exhausted_today | invalid_401
    cooldown_until: float = 0.0
    requests: int = 0
    errors: int = 0
    last_error: str = ""


# Strict whitelist of non-sensitive routine tools ever allowed on OpenRouter
OPENROUTER_ROUTINE_TOOLS: frozenset[str] = frozenset({
    "get_current_time",
    "get_weather",
    "get_system_status",
    "search_web",
    "fetch_web_page",
    "launch_application",
    "launch_discovered_app",
    "close_application",
    "adjust_system_volume",
    "mute_system_volume",
    "media_control",
    "local_timer_reminder",
    "schedule_voice_reminder",
    "list_voice_reminders",
    "cancel_voice_reminder",
    "open_url",
})

_PRIVATE_TOOLS = {
    "manage_file", "manage_file_batch", "list_files", "search_files", "read_text_file", "read_pdf_document", "open_file", "prepare_attachment",
    "check_phone_inbox", "take_screenshot", "analyze_screen", "inspect_screen_selection_or_cursor",
    "inspect_desktop_controls", "activate_desktop_control", "activate_open_desktop_window",
    "find_open_desktop_windows", "get_active_window", "universal_input",
    "execute_autonomous_task", "inspect_project_structure", "read_project_file",
    "link_university_workspace", "diagnose_project", "prepare_project_change", "apply_code_edit",
    "search_project_code", "check_whatsapp_notifications", "read_whatsapp_chat",
    "send_whatsapp_message", "open_whatsapp_chat", "send_phone_chat_message",
    "send_discord_message", "check_discord_messages", "list_discord_channels",
    "get_discord_server_overview", "list_discord_voice_channels", "search_discord_messages",
    "delete_discord_message", "create_discord_channel", "create_discord_category",
    "edit_discord_channel", "create_discord_thread", "manage_discord_message", "create_discord_poll",
    "configure_discord_server", "delete_discord_channel", "create_discord_role", "assign_discord_role",
    "acknowledge_reminder", "save_commitment", "update_commitment", "get_companion_briefing",
    "local_timer_reminder", "schedule_voice_reminder", "list_voice_reminders", "cancel_voice_reminder",
    "play_whatsapp_voice_note", "transcribe_whatsapp_voice_note", "stop_whatsapp_voice_note",
    "delete_whatsapp_voice_note", "send_whatsapp_voice_note", "manage_whatsapp_vip",
    "get_whatsapp_group_digest", "manage_whatsapp_watched_groups", "inspect_whatsapp_study_image",
    "remember_fact", "learn_correction", "recall_memory", "list_memories", "delete_memory",
}

_CODE_TOOLS = {
    "execute_autonomous_task",
    "diagnose_project",
    "prepare_project_change",
    "apply_code_edit",
    "inspect_project_structure",
    "configure_discord_server",
}

_ROUTINE_CUES = (
    "time", "clock", "weather", "temperature", "volume", "mute", "unmute",
    "remind", "timer", "alarm", "open app", "launch", "close ", "quit ",
    "الوقت", "الساعة", "الطقس", "الحرارة", "الصوت", "كتم", "تذكير", "منبه", "مؤقت",
    "افتح ", "شغل ", "اغلق ", "أغلق ",
)


def classify_task(
    task: str,
    selected_tools: set[str] | None = None,
    *,
    force_tier: TaskTier | None = None,
) -> TaskClassification:
    """Classify a task into ROUTINE / GENERAL / CODE and determine OpenRouter privacy eligibility.

    Default when uncertain is TaskTier.GENERAL on Gemini.
    """
    text = " ".join(str(task or "").casefold().split())
    tools = set(selected_tools or set())

    # 1. Privacy check: local files, screen, messages, code, memory stay on Gemini
    private_cues = (
        "screenshot", "screen", "whatsapp", "discord", "desktop", "downloads", "documents",
        "folder", "file", ".env", ".py", ".txt", ".xlsx", ".pdf", ".pptx", ".docx",
        "شاشة", "ملف", "مجلد", "واتساب", "ديسكورد", "التنزيلات", "سطح المكتب", "مشروع", "كود",
    )
    privacy_sensitive = (
        bool(tools & _PRIVATE_TOOLS)
        or any(name.startswith("mcp_memory_") for name in tools)
        or any(cue in text for cue in private_cues)
    )
    allow_openrouter_private = os.getenv("JARVIS_ALLOW_OPENROUTER_PRIVATE", "0").strip() == "1"
    allow_openrouter = (not privacy_sensitive) or allow_openrouter_private
    allow_groq = not privacy_sensitive

    if force_tier is not None:
        return TaskClassification(
            tier=force_tier,
            privacy_sensitive=privacy_sensitive,
            allow_openrouter=allow_openrouter,
            reason=f"forced:{force_tier.value}",
            allow_groq=allow_groq,
        )

    # 2. Code / Complex tier detection
    code_cues = (
        "python", "script", "refactor", "debug", "fix bug", "traceback", "compile",
        "execute_autonomous_task", "pptx", "openpyxl", "pandas",
        "برمج", "سكربت", "كود", "أصلح", "اصلح", "صحح", "أنشئ جدول", "توليد كود",
    )
    multi_step_cues = (
        "step by step", "and then", "after that", "compare",
        "ثم", "بعد ذلك", "بعدها", "خطوة بخطوة", "قارن",
    )
    if (tools & _CODE_TOOLS) or any(cue in text for cue in code_cues) or sum(c in text for c in multi_step_cues) >= 2:
        return TaskClassification(
            tier=TaskTier.CODE,
            privacy_sensitive=privacy_sensitive,
            allow_openrouter=allow_openrouter,
            reason="code_or_multistep",
            allow_groq=allow_groq,
        )

    # 3. Explicit Routine tier: only when tools are strictly routine OR clear routine cues exist
    if tools and tools.issubset(OPENROUTER_ROUTINE_TOOLS) and any(cue in text for cue in _ROUTINE_CUES):
        return TaskClassification(
            tier=TaskTier.ROUTINE,
            privacy_sensitive=privacy_sensitive,
            allow_openrouter=allow_openrouter,
            reason="routine_tools",
            allow_groq=allow_groq,
        )

    if not privacy_sensitive and any(cue in text for cue in _ROUTINE_CUES) and len(text.split()) <= 24:
        return TaskClassification(
            tier=TaskTier.ROUTINE,
            privacy_sensitive=privacy_sensitive,
            allow_openrouter=allow_openrouter,
            reason="routine_cues",
            allow_groq=allow_groq,
        )

    # 4. Default when uncertain: GENERAL on Gemini
    return TaskClassification(
        tier=TaskTier.GENERAL,
        privacy_sensitive=privacy_sensitive,
        allow_openrouter=allow_openrouter,
        reason="default_general",
        allow_groq=allow_groq,
    )


def classify_api_error(error_text: str, status_code: int | None = None) -> ErrorKind:
    """Distinguish 401/403 invalid key, 429 daily quota, 429 per-minute rate limit, and unavailable models."""
    msg = str(error_text or "").lower()
    if status_code in (401, 403) or any(
        term in msg for term in ("401", "api_key_invalid", "invalid api key", "unauthorized", "permission_denied")
    ):
        return ErrorKind.INVALID_KEY

    is_429 = status_code == 429 or any(
        term in msg for term in ("429", "resource_exhausted", "quota", "rate limit", "rate_limit", "too many requests")
    )
    if is_429:
        if any(term in msg for term in ("per_day", "per day", "daily", "rpd", "requests per day", "limit: 20")):
            return ErrorKind.RATE_LIMIT_DAY
        return ErrorKind.RATE_LIMIT_MINUTE

    if status_code in (404, 503, 504) or any(
        term in msg for term in ("404", "503", "504", "not_found", "unavailable", "high demand", "overloaded", "deadline_exceeded", "deadline expired", "timed out")
    ):
        return ErrorKind.MODEL_UNAVAILABLE

    return ErrorKind.TRANSIENT


def seconds_until_next_day_pt(now: float | None = None) -> float:
    """Return seconds until next midnight in America/Los_Angeles (Google AI Studio daily reset)."""
    current = dt.datetime.fromtimestamp(time.time() if now is None else now, tz=PACIFIC_TZ)
    tomorrow = (current + dt.timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    return max(60.0, (tomorrow - current).total_seconds())


class QuotaManager:
    """Thread-safe, persistent per-(provider, model, key_index) health & routing manager."""

    def __init__(self, state_file: Path | None = None, now: float | None = None) -> None:
        self._lock = threading.Lock()
        self._state_file = state_file or QUOTA_STATE_FILE
        self._health: dict[tuple[str, str, int], KeyModelHealth] = {}
        self._invalid_keys: set[tuple[str, int]] = set()
        self._sticky_key_idx: dict[str, int] = {}
        self._load_state(now=now)

    def _load_state(self, now: float | None = None) -> None:
        try:
            if not self._state_file.is_file():
                return
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            current_time = time.time() if now is None else now
            for item in data.get("invalid_keys", []):
                if isinstance(item, list) and len(item) == 2:
                    self._invalid_keys.add((str(item[0]), int(item[1])))
            for row in data.get("health", []):
                if not isinstance(row, dict):
                    continue
                prov = str(row.get("provider", ""))
                model = str(row.get("model", ""))
                idx = int(row.get("key_index", 0))
                status = str(row.get("status", "ready"))
                cooldown = row.get("cooldown_until", 0.0)
                cooldown_val = float("inf") if cooldown == "inf" else float(cooldown or 0.0)
                if status in ("cooldown_minute", "exhausted_today") and cooldown_val <= current_time:
                    status = "ready"
                    cooldown_val = 0.0
                self._health[(prov, model, idx)] = KeyModelHealth(
                    provider=prov,
                    model=model,
                    key_index=idx,
                    status=status,
                    cooldown_until=cooldown_val,
                    requests=int(row.get("requests", 0)),
                    errors=int(row.get("errors", 0)),
                    last_error=str(row.get("last_error", ""))[:240],
                )
        except Exception:
            pass

    def _save_state_unlocked(self) -> None:
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "updated_at": time.time(),
                "invalid_keys": [[p, idx] for (p, idx) in sorted(self._invalid_keys)],
                "health": [
                    {
                        "provider": e.provider,
                        "model": e.model,
                        "key_index": e.key_index,
                        "status": e.status,
                        "cooldown_until": "inf" if e.cooldown_until == float("inf") else e.cooldown_until,
                        "requests": e.requests,
                        "errors": e.errors,
                        "last_error": e.last_error,
                    }
                    for e in self._health.values()
                ],
            }
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._state_file)
        except Exception:
            pass

    def _entry(self, provider: str, model: str, key_index: int) -> KeyModelHealth:
        k = (provider, model, key_index)
        if k not in self._health:
            self._health[k] = KeyModelHealth(provider=provider, model=model, key_index=key_index)
        return self._health[k]

    def is_available(self, provider: str, model: str, key_index: int, now: float | None = None) -> bool:
        t = time.time() if now is None else now
        with self._lock:
            if (provider, key_index) in self._invalid_keys:
                return False
            entry = self._health.get((provider, model, key_index))
            if entry is None:
                return True
            if entry.status == "invalid_401":
                return False
            if entry.cooldown_until > t:
                return False
            if entry.status != "ready" and entry.cooldown_until <= t:
                entry.status = "ready"
            return True

    def record_success(self, provider: str, model: str, key_index: int) -> None:
        with self._lock:
            entry = self._entry(provider, model, key_index)
            entry.requests += 1
            entry.status = "ready"
            entry.cooldown_until = 0.0
            self._sticky_key_idx[provider] = key_index
            self._save_state_unlocked()

    def record_failure(
        self,
        provider: str,
        model: str,
        key_index: int,
        error_text: str,
        status_code: int | None = None,
        now: float | None = None,
    ) -> ErrorKind:
        t = time.time() if now is None else now
        kind = classify_api_error(error_text, status_code=status_code)
        with self._lock:
            entry = self._entry(provider, model, key_index)
            entry.requests += 1
            entry.errors += 1
            entry.last_error = str(error_text)[:240]

            if kind == ErrorKind.INVALID_KEY:
                entry.status = "invalid_401"
                entry.cooldown_until = float("inf")
                self._invalid_keys.add((provider, key_index))
            elif kind == ErrorKind.RATE_LIMIT_DAY:
                entry.status = "exhausted_today"
                entry.cooldown_until = t + seconds_until_next_day_pt(t)
            elif kind == ErrorKind.RATE_LIMIT_MINUTE:
                entry.status = "cooldown_minute"
                entry.cooldown_until = t + 60.0
            elif kind == ErrorKind.MODEL_UNAVAILABLE:
                entry.status = "cooldown_minute"
                entry.cooldown_until = t + 300.0
            else:
                entry.status = "cooldown_minute"
                entry.cooldown_until = t + 15.0
            self._save_state_unlocked()
        return kind

    def _ordered_key_indices(self, provider: str, total_keys: int, purpose: str) -> list[int]:
        if total_keys <= 0:
            return []
        if total_keys == 1:
            return [0]
        if provider == "Gemini" and purpose != "live_voice":
            start = 1
        else:
            start = self._sticky_key_idx.get(provider, 0) % total_keys
        return [(start + offset) % total_keys for offset in range(total_keys)]

    def _models_for_provider(self, provider: str, tier: TaskTier) -> list[str]:
        if provider == "Gemini":
            if tier == TaskTier.CODE:
                candidates = [MODEL_ROLE_TASK, *MODEL_ROLE_TASK_FALLBACKS, MODEL_ROLE_FAST_TOOLS]
            elif tier == TaskTier.GENERAL:
                candidates = [MODEL_ROLE_FAST_TOOLS, "gemini-3-flash-preview", MODEL_ROLE_TASK, *MODEL_ROLE_FAST_TOOLS_FALLBACKS]
            else:
                candidates = [MODEL_ROLE_FAST_TOOLS, *MODEL_ROLE_FAST_TOOLS_FALLBACKS]
            return list(dict.fromkeys(m for m in candidates if m))

        if provider == "Groq":
            from modules.core.key_pool_manager import get_cached_groq_models

            if tier == TaskTier.ROUTINE:
                defaults = ["llama-3.1-8b-instant", "llama-3.3-70b-versatile"]
            else:
                defaults = [
                    "llama-3.3-70b-versatile",
                    "qwen/qwen3-32b",
                    "openai/gpt-oss-120b",
                ]
            return list(dict.fromkeys([
                *GROQ_TASK_MODELS,
                *get_cached_groq_models(),
                *defaults,
            ]))

        configured = [m for m in OPENROUTER_TASK_MODELS if m]
        if tier == TaskTier.CODE:
            defaults = [
                "nvidia/nemotron-3-super-120b-a12b:free",
                "cohere/north-mini-code:free",
                "google/gemma-4-31b-it:free",
            ]
        elif tier == TaskTier.GENERAL:
            defaults = [
                "google/gemma-4-31b-it:free",
                "nvidia/nemotron-3.5-lightning:free",
            ]
        else:
            defaults = [
                "nvidia/nemotron-3.5-lightning:free",
                "google/gemma-4-26b-a4b-it:free",
            ]
        return list(dict.fromkeys([*configured, *defaults] if configured else defaults))

    def plan_routes(
        self,
        classification: TaskClassification,
        *,
        purpose: str = "task",
        gemini_keys: list[str] | None = None,
        openrouter_keys: list[str] | None = None,
        groq_keys: list[str] | None = None,
        max_routes_per_provider: int = 8,
    ) -> list[PlannedRoute]:
        """Build ordered list of healthy (provider, model, key) routes."""
        g_keys = get_api_keys() if gemini_keys is None else gemini_keys
        or_keys = get_openrouter_api_keys() if openrouter_keys is None else openrouter_keys
        gr_keys = get_groq_api_keys() if groq_keys is None else groq_keys

        # Sensitive requests stay on Gemini; approved OpenRouter emergency
        # routing is handled separately by plan_openrouter_emergency_routes.
        configured_order = [
            p.casefold() for p in TASK_PROVIDER_ORDER
            if p.casefold() in {"gemini", "openrouter", "groq"}
        ]
        configured_order = list(dict.fromkeys(configured_order))
        if classification.privacy_sensitive:
            providers = ["gemini"]
        elif classification.tier == TaskTier.ROUTINE and classification.allow_openrouter and configured_order:
            providers = configured_order
        elif configured_order:
            providers = ["gemini", "openrouter"]
        else:
            providers = ["gemini", "openrouter"]

        if not classification.allow_openrouter:
            providers = [p for p in providers if p != "openrouter"]
        groq_allowed = classification.allow_groq and not classification.privacy_sensitive
        if not groq_allowed:
            providers = [p for p in providers if p != "groq"]
        elif gr_keys:
            raw_order = [str(p).casefold() for p in TASK_PROVIDER_ORDER]
            auto_order = not raw_order or raw_order == ["auto"]
            gemini_position = configured_order.index("gemini") if "gemini" in configured_order else len(configured_order)
            groq_position = configured_order.index("groq") if "groq" in configured_order else len(configured_order)
            if auto_order or groq_position < gemini_position:
                providers = ["groq", *[provider for provider in providers if provider != "groq"]]
            elif "groq" not in providers:
                providers.append("groq")

        routes: list[PlannedRoute] = []
        now = time.time()
        for prov_lower in providers:
            provider = {"gemini": "Gemini", "openrouter": "OpenRouter", "groq": "Groq"}[prov_lower]
            keys = {"Gemini": g_keys, "OpenRouter": or_keys, "Groq": gr_keys}[provider]
            if not keys:
                continue
            models = self._models_for_provider(provider, classification.tier)
            key_order = self._ordered_key_indices(provider, len(keys), purpose)
            provider_routes: list[PlannedRoute] = []
            for model in models:
                for idx in key_order:
                    if self.is_available(provider, model, idx, now=now):
                        provider_routes.append(
                            PlannedRoute(
                                provider=provider,
                                model=model,
                                key=keys[idx],
                                key_index=idx,
                                tier=classification.tier,
                                reason=f"{classification.reason}->{provider}:{model}:k{idx}",
                            )
                        )
            routes.extend(provider_routes[:max_routes_per_provider])
        return routes

    def plan_openrouter_emergency_routes(
        self,
        classification: TaskClassification,
        *,
        openrouter_keys: list[str] | None = None,
        max_routes: int = 6,
    ) -> list[PlannedRoute]:
        """Plan healthy OpenRouter routes for a user-approved emergency fallback."""
        keys = get_openrouter_api_keys() if openrouter_keys is None else openrouter_keys
        if not keys or max_routes <= 0:
            return []
        routes: list[PlannedRoute] = []
        now = time.time()
        for model in self._models_for_provider("OpenRouter", classification.tier):
            for key_index in self._ordered_key_indices("OpenRouter", len(keys), "task"):
                if self.is_available("OpenRouter", model, key_index, now=now):
                    routes.append(
                        PlannedRoute(
                            provider="OpenRouter",
                            model=model,
                            key=keys[key_index],
                            key_index=key_index,
                            tier=classification.tier,
                            reason=f"{classification.reason}->OpenRouter:{model}:k{key_index}:approved_emergency",
                        )
                    )
                    if len(routes) >= max_routes:
                        return routes
        return routes

    def log_route_event(
        self,
        *,
        purpose: str,
        classification: TaskClassification,
        provider: str,
        model: str,
        key_index: int,
        outcome: str,
        reason: str = "",
        latency_ms: float | None = None,
    ) -> None:
        """Append one non-secret routing event to work/routing_log.jsonl (never logs task text or API keys)."""
        try:
            ROUTING_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            row = {
                "ts": dt.datetime.now().isoformat(),
                "purpose": purpose,
                "tier": classification.tier.value,
                "privacy_sensitive": classification.privacy_sensitive,
                "provider": provider,
                "model": model,
                "key_index": key_index,
                "outcome": outcome,
                "reason": str(reason)[:240],
                "latency_ms": round(latency_ms, 1) if latency_ms is not None else None,
            }
            with open(ROUTING_LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def get_quota_snapshot(self) -> list[dict[str, Any]]:
        """Return safe status summary (without raw keys) for Overview UI."""
        now = time.time()
        with self._lock:
            rows = []
            for entry in self._health.values():
                rem = 0
                if entry.cooldown_until == float("inf"):
                    rem = -1
                elif entry.cooldown_until > now:
                    rem = int(entry.cooldown_until - now)
                rows.append({
                    "provider": entry.provider,
                    "model": entry.model,
                    "key_index": entry.key_index,
                    "status": entry.status if (rem != 0 or entry.status == "ready") else "ready",
                    "cooldown_remaining_s": rem,
                    "requests": entry.requests,
                    "errors": entry.errors,
                    "last_error": entry.last_error,
                })
            return rows


_QUOTA_MANAGER = QuotaManager()


def get_quota_manager() -> QuotaManager:
    return _QUOTA_MANAGER
