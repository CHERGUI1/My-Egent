import tempfile
import hashlib
import threading
import time
from pathlib import Path

import proactive_engine
import pytest
import tools
import tools_files
from modules.core import local_reminder


@pytest.fixture(autouse=True)
def isolate_folder_permission_history(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_PERMISSION_HISTORY_PATH", str(tmp_path / "jarvis-permissions.jsonl"))


def _a6_post_decision(port, token, request_id, decision):
    import http.client
    import json
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    payload = json.dumps({"request_id": request_id, "decision": decision})
    headers = {
        "Origin": f"http://127.0.0.1:{port}",
        "Content-Type": "application/json",
        "X-Jarvis-Session-Token": token,
    }
    connection.request("POST", "/api/folder-policy/requests/decision", payload, headers)
    response = connection.getresponse()
    body = json.loads(response.read())
    status = response.status
    connection.close()
    return status, body


def test_search_files_returns_a_real_match(monkeypatch):
    monkeypatch.setattr(tools_files.folder_policy, "list_grants", lambda: [{"path": str(Path(__file__).parent), "level": "read_write", "expires_at": None}])
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temporary:
        root = Path(temporary)
        sample = root / "golden.txt"
        sample.write_text("jarvis-golden-search-marker", encoding="utf-8")
        monkeypatch.setattr(tools, "AUDIT_LOG", root / "audit.jsonl")

        result = tools.execute_tool(
            "search_files",
            {"query": "jarvis-golden-search-marker", "path": str(root)},
        )

        assert result["ok"] is True
        assert any(match["path"] == str(sample) for match in result["matches"])


def test_work_env_and_browser_data_are_excluded(monkeypatch):
    import folder_policy
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        local = Path(temp) / "local"
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: local / "JARVIS" / "folder-permissions.json")
        monkeypatch.setattr(folder_policy, "_known_folder_path", lambda _name: None)
        assert tools_files._resolve_approved_path(str(tools_files.WORK_DIR)) is None
        assert tools_files._resolve_approved_path(str(tools_files.PROJECT_ROOT / ".env")) is None
        browser_data = tools_files.Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "User Data"
        assert tools_files._resolve_approved_path(str(browser_data)) is None
        assert folder_policy._protected(tools_files.WORK_DIR / "extra_keys.json")
        assert folder_policy._protected(tools_files.PROJECT_ROOT / "keys" / "extra_keys.json")


def test_protected_paths_are_rejected_without_folder_approval_card(monkeypatch, tmp_path):
    import folder_policy
    import smart_runtime

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("JARVIS_PERMISSION_HISTORY_PATH", str(tmp_path / "history.jsonl"))
    monkeypatch.setattr(folder_policy, "policy_path", lambda: tmp_path / "local" / "JARVIS" / "folder-permissions.json")
    monkeypatch.setattr(folder_policy, "_known_folder_path", lambda _name: None)
    arbitrary_key_path = tmp_path / "granted-root" / "extra_keys.json"
    arbitrary_key_path.parent.mkdir()
    browser_path = Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "User Data" / "Local State"
    protected_paths = [
        tools_files.PROJECT_ROOT / "work" / "extra_keys.json",
        tools_files.PROJECT_ROOT / ".env",
        arbitrary_key_path,
        browser_path,
    ]
    for protected_path in protected_paths:
        result = tools_files.read_text_file(str(protected_path))
        assert result["ok"] is False
        assert "محمي دائماً" in result["error"]
        assert not result.get("awaiting_approval")
        assert folder_policy.list_access_requests() == []

    grants = [{"path": str(tmp_path / "granted-root"), "level": "full"}, {"path": str(tools_files.PROJECT_ROOT), "level": "full"}, {"path": str(Path.home()), "level": "full"}]
    monkeypatch.setattr(smart_runtime, "_folder_permission_snapshot", lambda: grants)
    monkeypatch.setattr(smart_runtime, "_log_audit_parent", lambda _entry: None)
    for protected_path in protected_paths:
        code_result = smart_runtime.run_task("read protected path", f"open({str(protected_path)!r}, 'r').read()")
        assert code_result["ok"] is False
        assert "غير ممنوح للقراءة" in str(code_result.get("error"))
        assert folder_policy.list_access_requests() == []


def test_proactive_queue_accepts_events_from_other_threads(monkeypatch):
    scheduled = []
    delivered = []

    class LoopProbe:
        def is_closed(self):
            return False

        def is_running(self):
            return True

        def call_soon_threadsafe(self, callback):
            scheduled.append(callback)

    class QueueProbe:
        def put_nowait(self, message):
            delivered.append(message)

    monkeypatch.setattr(proactive_engine, "_suggestion_queue", QueueProbe())
    monkeypatch.setattr(proactive_engine, "_suggestion_loop", LoopProbe())
    result = []
    producer = threading.Thread(target=lambda: result.append(proactive_engine.enqueue_suggestion("thread-event")))
    producer.start()
    producer.join(timeout=1)

    assert not producer.is_alive()
    assert result == [True]
    assert delivered == []
    assert len(scheduled) == 1
    scheduled[0]()
    assert delivered == ["thread-event"]


