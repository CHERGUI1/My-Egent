import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import tools
from modules.core import task_orchestrator as orchestrator


WRITE_REQUEST = "اقرأ الملف واكتب done في سطر جديد"


class OpenRouterResponse:
    status_code = 200
    text = ""

    def __init__(self, message):
        self._message = message

    def json(self):
        return {"choices": [{"message": self._message}]}


def _openrouter_call(name, arguments=None):
    return {
        "id": f"call-{name}",
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments or {}, ensure_ascii=False),
        },
    }


def _gemini_call(name, arguments=None):
    return SimpleNamespace(name=name, args=arguments or {}, id=f"call-{name}")


def _run_task(monkeypatch, provider, task, turns, execute_tool):
    monkeypatch.setattr(tools, "execute_tool", execute_tool)
    route = orchestrator.Route(provider, "test-model", "test-key", 0)
    if provider == "OpenRouter":
        responses = iter(OpenRouterResponse(turn) for turn in turns)
        monkeypatch.setattr(orchestrator.httpx, "post", lambda *args, **kwargs: next(responses))
        return orchestrator._run_openrouter(
            route, task, "", [], {"list_files", "read_text_file", "manage_file", "manage_file_batch"},
            allow_emergency_tools=True,
        )

    responses = iter(
        SimpleNamespace(
            function_calls=turn.get("function_calls", []),
            text=turn.get("text", ""),
            candidates=[],
        )
        for turn in turns
    )

    class FakeClient:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                return next(responses)

    monkeypatch.setattr(orchestrator.genai, "Client", lambda **kwargs: FakeClient())
    return orchestrator._run_gemini(route, task, "", [], {"list_files", "read_text_file", "manage_file", "manage_file_batch"})


@pytest.mark.parametrize("provider", ["Groq", "OpenRouter"])
def test_approved_external_planners_receive_context_after_redaction(monkeypatch, provider):
    payloads = []
    monkeypatch.setattr(
        orchestrator.httpx,
        "post",
        lambda _url, **kwargs: payloads.append(kwargs["json"]) or SimpleNamespace(
            status_code=200,
            json=lambda: {"choices": [{"message": {"content": "Done."}}]},
        ),
    )
    route = orchestrator.Route(provider, "test-model", "test-key", 0)

    if provider == "OpenRouter":
        orchestrator._run_openrouter(
            route, "Review my file", "PRIVATE_CONVERSATION_SENTINEL", [], {"list_files"},
            allow_emergency_tools=True,
        )
    else:
        orchestrator._run_groq(route, "Review my file", "PRIVATE_CONVERSATION_SENTINEL", [], {"list_files"})

    assert payloads
    assert "PRIVATE_CONVERSATION_SENTINEL" in json.dumps(payloads[0]["messages"])


def test_run_task_supplies_bounded_conversation_history_to_gemini(monkeypatch):
    from modules.core import routing_manager

    captured = {}
    requested_limits = {}

    class FakeQuota:
        def plan_routes(self, *_args, **_kwargs):
            return [SimpleNamespace(provider="Gemini", model="test-model", key="test-key", key_index=0)]

        def record_success(self, *_args):
            pass

        def log_route_event(self, **_kwargs):
            pass

    monkeypatch.setattr(orchestrator, "_selected_tool_declarations", lambda _request: ([], set()))
    monkeypatch.setattr(routing_manager, "classify_task", lambda *_args, **_kwargs: SimpleNamespace(
        tier=SimpleNamespace(value="private"), reason="test", privacy_sensitive=True, allow_groq=False,
    ))
    monkeypatch.setattr(routing_manager, "get_quota_manager", lambda: FakeQuota())
    monkeypatch.setattr(orchestrator, "recent_dialogue_context", lambda **kwargs: requested_limits.update(kwargs) or "Recent user and assistant turns")
    monkeypatch.setattr(orchestrator, "recent_context", lambda **_kwargs: "")
    monkeypatch.setattr(orchestrator, "set_active_model", lambda *_args: None)
    monkeypatch.setattr(orchestrator, "_progress", lambda *_args: None)
    monkeypatch.setattr(orchestrator, "_run_gemini", lambda _route, _task, context, *_args, **_kwargs: captured.update(context=context) or {"ok": True})

    result = orchestrator.run_task("Read the current project notes")

    assert result["ok"] is True
    assert captured["context"] == "Recent user and assistant turns"
    assert requested_limits == {"limit": 6, "max_chars": 8_000}


