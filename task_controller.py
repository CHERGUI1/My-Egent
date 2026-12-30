"""Deterministic task, verification, and recovery helpers for Jarvis."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from context_store import record_event, recent_context, upsert_task

READ_ONLY_TOOLS = {
    "search_web", "get_weather", "search_files", "list_files", "read_text_file",
    "get_system_status", "get_jarvis_diagnostics", "take_screenshot", "analyze_screen",
    "check_discord_messages", "get_discord_status", "list_discord_channels",
    "check_whatsapp_notifications", "read_whatsapp_chat", "check_product_price",
}

RETRYABLE_TOOLS = READ_ONLY_TOOLS | {"get_active_window", "list_available_apps", "search_installed_apps"}


def classify_request(text: str) -> str:
    t = (text or "").lower()
    if any(x in t for x in ("discord", "whatsapp", "instagram", "message", "send", "post")):
        return "communications"
    if any(x in t for x in ("file", "folder", "document", "pdf", "screenshot", "screen")):
        return "files_and_screen"
    if any(x in t for x in ("search", "research", "price", "compare", "web")):
        return "research"
    if any(x in t for x in ("code", "coding", "debug", "program", "project")):
        return "coding"
    if any(x in t for x in ("open", "launch", "click", "type", "scroll", "pc")):
        return "desktop_control"
    return "conversation"


class TaskController:
    def __init__(self) -> None:
        self.active: dict[str, dict[str, Any]] = {}
        self.sequence = 0

    def begin(self, text: str) -> str:
        self.sequence += 1
        task_id = f"task-{int(time.time())}-{self.sequence}"
        mode = classify_request(text)
        self.active[task_id] = {"id": task_id, "request": text[:500], "mode": mode, "steps": [], "status": "active"}
        upsert_task(f"{task_id}: {text[:240]}", "active", self.active[task_id])
        record_event("task_started", f"{task_id} ({mode})", None, {"request": text[:500]})
        return task_id

    def current(self) -> dict[str, Any] | None:
        return next(reversed(self.active.values()), None) if self.active else None

    def step(self, tool: str, args: dict[str, Any]) -> None:
        task = self.current()
        if task:
            task["steps"].append({"tool": tool, "status": "running", "args": {k: str(v)[:200] for k, v in args.items() if k not in {"token", "api_key"}}})

    def finish_step(self, tool: str, result: dict[str, Any]) -> None:
        task = self.current()
        if task:
            for step in reversed(task["steps"]):
                if step["tool"] == tool and step["status"] == "running":
                    step["status"] = "waiting" if result.get("confirmation_required") else ("done" if result.get("ok") else "failed")
                    break
            upsert_task(f"{task['id']}: {task['request'][:240]}", "waiting" if result.get("confirmation_required") else ("active" if result.get("ok") else "active"), task)

    def context(self) -> str:
        if not self.active:
            return "No active task."
        recent_tasks = list(self.active.values())[-4:]
        summaries = []
        for task in recent_tasks:
            state = "current" if task is self.current() else task["status"]
            summaries.append(
                f"{state} {task['id']} ({task['mode']}), request={task['request']}, steps={task['steps'][-6:]}"
            )
        return "Recent task context:\n" + "\n".join(summaries)


def verify_result(tool: str, result: Any) -> dict[str, Any]:
    """Turn optimistic tool output into a verified outcome where possible."""
    if not isinstance(result, dict):
        return {"ok": False, "error": "Tool returned an invalid result instead of a structured object."}
    result = dict(result)
    if result.get("confirmation_required") or not result.get("ok"):
        return result
    # Verify filesystem mutations against their expected before/after state.
    # This also covers confirmed actions, whose wrapper returns the underlying
    # manage_file result.
    operation = str(result.get("operation") or "").lower()
    if tool == "manage_file" or operation in {"create_folder", "write_text", "prepend_text", "append_text", "copy", "move", "delete"}:
        path_value = result.get("path") or result.get("destination")
        source_value = result.get("source")
        path = Path(path_value).expanduser() if isinstance(path_value, str) and path_value else None
        source = Path(source_value).expanduser() if isinstance(source_value, str) and source_value else None
        verified = True
        if operation == "create_folder":
            verified = bool(path and path.is_dir())
        elif operation in {"write_text", "prepend_text", "append_text"}:
            verified = bool(path and path.is_file())
        elif operation == "copy":
            verified = bool(path and path.exists())
        elif operation == "move":
            verified = bool(path and path.exists() and source and not source.exists())
        elif operation == "delete":
            verified = bool(path and not path.exists())
        if operation in {"create_folder", "write_text", "prepend_text", "append_text", "copy", "move", "delete"} and not verified:
            return {
                "ok": False,
                "error": f"The file tool reported success, but the {operation} could not be verified at the expected path: {path_value or '(missing path)' }.",
                "verification_failed": True,
            }
    path_values = []
    for key in ("path", "file", "attachment", "screenshot_path", "output_path"):
        if operation == "delete" and key == "path":
            continue
        value = result.get(key)
        if isinstance(value, str) and ("\\" in value or "/" in value):
            path_values.append(value)
    for raw in path_values:
        p = Path(raw).expanduser()
        if p.suffix and not p.exists():
            return {"ok": False, "error": f"Tool reported success, but verification could not find {raw}.", "verification_failed": True}
        if p.suffix.lower() == ".pdf" and p.is_file() and tool not in {"read_pdf_document", "local_ocr"}:
            try:
                with p.open("rb") as fh:
                    head = fh.read(5)
                if head != b"%PDF-" or p.stat().st_size < 100:
                    return {
                        "ok": False,
                        "error": f"Verification failed: {p.name} is not a valid PDF (missing %PDF- signature).",
                        "verification_failed": True,
                    }
            except OSError:
                return {"ok": False, "error": f"Verification could not read PDF file {raw}.", "verification_failed": True}
    if tool in {"send_discord_message", "send_whatsapp_message", "send_instagram_dm"} and not any(result.get(k) for k in ("message_id", "id", "sent", "delivered")):
        return {"ok": False, "error": "Tool did not return a delivery identifier or verified delivery message.", "verification_failed": True}
    return result