def test_local_reminder_dispatches_through_thread_safe_queue(monkeypatch):
    scheduled = []
    delivered = []

    class LoopProbe:
        def is_closed(self):
            return False

        def is_running(self):
            return True

        def call_soon_threadsafe(self, callback):
            scheduled.append(callback)

    class QueueProbe:
        def put_nowait(self, message):
            delivered.append(message)

    class ImmediateTimer:
        def __init__(self, _delay, function):
            self.function = function

        def start(self):
            self.function()

    monkeypatch.setattr(proactive_engine, "_suggestion_queue", QueueProbe())
    monkeypatch.setattr(proactive_engine, "_suggestion_loop", LoopProbe())
    monkeypatch.setattr(local_reminder.threading, "Timer", ImmediateTimer)
    monkeypatch.setattr("ui_dashboard.get_dashboard", lambda: None)

    result = local_reminder.schedule_local_reminder(1, "golden reminder")

    assert result["ok"] is True
    assert len(scheduled) == 1
    scheduled[0]()
    assert delivered == ["[TIMER_DUE] golden reminder"]


def test_panel_decision_is_persisted_then_executed_and_queued_in_worker(monkeypatch, tmp_path):
    import json

    token = "panel-action-test"
    pending_file = tmp_path / "pending_confirmations.json"
    monkeypatch.setattr(tools, "PENDING_CONFIRMATIONS_FILE", pending_file)
    monkeypatch.setattr(tools, "PERMISSION_AUDIT_LOG", tmp_path / "permissions.jsonl")
    pending_file.write_text(json.dumps({token: {"name": "run_allowed_command", "arguments": {"command": "echo ok"}, "created_at": time.time()}}), encoding="utf-8")
    tool_calls = []
    queued = []
    monkeypatch.setattr(tools, "execute_tool", lambda name, args, _confirmed=False: tool_calls.append((name, args, _confirmed)) or {"ok": True, "stdout": "ok"})
    monkeypatch.setattr(proactive_engine, "enqueue_suggestion", lambda message: queued.append(message) or True)

    saved = tools.resolve_decision(token, True)
    assert saved["status"] == "decision_saved"
    assert json.loads(pending_file.read_text(encoding="utf-8"))[token]["decision"] == "approve"
    assert tool_calls == []

    result = tools.resolve_decision(token, True, execute=True)
    assert result["ok"] is True
    assert tool_calls == [("run_allowed_command", {"command": "echo ok"}, True)]
    assert any(message.startswith("[PENDING_RESULT ") for message in queued)


def test_panel_code_decision_executes_only_in_worker_and_queues_result(monkeypatch, tmp_path):
    import json

    token = "task-web-code"
    code = "print('approved')"
    pending_file = tmp_path / "pending_confirmations.json"
    monkeypatch.setattr(tools, "PENDING_CONFIRMATIONS_FILE", pending_file)
    monkeypatch.setattr(tools, "PERMISSION_AUDIT_LOG", tmp_path / "permissions.jsonl")
    queued = []
    monkeypatch.setattr(tools, "_enqueue_code_event", queued.append)
    monkeypatch.setattr("smart_runtime.run_task", lambda **_kwargs: {"ok": True, "stdout": "approved"})
    pending_file.write_text(json.dumps({token: {
        "name": "execute_autonomous_task",
        "arguments": {"instruction": "print a marker", "code": code, "code_hash": hashlib.sha256(code.encode()).hexdigest(), "tag": "test", "expires_at": time.time() + 300},
        "created_at": time.time(),
    }}), encoding="utf-8")

    assert tools.resolve_decision(token, True)["status"] == "decision_saved"
    result = tools.resolve_decision(token, True, execute=True)
    assert result["ok"] is True
    assert queued == ["[CODE_RESULT ok=true stdout=approved]"]


def test_panel_code_rejection_queues_rejected_event(monkeypatch, tmp_path):
    import json

    token = "task-web-reject"
    code = "print('must not run')"
    pending_file = tmp_path / "pending_confirmations.json"
    monkeypatch.setattr(tools, "PENDING_CONFIRMATIONS_FILE", pending_file)
    monkeypatch.setattr(tools, "PERMISSION_AUDIT_LOG", tmp_path / "permissions.jsonl")
    queued = []
    monkeypatch.setattr(tools, "_enqueue_code_event", queued.append)
    pending_file.write_text(json.dumps({token: {
        "name": "execute_autonomous_task",
        "arguments": {"instruction": "test", "code": code, "code_hash": hashlib.sha256(code.encode()).hexdigest(), "expires_at": time.time() + 300},
        "created_at": time.time(),
    }}), encoding="utf-8")

    assert tools.resolve_decision(token, False)["status"] == "decision_saved"
    result = tools.resolve_decision(token, False, execute=True)
    assert result["decision"] == "rejected"
    assert queued == ["[CODE_REJECTED]"]


def _register_code_task(token, *, expires_at=None):
    code = "print('done')"
    code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
    payload = {
        "action": "execute_autonomous_task",
        "instruction": "run test code",
        "code": code,
        "code_hash": code_hash,
        "tag": "test",
        "created_at": time.time(),
        "expires_at": expires_at if expires_at is not None else time.time() + 300,
    }
    with tools._PENDING_CONFIRMATIONS_LOCK:
        tools._PENDING_CONFIRMATIONS[token] = ("execute_autonomous_task", payload)
    return code_hash


