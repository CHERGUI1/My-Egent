from __future__ import annotations

from types import SimpleNamespace

from PIL import Image

import modules.core.routing_manager as routing_manager
import modules.core.task_orchestrator as orchestrator
import tools
import tools_vision


def _configure_confirmation_storage(monkeypatch, tmp_path):
    tools.clear_screen_approval_scope()
    monkeypatch.setenv("JARVIS_PERMISSION_PROFILE", "normal")
    monkeypatch.setattr("dashboard.settings._load_settings", lambda: {"permission_mode": "normal"})
    monkeypatch.setattr(tools, "PENDING_CONFIRMATIONS_FILE", tmp_path / "pending.json")
    monkeypatch.setattr(tools, "AUDIT_LOG", tmp_path / "audit.jsonl")
    monkeypatch.setattr(tools, "PERMISSION_AUDIT_LOG", tmp_path / "permissions.jsonl")
    monkeypatch.setattr(tools, "_PENDING_CONFIRMATIONS", {})


def _private_task_routes(qm):
    gemini_routes = [
        orchestrator.Route("Gemini", "gemini-test-a", "AIza-test-a", 0),
        orchestrator.Route("Gemini", "gemini-test-b", "AIza-test-b", 1),
    ]
    openrouter_route = routing_manager.PlannedRoute(
        provider="OpenRouter",
        model="openrouter-test",
        key="sk-or-test",
        key_index=0,
        tier=routing_manager.TaskTier.GENERAL,
        reason="test-approved-emergency",
    )
    qm.plan_routes = lambda *_args, **_kwargs: [
        routing_manager.PlannedRoute(
            provider=route.provider,
            model=route.model,
            key=route.key,
            key_index=route.key_index,
            tier=routing_manager.TaskTier.GENERAL,
            reason="test-gemini",
        )
        for route in gemini_routes
    ]
    qm.plan_openrouter_emergency_routes = lambda _classification: [openrouter_route]
    return gemini_routes


def test_gemini_429_rotates_key_in_place_after_mutating_tool(monkeypatch, tmp_path):
    monkeypatch.setattr(routing_manager, "ROUTING_LOG_FILE", tmp_path / "routes.jsonl")
    qm = routing_manager.QuotaManager(state_file=tmp_path / "quota.json")
    first = orchestrator.Route("Gemini", "gemini-test", "AIza-key-one", 0)
    second = orchestrator.Route("Gemini", "gemini-test", "AIza-key-two", 1)
    requests_seen = []
    tool_calls = []

    class FakeClient:
        def __init__(self, api_key):
            self.api_key = api_key

            class Models:
                def generate_content(_self, **kwargs):
                    requests_seen.append((api_key, kwargs["contents"], len(kwargs["contents"])))
                    if len(requests_seen) == 1:
                        return SimpleNamespace(
                            function_calls=[
                                SimpleNamespace(
                                    name="manage_file",
                                    args={"operation": "write_text", "path": "result.txt", "content": "ready"},
                                )
                            ],
                            text="",
                            candidates=[],
                        )
                    if api_key == "AIza-key-one":
                        raise RuntimeError("429 RESOURCE_EXHAUSTED")
                    return SimpleNamespace(function_calls=[], text="The file is ready.", candidates=[])

            self.models = Models()

    monkeypatch.setattr(orchestrator.genai, "Client", FakeClient)
    monkeypatch.setattr(
        orchestrator,
        "_execute_local_tool",
        lambda name, args, allowed, task: (
            tool_calls.append((name, args.copy())) or {"ok": True, "message": "written"}
        ),
    )
    classification = routing_manager.classify_task(
        "create result.txt", selected_tools={"manage_file"}
    )
    fallbacks = [second]
    result = orchestrator._run_gemini(
        first,
        "create result.txt",
        "",
        [{"name": "manage_file", "parameters": {"type": "OBJECT", "properties": {}}}],
        {"manage_file"},
        fallback_routes=fallbacks,
        qm=qm,
        classification=classification,
    )

    assert result["ok"] is True
    assert [key for key, _, _ in requests_seen] == [
        "AIza-key-one",
        "AIza-key-one",
        "AIza-key-two",
    ]
    assert requests_seen[1][1] is requests_seen[2][1]
    assert requests_seen[1][2] == requests_seen[2][2]
    assert len(tool_calls) == 1
    assert fallbacks == []
    assert qm.is_available("Gemini", "gemini-test", 0) is False


