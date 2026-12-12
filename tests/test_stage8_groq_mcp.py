from __future__ import annotations

import json
import http.client
import threading
from types import SimpleNamespace
from http.server import ThreadingHTTPServer

import pytest

import config
import mcp_bridge
import modules.core.key_pool_manager as key_pool
import modules.core.routing_manager as routing
import modules.core.task_orchestrator as orchestrator


def test_groq_key_pool_sentinel_and_validation(monkeypatch):
    secrets = {
        "GROQ_API_KEYS": "__EMPTY_POOL__",
        "GROQ_API_KEY": "gsk_1234567890123456",
    }
    monkeypatch.setattr(config, "get_secret", lambda name: secrets.get(name, ""))
    assert config.get_groq_api_keys() == []

    secrets["GROQ_API_KEYS"] = "gsk_1234567890123456,invalid,gsk_abcdefghijklmnop"
    assert config.get_groq_api_keys() == ["gsk_1234567890123456", "gsk_abcdefghijklmnop"]


def test_groq_model_discovery_uses_only_models_returned_for_account(monkeypatch, tmp_path):
    monkeypatch.setattr(key_pool, "_GROQ_MODEL_CACHE", tmp_path / "groq_models_cache.json")
    monkeypatch.setattr(
        key_pool.httpx,
        "get",
        lambda *args, **kwargs: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "data": [
                    {"id": "canopylabs/orpheus-v1-english"},
                    {"id": "canopylabs/orpheus-arabic-saudi"},
                    {"id": "allam-2-7b"},
                    {"id": "whisper-large-v3"},
                    {"id": "llama-3.1-8b-instant"},
                    {"id": "llama-4-scout"},
                    {"id": "qwen/qwen3-32b"},
                    {"id": "guard-llama"},
                ]
            },
        ),
    )
    models, error = key_pool.discover_groq_models("gsk_fake_key_123456", force_refresh=True)
    assert models == ["llama-3.1-8b-instant", "llama-4-scout", "qwen/qwen3-32b"]
    assert not any("orpheus" in model for model in models)
    assert "allam-2-7b" not in models
    assert error is None
    assert json.loads((tmp_path / "groq_models_cache.json").read_text())["models"] == models


def test_groq_model_discovery_never_falls_back_to_hardcoded_models(monkeypatch, tmp_path):
    monkeypatch.setattr(key_pool, "_GROQ_MODEL_CACHE", tmp_path / "groq_models_cache.json")
    monkeypatch.setattr(
        key_pool.httpx,
        "get",
        lambda *args, **kwargs: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"data": [{"id": "whisper-large-v3"}, {"id": "guard-llama"}]},
        ),
    )
    models, error = key_pool.discover_groq_models("gsk_fake_key_123456", force_refresh=True)
    assert models == []
    assert error == "no_chat_models"


def test_groq_cached_audio_models_are_filtered_before_routing(monkeypatch, tmp_path):
    cache_path = tmp_path / "groq_models_cache.json"
    cache_path.write_text(json.dumps({
        "fetched_at": key_pool.time.time(),
        "models": ["canopylabs/orpheus-v1-english", "allam-2-7b", "openai/gpt-oss-120b"],
    }), encoding="utf-8")
    monkeypatch.setattr(key_pool, "_GROQ_MODEL_CACHE", cache_path)

    models, error = key_pool.discover_groq_models("gsk_fake_key_123456")

    assert models == ["openai/gpt-oss-120b"]
    assert error is None


def test_groq_key_test_records_quota_and_returns_discovered_models(monkeypatch):
    class Quota:
        success = None

        def record_success(self, provider, model, key_index):
            self.success = (provider, model, key_index)

        def record_failure(self, *args, **kwargs):
            raise AssertionError("A successful Groq probe must not record a failure.")

    raw_key = "gsk_fake_key_123456"
    quota = Quota()
    monkeypatch.setattr(key_pool, "get_groq_api_keys", lambda: [raw_key])
    monkeypatch.setattr(key_pool, "_get_quota_manager", lambda: quota)
    monkeypatch.setattr(key_pool, "discover_groq_models", lambda *_args, **_kwargs: (["qwen/qwen3-32b"], None))
    monkeypatch.setattr(
        key_pool.httpx,
        "post",
        lambda *args, **kwargs: SimpleNamespace(raise_for_status=lambda: None),
    )
    result = key_pool.test_provider_key("groq", key_pool.key_id_for(raw_key))
    assert result["ok"] and result["discovered_models"] == ["qwen/qwen3-32b"]
    assert quota.success == ("Groq", "qwen/qwen3-32b", 0)