def test_cockpit_code_approval_path_is_disabled(monkeypatch):
    token = "golden-cockpit-disabled"
    code_hash = _register_code_task(token)
    monkeypatch.setattr("smart_runtime.run_task", lambda **kwargs: pytest.fail("Cockpit must not execute code"))

    tools._handle_ui_decision(token, code_hash, True)

    assert token in tools._PENDING_CONFIRMATIONS
    ui_source = Path("ui_dashboard.py").read_text(encoding="utf-8")
    assert 'self.notebook.add(self.tab_approval' not in ui_source
    assert "ui.show_approval_request(" not in Path("tools.py").read_text(encoding="utf-8")


def test_code_card_expiry_queues_expired_event(monkeypatch):
    events = []
    token = "golden-expired"
    code_hash = _register_code_task(token, expires_at=time.time() - 1)
    monkeypatch.setattr(tools, "_save_pending_confirmations", lambda: None)
    monkeypatch.setattr(tools, "_enqueue_code_event", events.append)

    tools._expire_autonomous_task(token, code_hash)

    assert events == ["[CODE_EXPIRED]"]


def test_confirm_action_cannot_approve_tier_three_without_panel_button(monkeypatch):
    token = "golden-tier-three"
    with tools._PENDING_CONFIRMATIONS_LOCK:
        tools._PENDING_CONFIRMATIONS[token] = ("send_whatsapp_message", {"message": "hello"})
    monkeypatch.setattr(tools, "_load_pending_confirmations", lambda: None)
    monkeypatch.setattr(tools, "_save_pending_confirmations", lambda: None)
    monkeypatch.setattr(tools, "execute_tool", lambda *args, **kwargs: pytest.fail("tier 3 tool executed"))

    result = tools._confirm_pending_action(token)

    assert result["ok"] is False
    assert result["permission_denied"] is True
    assert token in tools._PENDING_CONFIRMATIONS


def test_confirm_action_is_not_exposed_to_voice_or_phone_model():
    voice_names = {
        declaration["name"]
        for group in tools.VOICE_TOOL_DECLARATIONS
        for declaration in group.get("function_declarations", [])
    }
    assert "confirm_action" not in voice_names
    import phone_dashboard
    assert "confirm_action" not in phone_dashboard.PHONE_ALLOWED_TOOL_NAMES
    all_names = {d["name"] for group in tools.TOOL_DECLARATIONS for d in group.get("function_declarations", [])}
    assert "confirm_action" not in all_names


def test_tier_three_stages_panel_card_instead_of_executing_or_voice_confirmation(monkeypatch):
    monkeypatch.setenv("JARVIS_PERMISSION_PROFILE", "normal")
    monkeypatch.setattr("dashboard.settings._load_settings", lambda: {"permission_mode": "normal"})
    monkeypatch.setattr(tools, "_PENDING_CONFIRMATIONS", {})
    monkeypatch.setattr(tools, "_load_pending_confirmations", lambda: None)
    monkeypatch.setattr(tools, "_save_pending_confirmations", lambda: None)
    monkeypatch.setattr(tools, "_record_permission_event", lambda *args, **kwargs: None)
    result = tools.execute_tool("send_whatsapp_message", {"message": "hello"})
    assert result["confirmation_required"] is True
    assert "panel Approve button" in result["message"]


def test_folder_grants_gate_reads_writes_and_protect_path_escapes(monkeypatch):
    import folder_policy
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        monkeypatch.setenv("LOCALAPPDATA", str(root / "local"))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: root / "local" / "JARVIS" / "folder-permissions.json")
        allowed = root / "allowed"
        allowed.mkdir()
        outside = root / "outside.txt"
        outside.write_text("private", encoding="utf-8")
        source = allowed / "sample.txt"
        source.write_text("before", encoding="utf-8")
        folder_policy.add_grant(str(allowed), "read")
        assert tools_files.read_text_file(str(source))["content"] == "before"
        assert tools_files.manage_file("write_text", str(source), content="blocked")["ok"] is False
        folder_policy.add_grant(str(allowed), "read_write")
        policy_backups = list((root / "local" / "JARVIS" / "backups").glob("folder-permissions-*.json"))
        assert policy_backups, "updating folder policy must preserve its prior copy"
        blocked_overwrite = tools_files.manage_file("write_text", str(source), content="after")
        assert blocked_overwrite["ok"] is False
        assert blocked_overwrite.get("destructive_overwrite_blocked") is True
        assert source.read_text(encoding="utf-8") == "before"
        result = tools_files.manage_file("write_text", str(source), content="after", replace_all=True)
        assert result["ok"] is True
        assert Path(result["backup"]).read_text(encoding="utf-8") == "before"
        assert tools_files.read_text_file(str(outside))["ok"] is False
        assert folder_policy.authorize(allowed / ".." / "outside.txt", "read") is None
        folder_policy.add_grant(str(allowed), "full")
        deleted = tools_files.manage_file("delete", str(source))
        assert deleted["ok"] is True
        assert not source.exists()
        assert Path(deleted["trash_path"]).is_file()
        assert Path(deleted["backup"]).is_file()


def test_folder_policy_permanent_exclusions_win_over_grants():
    import folder_policy
    assert folder_policy._protected(tools_files.WORK_DIR.resolve())
    assert folder_policy._protected((tools_files.PROJECT_ROOT / ".env").resolve())
    assert folder_policy._protected((Path.home() / "AppData" / "Local" / "Google" / "Chrome").resolve())