def test_exhausted_public_task_shows_exact_redacted_payload_before_openrouter(monkeypatch, tmp_path):
    _configure_confirmation_storage(monkeypatch, tmp_path)
    monkeypatch.setattr(routing_manager, "ROUTING_LOG_FILE", tmp_path / "routes.jsonl")
    qm = routing_manager.QuotaManager(state_file=tmp_path / "quota.json")
    _private_task_routes(qm)
    monkeypatch.setattr(routing_manager, "_QUOTA_MANAGER", qm)
    monkeypatch.setattr(orchestrator, "get_api_keys", lambda: ["AIza-test-a", "AIza-test-b"])
    monkeypatch.setattr(orchestrator, "get_groq_api_keys", lambda: [])
    monkeypatch.setattr(orchestrator, "get_openrouter_api_keys", lambda: ["sk-or-test"])
    gemini_calls = []
    openrouter_payloads = []
    executions = []

    class FakeClient:
        def __init__(self, api_key):
            self.api_key = api_key

            class Models:
                def generate_content(_self, **_kwargs):
                    gemini_calls.append(api_key)
                    raise RuntimeError("429 RESOURCE_EXHAUSTED")

            self.models = Models()

    monkeypatch.setattr(orchestrator.genai, "Client", FakeClient)
    monkeypatch.setattr(
        orchestrator,
        "_execute_local_tool",
        lambda name, args, allowed, task: (
            executions.append((name, args.copy())) or {"ok": True, "content": "report contents"}
        ),
    )

    def fake_openrouter_post(_url, *, json, **_kwargs):
        openrouter_payloads.append(json)
        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {"choices": [{"message": {"content": "The report says ready."}}]},
        )

    monkeypatch.setattr(orchestrator.httpx, "post", fake_openrouter_post)
    monkeypatch.setattr(orchestrator, "recent_context", lambda **_kwargs: "durable fact; credential gsk_abcdefghijklmnopqrstuvwxyz123456")
    monkeypatch.setattr(orchestrator, "recent_dialogue_context", lambda **_kwargs: "recent dialogue")

    pending = orchestrator.run_task("read file report.txt")
    assert pending.get("confirmation_required") is True, pending
    assert "await" in pending["message"].lower() or "ينتظر" in pending["message"]
    assert tools._PENDING_CONFIRMATIONS[pending["confirmation_token"]][0] == "approve_openrouter_fallback"
    saved_arguments = tools._PENDING_CONFIRMATIONS[pending["confirmation_token"]][1]
    preview = saved_arguments["outbound_text_preview"]
    assert "read file report.txt" in preview
    assert "durable fact" in preview and "recent dialogue" in preview
    assert "gsk_abcdefghijklmnopqrstuvwxyz123456" not in preview
    assert "[REDACTED]" in preview
    assert openrouter_payloads == []
    assert len(gemini_calls) == 2
    token = pending["confirmation_token"]

    assert tools.resolve_decision(token, True, execute=False)["ok"] is True
    approved = tools.resolve_decision(token, True, execute=True)
    assert approved["ok"] is True
    assert approved["provider"] == "OpenRouter"
    assert len(openrouter_payloads) == 1
    assert openrouter_payloads[0]["messages"] == __import__("json").loads(preview)
    assert openrouter_payloads[0]["tools"] == []
    assert executions == []

    monkeypatch.setattr(tools, "_PENDING_CONFIRMATIONS", {})
    gemini_calls.clear()
    openrouter_payloads.clear()
    rejected_pending = orchestrator.run_task("read file report.txt")
    assert rejected_pending["confirmation_required"] is True
    assert tools.resolve_decision(
        rejected_pending["confirmation_token"], False, execute=False
    )["ok"] is True
    rejected = tools.resolve_decision(
        rejected_pending["confirmation_token"], False, execute=True
    )
    assert rejected["decision"] == "rejected"
    assert openrouter_payloads == []


def test_exhausted_gemini_after_mutation_returns_partial_without_openrouter(monkeypatch, tmp_path):
    monkeypatch.setattr(routing_manager, "ROUTING_LOG_FILE", tmp_path / "routes.jsonl")
    qm = routing_manager.QuotaManager(state_file=tmp_path / "quota.json")
    _private_task_routes(qm)
    monkeypatch.setattr(routing_manager, "_QUOTA_MANAGER", qm)
    monkeypatch.setattr(orchestrator, "get_api_keys", lambda: ["AIza-test-a", "AIza-test-b"])
    monkeypatch.setattr(orchestrator, "get_openrouter_api_keys", lambda: ["sk-or-test"])
    calls = []

    class FakeClient:
        def __init__(self, api_key):
            self.api_key = api_key

            class Models:
                def generate_content(_self, **_kwargs):
                    calls.append(api_key)
                    if len(calls) == 1:
                        return SimpleNamespace(
                            function_calls=[
                                SimpleNamespace(
                                    name="manage_file",
                                    args={"operation": "write_text", "path": "output.txt", "content": "done"},
                                )
                            ],
                            text="",
                            candidates=[],
                        )
                    raise RuntimeError("429 RESOURCE_EXHAUSTED")

            self.models = Models()

    monkeypatch.setattr(orchestrator.genai, "Client", FakeClient)
    monkeypatch.setattr(
        orchestrator,
        "_selected_tool_declarations",
        lambda _request: (
            [{"name": "manage_file", "parameters": {"type": "OBJECT", "properties": {}}}],
            {"manage_file"},
        ),
    )
    monkeypatch.setattr(
        orchestrator,
        "_execute_local_tool",
        lambda *_args: {"ok": True, "message": "written"},
    )
    monkeypatch.setattr(
        tools,
        "execute_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Emergency approval must not be offered after a mutation.")
        ),
    )

    result = orchestrator.run_task("create output.txt")
    assert result["ok"] is False
    assert result["partial"] is True
    assert "No other provider was started to avoid repeating actions" in result["error"]
    assert calls == ["AIza-test-a", "AIza-test-a", "AIza-test-b"]


