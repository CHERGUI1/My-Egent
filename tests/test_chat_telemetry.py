import json
from types import SimpleNamespace

from google.genai import types

from dashboard import ai_handler


class _FakeLedger:
    class _Task:
        id = "test-task"

    def create(self, *args, **kwargs):
        return self._Task()

    def update(self, *args, **kwargs):
        pass

    def event(self, *args, **kwargs):
        pass


class _FakeClient:
    class _Models:
        def __init__(self, response):
            self.response = response
            self.config = None

        def generate_content(self, **kwargs):
            self.config = kwargs["config"]
            return self.response

    def __init__(self, response):
        self.models = self._Models(response)


class _FakePool:
    keys = ["not-a-real-key"]

    def __init__(self, client):
        self.client = client

    def get_client(self):
        return self.client, 0

    def mark_success(self, idx):
        pass


class _FailOncePool(_FakePool):
    keys = ["not-a-real-key", "also-not-a-real-key"]

    def __init__(self, client):
        super().__init__(client)
        self.index = 0

    def get_client(self):
        self.index += 1
        return self.client, min(self.index - 1, 1)

    def rotate_on_error(self, idx):
        pass


class _FailOnceClient(_FakeClient):
    def __init__(self, response):
        super().__init__(response)
        self.calls = 0


def test_chat_telemetry_records_429_retry(monkeypatch, tmp_path):
    log = tmp_path / "chat_requests.jsonl"
    response = SimpleNamespace(
        candidates=[SimpleNamespace(content=types.Content(role="model", parts=[types.Part(text="Hello")]))],
        text="Hello",
        function_calls=[],
    )
    client = _FailOnceClient(response)

    def generate_content(**kwargs):
        client.models.config = kwargs["config"]
        client.calls += 1
        if client.calls == 1:
            raise RuntimeError("429 quota exhausted")
        return response

    client.models.generate_content = generate_content
    monkeypatch.setattr(ai_handler, "_CHAT_LOG", log)
    monkeypatch.setattr(ai_handler, "PHONE_TOOLS", [{"function_declarations": [{"name": "delegate_task", "parameters": {}}]}])
    monkeypatch.setattr(ai_handler, "_ledger", lambda: _FakeLedger())
    monkeypatch.setattr(ai_handler, "_phone_progress", lambda message: None)
    monkeypatch.setattr(ai_handler, "register_user_transcript", lambda text: None)

    assert ai_handler.run_phone_turn(_FailOncePool(client), "gemini-test", "hello") == "Hello"
    row = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert row["attempt_count"] == 2
    assert row["attempts"][0]["retry_reason"] == "429"
    assert row["attempts"][1]["retry_reason"] == ""
    assert row["attempts"][1]["key_index"] == 2


def test_chat_turn_logs_metrics_and_only_sends_compact_tool_set(monkeypatch, tmp_path):
    log = tmp_path / "chat_requests.jsonl"
    response = SimpleNamespace(
        candidates=[SimpleNamespace(content=types.Content(role="model", parts=[types.Part(text="Hello")]))],
        text="Hello",
        function_calls=[],
    )
    client = _FakeClient(response)
    monkeypatch.setattr(ai_handler, "_CHAT_LOG", log)
    monkeypatch.setattr(ai_handler, "PHONE_TOOLS", [{"function_declarations": [
        {"name": "delegate_task", "parameters": {"type": "OBJECT"}},
        {"name": "get_current_time", "parameters": {"type": "OBJECT"}},
        {"name": "manage_file", "parameters": {"type": "OBJECT"}},
        {"name": "browser_control", "parameters": {"type": "OBJECT"}},
    ]}])
    monkeypatch.setattr(ai_handler, "_ledger", lambda: _FakeLedger())
    monkeypatch.setattr(ai_handler, "_phone_progress", lambda message: None)
    monkeypatch.setattr(ai_handler, "register_user_transcript", lambda text: None)

    result = ai_handler.run_phone_turn(_FakePool(client), "gemini-test", "hello")

    assert result == "Hello"
    names = [decl.name for group in client.models.config.tools for decl in group.function_declarations]
    assert names == ["delegate_task", "get_current_time"]
    row = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert row["provider"] == "Gemini"
    assert row["model"] == "gemini-test"
    assert row["key_index"] == 1
    assert row["attempt_count"] == 1
    assert row["attempts"][0]["result"] == "ok"
    assert row["pre_send_ms"] >= 0
    assert row["model_ms"] >= 0
    assert row["tools_ms"] == 0
    assert row["request_tokens_estimate"] > 0
    assert row["tool_count"] == 2
    assert row["tool_schema_bytes"] > 0
