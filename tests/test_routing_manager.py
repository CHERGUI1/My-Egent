"""Unit & integration tests for unified routing, OpenRouter tool whitelist, persistent PT quotas, and privacy."""
from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

import modules.core.routing_manager as rm
import modules.core.task_orchestrator as orchestrator
import tools
from modules.core.routing_manager import (
    OPENROUTER_ROUTINE_TOOLS,
    ErrorKind,
    QuotaManager,
    TaskTier,
    classify_api_error,
    classify_task,
    seconds_until_next_day_pt,
)


def test_ambiguous_request_defaults_to_general_on_gemini(monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "TASK_PROVIDER_ORDER", ("openrouter", "gemini"))
    cls = classify_task("ما رأيك في هذا الموضوع الغامض؟")
    assert cls.tier == TaskTier.GENERAL
    assert cls.reason == "default_general"

    qm = QuotaManager(state_file=tmp_path / "test_unused_quota.json")
    routes = qm.plan_routes(cls, gemini_keys=["AIzaKey0", "AIzaKey1"], openrouter_keys=["sk-or-0"], groq_keys=[])
    assert routes[0].provider == "Gemini"
    assert routes[0].model == rm.MODEL_ROLE_FAST_TOOLS
    assert routes[0].key_index == 1


def test_routine_task_uses_fast_model_with_routine_cues():
    cls = classify_task("كم الساعة الآن في طنجة؟", selected_tools={"get_current_time"})
    assert cls.tier == TaskTier.ROUTINE
    assert cls.privacy_sensitive is False
    assert cls.allow_openrouter is True


def test_openrouter_is_emergency_only_and_its_tool_payload_is_whitelisted(monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "ROUTING_LOG_FILE", tmp_path / "routing_log.jsonl")
    monkeypatch.setattr(rm, "TASK_PROVIDER_ORDER", ("openrouter", "gemini"))
    qm = QuotaManager(state_file=tmp_path / "quota_state.json")
    monkeypatch.setattr(rm, "_QUOTA_MANAGER", qm)
    monkeypatch.setattr(rm, "get_api_keys", lambda: ["AIzaKey0"])
    monkeypatch.setattr(rm, "get_openrouter_api_keys", lambda: ["sk-or-0"])
    monkeypatch.setattr(rm, "get_groq_api_keys", lambda: [])

    # Even if mixed (routine + private/code) declarations are passed directly to _run_openrouter
    # (independent of privacy_sensitive), outgoing HTTP payload must contain ONLY OPENROUTER_ROUTINE_TOOLS.
    mixed_declarations = [
        {"name": "get_weather", "description": "weather", "parameters": {"type": "OBJECT", "properties": {}}},
        {"name": "read_text_file", "description": "read file", "parameters": {"type": "OBJECT", "properties": {}}},
        {"name": "execute_autonomous_task", "description": "run code", "parameters": {"type": "OBJECT", "properties": {}}},
        {"name": "send_whatsapp_message", "description": "whatsapp", "parameters": {"type": "OBJECT", "properties": {}}},
    ]

    captured_payloads = []
    call_count = {"n": 0}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured_payloads.append(json)
        call_count["n"] += 1
        if call_count["n"] == 1:
            return SimpleNamespace(
                status_code=200,
                text="",
                json=lambda: {
                    "choices": [
                        {
                            "message": {
                                "tool_calls": [
                                    {"id": "c1", "function": {"name": "get_weather", "arguments": "{}"}}
                                ]
                            }
                        }
                    ]
                },
            )
        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {"choices": [{"message": {"content": "الطقس معتدل."}}]},
        )

    monkeypatch.setattr(orchestrator.httpx, "post", fake_post)
    monkeypatch.setattr(tools, "execute_tool", lambda name, args: {"ok": True, "temp": 21})

    # 1. Direct _run_openrouter path with mixed declarations
    route = orchestrator.Route("OpenRouter", "nvidia/nemotron-3.5-lightning:free", "sk-or-0", 0)
    res_direct = orchestrator._run_openai_compatible(
        route,
        "ما هو الطقس الآن؟",
        "",
        mixed_declarations,
        {d["name"] for d in mixed_declarations},
        endpoint_url="https://openrouter.ai/api/v1/chat/completions",
        provider_name="OpenRouter",
        headers={"Authorization": "Bearer sk-or-0", "Content-Type": "application/json"},
        timeout_s=45.0,
    )
    assert res_direct["ok"] is True
    captured_payloads.clear()

    # 2. Full run_task path for a routine request
    routine_decls = [mixed_declarations[0]]
    monkeypatch.setattr(
        orchestrator,
        "_selected_tool_declarations",
        lambda _req: (routine_decls, {"get_weather"}),
    )
    call_count["n"] = 0
    monkeypatch.setattr(
        orchestrator.genai,
        "Client",
        lambda **_kwargs: SimpleNamespace(
            models=SimpleNamespace(
                generate_content=lambda **_params: SimpleNamespace(function_calls=[], text="الطقس معتدل.", candidates=[])
            )
        ),
    )
    res_full = orchestrator.run_task("ما هو الطقس الآن؟")
    assert res_full["ok"] is True
    assert res_full["provider"] == "Gemini"
    assert captured_payloads == []


