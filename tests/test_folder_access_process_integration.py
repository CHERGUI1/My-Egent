"""Cross-process folder approval integration for the local dashboard and JARVIS worker."""

from __future__ import annotations

import json
import multiprocessing
import os
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path


def _dashboard_process(local_path: str, ready, stop) -> None:
    os.environ["LOCALAPPDATA"] = local_path
    os.environ["JARVIS_PERMISSION_HISTORY_PATH"] = str(Path(local_path) / "history.jsonl")
    from approval_endpoint import get_session_token
    from dashboard.routes import make_handler

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler("a6-dashboard-test-token", None, "", None))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ready.put((server.server_address[1], get_session_token()))
    try:
        stop.wait(30)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _approval_dashboard_process(local_path: str, ready, stop) -> None:
    os.environ["LOCALAPPDATA"] = local_path
    os.environ["JARVIS_PERMISSION_HISTORY_PATH"] = str(Path(local_path) / "history.jsonl")
    from dashboard.routes import make_handler
    from http.server import ThreadingHTTPServer

    import tools
    tools.PENDING_CONFIRMATIONS_FILE = Path(local_path) / "pending_confirmations.json"
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler("a7-panel-token", None, "", None))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ready.put(server.server_address[1])
    try:
        stop.wait(30)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _code_jarvis_worker_process(local_path: str, decision: str, output) -> None:
    import asyncio
    import hashlib
    import json
    import time

    os.environ["LOCALAPPDATA"] = local_path
    os.environ["JARVIS_PERMISSION_HISTORY_PATH"] = str(Path(local_path) / "history.jsonl")
    import proactive_engine
    import tools
    import smart_runtime
    tools.PENDING_CONFIRMATIONS_FILE = Path(local_path) / "pending_confirmations.json"
    smart_runtime.AUDIT_LOG_FILE = Path(local_path) / "audit.jsonl"

    async def work() -> None:
        events = asyncio.Queue()
        proactive_engine.set_suggestion_queue(events)
        code = "print('a7-panel-approved')"
        staged = tools.prepare_autonomous_task("A7 separate-process approval test", code, "test")
        output.put({"phase": "prepared", "request_id": staged["confirmation_token"], "hash": hashlib.sha256(code.encode()).hexdigest()})
        deadline = asyncio.get_running_loop().time() + 15
        while asyncio.get_running_loop().time() < deadline:
            pending = tools.list_resolved_decision_ids()
            selected = next((approved for token, approved in pending if token == staged["confirmation_token"]), None)
            if selected is None:
                await asyncio.sleep(0.05)
                continue
            result = await asyncio.to_thread(tools.resolve_decision, staged["confirmation_token"], selected, execute=True)
            event = await asyncio.wait_for(events.get(), timeout=3)
            output.put({"phase": "finished", "result": result, "event": event, "decision": decision})
            return
        raise TimeoutError("JARVIS worker did not observe panel decision.")

    asyncio.run(work())


def _jarvis_main_process(local_path: str, target_path: str, output) -> None:
    import asyncio

    os.environ["LOCALAPPDATA"] = local_path
    os.environ["JARVIS_PERMISSION_HISTORY_PATH"] = str(Path(local_path) / "history.jsonl")
    import folder_policy
    import proactive_engine
    import tools
    from agent_core import TaskLedger

    async def work_once() -> None:
        event_queue = asyncio.Queue()
        proactive_engine.set_suggestion_queue(event_queue)
        ledger = TaskLedger(Path(local_path) / "jarvis-tasks.json")
        task = ledger.create("Read a file after folder approval", channel="voice")
        ledger.update(task.id, "awaiting_confirmation", "Waiting for folder access decision.")
        with folder_policy.pending_task_context(task.request, task.id):
            request = folder_policy.create_access_request(
                target_path,
                "read",
                "read_text_file",
                {"path": target_path, "_folder_requested_field": "path"},
            )
        output.put({"phase": "requested", "request": request})

        deadline = asyncio.get_running_loop().time() + 20
        while asyncio.get_running_loop().time() < deadline:
            ready = folder_policy.list_decided_access_request_ids()
            if not any(request_id == request["request_id"] for request_id, _decision in ready):
                await asyncio.sleep(0.05)
                continue
            decided = next(decision for request_id, decision in ready if request_id == request["request_id"])
            processed = await asyncio.to_thread(tools.resolve_decision, request["request_id"], decided, execute=True)
            if processed is None or not processed.get("request"):
                await asyncio.sleep(0.05)
                continue
            terminal_state = "rejected" if processed["state"] == "rejected" else (
                "completed" if processed["result"].get("ok") else "failed"
            )
            ledger.update(task.id, terminal_state, str(processed["result"].get("error") or "Stored file operation completed."))
            while True:
                message = await asyncio.wait_for(event_queue.get(), timeout=3)
                if message.startswith("[PENDING_RESULT "):
                    output.put({"phase": "completed", "processed": processed, "message": message, "task": ledger.all(10)[0]})
                    return
        raise TimeoutError("JARVIS worker did not observe the cross-process decision.")

    asyncio.run(work_once())


def _post_decision(port: int, token: str, request_id: str, decision: str) -> tuple[int, dict]:
    import http.client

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