def _turn(provider, calls=(), text=""):
    if provider == "OpenRouter":
        message = {"content": text}
        if calls:
            message["tool_calls"] = [_openrouter_call(name, args) for name, args in calls]
        return message
    return {
        "function_calls": [_gemini_call(name, args) for name, args in calls],
        "text": text,
    }


@pytest.mark.parametrize("task", ["نظف سطح المكتب ورتب الملفات", "Organize files into folders"])
def test_file_organization_tasks_expose_batch_tool(task):
    declarations, allowed = orchestrator._selected_tool_declarations(task)

    assert "manage_file_batch" in allowed
    assert any(item["name"] == "manage_file_batch" for item in declarations)


def test_general_knowledge_requests_send_no_tool_catalog():
    declarations, allowed = orchestrator._selected_tool_declarations("اشرح الفرق بين TCP وUDP في جملتين.")

    assert declarations == []
    assert allowed == set()


def test_desktop_file_read_exposes_only_file_read_tools():
    declarations, allowed = orchestrator._selected_tool_declarations(
        "اقرأ ملف معلومات_التداول_بالمغرب.txt من سطح المكتب ولخصه."
    )

    assert allowed <= {"list_files", "search_files", "read_text_file", "open_file"}
    assert "read_text_file" in allowed
    assert not {"browser_control", "universal_input", "manage_file", "manage_file_batch"} & allowed


@pytest.mark.parametrize("provider", ["Gemini", "OpenRouter"])
def test_a_change_request_with_only_read_tools_is_no_effect(monkeypatch, provider):
    turns = [
        _turn(provider, [("list_files", {}), ("read_text_file", {"path": "notes.txt"})]),
        _turn(provider, text="I completed the request."),
    ]

    def execute_tool(name, arguments):
        if name == "list_files":
            return {"ok": True, "files": ["notes.txt"]}
        return {"ok": True, "content": "existing text"}

    result = _run_task(monkeypatch, provider, WRITE_REQUEST, turns, execute_tool)

    assert result["ok"] is False
    assert result["outcome"] == "no_effect"
    assert "list_files: ok" in result["message"]
    assert "read_text_file: ok" in result["message"]
    assert "done" not in result["message"]
    assert tools._audit_outcome(result) == "no_effect"


@pytest.mark.parametrize("provider", ["Gemini", "OpenRouter"])
def test_b_successful_write_is_ok_and_done_is_in_the_file(monkeypatch, provider, tmp_path):
    target = tmp_path / "notes.txt"
    target.write_text("existing text\n", encoding="utf-8")
    turns = [
        _turn(provider, [("manage_file", {"path": str(target)})]),
        _turn(provider, text="Wrote done in a new line."),
    ]

    def execute_tool(name, arguments):
        path = Path(arguments["path"])
        path.write_text(path.read_text(encoding="utf-8") + "done\n", encoding="utf-8")
        return {"ok": True, "operation": "write_text", "path": str(path), "message": "Wrote done in a new line."}

    result = _run_task(monkeypatch, provider, WRITE_REQUEST, turns, execute_tool)

    assert result["ok"] is True
    assert result.get("outcome") != "no_effect"
    assert "done" in target.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("provider", ["Gemini", "OpenRouter"])
def test_c_read_only_summary_stays_ok(monkeypatch, provider):
    turns = [
        _turn(provider, [("read_text_file", {"path": "notes.txt"})]),
        _turn(provider, text="This is the summary."),
    ]
    result = _run_task(
        monkeypatch,
        provider,
        "لخّص الملف",
        turns,
        lambda name, arguments: {"ok": True, "content": "source text"},
    )

    assert result["ok"] is True
    assert result.get("outcome") != "no_effect"


@pytest.mark.parametrize("provider", ["Gemini", "OpenRouter"])
def test_success_fallback_lists_executed_tools_and_results(monkeypatch, provider):
    turns = [
        _turn(provider, [("read_text_file", {"path": "notes.txt"})]),
        _turn(provider),
    ]
    result = _run_task(
        monkeypatch,
        provider,
        "اقرأ الملف",
        turns,
        lambda name, arguments: {"ok": True, "message": "Read notes.txt."},
    )

    assert result["ok"] is True
    assert "read_text_file: ok" in result["message"]
    assert "Read notes.txt." in result["message"]


@pytest.mark.parametrize("provider", ["Gemini", "OpenRouter"])
def test_pending_mutation_keeps_awaiting_approval_outcome(monkeypatch, provider):
    turns = [_turn(provider, [("manage_file", {"path": "notes.txt"})])]
    pending_result = {
        "ok": False,
        "confirmation_required": True,
        "confirmation_token": "test-token",
        "message": "Review the requested file change.",
    }
    result = _run_task(monkeypatch, provider, WRITE_REQUEST, turns, lambda *_: pending_result)

    assert result["outcome"] == "awaiting_approval"
    assert tools._audit_outcome(result) == "awaiting_approval"