def test_groq_is_first_for_auto_while_private_messages_stay_gemini_only(monkeypatch, tmp_path):
    monkeypatch.setattr(routing, "TASK_PROVIDER_ORDER", ("auto",))
    monkeypatch.setattr(key_pool, "_GROQ_MODEL_CACHE", tmp_path / "no-cache.json")
    monkeypatch.setattr(key_pool, "discover_groq_models", lambda *_args, **_kwargs: (["llama-4-scout"], None))
    quota = routing.QuotaManager(state_file=tmp_path / "quota.json")
    public = routing.classify_task("Write a Python algorithm to sort records.")
    routes = quota.plan_routes(
        public,
        gemini_keys=["AIzaFakeGeminiKey"],
        openrouter_keys=["sk-or-fake"],
        groq_keys=["gsk_fake_groq_key"],
    )
    assert routes[0].provider == "Groq"
    assert all(route.provider != "OpenRouter" for route in routes)

    unprotected_file = routing.classify_task("Read my local file", selected_tools={"read_text_file"})
    assert unprotected_file.privacy_sensitive is False
    assert unprotected_file.allow_groq is True

    private = routing.classify_task("Read my private WhatsApp chat", selected_tools={"read_whatsapp_chat"})
    assert private.privacy_sensitive
    assert private.allow_groq is False
    private_routes = quota.plan_routes(
        private,
        gemini_keys=["AIzaFakeGeminiKey"],
        openrouter_keys=["sk-or-fake"],
        groq_keys=["gsk_fake_groq_key"],
    )
    assert {route.provider for route in private_routes} == {"Gemini"}


def test_groq_runner_uses_shared_openai_compatible_path(monkeypatch):
    payloads = []

    def fake_post(url, *, headers, json, timeout):
        payloads.append((url, headers, json, timeout))
        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {"choices": [{"message": {"content": "Ready."}}]},
        )

    monkeypatch.setattr(orchestrator.httpx, "post", fake_post)
    route = orchestrator.Route("Groq", "qwen/qwen3-32b", "gsk_fake", 0)
    result = orchestrator._run_groq(
        route,
        "Summarize public API documentation.",
        "Personal context: concise tone. Protected path: work\\private.txt. Credential gsk_abcdefghijklmnopqrstuvwxyz123456",
        [{"name": "mcp_context7_get-library-docs", "parameters": {"type": "OBJECT", "properties": {}}}],
        {"mcp_context7_get-library-docs"},
    )
    assert len(payloads) == 1
    url, headers, body, timeout = payloads[0]
    assert url == "https://api.groq.com/openai/v1/chat/completions"
    assert headers["Authorization"] == "Bearer gsk_fake"
    assert body["tools"][0]["function"]["name"] == "mcp_context7_get-library-docs"
    assert "Personal context: concise tone." in body["messages"][0]["content"]
    assert "work\\private.txt" not in body["messages"][0]["content"]
    assert "gsk_abcdefghijklmnopqrstuvwxyz123456" not in body["messages"][0]["content"]
    assert "[PROTECTED_PATH]" in body["messages"][0]["content"]
    assert "[REDACTED]" in body["messages"][0]["content"]
    assert timeout == 15.0
    assert isinstance(result, dict)


