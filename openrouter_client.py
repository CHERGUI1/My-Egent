"""
OpenRouter Fallback & Reasoning Client for JARVIS.
Allows JARVIS to seamlessly fall back to OpenRouter free models if Gemini hits quota limits,
or to invoke high-capability reasoning models on demand.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any, Generator

import httpx
from dotenv import load_dotenv
from config import get_openrouter_api_keys
from model_activity import set_active_model

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

DEFAULT_MODEL = os.getenv("OPENROUTER_MODEL", "nvidia/nemotron-3.5-lightning:free")

FREE_MODELS_POOL = [
    "nvidia/nemotron-3.5-lightning:free",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
    "nvidia/nemotron-3-super-120b-a12b:free",
    "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free",
    "cohere/north-mini-code:free",
]


def analyze_image_openrouter(
    prompt: str,
    image_bytes: bytes,
    mime_type: str = "image/png",
    *,
    task: str = "screen vision",
    exclude_models: set[str] | None = None,
) -> tuple[str, str]:
    """Try configured vision model IDs in order and report the model used."""
    api_keys = get_openrouter_api_keys()
    if not api_keys:
        raise ValueError("OPENROUTER_API_KEY is not configured")
    free_fallbacks = (
        "nvidia/nemotron-3.5-super-vl:free",
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
        "google/gemma-4-31b-it:free",
    )
    configured = os.getenv(
        "OPENROUTER_VISION_MODELS",
        ",".join(free_fallbacks),
    )
    model_candidates = [item.strip() for item in configured.split(",") if item.strip().endswith(":free")]
    if not model_candidates:
        model_candidates = list(free_fallbacks)
    excluded = {str(item).strip() for item in (exclude_models or set())}
    model_candidates = [item for item in model_candidates if item not in excluded]
    if not model_candidates:
        raise RuntimeError("No independent OpenRouter vision model remains for verification")
    image_url = f"data:{mime_type};base64,{base64.b64encode(image_bytes).decode('ascii')}"
    last_error = None
    for target_model in model_candidates:
        for key in api_keys:
            try:
                set_active_model("OpenRouter", target_model, task)
                response = httpx.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "X-Title": "JARVIS"},
                    json={"model": target_model, "messages": [{"role": "user", "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ]}], "max_tokens": 1200},
                    timeout=45.0,
                )
                if response.is_error:
                    last_error = f"Model {target_model} failed ({response.status_code})"
                    continue
                text = response.json()["choices"][0]["message"].get("content", "")
                if text and str(text).strip():
                    set_active_model("OpenRouter", target_model, task, "completed")
                    return str(text).strip(), target_model
                last_error = f"Model {target_model} returned an empty response"
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
    set_active_model("OpenRouter", model_candidates[0], task, "failed")
    raise RuntimeError(f"OpenRouter vision fallback failed: {last_error or 'no compatible model configured'}")

def query_openrouter(
    prompt: str,
    system_instruction: str = "You are JARVIS, a sophisticated AI assistant.",
    model: str | None = None,
    timeout: float = 30.0,
    task: str = "text",
) -> str:
    """Queries OpenRouter using free models with automatic pool failover."""
    api_keys = get_openrouter_api_keys()
    if not api_keys:
        raise ValueError("OPENROUTER_API_KEY is not set in .env")

    models_to_try = [model] if model else FREE_MODELS_POOL

    headers = {
        "HTTP-Referer": "https://github.com/user/jarvis",
        "X-Title": "JARVIS Voice Assistant",
    }

    last_error = None
    for target_model in models_to_try:
        if not target_model:
            continue
        for api_key in api_keys:
            try:
                set_active_model("OpenRouter", target_model, task)
                payload = {
                    "model": target_model,
                    "messages": [
                        {"role": "system", "content": system_instruction},
                        {"role": "user", "content": prompt},
                    ],
                }
                key_headers = {**headers, "Authorization": f"Bearer {api_key}"}
                with httpx.Client(timeout=timeout) as client:
                    resp = client.post(
                        "https://openrouter.ai/api/v1/chat/completions",
                        headers=key_headers,
                        json=payload,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        result = data["choices"][0]["message"]["content"]
                        set_active_model("OpenRouter", target_model, task, "completed")
                        return result
                    elif resp.status_code == 429:
                        last_error = f"Model {target_model} rate limited (429)"
                        continue
                    else:
                        last_error = f"Model {target_model} error {resp.status_code}"
            except Exception as exc:
                last_error = str(exc)
                continue

    set_active_model("OpenRouter", models_to_try[-1] if models_to_try else "", task, "failed")
    raise RuntimeError(f"OpenRouter all free models failed. Last error: {last_error}")

if __name__ == "__main__":
    print("[*] Testing OpenRouter fallback engine...")
    try:
        reply = query_openrouter("State status in 5 words.")
        print("[SUCCESS] Response:", reply)
    except Exception as e:
        print("[FAIL]:", e)