def test_folder_grant_rejects_junction_escape(monkeypatch):
    import folder_policy
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        monkeypatch.setenv("LOCALAPPDATA", str(root / "local"))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: root / "local" / "JARVIS" / "folder-permissions.json")
        allowed = root / "allowed"
        external = root / "external"
        allowed.mkdir()
        external.mkdir()
        (external / "secret.txt").write_text("secret", encoding="utf-8")
        folder_policy.add_grant(str(allowed), "read")
        junction = allowed / "jump"
        import subprocess
        completed = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(external)], capture_output=True, text=True)
        if completed.returncode != 0:
            pytest.skip(f"Windows junction creation unavailable: {completed.stderr.strip()}")
        assert tools_files.read_text_file(str(junction / "secret.txt"))["ok"] is False


def test_model_instructions_prefer_tools_then_code_then_screen():
    main_source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    from modules.core.task_orchestrator import _system_prompt
    expected_order = "(1) call a direct local tool"
    assert expected_order in main_source
    assert "(2) use sandbox code" in main_source
    assert "(3) use the screen as a last resort" in main_source
    assert "Always use manage_file, manage_file_batch, read_text_file, list_files, or search_files for user-file creation, reading, editing, listing, or searching." in main_source
    assert "For a multi-file change, or creating a folder before moving/copying files into it, call manage_file_batch once" in main_source
    assert "Never use generated code to perform user-file operations." in main_source
    task_prompt = _system_prompt("test", "", set())
    assert "(1) use a direct tool" in task_prompt
    assert "(2) use sandbox code" in task_prompt
    assert "(3) use screen interaction last" in task_prompt
    assert "For a task that changes multiple files" in task_prompt
    assert "call manage_file_batch once with the complete ordered operation list" in task_prompt
    assert "Never use generated code or another tool path for user-file operations." in task_prompt

    declarations = [declaration for group in tools.TOOL_DECLARATIONS for declaration in group.get("function_declarations", [])]
    code_tool = next(declaration for declaration in declarations if declaration["name"] == "execute_autonomous_task")
    assert "calculations, data or format conversion, and processing content" in code_tool["description"]
    assert "do not use this tool for those operations" in code_tool["description"]
    assert "Use this for file editing" not in code_tool["description"]


def test_folder_permission_changes_require_local_panel_session():
    from email.message import Message
    from approval_endpoint import get_session_token
    from dashboard.routes import make_handler

    handler_type = make_handler("dashboard-token", None, "", None)
    handler = object.__new__(handler_type)
    handler.client_address = ("127.0.0.1", 12345)
    handler.headers = Message()
    handler.headers["Host"] = "127.0.0.1:8000"
    handler.headers["Origin"] = "http://127.0.0.1:8000"
    handler.headers["X-Jarvis-Session-Token"] = get_session_token()
    assert handler._folder_policy_panel_authorized() is True

    handler.client_address = ("192.168.1.20", 12345)
    assert handler._folder_policy_panel_authorized() is False
    handler.client_address = ("127.0.0.1", 12345)
    handler.headers.replace_header("Origin", "https://evil.example")
    assert handler._folder_policy_panel_authorized() is False


def test_first_policy_load_seeds_known_folders_and_private_workspace(monkeypatch):
    import folder_policy
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        local = root / "local"
        desktop = root / "onedrive" / "Desktop"
        documents = root / "Documents"
        downloads = root / "Downloads"
        for folder in (desktop, documents, downloads):
            folder.mkdir(parents=True)
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: local / "JARVIS" / "folder-permissions.json")
        monkeypatch.setattr(folder_policy, "_known_folder_path", lambda name: {"desktop": desktop, "documents": documents, "downloads": downloads}.get(name))

        grants = folder_policy.list_grants()

        assert {Path(grant["path"]) for grant in grants} == {
            desktop.resolve(), documents.resolve(), downloads.resolve(), (local / "JARVIS" / "workspace").resolve(),
        }
        levels = {Path(grant["path"]): grant["level"] for grant in grants}
        assert levels[desktop.resolve()] == "read_write"
        assert levels[documents.resolve()] == "read"
        assert levels[downloads.resolve()] == "read"
        assert levels[(local / "JARVIS" / "workspace").resolve()] == "full"
        assert folder_policy.policy_path().is_file()


