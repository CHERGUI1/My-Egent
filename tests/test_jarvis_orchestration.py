from pathlib import Path

from task_controller import TaskController, classify_request, verify_result


def test_request_modes_are_stable():
    assert classify_request("search the price online") == "research"
    assert classify_request("send this Discord message") == "communications"
    assert classify_request("find the PDF on my screen") == "files_and_screen"


def test_task_controller_tracks_steps():
    controller = TaskController()
    task_id = controller.begin("check a Discord channel")
    controller.step("get_discord_status", {})
    controller.finish_step("get_discord_status", {"ok": True, "message": "connected"})
    assert controller.current()["id"] == task_id
    assert controller.current()["steps"][0]["status"] == "done"


def test_task_controller_context_keeps_recent_prior_tasks():
    controller = TaskController()
    for request in ("earlier research", "first follow-up", "second follow-up", "current request", "new request"):
        controller.begin(request)
        controller.step("search_web", {"query": request})
        controller.finish_step("search_web", {"ok": True, "message": f"Found {request}"})

    context = controller.context()

    assert "Recent task context" in context
    assert "earlier research" not in context
    assert all(label in context for label in ("first follow-up", "second follow-up", "current request", "new request"))
    assert "search_web" in context and "done" in context


def test_verifier_rejects_missing_delivery_proof():
    result = verify_result("send_discord_message", {"ok": True, "message": "attempted"})
    assert result["ok"] is False
    assert result["verification_failed"] is True


def test_verifier_accepts_message_id():
    result = verify_result("send_discord_message", {"ok": True, "message_id": "123"})
    assert result["ok"] is True


def test_verifier_checks_reported_file():
    result = verify_result("take_screenshot", {"ok": True, "path": str(Path("Z:/does-not-exist.png"))})
    assert result["ok"] is False
