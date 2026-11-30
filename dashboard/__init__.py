"""
dashboard package - modular components of phone_dashboard.py.
"""
from dashboard.gemini_pool import ClientPool, RequestLimiter, get_api_keys
from dashboard.tts import generate_neural_tts
from dashboard.ai_handler import (
    run_phone_turn, _detect_discord_voice_request,
    _detect_discord_live_voice_request, _phone_progress,
)
from dashboard.settings import (
    _load_settings, _save_settings, DEFAULT_PROFILE, DEFAULT_TOOL_STATE,
    PROFILE_PRESETS, PROFILE_NAMES, PERMISSION_MODES, INPUT_MODES, AVAILABLE_PTT_KEYS,
)
from dashboard.devices import (
    _device_registry, _save_device_registry, _token_hash, PHONE_SYSTEM_INSTRUCTION,
)

__all__ = [
    "ClientPool", "RequestLimiter", "get_api_keys",
    "generate_neural_tts",
    "run_phone_turn", "_detect_discord_voice_request", "_detect_discord_live_voice_request", "_phone_progress",
    "_load_settings", "_save_settings", "DEFAULT_PROFILE", "DEFAULT_TOOL_STATE",
    "PROFILE_PRESETS", "PROFILE_NAMES", "PERMISSION_MODES", "INPUT_MODES", "AVAILABLE_PTT_KEYS",
    "_device_registry", "_save_device_registry", "_token_hash", "PHONE_SYSTEM_INSTRUCTION",
]