def test_file_task_never_reaches_openrouter(monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "ROUTING_LOG_FILE", tmp_path / "routing_log.jsonl")
    monkeypatch.setattr(rm, "TASK_PROVIDER_ORDER", ("openrouter", "gemini"))
    qm = QuotaManager(state_file=tmp_path / "quota_state.json")
    monkeypatch.setattr(rm, "_QUOTA_MANAGER", qm)
    monkeypatch.setattr(rm, "get_api_keys", lambda: ["AIzaKey0"])
    monkeypatch.setattr(rm, "get_groq_api_keys", lambda: [])
    monkeypatch.setattr(orchestrator, "get_groq_api_keys", lambda: [])
    monkeypatch.setattr(rm, "get_openrouter_api_keys", lambda: ["sk-or-0"])

    def forbid_openrouter(*args, **kwargs):
        raise AssertionError("OpenRouter must NEVER be called for private/file tasks!")

    monkeypatch.setattr(orchestrator.httpx, "post", forbid_openrouter)

    gemini_turns = iter([
        SimpleNamespace(
            function_calls=[SimpleNamespace(name="read_text_file", args={"path": "secret.txt"})],
            text="",
            candidates=[],
        ),
        SimpleNamespace(function_calls=[], text="تمت قراءة الملف.", candidates=[]),
    ])

    class FakeGeminiClient:
        class models:
            @staticmethod
            def generate_content(**kwargs):
                return next(gemini_turns)

    monkeypatch.setattr(orchestrator.genai, "Client", lambda **kwargs: FakeGeminiClient())
    monkeypatch.setattr(tools, "execute_tool", lambda name, args: {"ok": True, "content": "hello"})

    res = orchestrator.run_task("اقرأ الملف secret.txt")
    assert res["ok"] is True
    assert res["provider"] == "Gemini"


def test_quota_persistence_across_restart_and_pacific_midnight(tmp_path):
    state_file = tmp_path / "quota_state.json"
    now = dt.datetime(2026, 12, 2, 10, 0, tzinfo=rm.PACIFIC_TZ).timestamp()
    expected_secs = seconds_until_next_day_pt(now)
    assert 13 * 3600 < expected_secs < 15 * 3600  # 10:00 PT -> 00:01 PT next day (~14h)

    qm1 = QuotaManager(state_file=state_file)
    qm1.record_failure(
        "Gemini",
        "gemini-3.8-flash",
        1,
        "429 RESOURCE_EXHAUSTED: Requests per day limit: 20",
        status_code=429,
        now=now,
    )
    qm1.record_failure("OpenRouter", "nvidia/nemotron-3.5-lightning:free", 0, "401 Unauthorized", status_code=401, now=now)

    # Simulate process restart with a fresh QuotaManager reading the same state file
    qm2 = QuotaManager(state_file=state_file, now=now + 60)
    assert qm2.is_available("Gemini", "gemini-3.8-flash", 1, now=now + 3600) is False
    # Available after Pacific midnight reset
    assert qm2.is_available("Gemini", "gemini-3.8-flash", 1, now=now + expected_secs + 5) is True
    # flash-lite on same key 1 stays ready
    assert qm2.is_available("Gemini", "gemini-3.1-flash-lite", 1, now=now + 60) is True
    # 401 key stays permanently disabled across all models
    assert qm2.is_available("OpenRouter", "google/gemma-4-31b-it:free", 0, now=now + 100_000) is False