def test_approved_openrouter_fallback_tools_are_never_model_exposed():
    declarations, allowed = orchestrator._selected_tool_declarations("read file report.txt")
    exposed_names = {
        item["name"]
        for group in tools.VOICE_TOOL_DECLARATIONS
        for item in group["function_declarations"]
    }
    exposed_names.update(item["name"] for item in declarations)
    assert "approve_openrouter_fallback" not in exposed_names
    assert "approve_openrouter_vision" not in exposed_names
    assert "approve_openrouter_fallback" not in allowed
    assert "approve_openrouter_vision" not in allowed


def test_vision_tries_gemini_before_staging_approved_openrouter_fallback(monkeypatch, tmp_path):
    _configure_confirmation_storage(monkeypatch, tmp_path)
    monkeypatch.setattr(tools_vision, "capture_screen", lambda **_kwargs: SimpleNamespace(
        image=Image.new("RGB", (8, 8), "white"), backend="test-capture"
    ))
    monkeypatch.setattr(tools_vision, "_archive_capture", lambda *_args: str(tmp_path / "frame.jpg"))
    monkeypatch.setattr(tools_vision, "get_config_api_keys", lambda: ["AIza-vision"])
    monkeypatch.setattr(tools_vision, "get_openrouter_api_keys", lambda: ["sk-or-vision"])
    monkeypatch.setattr(tools_vision, "set_active_model", lambda *_args, **_kwargs: None)
    events = []

    class FakeGeminiClient:
        def __init__(self, **_kwargs):
            class Models:
                def generate_content(_self, **_kwargs):
                    events.append("gemini")
                    raise RuntimeError("Gemini unavailable")

            self.models = Models()

    monkeypatch.setattr(tools_vision.genai, "Client", FakeGeminiClient)
    monkeypatch.setattr(
        "openrouter_client.analyze_image_openrouter",
        lambda *_args, **_kwargs: (
            events.append("openrouter") or ("Visible detail", "test-vision-model")
        ),
    )

    pending = tools_vision.analyze_screen("read the visible heading")
    assert pending["confirmation_required"] is True
    assert tools._PENDING_CONFIRMATIONS[pending["confirmation_token"]][0] == "approve_openrouter_vision"
    assert events and set(events) == {"gemini"}
    token = pending["confirmation_token"]
    assert tools.resolve_decision(token, True, execute=False)["ok"] is True
    result = tools.resolve_decision(token, True, execute=True)
    assert result["ok"] is True
    assert result["analysis"] == "Visible detail"
    assert "openrouter" in events
    first_openrouter = events.index("openrouter")
    assert first_openrouter > 0
    assert all(event == "gemini" for event in events[:first_openrouter])
    assert result["reused_approved_capture"] is True
    tools.clear_screen_approval_scope()


def test_emergency_route_planner_respects_privacy_gate_and_health(tmp_path):
    qm = routing_manager.QuotaManager(state_file=tmp_path / "quota.json")
    classification = routing_manager.classify_task("send a WhatsApp message")
    assert classification.allow_openrouter is False
    routes = qm.plan_openrouter_emergency_routes(
        classification,
        openrouter_keys=["sk-or-test"],
        max_routes=2,
    )
    assert routes == []
    public_classification = routing_manager.classify_task(
        "summarize the public release notes", selected_tools={"web_search"}
    )
    routes = qm.plan_openrouter_emergency_routes(
        public_classification,
        openrouter_keys=["sk-or-test"],
        max_routes=2,
    )
    assert len(routes) == 2
    assert all(route.provider == "OpenRouter" for route in routes)
    qm.record_failure("OpenRouter", routes[0].model, routes[0].key_index, "401 Unauthorized")
    refreshed = qm.plan_openrouter_emergency_routes(
        classification,
        openrouter_keys=["sk-or-test"],
        max_routes=6,
    )
    assert all(route.model != routes[0].model for route in refreshed)
