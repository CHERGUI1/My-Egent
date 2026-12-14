import json
from types import SimpleNamespace

from modules.core import task_orchestrator as orchestrator
from modules.core.background_log import read_recent_background_events
from modules.core.routing_manager import _PRIVATE_TOOLS


class _FakeHttpResp:
    def __init__(self, payload):
        self.status_code = 200
        self.headers = {}
        self.text = ""
        self._payload = payload

    def json(self):
        return self._payload


def test_groq_loads_apps_tools_dynamically_for_unseen_darija_phrase(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    seen_payloads = []
    responses = iter([
        _FakeHttpResp({
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "load_tools", "arguments": json.dumps({"categories": ["apps_windows"]})},
                    }],
                }
            }]
        }),
        _FakeHttpResp({
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call_2",
                        "type": "function",
                        "function": {"name": "close_application", "arguments": json.dumps({"app_name": "Discord"})},
                    }],
                }
            }]
        }),
        _FakeHttpResp({"choices": [{"message": {"role": "assistant", "content": "تم إغلاق ديسكورد."}}]}),
    ])

    def fake_post(_url, headers=None, json=None, timeout=None):
        seen_payloads.append(json)
        return next(responses)

    monkeypatch.setattr(orchestrator.httpx, "post", fake_post)
    executed = []
    monkeypatch.setattr(
        orchestrator,
        "_execute_local_tool",
        lambda name, args, allowed, task: (
            executed.append((name, args, name in allowed))
            or {"ok": True, "message": "Closed Discord."}
        ),
    )

    route = orchestrator.Route(provider="Groq", model="openai/gpt-oss-120b", key="gsk_fake", key_index=0)
    # Start with ZERO pre-selected tools (simulating an unseen Darija phrase)
    res = orchestrator._run_openai_compatible(
        route,
        "حيّد ليا ديسكورد عافاك",
        "",
        [],
        set(),
        endpoint_url="https://api.groq.com/openai/v1/chat/completions",
        provider_name="Groq",
        headers={},
        allow_all_selected_tools=True,
        timeout_s=10.0,
    )

    assert res["ok"] is True
    assert executed == [("close_application", {"app_name": "Discord"}, True)]
    # First request only carried load_tools; second request carried close_application
    first_tools = [t["function"]["name"] for t in seen_payloads[0]["tools"]]
    second_tools = [t["function"]["name"] for t in seen_payloads[1]["tools"]]
    assert first_tools == ["load_tools"]
    assert "close_application" in second_tools
    events = read_recent_background_events(component="task_orchestrator", work_dir=tmp_path)
    assert any(ev["event"] == "tools_loaded_dynamically" for ev in events)


def test_gemini_loads_tools_dynamically_when_starting_with_empty_set(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    call_num = {"n": 0}

    class FakeGemini:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                call_num["n"] += 1
                if call_num["n"] == 1:
                    return SimpleNamespace(
                        function_calls=[SimpleNamespace(name="load_tools", args={"categories": ["system_info"]})],
                        text="",
                        candidates=[],
                    )
                if call_num["n"] == 2:
                    # Verify get_system_status schema was injected into config.tools
                    decls = kwargs["config"].tools[0].function_declarations
                    assert any(d.name == "get_system_status" for d in decls)
                    return SimpleNamespace(
                        function_calls=[SimpleNamespace(name="get_system_status", args={})],
                        text="",
                        candidates=[],
                    )
                return SimpleNamespace(function_calls=[], text="كل شيء شغال تماماً.", candidates=[])

    monkeypatch.setattr(orchestrator.genai, "Client", lambda **_kw: FakeGemini())
    monkeypatch.setattr(
        orchestrator,
        "_execute_local_tool",
        lambda name, args, allowed, task: {"ok": True, "message": "CPU 15%"} if name in allowed else {"ok": False},
    )

    route = orchestrator.Route(provider="Gemini", model="gemini-3.8-flash", key="AIza_fake", key_index=0)
    res = orchestrator._run_gemini(route, "شوف ليا البيسي واش تقيل", "", [], set())
    assert res["ok"] is True
    assert "كل شيء شغال تماماً" in res["message"]


def test_dynamic_loader_blocks_private_tools_on_groq_only(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    groq_decls, groq_allowed = [], set()
    orchestrator._resolve_dynamic_tools(
        ["whatsapp"],
        active_declarations=groq_decls,
        active_allowed=groq_allowed,
        block_private=True,
    )
    assert not (groq_allowed & _PRIVATE_TOOLS)

    gemini_decls, gemini_allowed = [], set()
    orchestrator._resolve_dynamic_tools(
        ["whatsapp"],
        active_declarations=gemini_decls,
        active_allowed=gemini_allowed,
        block_private=False,
    )
    assert "read_whatsapp_chat" in gemini_allowed


def test_honest_clarifying_question_is_returned_while_false_completion_is_blocked():
    clar = orchestrator._no_tool_result("اكتب داكشي في الملف", "لم أفهم أي ملف تقصد بالضبط — هل تقصد ping.txt أم ملفاً جديداً؟")
    assert clar["ok"] is True
    assert clar["needs_clarification"] is True
    assert "ping.txt" in clar["message"]

    fake = orchestrator._no_tool_result("اكتب داكشي في الملف", "تم إنشاء الملف وكتابة المحتوى بنجاح.")
    assert fake["ok"] is False
    assert fake["outcome"] == "no_effect"