def test_folder_grant_endpoint_requires_session_token(monkeypatch):
    import http.client
    import json
    import threading
    from http.server import ThreadingHTTPServer

    import folder_policy
    import dashboard.routes as dashboard_routes
    from approval_endpoint import get_session_token
    from dashboard.routes import make_handler

    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        local = root / "local"
        allowed = root / "allowed"
        allowed.mkdir()
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: local / "JARVIS" / "folder-permissions.json")
        monkeypatch.setattr(folder_policy, "_known_folder_path", lambda _name: None)
        monkeypatch.setattr(dashboard_routes, "_pick_windows_folder", lambda: str(allowed))

        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler("dashboard-token", None, "", None))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            payload = json.dumps({"path": str(allowed), "level": "read"})
            headers = {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"}
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("POST", "/api/folder-policy/grants/add", payload, headers)
            denied = connection.getresponse()
            denied.read()
            assert denied.status == 403
            connection.close()

            headers["X-Jarvis-Session-Token"] = get_session_token()
            headers["Host"] = "evil.example"
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("POST", "/api/folder-policy/grants/add", payload, headers)
            bad_host = connection.getresponse()
            bad_host.read()
            assert bad_host.status == 403
            connection.close()
            headers["Host"] = f"127.0.0.1:{port}"
            headers["Origin"] = "https://evil.example"
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("POST", "/api/folder-policy/grants/add", payload, headers)
            bad_origin = connection.getresponse()
            bad_origin.read()
            assert bad_origin.status == 403
            connection.close()
            headers["Origin"] = f"http://127.0.0.1:{port}"
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("POST", "/api/folder-policy/grants/add", payload, headers)
            accepted = connection.getresponse()
            body = json.loads(accepted.read())
            assert accepted.status == 200
            assert body["ok"] is True
            assert any(Path(grant["path"]) == allowed.resolve() for grant in body["grants"])
            connection.close()

            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("POST", "/api/folder-policy/pick", "{}", headers)
            picked = connection.getresponse()
            picked_body = json.loads(picked.read())
            assert picked.status == 200
            assert picked_body["path"] == str(allowed.resolve())
            connection.close()

            folder_policy.record_rejection(allowed / "private.txt", "read")
            headers["X-Jarvis-Token"] = "dashboard-token"
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("GET", "/api/folder-policy", headers=headers)
            summary_response = connection.getresponse()
            summary = json.loads(summary_response.read())
            assert summary_response.status == 200
            assert summary["summary"]["granted_count"] == sum(item["status"] == "active" for item in summary["grants"])
            assert summary["summary"]["last_rejection"]["operation"] == "read"
            assert summary["summary"]["last_rejection"]["path"] == str((allowed / "private.txt").resolve())
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_ungranted_read_creates_card_and_allow_once_executes_exactly_once(monkeypatch):
    import http.client
    import json
    import threading
    from http.server import ThreadingHTTPServer

    import folder_policy
    import proactive_engine
    from approval_endpoint import get_session_token
    from dashboard.routes import make_handler

    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        local = root / "local"
        allowed_later = root / "not-yet-granted"
        allowed_later.mkdir()
        target = allowed_later / "notes.txt"
        target.write_text("exact file result", encoding="utf-8")
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: local / "JARVIS" / "folder-permissions.json")
        monkeypatch.setattr(folder_policy, "_known_folder_path", lambda _name: None)
        monkeypatch.setattr(folder_policy, "_PENDING_REQUESTS", {})
        events = []
        monkeypatch.setattr(proactive_engine, "enqueue_suggestion", events.append)

        first = tools_files.read_text_file(str(target))
        assert first["awaiting_approval"] is True
        assert first["error"] == "بانتظار قرار المستخدم."
        requests = folder_policy.list_access_requests()
        assert len(requests) == 1
        assert requests[0]["path"] == str(target.resolve())

        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler("dashboard-token", None, "", None))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("GET", "/api/permissions/history", headers={"X-Jarvis-Token": "dashboard-token"})
            response = connection.getresponse()
            history = json.loads(response.read())
            connection.close()
            assert any(event.get("token") == first["request_id"] and event.get("decision") == "requested" for event in history["events"])

            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            headers = {
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-Jarvis-Session-Token": get_session_token(),
            }
            payload = json.dumps({"request_id": first["request_id"], "decision": "allow_once"})
            connection.request("POST", "/api/folder-policy/requests/decision", payload, headers)
            response = connection.getresponse()
            body = json.loads(response.read())
            connection.close()
            assert response.status == 202
            assert body["status"] == "decision_saved"
            assert not folder_policy.authorize(target, "read")
            processed = folder_policy.process_next_access_decision()
            assert processed["state"] == "completed"
            assert processed["result"]["content"] == "exact file result"
            repeated_status, repeated_body = _a6_post_decision(port, get_session_token(), first["request_id"], "allow_once")
            assert repeated_status == 409
            assert repeated_body["ok"] is False

            rejected_file = root / "rejected.txt"
            rejected_file.write_text("do not return", encoding="utf-8")
            denied = tools_files.read_text_file(str(rejected_file))
            assert denied["awaiting_approval"] is True
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            payload = json.dumps({"request_id": denied["request_id"], "decision": "reject"})
            connection.request("POST", "/api/folder-policy/requests/decision", payload, headers)
            response = connection.getresponse()
            body = json.loads(response.read())
            connection.close()
            assert response.status == 202
            assert body["status"] == "decision_saved"
            processed = folder_policy.process_next_access_decision()
            assert processed["state"] == "rejected"
            assert folder_policy.authorize(rejected_file, "read") is None
            assert any('"status": "رُفض"' in event for event in events)
            assert any("نُفِّذ" in event and "exact file result" in event for event in events)

            assert folder_policy.authorize(target, "read") is None
            second = tools_files.read_text_file(str(target))
            assert second["awaiting_approval"] is True
            assert second["request_id"] != first["request_id"]
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            payload = json.dumps({"request_id": second["request_id"], "decision": "add_folder"})
            connection.request("POST", "/api/folder-policy/requests/decision", payload, headers)
            response = connection.getresponse()
            body = json.loads(response.read())
            connection.close()
            assert response.status == 202
            assert body["status"] == "decision_saved"
            processed = folder_policy.process_next_access_decision()
            assert processed["state"] == "completed"
            assert processed["result"]["content"] == "exact file result"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        assert folder_policy.authorize(target, "read") is not None
        assert tools_files.read_text_file(str(target))["content"] == "exact file result"