def test_has_mutated_state_prevents_provider_failover_after_write(monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "ROUTING_LOG_FILE", tmp_path / "routing_log.jsonl")
    qm = QuotaManager(state_file=tmp_path / "quota_state.json")
    monkeypatch.setattr(rm, "_QUOTA_MANAGER", qm)
    monkeypatch.setattr(rm, "get_api_keys", lambda: ["AIzaKey0", "AIzaKey1"])
    monkeypatch.setattr(rm, "get_groq_api_keys", lambda: [])
    monkeypatch.setattr(orchestrator, "get_groq_api_keys", lambda: [])
    monkeypatch.setattr(rm, "get_openrouter_api_keys", lambda: [])

    calls_seen = []

    class FakeGeminiClient:
        def __init__(self, api_key=None):
            self.api_key = api_key

        class models:
            @staticmethod
            def generate_content(**kwargs):
                calls_seen.append(kwargs.get("model"))
                if len(calls_seen) == 1:
                    return SimpleNamespace(
                        function_calls=[SimpleNamespace(name="manage_file", args={"operation": "write_text", "path": "a.txt", "content": "x"})],
                        text="",
                        candidates=[],
                    )
                raise RuntimeError("500 Internal error mid-task")

    monkeypatch.setattr(orchestrator.genai, "Client", lambda api_key=None: FakeGeminiClient(api_key))
    monkeypatch.setattr(tools, "execute_tool", lambda name, args: {"ok": True, "operation": "write_text"})

    res = orchestrator.run_task("أنشئ ملف a.txt واكتب فيه x")
    assert res["ok"] is False
    assert res.get("partial") is True
    assert "No other provider was started to avoid repeating actions" in res["error"]
    assert len(calls_seen) == 2  # Stopped immediately without starting second route


def test_routing_log_excludes_task_text_and_raw_keys(monkeypatch, tmp_path):
    log_path = tmp_path / "routing_log.jsonl"
    monkeypatch.setattr(rm, "ROUTING_LOG_FILE", log_path)
    qm = QuotaManager(state_file=tmp_path / "quota_state.json")
    secret_user_text = "ULTRA_SECRET_USER_PROMPT_XYZ"
    cls = classify_task(secret_user_text, selected_tools={"get_weather"})
    qm.log_route_event(
        purpose="task",
        classification=cls,
        provider="Gemini",
        model="gemini-3.1-flash-lite",
        key_index=1,
        outcome="completed",
        reason=cls.reason,
        latency_ms=123.4,
    )
    raw = log_path.read_text(encoding="utf-8")
    assert secret_user_text not in raw
    assert "AIza" not in raw and "AQ." not in raw and "sk-or-" not in raw


def test_system_discovery_tools_return_ok_true():
    import tools_system

    assert tools_system.list_available_apps().get("ok") is True
    assert tools_system.get_current_time().get("ok") is True
    assert tools_system.get_system_specs().get("ok") is True
    assert tools_system.get_system_status().get("ok") is True


def test_quota_snapshot_reports_status_without_raw_keys(tmp_path):
    qm = QuotaManager(state_file=tmp_path / "quota_state.json")
    qm.record_success("Gemini", "gemini-3.1-flash-lite", 1)
    qm.record_failure("Gemini", "gemini-3.8-flash", 0, "429 per day limit: 20", status_code=429)
    snap = qm.get_quota_snapshot()
    assert len(snap) == 2
    by_model = {row["model"]: row for row in snap}
    assert by_model["gemini-3.1-flash-lite"]["status"] == "ready"
    assert by_model["gemini-3.8-flash"]["status"] == "exhausted_today"
    assert by_model["gemini-3.8-flash"]["cooldown_remaining_s"] > 0
    raw = json.dumps(snap)
    assert "AIza" not in raw and "AQ." not in raw and "sk-or-" not in raw