@pytest.mark.parametrize("provider", ["Gemini", "OpenRouter"])
def test_folder_decision_wait_stops_planner_and_is_not_no_effect(monkeypatch, provider):
    turns = [_turn(provider, [("manage_file", {"path": "D:/ungranted/new.txt"})])]
    pending_result = {
        "ok": False,
        "awaiting_approval": True,
        "request_id": "folder-request-1",
        "error": "بانتظار قرار المستخدم.",
    }
    result = _run_task(monkeypatch, provider, WRITE_REQUEST, turns, lambda *_: pending_result)

    assert result["ok"] is False
    assert result["outcome"] == "awaiting_approval"
    assert result["request_id"] == "folder-request-1"
    assert "لا تجرّب طريقاً آخر" in result["message"]
    assert "لا تولّد كوداً" in result["message"]
    assert tools._audit_outcome(result) == "awaiting_approval"


@pytest.mark.parametrize("provider", ["Gemini", "OpenRouter"])
@pytest.mark.parametrize("outcome", ["partial", "no_effect", "failed"])
def test_file_batch_non_success_is_returned_without_claiming_full_success(monkeypatch, provider, outcome):
    results = {
        "partial": {
            "ok": False,
            "partial": True,
            "outcome": "partial",
            "message": "نُقل 2 من 3، وفشل 1 بسبب الملف قيد الاستخدام. العناصر الفاشلة: 2. b.txt: الملف قيد الاستخدام",
            "items": [
                {"index": 1, "operation": "move", "path": "a.txt", "destination": "out/a.txt", "ok": True},
                {"index": 2, "operation": "move", "path": "b.txt", "destination": "out/b.txt", "ok": False, "error": "locked"},
            ],
        },
        "no_effect": {
            "ok": False,
            "outcome": "no_effect",
            "items": [{"index": 1, "operation": "create_folder", "path": "out", "ok": True, "message": "already existed"}],
        },
        "failed": {
            "ok": False,
            "outcome": "failed",
            "items": [{"index": 1, "operation": "move", "path": "a.txt", "destination": "out/a.txt", "ok": False, "error": "locked"}],
        },
    }
    batch_result = results[outcome]
    result = _run_task(
        monkeypatch,
        provider,
        "رتب الملفات في مجلد",
        [_turn(provider, [("manage_file_batch", {"operations": []})])],
        lambda *_: batch_result,
    )

    assert result["ok"] is False
    assert result["outcome"] == outcome
    assert result["items"] == batch_result["items"]
    if outcome == "partial":
        assert result["message"] == batch_result["message"]
        assert "تم" not in result["message"]


@pytest.mark.parametrize("provider", ["Gemini", "OpenRouter"])
@pytest.mark.parametrize(
    "task,answer",
    [
        ("لخّص الملف وأرسل لي الملخص", "هذا ملخص الملف."),
        ("اكتب لي ملخصاً قصيراً", "هذا ملخص قصير."),
    ],
)
def test_d_e_text_only_replies_are_not_misclassified(monkeypatch, provider, task, answer):
    result = _run_task(monkeypatch, provider, task, [_turn(provider, text=answer)], lambda *_: None)

    assert result["ok"] is True
    assert result.get("outcome") != "no_effect"
    assert result["message"] == answer


def test_web_article_and_images_task_exposes_open_url_and_browser_control():
    task = "Search web for 'GTA 6 Snow Weather Showcased in Clips Online - Insider Gaming' show images and the article"
    _, allowed = orchestrator._selected_tool_declarations(task)

    assert "search_web" in allowed
    assert "open_url" in allowed
    assert "browser_control" in allowed