def test_ungranted_read_reject_notifies_model_without_reading(monkeypatch):
    import folder_policy
    import proactive_engine

    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        local = root / "local"
        target = root / "private.txt"
        target.write_text("must stay unread", encoding="utf-8")
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: local / "JARVIS" / "folder-permissions.json")
        monkeypatch.setattr(folder_policy, "_known_folder_path", lambda _name: None)
        monkeypatch.setattr(folder_policy, "_PENDING_REQUESTS", {})
        events = []
        monkeypatch.setattr(proactive_engine, "enqueue_suggestion", events.append)
        result = tools_files.read_text_file(str(target))
        request = folder_policy.take_access_request(result["request_id"])
        assert request is not None
        folder_policy.queue_access_result("رُفض", request, {"ok": False, "error": "رُفض طلب الوصول."})
        assert any("رُفض" in event for event in events)
        assert folder_policy.authorize(target, "read") is None


def test_permanent_folder_exceptions_cannot_be_granted(monkeypatch):
    import folder_policy
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        monkeypatch.setenv("LOCALAPPDATA", str(root / "local"))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: root / "local" / "JARVIS" / "folder-permissions.json")
        protected = [root / ".env", root / "work", root / "AppData" / "Local" / "Google" / "Chrome" / "User Data"]
        for path in protected:
            path.mkdir(parents=True, exist_ok=True)
            with pytest.raises(ValueError, match="permanently protected|permanently"):
                folder_policy.add_grant(str(path), "full")


def test_ungranted_file_tools_return_actionable_path_denial(monkeypatch):
    import folder_policy
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        local = root / "local"
        folder = root / "ungranted"
        folder.mkdir()
        (folder / "sample.txt").write_text("sample text", encoding="utf-8")
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: local / "JARVIS" / "folder-permissions.json")
        monkeypatch.setattr(folder_policy, "_known_folder_path", lambda _name: None)
        monkeypatch.setattr(folder_policy, "_PENDING_REQUESTS", {})

        cases = [
            (tools_files.read_text_file(str(folder / "sample.txt")), folder / "sample.txt"),
            (tools_files.list_files(str(folder)), folder),
            (tools_files.search_files("sample", str(folder)), folder),
            (tools_files.manage_file("write_text", str(folder / "new.txt"), content="new"), folder / "new.txt"),
        ]
        assert all(result["error"] == "بانتظار قرار المستخدم." for result, _path in cases)
        assert all(result.get("awaiting_approval") is True for result, _path in cases)
        assert all(tools._audit_outcome(result) == "awaiting_approval" for result, _path in cases)


def test_folder_access_request_survives_module_restart_and_is_announced(monkeypatch):
    import importlib
    import folder_policy
    import proactive_engine

    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        monkeypatch.setenv("LOCALAPPDATA", str(root / "local"))
        monkeypatch.setattr(folder_policy, "_known_folder_path", lambda _name: None)
        events = []
        monkeypatch.setattr(proactive_engine, "enqueue_suggestion", events.append)
        target = root / "not-granted" / "new.txt"
        request = folder_policy.create_access_request(target, "write", "manage_file", {"operation": "write_text"})
        assert request is not None
        assert events and events[0].startswith("[PENDING_DECISION ")
        assert (root / "local" / "JARVIS" / "folder-access-requests.json").exists()

        importlib.reload(folder_policy)
        pending = folder_policy.list_access_requests()
        assert [item["request_id"] for item in pending] == [request["request_id"]]
        claimed = folder_policy.take_access_request(request["request_id"])
        assert claimed and claimed["original_task"] == ""
        assert folder_policy.list_access_requests() == []


