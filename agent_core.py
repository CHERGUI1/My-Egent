"""Cloud-only orchestration primitives for Jarvis.

This module deliberately stores task state and tool audit metadata locally while
delegating all language reasoning to Gemini. It never downloads, loads, or serves
an LLM on the PC.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


TASKS_FILE = Path(os.environ.get("JARVIS_WORK_DIR") or Path(__file__).resolve().parent / "work").expanduser().resolve() / "jarvis-tasks.json"
MAX_TASKS = 200
VALID_STATES = {"queued", "running", "awaiting_confirmation", "completed", "failed", "rejected", "cancelled"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Task:
    id: str
    request: str
    channel: str
    state: str = "queued"
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    events: list[dict[str, Any]] = field(default_factory=list)
    client_request_id: str = ""
    workspace_id: str = "general"
    assistant_response: str = ""


class TaskLedger:
    """Small atomic JSON ledger for long-running or approval-gated workflows."""

    def __init__(self, path: Path = TASKS_FILE) -> None:
        self.path = path
        self.lock = threading.Lock()

    def _read(self) -> list[Task]:
        try:
            items = json.loads(self.path.read_text(encoding="utf-8"))
            tasks = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                # Older task ledgers predate client correlation and workspaces.
                # Keep their history readable when these fields are introduced.
                item.setdefault("client_request_id", "")
                item.setdefault("workspace_id", "general")
                item.setdefault("assistant_response", "")
                tasks.append(Task(**item))
            return tasks
        except (OSError, json.JSONDecodeError, TypeError):
            return []

    def _write(self, tasks: list[Task]) -> None:
        self.path.parent.mkdir(exist_ok=True)
        content = json.dumps([asdict(task) for task in tasks[-MAX_TASKS:]], indent=2)
        temporary = self.path.with_suffix(".tmp")
        try:
            temporary.write_text(content, encoding="utf-8")
            for _ in range(6):
                try:
                    temporary.replace(self.path)
                    return
                except PermissionError:
                    time.sleep(0.04)
            self.path.write_text(content, encoding="utf-8")
            temporary.unlink(missing_ok=True)
        except Exception:
            try:
                self.path.write_text(content, encoding="utf-8")
            except Exception:
                pass

    def create(
        self,
        request: str,
        channel: str,
        client_request_id: str = "",
        workspace_id: str = "general",
    ) -> Task:
        task = Task(
            id=uuid.uuid4().hex[:12],
            request=request[:4_000],
            channel=channel[:40],
            client_request_id=client_request_id[:100],
            workspace_id=workspace_id[:80] or "general",
        )
        with self.lock:
            tasks = self._read()
            tasks.append(task)
            self._write(tasks)
        return task

    def by_client_request_id(self, client_request_id: str) -> Task | None:
        key = str(client_request_id or "").strip()
        if not key:
            return None
        with self.lock:
            for task in reversed(self._read()):
                if task.client_request_id == key:
                    return task
        return None

    def recover_interrupted(self) -> int:
        """Mark work interrupted by a process restart as clean, and cancel orphaned approvals."""
        recovered = 0
        active_tokens = set()
        try:
            pending_file = self.path.parent / "pending_confirmations.json"
            if pending_file.is_file():
                raw = json.loads(pending_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    active_tokens = set(raw.keys())
        except Exception:
            pass

        with self.lock:
            tasks = self._read()
            for task in tasks:
                if task.state in {"running", "queued"}:
                    task.state = "cancelled"
                    task.updated_at = _now()
                    task.events.append({"at": task.updated_at, "state": "cancelled", "detail": "Interrupted by Jarvis shutdown/restart."})
                    recovered += 1
                elif task.state == "awaiting_confirmation" and not active_tokens:
                    task.state = "cancelled"
                    task.updated_at = _now()
                    task.events.append({"at": task.updated_at, "state": "cancelled", "detail": "Approval expired or dismissed on restart."})
                    recovered += 1
            if recovered:
                self._write(tasks)
        return recovered

    def update(self, task_id: str, state: str, detail: str) -> Task | None:
        if state not in VALID_STATES:
            raise ValueError(f"Unknown task state: {state}")
        with self.lock:
            tasks = self._read()
            for task in tasks:
                if task.id == task_id:
                    task.state = state
                    task.updated_at = _now()
                    task.events.append({"at": task.updated_at, "state": state, "detail": detail[:1_000]})
                    self._write(tasks)
                    return task
        return None

    def set_assistant_response(self, task_id: str, response: str) -> Task | None:
        """Persist the complete spoken reply separately from the short event feed."""
        with self.lock:
            tasks = self._read()
            for task in tasks:
                if task.id == task_id:
                    task.assistant_response = str(response or "")[:20_000]
                    task.updated_at = _now()
                    self._write(tasks)
                    return task
        return None

    def event(self, task_id: str, detail: str, state: str | None = None, metadata: dict[str, Any] | None = None) -> Task | None:
        """Append a precise live-work event without losing the task history."""
        with self.lock:
            tasks = self._read()
            for task in tasks:
                if task.id == task_id:
                    if state is not None:
                        if state not in VALID_STATES:
                            raise ValueError(f"Unknown task state: {state}")
                        task.state = state
                    task.updated_at = _now()
                    item: dict[str, Any] = {"at": task.updated_at, "state": task.state, "detail": detail[:2_000]}
                    if metadata:
                        item["metadata"] = {str(k): str(v)[:500] for k, v in metadata.items()}
                    task.events.append(item)
                    self._write(tasks)
                    return task
        return None

    def summary(self) -> dict[str, Any]:
        with self.lock:
            tasks = self._read()
        return {
            "runtime": "cloud-gemini-only",
            "local_llm": False,
            "total_tasks": len(tasks),
            "recent": [
                {"id": task.id, "state": task.state, "channel": task.channel, "updated_at": task.updated_at}
                for task in tasks[-10:]
            ],
        }

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return recent task details for trusted companion clients."""
        limit = max(1, min(int(limit), 50))
        with self.lock:
            tasks = self._read()[-limit:]
        return [
            {
                "id": task.id,
                "request": task.request,
                "channel": task.channel,
                "client_request_id": task.client_request_id,
                "workspace_id": task.workspace_id,
                "assistant_response": task.assistant_response,
                "state": task.state,
                "created_at": task.created_at,
                "updated_at": task.updated_at,
                "latest": task.events[-1] if task.events else None,
            }
            for task in reversed(tasks)
        ]

    def all(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return both active and historical tasks with full event history."""
        limit = max(1, min(int(limit), 100))
        with self.lock:
            tasks = self._read()[-limit:]
        return [
            {
                "id": task.id,
                "request": task.request,
                "channel": task.channel,
                "client_request_id": task.client_request_id,
                "workspace_id": task.workspace_id,
                "assistant_response": task.assistant_response,
                "state": task.state,
                "created_at": task.created_at,
                "updated_at": task.updated_at,
                "events": task.events[-60:],
            }
            for task in reversed(tasks)
        ]

    def active(self) -> list[dict[str, Any]]:
        """Return only currently live work, including its step-by-step events."""
        terminal = {"completed", "failed", "rejected", "cancelled"}
        with self.lock:
            tasks = [task for task in self._read() if task.state not in terminal]
        return [
            {
                "id": task.id,
                "request": task.request,
                "channel": task.channel,
                "client_request_id": task.client_request_id,
                "workspace_id": task.workspace_id,
                "assistant_response": task.assistant_response,
                "state": task.state,
                "created_at": task.created_at,
                "updated_at": task.updated_at,
                "events": task.events[-50:],
            }
            for task in reversed(tasks)
        ]
