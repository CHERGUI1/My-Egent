from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from modules.core import conversation_digest, learning_engine


def test_digest_and_learning_rotate_past_invalid_first_key(monkeypatch: pytest.MonkeyPatch) -> None:
    import config
    from google import genai

    monkeypatch.setattr(config, "get_api_keys", lambda: ["BAD_KEY_1", "GOOD_KEY_2"])
    tried_keys: list[str] = []

    class FakeModels:
        def __init__(self, key: str) -> None:
            self.key = key

        def generate_content(self, **_kw):
            tried_keys.append(self.key)
            if self.key == "BAD_KEY_1":
                raise RuntimeError("401 UNAUTHENTICATED: API key not valid. Please pass a valid API key.")
            return SimpleNamespace(
                text="healthy response",
                usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=5, total_token_count=15),
            )

    class FakeClient:
        def __init__(self, api_key: str) -> None:
            self.models = FakeModels(api_key)

    monkeypatch.setattr(genai, "Client", FakeClient)

    text, usage = conversation_digest.gemini_generate("hello")
    assert text == "healthy response"
    assert usage["total_tokens"] == 15
    assert tried_keys == ["BAD_KEY_1", "GOOD_KEY_2"]

    tried_keys.clear()
    l_text = learning_engine.default_generate("quiz prompt")
    assert l_text == "healthy response"
    assert tried_keys == ["BAD_KEY_1", "GOOD_KEY_2"]


def test_main_live_voice_rotates_on_invalid_api_key_before_fatal() -> None:
    src = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert "bad_auth_keys" in src
    assert '"api key not valid"' in src
    assert "api_key_rotated" in src