def test_run_task_uses_groq_and_logs_real_success(monkeypatch, tmp_path):
    monkeypatch.setattr(routing, "ROUTING_LOG_FILE", tmp_path / "routing_log.jsonl")
    monkeypatch.setattr(routing, "TASK_PROVIDER_ORDER", ("auto",))
    quota = routing.QuotaManager(state_file=tmp_path / "quota.json")
    monkeypatch.setattr(routing, "_QUOTA_MANAGER", quota)
    monkeypatch.setattr(routing, "get_api_keys", lambda: [])
    monkeypatch.setattr(routing, "get_groq_api_keys", lambda: ["gsk_fake_groq_key"])
    monkeypatch.setattr(routing, "get_openrouter_api_keys", lambda: [])
    monkeypatch.setattr(orchestrator, "get_api_keys", lambda: [])
    monkeypatch.setattr(orchestrator, "get_groq_api_keys", lambda: ["gsk_fake_groq_key"])
    monkeypatch.setattr(orchestrator, "get_openrouter_api_keys", lambda: [])
    monkeypatch.setattr(key_pool, "discover_groq_models", lambda *_args, **_kwargs: (["llama-4-scout"], None))
    monkeypatch.setattr(orchestrator, "_selected_tool_declarations", lambda _task: ([], set()))
    monkeypatch.setattr(orchestrator, "recent_context", lambda **_kwargs: "I prefer concise explanations.")
    monkeypatch.setattr(orchestrator, "recent_dialogue_context", lambda **_kwargs: "We discussed the project yesterday.")

    sent = []
    monkeypatch.setattr(
        orchestrator.httpx,
        "post",
        lambda _url, *, json, **_kwargs: (
            sent.append(json)
            or SimpleNamespace(
                status_code=200,
                text="",
            headers={
                "x-ratelimit-limit-requests": "30",
                "x-ratelimit-remaining-requests": "29",
                "x-ratelimit-reset-requests": "1m",
            },
                json=lambda: {"choices": [{"message": {"content": "The project plan has three stages."}}]},
            )
        ),
    )

    result = orchestrator.run_task("Summarize the project plan we discussed.")

    assert result["ok"] is True
    assert result["provider"] == "Groq"
    assert sent and "We discussed the project yesterday." in sent[0]["messages"][0]["content"]
    rows = [json.loads(line) for line in (tmp_path / "routing_log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(row["provider"] == "Groq" and row["outcome"] == "completed" for row in rows)
    api_call = next(row["groq_call"] for row in rows if row.get("outcome") == "api_call")
    assert api_call["input_tokens"] is None
    assert api_call["output_tokens"] is None
    assert api_call["rate_limit_headers"]["x-ratelimit-limit-requests"] == "30"


def test_groq_success_logs_usage_and_429_logs_headers_without_keys(monkeypatch, tmp_path):
    collected = []
    monkeypatch.setattr(
        orchestrator.httpx,
        "post",
        lambda *_args, **_kwargs: SimpleNamespace(
            status_code=200,
            text="",
            headers={"X-RateLimit-Limit-Tokens": "8000", "x-ratelimit-remaining-tokens": "1200", "x-ratelimit-reset-tokens": "2s"},
            json=lambda: {"usage": {"prompt_tokens": 321, "completion_tokens": 17}, "choices": [{"message": {"content": "ok"}}]},
        ),
    )
    route = orchestrator.Route("Groq", "openai/gpt-oss-20b", "gsk_fake", 0)
    orchestrator._run_groq(route, "Explain TCP.", "", [], set(), on_provider_call=collected.append)
    assert collected[0]["input_tokens"] == 321
    assert collected[0]["output_tokens"] == 17
    assert collected[0]["rate_limit_headers"]["x-ratelimit-reset-tokens"] == "2s"

    monkeypatch.setattr(
        orchestrator.httpx,
        "post",
        lambda *_args, **_kwargs: SimpleNamespace(
            status_code=429,
            text='{"error":"rate limit for gsk_fake_groq_secret_123456"}',
            headers={"x-ratelimit-limit-requests": "30", "x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "45s"},
            json=lambda: {},
        ),
    )
    with pytest.raises(RuntimeError):
        orchestrator._run_groq(route, "Explain TCP.", "", [], set(), on_provider_call=collected.append)
    failed = collected[-1]
    assert failed["http_status"] == 429
    assert failed["rate_limit_headers"]["x-ratelimit-remaining-requests"] == "0"
    assert "rate limit" in failed["error_detail"]
    assert "gsk_fake_groq_secret_123456" not in failed["error_detail"]


def test_awaiting_confirmation_route_log_identifies_gated_tool(monkeypatch, tmp_path):
    import tools

    monkeypatch.setattr(routing, "ROUTING_LOG_FILE", tmp_path / "routing_log.jsonl")
    monkeypatch.setattr(routing, "TASK_PROVIDER_ORDER", ("auto",))
    quota = routing.QuotaManager(state_file=tmp_path / "quota.json")
    monkeypatch.setattr(routing, "_QUOTA_MANAGER", quota)
    monkeypatch.setattr(routing, "get_api_keys", lambda: [])
    monkeypatch.setattr(routing, "get_groq_api_keys", lambda: ["gsk_fake_groq_key"])
    monkeypatch.setattr(routing, "get_openrouter_api_keys", lambda: [])
    monkeypatch.setattr(orchestrator, "get_api_keys", lambda: [])
    monkeypatch.setattr(orchestrator, "get_groq_api_keys", lambda: ["gsk_fake_groq_key"])
    monkeypatch.setattr(orchestrator, "get_openrouter_api_keys", lambda: [])
    monkeypatch.setattr(key_pool, "discover_groq_models", lambda *_args, **_kwargs: (["llama-4-scout"], None))
    monkeypatch.setattr(
        routing,
        "classify_task",
        lambda *_args, **_kwargs: routing.TaskClassification(
            tier=routing.TaskTier.GENERAL, privacy_sensitive=False,
            allow_openrouter=False, reason="test", allow_groq=True,
        ),
    )
    monkeypatch.setattr(
        orchestrator,
        "_selected_tool_declarations",
        lambda _task: ([{"name": "manage_file", "parameters": {}}], {"manage_file"}),
    )
    monkeypatch.setattr(orchestrator, "recent_context", lambda **_kwargs: "")
    monkeypatch.setattr(orchestrator, "recent_dialogue_context", lambda **_kwargs: "")
    monkeypatch.setattr(
        tools,
        "execute_tool",
        lambda *_args, **_kwargs: {
            "ok": False,
            "confirmation_required": True,
            "confirmation_token": "fake-token",
            "message": "Review in the panel.",
        },
    )
    monkeypatch.setattr(
        orchestrator.httpx,
        "post",
        lambda *_args, **_kwargs: SimpleNamespace(
            status_code=200,
            text="",
            headers={"x-ratelimit-remaining-requests": "29"},
            json=lambda: {
                "usage": {"prompt_tokens": 120, "completion_tokens": 8},
                "choices": [{"message": {"tool_calls": [{
                    "id": "call-1",
                    "function": {"name": "manage_file", "arguments": json.dumps({"action": "write", "path": "notes.txt", "text": "private body"})},
                }]}}],
            },
        ),
    )

    result = orchestrator.run_task("Write notes.txt")
    assert result["confirmation_required"] is True
    rows = [json.loads(line) for line in (tmp_path / "routing_log.jsonl").read_text(encoding="utf-8").splitlines()]
    pending = next(row for row in rows if row["outcome"] == "awaiting_confirmation")
    assert pending["confirmation_action"]["tool"] == "manage_file"
    assert pending["confirmation_action"]["arguments"]["action"] == "write"
    assert pending["confirmation_action"]["arguments"]["text"] == "[omitted from routing log]"


def test_groq_failure_is_logged_and_disclosed_when_gemini_completes(monkeypatch, tmp_path):
    monkeypatch.setattr(routing, "ROUTING_LOG_FILE", tmp_path / "routing_log.jsonl")
    monkeypatch.setattr(routing, "TASK_PROVIDER_ORDER", ("auto",))
    quota = routing.QuotaManager(state_file=tmp_path / "quota.json")
    monkeypatch.setattr(routing, "_QUOTA_MANAGER", quota)
    monkeypatch.setattr(routing, "get_api_keys", lambda: ["AIza_fake_gemini"])
    monkeypatch.setattr(routing, "get_groq_api_keys", lambda: ["gsk_fake_groq_key"])
    monkeypatch.setattr(routing, "get_openrouter_api_keys", lambda: [])
    monkeypatch.setattr(orchestrator, "get_api_keys", lambda: ["AIza_fake_gemini"])
    monkeypatch.setattr(orchestrator, "get_groq_api_keys", lambda: ["gsk_fake_groq_key"])
    monkeypatch.setattr(orchestrator, "get_openrouter_api_keys", lambda: [])
    monkeypatch.setattr(key_pool, "discover_groq_models", lambda *_args, **_kwargs: (["llama-4-scout"], None))
    monkeypatch.setattr(orchestrator, "_selected_tool_declarations", lambda _task: ([], set()))
    monkeypatch.setattr(orchestrator, "recent_context", lambda **_kwargs: "")
    monkeypatch.setattr(orchestrator, "recent_dialogue_context", lambda **_kwargs: "")

    def failing_groq(*_args, **_kwargs):
        return SimpleNamespace(status_code=503, text="service unavailable", json=lambda: {})

    monkeypatch.setattr(orchestrator.httpx, "post", failing_groq)

    class FakeGemini:
        class models:
            @staticmethod
            def generate_content(**_kwargs):
                return SimpleNamespace(function_calls=[], text="Gemini completed the task.", candidates=[])

    monkeypatch.setattr(orchestrator.genai, "Client", lambda **_kwargs: FakeGemini())

    result = orchestrator.run_task("Summarize our previous discussion.")

    assert result["ok"] is True
    assert result["provider"] == "Gemini"
    assert "Groq/llama-4-scout failed" in result["routing_notice"]
    rows = [json.loads(line) for line in (tmp_path / "routing_log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(row["provider"] == "Groq" and row["outcome"].startswith("error:") for row in rows)
    assert any(row["provider"] == "Gemini" and row["outcome"] == "completed" for row in rows)


def test_groq_account_without_chat_models_is_logged_and_disclosed(monkeypatch, tmp_path):
    monkeypatch.setattr(routing, "ROUTING_LOG_FILE", tmp_path / "routing_log.jsonl")
    monkeypatch.setattr(routing, "TASK_PROVIDER_ORDER", ("auto",))
    quota = routing.QuotaManager(state_file=tmp_path / "quota.json")
    monkeypatch.setattr(routing, "_QUOTA_MANAGER", quota)
    monkeypatch.setattr(routing, "get_api_keys", lambda: ["AIza_fake_gemini"])
    monkeypatch.setattr(routing, "get_groq_api_keys", lambda: ["gsk_fake_groq_key"])
    monkeypatch.setattr(routing, "get_openrouter_api_keys", lambda: [])
    monkeypatch.setattr(orchestrator, "get_api_keys", lambda: ["AIza_fake_gemini"])
    monkeypatch.setattr(orchestrator, "get_groq_api_keys", lambda: ["gsk_fake_groq_key"])
    monkeypatch.setattr(orchestrator, "get_openrouter_api_keys", lambda: [])
    monkeypatch.setattr(key_pool, "discover_groq_models", lambda *_args, **_kwargs: ([], "no_chat_models"))
    monkeypatch.setattr(orchestrator, "_selected_tool_declarations", lambda _task: ([], set()))
    monkeypatch.setattr(orchestrator, "recent_context", lambda **_kwargs: "")
    monkeypatch.setattr(orchestrator, "recent_dialogue_context", lambda **_kwargs: "")

    class FakeGemini:
        class models:
            @staticmethod
            def generate_content(**_kwargs):
                return SimpleNamespace(function_calls=[], text="Gemini completed the task.", candidates=[])

    monkeypatch.setattr(orchestrator.genai, "Client", lambda **_kwargs: FakeGemini())
    result = orchestrator.run_task("Summarize the public release notes.")

    assert result["ok"] is True
    assert result["provider"] == "Gemini"
    assert "Groq unavailable: account model discovery returned no_chat_models" in result["routing_notice"]
    rows = [json.loads(line) for line in (tmp_path / "routing_log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(row["provider"] == "Groq" and row["outcome"] == "unavailable:no_chat_models" for row in rows)


def test_mcp_server_validation_status_and_confirmation(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_bridge, "MCP_SERVERS_FILE", tmp_path / "mcp_servers.json")
    monkeypatch.setenv("JARVIS_MCP_SERVERS", "")
    assert mcp_bridge.set_preset_enabled("memory", True)["ok"]
    status = mcp_bridge.MCPBridge().get_status()
    assert status["servers"][0]["name"] == "memory"
    assert "env" not in status["servers"][0]

    parsed = mcp_bridge.parse_mcp_server_payload(
        {"command": "python", "args": ["-m", "example_mcp"], "env": {}},
        single_name="custom",
    )
    assert parsed["custom"]["command"] == "python"
    with pytest.raises(ValueError, match="launcher"):
        mcp_bridge.parse_mcp_server_payload(
            {"mcpServers": {"unsafe": {"command": "powershell", "args": [], "env": {}}}}
        )

    assert not mcp_bridge.MCPBridge.requires_confirmation("mcp_memory_create_entities")
    assert not mcp_bridge.MCPBridge.requires_confirmation("mcp_context7_get-library-docs")
    assert mcp_bridge.MCPBridge.requires_confirmation("mcp_playwright_browser_click")
    assert mcp_bridge.MCPBridge.requires_confirmation("mcp_custom_write_file")


def test_saved_placeholder_mcp_services_are_removed_on_load(monkeypatch, tmp_path):
    config_path = tmp_path / "mcp_servers.json"
    config_path.write_text(json.dumps({"mcpServers": {
        "snyk": {"command": "npx", "args": ["-y", "snyk-mcp"], "env": {"SNYK_TOKEN": "template"}},
        "github": {"command": "npx", "args": ["-y", "github-mcp"], "env": {"GITHUB_TOKEN": "template"}},
        "memory": {"command": "npx", "args": ["-y", "memory"], "env": {}, "enabled": True},
    }}), encoding="utf-8")
    monkeypatch.setattr(mcp_bridge, "MCP_SERVERS_FILE", config_path)
    monkeypatch.setenv("JARVIS_MCP_SERVERS", "")

    configured = mcp_bridge._config_payload()["mcpServers"]
    persisted = json.loads(config_path.read_text(encoding="utf-8"))["mcpServers"]

    assert set(configured) == {"memory"}
    assert set(persisted) == {"memory"}


def test_orchestrator_exposes_selected_mcp_declarations_and_hyphenated_readonly_check(monkeypatch):
    import tools

    fake_bridge = SimpleNamespace(
        declarations=lambda: [{
            "function_declarations": [
                {"name": "mcp_memory_search_nodes", "description": "Search KG", "parameters": {"type": "OBJECT", "properties": {}}},
                {"name": "mcp_context7_get-library-docs", "description": "Docs", "parameters": {"type": "OBJECT", "properties": {}}},
                {"name": "mcp_github_list_issues", "description": "GitHub issues", "parameters": {"type": "OBJECT", "properties": {}}},
            ]
        }]
    )
    try:
        tools.set_active_mcp_bridge(fake_bridge, None)
        kg_decls, kg_allowed = orchestrator._selected_tool_declarations("Search my knowledge graph for ATAR entities")
        assert "mcp_memory_search_nodes" in kg_allowed
        assert any(d.get("name") == "mcp_memory_search_nodes" for d in kg_decls)

        docs_decls, docs_allowed = orchestrator._selected_tool_declarations("Check hyperframes library documentation")
        assert "mcp_context7_get-library-docs" in docs_allowed
        assert any(d.get("name") == "mcp_context7_get-library-docs" for d in docs_decls)
        assert "mcp_memory_search_nodes" not in docs_allowed

        gh_decls, gh_allowed = orchestrator._selected_tool_declarations("Check github open issues")
        assert "mcp_github_list_issues" in gh_allowed
        assert any(d.get("name") == "mcp_github_list_issues" for d in gh_decls)
    finally:
        tools.set_active_mcp_bridge(None, None)

    assert orchestrator._is_read_only_tool("mcp_context7_get-library-docs") is True
    assert orchestrator._is_read_only_tool("mcp_memory_search_nodes") is True
    assert orchestrator._is_read_only_tool("mcp_playwright_browser_click") is False
    assert "[REDACTED_KEY]" in tools._safe_audit_error({"ok": False, "error": "token gsk_abcdefghijklmnopqrstuvwxyz123456"}, "tool_error")


def test_mcp_panel_routes_require_local_session_and_support_preset_toggle(monkeypatch, tmp_path):
    import approval_endpoint
    from dashboard.routes import make_handler

    monkeypatch.setattr(mcp_bridge, "MCP_SERVERS_FILE", tmp_path / "mcp_servers.json")
    monkeypatch.setattr(mcp_bridge, "MCP_STATUS_FILE", tmp_path / "mcp_status.json")
    monkeypatch.setattr(mcp_bridge, "_GLOBAL_BRIDGE", None)
    monkeypatch.setattr(mcp_bridge, "_GLOBAL_LOOP", None)
    monkeypatch.setattr(approval_endpoint, "get_session_token", lambda: "panel-session")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler("unused", None, "", None))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for path in ("/api/mcp", "/api/provider-keys/status", "/api/model-router/status"):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            connection.request("GET", path)
            response = connection.getresponse()
            assert response.status == 403
            response.read()
            connection.close()

        payload = json.dumps({"name": "memory", "enabled": True})
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        connection.request(
            "POST",
            "/api/mcp/preset",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{server.server_port}",
            },
        )
        response = connection.getresponse()
        assert response.status == 403
        response.read()

        # Reusing the same keep-alive socket after an early 403 POST must not poison the stream.
        connection.request(
            "POST",
            "/api/mcp/preset",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{server.server_port}",
                "X-Jarvis-Session-Token": "panel-session",
            },
        )
        response = connection.getresponse()
        result = json.loads(response.read())
        assert response.status == 200
        assert result["ok"] and result["reload"]["scheduled"]
        connection.close()
        assert mcp_bridge.get_global_status()["presets"][0]["enabled"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_mcp_bridge_isolates_hanging_and_placeholder_servers(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_bridge, "MCP_SERVERS_FILE", tmp_path / "mcp_servers.json")
    monkeypatch.setattr(mcp_bridge, "MCP_STATUS_FILE", tmp_path / "mcp_status.json")
    monkeypatch.setattr(mcp_bridge, "_SERVER_START_TIMEOUT_S", 0.25)
    monkeypatch.setattr(mcp_bridge, "_GLOBAL_BRIDGE", None)
    monkeypatch.setattr(mcp_bridge, "_GLOBAL_LOOP", None)

    mcp_bridge.save_custom_servers({
        "mcpServers": {
            "fast": {"command": "python", "args": ["-V"], "env": {}},
            "hang": {"command": "python", "args": ["-V"], "env": {}},
            "placeholder": {"command": "npx.cmd", "args": ["-y", "snyk"], "env": {"SNYK_TOKEN": "ضع_مفتاح_Snyk_هنا"}},
        }
    })

    async def fake_run_server_task(self, server_name, definition, ready, stop_event):
        if server_name == "fast":
            fake_tool = type("Tool", (), {"name": "ping", "description": "ping", "inputSchema": {}})()
            ready.set_result((object(), [fake_tool]))
            await stop_event.wait()
        else:
            await stop_event.wait()

    monkeypatch.setattr(mcp_bridge.MCPBridge, "_run_server_task", fake_run_server_task)

    async def exercise():
        bridge = mcp_bridge.MCPBridge()
        await bridge.start()
        status = bridge.get_status()
        by_name = {row["name"]: row for row in status["servers"]}
        assert by_name["fast"]["connected"] is True
        assert by_name["fast"]["loaded_tool_count"] == 1
        assert by_name["hang"]["connected"] is False
        assert "TimeoutError" in by_name["hang"]["last_error"]
        assert by_name["placeholder"]["connected"] is False
        assert "Placeholder token" in by_name["placeholder"]["last_error"]
        await bridge.close()

    import asyncio
    asyncio.run(exercise())