def _make_pending_folder_read(monkeypatch, request_fixture, *, target_name="race.txt"):
    import folder_policy

    temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
    request_fixture.addfinalizer(temporary.cleanup)
    root = Path(temporary.name)
    local = root / "local-policy"
    target = root / target_name
    target.write_text("ready result", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(folder_policy, "policy_path", lambda: local / "JARVIS" / "folder-permissions.json")
    monkeypatch.setattr(folder_policy, "_known_folder_path", lambda _name: None)
    monkeypatch.setattr(folder_policy, "_PENDING_REQUESTS", {})
    request = folder_policy.create_access_request(
        target,
        "read",
        "read_text_file",
        {"path": str(target), "_folder_requested_field": "path"},
    )
    assert request is not None
    return folder_policy, target, request


def _poll_folder_decision_until_processed(folder_policy, request_id, output, started=None):
    if started is not None:
        started.set()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        ready = dict(folder_policy.list_decided_access_request_ids())
        if request_id in ready:
            output.append(tools.resolve_decision(request_id, ready[request_id], execute=True))
            return
        time.sleep(0.02)
    output.append(None)


def test_folder_decision_saved_before_worker_starts_is_processed(monkeypatch, request):
    import folder_policy
    import proactive_engine

    folder_policy, target, pending = _make_pending_folder_read(monkeypatch, request)
    events = []
    monkeypatch.setattr(proactive_engine, "enqueue_suggestion", lambda message: events.append(message) or True)
    assert folder_policy.record_access_decision(pending["request_id"], "allow_once")
    stored = folder_policy._read_pending()[pending["request_id"]]
    assert stored["state"] == "approved"

    processed = []
    worker = threading.Thread(target=_poll_folder_decision_until_processed, args=(folder_policy, pending["request_id"], processed))
    worker.start()
    worker.join(timeout=4)

    assert processed and processed[0]["result"]["content"] == "ready result"
    assert folder_policy._read_pending()[pending["request_id"]]["state"] == "executed"
    assert sum(message.startswith("[PENDING_RESULT ") for message in events) == 1
    assert target.read_text(encoding="utf-8") == "ready result"


def test_folder_decision_after_worker_starts_is_processed(monkeypatch, request):
    import folder_policy
    import proactive_engine

    folder_policy, _target, pending = _make_pending_folder_read(monkeypatch, request)
    events = []
    monkeypatch.setattr(proactive_engine, "enqueue_suggestion", lambda message: events.append(message) or True)
    processed = []
    started = threading.Event()
    worker = threading.Thread(target=_poll_folder_decision_until_processed, args=(folder_policy, pending["request_id"], processed, started))
    worker.start()
    assert started.wait(timeout=1)
    assert folder_policy.record_access_decision(pending["request_id"], "allow_once")
    worker.join(timeout=4)

    assert processed and processed[0]["result"]["content"] == "ready result"
    assert folder_policy._read_pending()[pending["request_id"]]["state"] == "executed"
    assert sum(message.startswith("[PENDING_RESULT ") for message in events) == 1


def test_folder_rejection_is_persisted_and_result_is_queued(monkeypatch, request):
    import folder_policy
    import proactive_engine

    folder_policy, _target, pending = _make_pending_folder_read(monkeypatch, request)
    events = []
    monkeypatch.setattr(proactive_engine, "enqueue_suggestion", lambda message: events.append(message) or True)
    assert folder_policy.record_access_decision(pending["request_id"], "reject")
    assert folder_policy._read_pending()[pending["request_id"]]["state"] == "rejected"

    processed = folder_policy.process_access_decision(pending["request_id"])
    assert processed["state"] == "rejected"
    assert any(message.startswith("[PENDING_RESULT ") and '"status": "رُفض"' in message for message in events)
    assert folder_policy._read_pending()[pending["request_id"]]["state"] == "rejected"


def test_duplicate_folder_request_reuses_active_card_and_emits_one_notice(monkeypatch, request):
    import folder_policy
    import proactive_engine

    events = []
    persisted_before_notice = []

    def capture_notice(message):
        import json
        request_id = json.loads(message[len("[PENDING_DECISION "):-1])["request_id"]
        persisted_before_notice.append(request_id in folder_policy._read_pending())
        events.append(message)
        return True

    monkeypatch.setattr(proactive_engine, "enqueue_suggestion", capture_notice)
    folder_policy, target, first = _make_pending_folder_read(monkeypatch, request)
    repeated = folder_policy.create_access_request(
        target,
        "read",
        "search_files",
        {"path": str(target), "query": "same file", "_folder_requested_field": "path"},
    )

    assert repeated["request_id"] == first["request_id"]
    assert len(folder_policy.list_access_requests()) == 1
    assert sum(message.startswith("[PENDING_DECISION ") for message in events) == 1
    assert persisted_before_notice == [True]


def test_folder_decision_is_consumed_once(monkeypatch, request):
    import folder_policy
    import proactive_engine

    folder_policy, _target, pending = _make_pending_folder_read(monkeypatch, request)
    events = []
    monkeypatch.setattr(proactive_engine, "enqueue_suggestion", lambda message: events.append(message) or True)
    assert folder_policy.record_access_decision(pending["request_id"], "allow_once")
    first = folder_policy.process_access_decision(pending["request_id"])
    second = folder_policy.process_access_decision(pending["request_id"])

    assert first and first["result"]["content"] == "ready result"
    assert second is None
    assert sum(message.startswith("[PENDING_RESULT ") for message in events) == 1


def test_ungranted_write_allow_once_creates_file_once(monkeypatch):
    import folder_policy
    import tools_files

    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
        root = Path(temp)
        local = root / "local-policy"
        folder = root / "Desktop"
        folder.mkdir()
        target = folder / "created-once.txt"
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        monkeypatch.setattr(folder_policy, "policy_path", lambda: local / "JARVIS" / "folder-permissions.json")
        monkeypatch.setattr(folder_policy, "_known_folder_path", lambda _name: None)
        monkeypatch.setattr(folder_policy, "_PENDING_REQUESTS", {})

        pending = tools_files.manage_file("write_text", str(target), content="done\n")
        assert pending["awaiting_approval"] is True
        request = folder_policy.take_access_request(pending["request_id"])
        assert request is not None
        result = tools_files.execute_folder_access_request(request)

        assert result["ok"] is True
        assert target.read_text(encoding="utf-8") == "done\n"
        assert folder_policy.authorize(target, "write") is None
        assert folder_policy.list_access_requests() == []


def test_models_and_generated_code_cannot_edit_folder_policy():
    import smart_runtime
    names = {declaration["name"] for group in tools.TOOL_DECLARATIONS for declaration in group.get("function_declarations", [])}
    assert not names.intersection({"add_folder_permission", "grant_folder_access", "set_folder_permissions"})
    allowed, reason = smart_runtime.validate_code_ast("import folder_policy")
    assert allowed is False
    assert "not in approved whitelist" in reason


def test_sandbox_reads_file_under_read_grant(monkeypatch, tmp_path):
    import smart_runtime
    allowed = tmp_path / "read-only"
    allowed.mkdir()
    sample = allowed / "sample.txt"
    sample.write_text("readable", encoding="utf-8")
    monkeypatch.setattr(smart_runtime, "_folder_permission_snapshot", lambda: [{"path": str(allowed), "level": "read"}])
    result = smart_runtime.run_task(
        "read granted file",
        f"from pathlib import Path\nprint(Path({str(sample)!r}).read_text(encoding='utf-8'))",
    )
    assert result["ok"] is True
    assert result["stdout"] == "readable"


def test_sandbox_rejects_write_under_read_grant_with_clear_guidance(monkeypatch, tmp_path):
    import smart_runtime
    allowed = tmp_path / "read-only"
    allowed.mkdir()
    sample = allowed / "new.txt"
    monkeypatch.setattr(smart_runtime, "_folder_permission_snapshot", lambda: [{"path": str(allowed), "level": "read"}])
    result = smart_runtime.run_task(
        "write denied file",
        f"from pathlib import Path\nPath({str(sample)!r}).write_text('no', encoding='utf-8')",
    )
    assert result["ok"] is False
    assert "غير ممنوح للكتابة" in result["error"]
    assert "عمليات ملفات المستخدم تتم بـ manage_file وread_text_file وlist_files" in result["error"]
    assert sample.exists() is False


def test_sandbox_write_grant_creates_backup(monkeypatch, tmp_path):
    import smart_runtime
    allowed = tmp_path / "read-write"
    allowed.mkdir()
    sample = allowed / "existing.txt"
    sample.write_text("before", encoding="utf-8")
    monkeypatch.setattr(smart_runtime, "_folder_permission_snapshot", lambda: [{"path": str(allowed), "level": "read_write"}])
    result = smart_runtime.run_task(
        "write granted file",
        f"from pathlib import Path\nPath({str(sample)!r}).write_text('after', encoding='utf-8')",
    )
    assert result["ok"] is True
    assert sample.read_text(encoding="utf-8") == "after"
    backup_dir = Path(result["output_files"][0]).parent
    backups = list(backup_dir.glob("*-existing.txt"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "before"


def test_sandbox_denies_parent_escape_and_protected_work(monkeypatch, tmp_path):
    import smart_runtime
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    work_target = Path(__file__).resolve().parents[1] / "work" / "do-not-read.txt"
    monkeypatch.setattr(smart_runtime, "_folder_permission_snapshot", lambda: [{"path": str(allowed), "level": "full"}, {"path": str(Path(__file__).resolve().parents[1]), "level": "full"}])
    escape = smart_runtime.run_task(
        "read traversal",
        f"from pathlib import Path\nprint(Path({str(allowed / '..' / 'outside.txt')!r}).read_text())",
    )
    protected = smart_runtime.run_task(
        "read protected work",
        f"from pathlib import Path\nprint(Path({str(work_target)!r}).read_text())",
    )
    assert escape["ok"] is False
    assert "غير ممنوح للقراءة" in escape["error"]
    assert protected["ok"] is False
    assert "غير ممنوح للقراءة" in protected["error"]


def test_sandbox_permission_snapshot_cannot_be_reassigned_by_task_code(monkeypatch, tmp_path):
    import smart_runtime
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("not granted", encoding="utf-8")
    monkeypatch.setattr(smart_runtime, "_folder_permission_snapshot", lambda: [{"path": str(allowed), "level": "read"}])
    code = (
        "from pathlib import Path\n"
        f"_GRANTS = ((Path({str(tmp_path)!r}), 'full'),)\n"
        f"print(Path({str(secret)!r}).read_text())"
    )
    result = smart_runtime.run_task("change permission snapshot", code)
    assert result["ok"] is False
    assert "غير ممنوح للقراءة" in result["error"]


def test_sandbox_allows_os_path_and_converts_path_enumeration_to_file_tool_guidance():
    import smart_runtime
    allowed, _ = smart_runtime.validate_code_ast("import os\nimport pathlib\nprint(os.path.basename('a/b'))")
    assert allowed is True
    allowed, reason = smart_runtime.validate_code_ast("import os\nos.listdir('C:/')")
    assert allowed is False
    assert "عمليات ملفات المستخدم تتم بـ manage_file وread_text_file وlist_files" in reason


def test_failed_live_steps_render_red_and_do_not_claim_voice_approval():
    root = Path(__file__).resolve().parents[1]
    main_source = (root / "main.py").read_text(encoding="utf-8")
    dashboard = (root / "desktop_pc_next.html").read_text(encoding="utf-8")
    assert '"ok": str(bool(result.get("ok", False)))' in main_source
    assert "Voice approval was received, but the approved action failed" not in main_source
    assert "JARVIS could not complete this task. See the task details for the error." in main_source
    assert ".step.failed .step-dot" in dashboard
    assert "task.state==='failed'" in dashboard
    assert "failed?'×'" in dashboard


def test_folder_access_decision_updates_mission_banner_and_history():
    root = Path(__file__).resolve().parents[1]
    dashboard = (root / "desktop_pc_next.html").read_text(encoding="utf-8")
    main_source = (root / "main.py").read_text(encoding="utf-8")
    assert "async function waitForFolderDecision(requestId" in dashboard
    assert "['executed','rejected','execution_failed','no_effect','expired']" in dashboard
    assert "دفعة ملفات كاملة تنتظر موافقتك" in dashboard
    assert "حذف عنصر (صريح)" in dashboard
    assert "await refreshFolderAccessRequests();await loadPermissions();await refreshAll()" in dashboard
    assert "rejected:'Rejected'" in dashboard
    assert "async def watch_pending_decisions()" in main_source
    assert 'msg.startswith("[PENDING_RESULT ")' in main_source


