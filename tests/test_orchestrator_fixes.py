from types import SimpleNamespace

import conversation_history as history
from modules.core import routing_manager as routing
from modules.core import task_orchestrator as orchestrator
from modules.core.background_log import read_recent_background_events


def test_arabic_polite_close_and_running_apps_select_proper_tools():
    _, allowed_close = orchestrator._selected_tool_declarations("Hey Jarvis, كيف الحال؟ هل ممكن تغلق ديسكورد من فضلك؟")
    assert "close_application" in allowed_close

    _, allowed_running = orchestrator._selected_tool_declarations("ما التطبيقات الشغالة الان في الحاسوب")
    assert "find_open_desktop_windows" in allowed_running
    assert "get_system_status" in allowed_running


def test_extract_text_tool_calls_parses_tagged_and_bare_json():
    calls, is_raw = orchestrator._extract_text_tool_calls('<tool_call>\n{"name": "get_system_status", "arguments": {"purpose": "apps"}}')
    assert is_raw is True
    assert calls == [("get_system_status", {"purpose": "apps"})]

    calls2, is_raw2 = orchestrator._extract_text_tool_calls('{"name": "get_system_status", "arguments": {"purpose": "apps"}}')
    assert is_raw2 is True
    assert calls2 == [("get_system_status", {"purpose": "apps"})]

    calls3, is_raw3 = orchestrator._extract_text_tool_calls("عادي تماماً، لا يوجد أي استدعاء أداة هنا.")
    assert is_raw3 is False and calls3 == []


def test_openai_compatible_recovers_allowed_text_tool_call_and_blocks_disallowed(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))

    class _FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self.headers = {}
            self._payload = payload
            self.text = ""

        def json(self):
            return self._payload

    # Case 1: Model emits <tool_call> for an allowed tool -> recovered and executed cleanly
    responses = iter([
        _FakeResp({"choices": [{"message": {"role": "assistant", "content": '<tool_call>\n{"name": "get_system_status", "arguments": {}}'}}]}),
        _FakeResp({"choices": [{"message": {"role": "assistant", "content": "الجهاز يعمل بشكل طبيعي."}}]}),
    ])
    monkeypatch.setattr(orchestrator.httpx, "post", lambda *_a, **_kw: next(responses))
    executed = []
    monkeypatch.setattr(
        orchestrator,
        "_execute_local_tool",
        lambda name, args, allowed, task: executed.append(name) or {"ok": True, "message": "CPU 12%"},
    )
    route = orchestrator.Route(provider="Groq", model="qwen/qwen3.8-27b", key="gsk_fake", key_index=0)
    res = orchestrator._run_openai_compatible(
        route,
        "حالة الجهاز",
        "",
        [{"name": "get_system_status", "description": "status", "parameters": {"type": "OBJECT", "properties": {}}}],
        {"get_system_status"},
        endpoint_url="https://api.groq.com/openai/v1/chat/completions",
        provider_name="Groq",
        headers={},
        allow_all_selected_tools=True,
        timeout_s=10.0,
    )
    assert res["ok"] is True
    assert executed == ["get_system_status"]
    assert "<tool_call>" not in res["message"]

    # Case 2: Model emits raw JSON tool call when tool is NOT allowed -> blocked, never leaked
    monkeypatch.setattr(
        orchestrator.httpx,
        "post",
        lambda *_a, **_kw: _FakeResp({"choices": [{"message": {"role": "assistant", "content": '{"name": "get_system_status", "arguments": {"purpose": "apps"}}'}}]}),
    )
    blocked = orchestrator._run_openai_compatible(
        route,
        "ما هذا",
        "",
        [],
        set(),
        endpoint_url="https://api.groq.com/openai/v1/chat/completions",
        provider_name="Groq",
        headers={},
        allow_all_selected_tools=True,
        timeout_s=10.0,
    )
    assert blocked["ok"] is False
    assert blocked.get("raw_tool_call_blocked") is True
    assert "get_system_status" not in blocked["error"]
    events = read_recent_background_events(component="task_orchestrator", work_dir=tmp_path)
    assert any(ev["event"] == "raw_tool_call_blocked" for ev in events)


def test_failover_notice_stays_in_metadata_and_logs_not_user_message(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    monkeypatch.setattr(routing, "ROUTING_LOG_FILE", tmp_path / "routing_log.jsonl")
    monkeypatch.setattr(routing, "TASK_PROVIDER_ORDER", ("groq", "gemini"))
    quota = routing.QuotaManager(state_file=tmp_path / "quota.json")
    monkeypatch.setattr(routing, "_QUOTA_MANAGER", quota)
    monkeypatch.setattr(routing, "get_api_keys", lambda: ["AIza_fake_gemini"])
    monkeypatch.setattr(routing, "get_groq_api_keys", lambda: ["gsk_fake_groq_key"])
    monkeypatch.setattr(routing, "get_openrouter_api_keys", lambda: [])
    monkeypatch.setattr(orchestrator, "get_api_keys", lambda: ["AIza_fake_gemini"])
    monkeypatch.setattr(orchestrator, "get_groq_api_keys", lambda: ["gsk_fake_groq_key"])
    monkeypatch.setattr(orchestrator, "get_openrouter_api_keys", lambda: [])
    from modules.core import key_pool_manager as key_pool
    monkeypatch.setattr(key_pool, "discover_groq_models", lambda *_a, **_kw: (["openai/gpt-oss-120b"], None))
    monkeypatch.setattr(orchestrator, "_selected_tool_declarations", lambda _t: ([], set()))
    monkeypatch.setattr(orchestrator, "recent_context", lambda **_kw: "")
    monkeypatch.setattr(orchestrator, "recent_dialogue_context", lambda **_kw: "")
    monkeypatch.setattr(orchestrator, "_run_groq", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("429 rate limit")))

    class FakeGemini:
        class models:
            @staticmethod
            def generate_content(**_kwargs):
                return SimpleNamespace(function_calls=[], text="مرحباً بك!", candidates=[])

    monkeypatch.setattr(orchestrator.genai, "Client", lambda **_kw: FakeGemini())
    result = orchestrator.run_task("أهلاً")

    assert result["ok"] is True
    assert result["message"] == "مرحباً بك!"
    assert "تعذّر المسار الأساسي" not in result["message"]
    assert "Groq/openai/gpt-oss-120b failed" in result["routing_notice"]
    events = read_recent_background_events(component="task_orchestrator", work_dir=tmp_path)
    assert any(ev["event"] == "route_failover" for ev in events)


def test_conversation_history_skips_poisoned_raw_tool_call_blobs(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "c.sqlite3")
    t1 = history.begin_turn("ما التطبيقات الشغالة", "telegram", "user")
    history.finish_turn(t1, '<tool_call>\n{"name": "get_system_status", "arguments": {"purpose": "apps"}}', "completed")
    t2 = history.begin_turn("مرحبا", "telegram", "user")
    history.finish_turn(t2, "أهلاً محمد أمين", "completed")

    dialogue = history.recent_dialogue_context()
    msgs = history.recent_context_messages()
    assert "<tool_call>" not in dialogue
    assert "أهلاً محمد أمين" in dialogue
    assert all("<tool_call>" not in m["text"] for m in msgs)