def test_dashboard_decision_is_executed_and_queued_by_separate_jarvis_process():
    ctx = multiprocessing.get_context("spawn")
    temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
    root = Path(temporary.name)
    local = root / "process-local"
    target_dir = root / "download-request"
    target_dir.mkdir()
    target = target_dir / "cross-process.txt"
    target.write_text("result from the approved file", encoding="utf-8")
    ready = ctx.Queue()
    output = ctx.Queue()
    stop = ctx.Event()
    dashboard = ctx.Process(target=_dashboard_process, args=(str(local), ready, stop))
    jarvis = ctx.Process(target=_jarvis_main_process, args=(str(local), str(target), output))
    dashboard.start()
    jarvis.start()
    try:
        port, session_token = ready.get(timeout=20)
        request_notice = output.get(timeout=20)
        assert request_notice["phase"] == "requested"
        request_id = request_notice["request"]["request_id"]
        status, response = _post_decision(port, session_token, request_id, "allow_once")
        assert status == 202
        assert response["status"] == "decision_saved"

        final = output.get(timeout=20)
        assert final["phase"] == "completed"
        assert final["processed"]["state"] == "completed"
        assert final["processed"]["result"]["content"] == "result from the approved file"
        assert final["message"].startswith("[PENDING_RESULT ")
        queued = json.loads(final["message"][len("[PENDING_RESULT "):-1])
        assert queued["result"]["content"] == "result from the approved file"
        assert final["task"]["state"] == "completed"
        history = [json.loads(line) for line in (local / "history.jsonl").read_text(encoding="utf-8").splitlines()]
        decisions = [row["decision"] for row in history if row.get("token") == request_id]
        assert decisions == ["requested", "approved", "executed"]
    finally:
        stop.set()
        dashboard.join(timeout=6)
        jarvis.join(timeout=6)
        if dashboard.is_alive():
            dashboard.terminate()
            dashboard.join(timeout=3)
        if jarvis.is_alive():
            jarvis.terminate()
            jarvis.join(timeout=3)
        temporary.cleanup()


def _post_tool_decision(port: int, request_id: str, decision: str) -> tuple[int, dict]:
    import http.client

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    payload = json.dumps({"token": request_id})
    headers = {"X-Jarvis-Token": "a7-panel-token", "Content-Type": "application/json"}
    connection.request("POST", f"/api/permissions/{decision}", payload, headers)
    response = connection.getresponse()
    body = json.loads(response.read())
    status = response.status
    connection.close()
    return status, body


def test_panel_code_approve_runs_in_second_process_and_queues_result():
    ctx = multiprocessing.get_context("spawn")
    temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
    root = Path(temporary.name)
    local = root / "process-local"
    ready, output, stop = ctx.Queue(), ctx.Queue(), ctx.Event()
    dashboard = ctx.Process(target=_approval_dashboard_process, args=(str(local), ready, stop))
    jarvis = ctx.Process(target=_code_jarvis_worker_process, args=(str(local), "approve", output))
    dashboard.start()
    jarvis.start()
    try:
        port = ready.get(timeout=20)
        prepared = output.get(timeout=20)
        assert prepared["phase"] == "prepared"
        status, response = _post_tool_decision(port, prepared["request_id"], "approve")
        assert status == 202
        assert response["status"] == "decision_saved"
        final = output.get(timeout=25)
        assert final["phase"] == "finished"
        assert final["result"]["ok"] is True
        assert final["result"]["stdout"] == "a7-panel-approved"
        assert final["event"].startswith("[CODE_RESULT ok=true stdout=a7-panel-approved]")
    finally:
        stop.set()
        dashboard.join(timeout=6)
        jarvis.join(timeout=6)
        if dashboard.is_alive():
            dashboard.terminate()
            dashboard.join(timeout=3)
        if jarvis.is_alive():
            jarvis.terminate()
            jarvis.join(timeout=3)
        temporary.cleanup()


def test_panel_code_reject_reaches_second_process_without_execution():
    ctx = multiprocessing.get_context("spawn")
    temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
    root = Path(temporary.name)
    local = root / "process-local"
    ready, output, stop = ctx.Queue(), ctx.Queue(), ctx.Event()
    dashboard = ctx.Process(target=_approval_dashboard_process, args=(str(local), ready, stop))
    jarvis = ctx.Process(target=_code_jarvis_worker_process, args=(str(local), "reject", output))
    dashboard.start()
    jarvis.start()
    try:
        port = ready.get(timeout=20)
        prepared = output.get(timeout=20)
        status, response = _post_tool_decision(port, prepared["request_id"], "reject")
        assert status == 202
        assert response["status"] == "decision_saved"
        final = output.get(timeout=25)
        assert final["result"]["decision"] == "rejected"
        assert final["event"] == "[CODE_REJECTED]"
    finally:
        stop.set()
        dashboard.join(timeout=6)
        jarvis.join(timeout=6)
        if dashboard.is_alive():
            dashboard.terminate()
            dashboard.join(timeout=3)
        if jarvis.is_alive():
            jarvis.terminate()
            jarvis.join(timeout=3)
        temporary.cleanup()