def test_web_display_request_nudges_and_opens_url_instead_of_false_screen_claim(monkeypatch):
    task = "Search web for 'GTA 6 Snow Weather Showcased in Clips Online - Insider Gaming' show images and the article"
    called = []

    def execute_tool(name, arguments):
        called.append((name, arguments))
        if name == "search_web":
            return {"ok": True, "results": [{"url": "https://insider-gaming.com/gta-6-snow-weather/"}]}
        if name == "open_url":
            return {"ok": True, "message": "Opened web page in brave."}
        return {"ok": False}

    monkeypatch.setattr(tools, "execute_tool", execute_tool)
    route = orchestrator.Route("Gemini", "test-model", "test-key", 0)
    turns = iter([
        SimpleNamespace(function_calls=[_gemini_call("search_web", {"query": "GTA 6 Snow Insider Gaming"})], text="", candidates=[]),
        SimpleNamespace(function_calls=[], text="Here is the article on screen.", candidates=[]),
        SimpleNamespace(function_calls=[_gemini_call("open_url", {"url": "https://insider-gaming.com/gta-6-snow-weather/"})], text="", candidates=[]),
        SimpleNamespace(function_calls=[], text="Opened the article on your screen.", candidates=[]),
    ])

    class FakeClient:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                return next(turns)

    monkeypatch.setattr(orchestrator.genai, "Client", lambda **kwargs: FakeClient())
    result = orchestrator._run_gemini(route, task, "", [], {"search_web", "open_url", "browser_control"})

    assert result["ok"] is True
    assert [name for name, _ in called] == ["search_web", "open_url"]


def test_web_display_request_without_opening_browser_returns_no_effect(monkeypatch):
    task = "اعرض لي صور أو ارتيكل عن تسريبات GTA 6"
    monkeypatch.setattr(tools, "execute_tool", lambda name, args: {"ok": True, "results": []})
    route = orchestrator.Route("Gemini", "test-model", "test-key", 0)
    turns = iter([
        SimpleNamespace(function_calls=[_gemini_call("search_web", {"query": "GTA 6 leaks"})], text="", candidates=[]),
        SimpleNamespace(function_calls=[], text="It is in front of you.", candidates=[]),
        SimpleNamespace(function_calls=[], text="Still claiming it is open.", candidates=[]),
    ])

    class FakeClient:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                return next(turns)

    monkeypatch.setattr(orchestrator.genai, "Client", lambda **kwargs: FakeClient())
    result = orchestrator._run_gemini(route, task, "", [], {"search_web", "open_url"})

    assert result["ok"] is False
    assert result["outcome"] == "no_effect"


def test_close_edge_and_open_valorant_succeeds_in_two_direct_steps_without_inspection_rejection(monkeypatch):
    task = "close Microsoft Edge and open Valorant"
    _, allowed = orchestrator._selected_tool_declarations(task)
    assert {"close_application", "launch_application"} <= allowed
    # Simple open/close lifecycle requests must not inject _PRIVATE_TOOLS window-inspection clutter
    assert "find_open_desktop_windows" not in allowed
    assert "inspect_desktop_controls" not in allowed

    called = []

    def execute_tool(name, arguments):
        called.append((name, arguments))
        if name == "close_application":
            return {"ok": True, "closed": True, "verified": True, "message": "Closed 1 instance(s) of 'Microsoft Edge'."}
        if name == "launch_application":
            return {"ok": True, "launched": True, "verified": True, "message": "Launched Valorant via Riot Client."}
        return {"ok": False}

    monkeypatch.setattr(tools, "execute_tool", execute_tool)
    route = orchestrator.Route("Gemini", "test-model", "test-key", 0)
    turns = iter([
        SimpleNamespace(function_calls=[_gemini_call("close_application", {"app_name": "Microsoft Edge"})], text="", candidates=[]),
        SimpleNamespace(function_calls=[_gemini_call("launch_application", {"app_name": "Valorant"})], text="", candidates=[]),
        SimpleNamespace(function_calls=[], text="Closed Microsoft Edge and launched Valorant.", candidates=[]),
    ])

    class FakeClient:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                return next(turns)

    monkeypatch.setattr(orchestrator.genai, "Client", lambda **kwargs: FakeClient())
    result = orchestrator._run_gemini(route, task, "", [], allowed)

    assert result["ok"] is True
    assert result["steps"] == 2
    assert [name for name, _ in called] == ["close_application", "launch_application"]


def test_compound_tasks_are_never_starved_of_core_or_whatsapp_stage5_tools():
    _, whatsapp_allowed = orchestrator._selected_tool_declarations("شنو المهم فكروب الواتساب وسجل الامتحان")
    assert {
        "get_whatsapp_group_digest",
        "manage_whatsapp_watched_groups",
        "inspect_whatsapp_study_image",
        "transcribe_whatsapp_voice_note",
        "save_commitment",
        "local_timer_reminder",
        "open_url",
    } <= whatsapp_allowed

    _, app_audio_allowed = orchestrator._selected_tool_declarations("افتح Spotify ونقص الصوت")
    assert {"launch_application", "adjust_system_volume", "media_control"} <= app_audio_allowed