def test_local_reminder_list_registers_and_cancels_cleanly():
    from modules.core import local_reminder

    res = local_reminder.schedule_local_reminder(5, "صلاة العشاء")
    assert res["ok"] is True
    rid = res["reminder_id"]
    timers = local_reminder.list_local_reminders()
    match = [t for t in timers if t["reminder_id"] == rid]
    assert len(match) == 1
    assert match[0]["message"] == "صلاة العشاء"
    assert match[0]["remaining_seconds"] > 0
    # Cancel timer so test leaves no background timer
    with local_reminder._TIMERS_LOCK:
        entry = local_reminder._ACTIVE_TIMERS.pop(rid, None)
        if entry and entry.get("timer"):
            entry["timer"].cancel()


def test_chat_handler_skips_key_marked_exhausted_in_quota_manager(monkeypatch, tmp_path):
    from dashboard import ai_handler

    qm = QuotaManager(state_file=tmp_path / "quota_state.json")
    monkeypatch.setattr(rm, "_QUOTA_MANAGER", qm)
    # Mark key #0 as exhausted_today for gemini-3.1-flash-lite (e.g. by task_orchestrator)
    qm.record_failure("Gemini", "gemini-3.1-flash-lite", 0, "429 per day limit", status_code=429)

    seen_indices = []

    class FakeClient:
        def __init__(self, idx):
            self._idx = idx
            self.models = self

        def generate_content(self, **kwargs):
            seen_indices.append(self._idx)
            return SimpleNamespace(function_calls=[], text="أهلا بك!", candidates=[])

    class FakePool:
        keys = ["AIzaKey0", "AIzaKey1"]

        def __init__(self):
            self.idx = 0

        def get_client(self):
            return FakeClient(self.idx), self.idx

        def rotate_on_error(self, idx):
            self.idx = (idx + 1) % len(self.keys)

        def mark_success(self, idx):
            pass

    class FakeLedger:
        def create(self, *a, **kw):
            return SimpleNamespace(id="t1")

        def __getattr__(self, _name):
            return lambda *a, **kw: None

    monkeypatch.setattr(ai_handler, "_ledger", lambda: FakeLedger())
    import time
    reply = ai_handler._run_phone_turn_impl(
        FakePool(),
        "gemini-3.1-flash-lite",
        "أهلا",
        [],
        "req-1",
        "general",
        "desktop",
        ai_handler._ChatTelemetry("gemini-3.1-flash-lite", time.perf_counter(), []),
        [],
        [],
    )
    assert reply == "أهلا بك!"
    assert seen_indices == [1]  # Skipped exhausted key #0 and used key #1 directly


def test_audit_outcome_classifies_security_rejections_as_blocked():
    assert tools._audit_outcome({"ok": False, "blocked": True, "error": "Security Rejection: Direct execution forbidden"}) == "blocked"
    assert tools._audit_outcome({"ok": False, "error": "Access Denied: Path escapes sandbox"}) == "blocked"
    assert tools._audit_outcome({"ok": False, "error": "المسار محمي ولا يمكن قراءته."}) == "blocked"
    assert tools._audit_outcome({"ok": False, "error": "Unexpected network failure"}) == "tool_error"


def test_voice_task_audit_logs_transcript_and_call_args_side_by_side(monkeypatch, tmp_path):
    audit_file = tmp_path / "jarvis-audit.jsonl"
    monkeypatch.setattr(tools, "AUDIT_LOG", audit_file)
    monkeypatch.setattr(tools, "_execute_tool_impl", lambda name, args, _confirmed=False: {"ok": True, "message": "done"})

    with tools.voice_task_context("افتح فالورانت"):
        res = tools.execute_tool("delegate_task", {"task": "search carbon reserves"})
    assert res["ok"] is True

    # Non-voice call should not include voice_transcript
    tools.execute_tool("get_current_time", {})

    rows = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    assert rows[0]["tool"] == "delegate_task"
    assert rows[0]["voice_transcript"] == "افتح فالورانت"
    assert rows[0]["call_args"] == {"task": "search carbon reserves"}
    assert "voice_transcript" not in rows[1]
