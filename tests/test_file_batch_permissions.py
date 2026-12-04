import json
import tempfile
from pathlib import Path

import folder_policy
import proactive_engine
import pytest
import tools
import tools_files


@pytest.fixture
def file_batch_root():
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temporary:
        yield Path(temporary)


def _isolate_policy(monkeypatch, root):
    local = root / "local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(folder_policy, "policy_path", lambda: local / "JARVIS" / "folder-permissions.json")
    monkeypatch.setattr(folder_policy, "_known_folder_path", lambda _name: None)
    monkeypatch.setattr(folder_policy, "_PENDING_REQUESTS", {})
    monkeypatch.setattr(proactive_engine, "enqueue_suggestion", lambda _message: True)
    return local


def _move_batch(first, second, destination):
    return [
        {"operation": "create_folder", "path": str(destination / "documents")},
        {"operation": "move", "path": str(first), "destination": str(destination / "documents")},
        {"operation": "create_folder", "path": str(destination / "pictures")},
        {"operation": "move", "path": str(second), "destination": str(destination / "pictures")},
    ]


def test_batch_waits_for_one_approval_then_moves_all_items_once_without_persistent_grants(monkeypatch, file_batch_root):
    root = file_batch_root
    _isolate_policy(monkeypatch, root)
    source_a = root / "source-a" / "report.txt"
    source_b = root / "source-b" / "photo.jpg"
    source_a.parent.mkdir()
    source_b.parent.mkdir()
    source_a.write_text("report", encoding="utf-8")
    source_b.write_bytes(b"photo")
    destination = root / "organized"

    pending = tools_files.manage_file_batch(_move_batch(source_a, source_b, destination))

    assert pending["awaiting_approval"] is True
    requests = folder_policy.list_access_requests()
    assert len(requests) == 1
    request = requests[0]
    assert request["kind"] == "batch"
    assert len(request["operations"]) == 4
    assert request["manifest_hash"] == pending["manifest_hash"]
    assert source_a.exists() and source_b.exists()
    assert not destination.exists()

    approved = folder_policy.record_access_decision(request["request_id"], "allow_once")
    assert approved is not None
    result = folder_policy.process_access_decision(request["request_id"])

    assert result["state"] == "completed", repr(result["result"])
    assert folder_policy.record_access_decision(request["request_id"], "allow_once") is None
    assert result["result"]["ok"] is True
    assert len(result["result"]["items"]) == 4
    assert (destination / "documents" / source_a.name).read_text(encoding="utf-8") == "report"
    assert (destination / "pictures" / source_b.name).read_bytes() == b"photo"
    assert not source_a.exists() and not source_b.exists()
    assert folder_policy.authorize(destination / "documents", "write") is None
    assert folder_policy.authorize(source_a, "read") is None


def test_batch_rejects_protected_paths_before_showing_approval_or_mutating(monkeypatch, file_batch_root):
    root = file_batch_root
    _isolate_policy(monkeypatch, root)
    source = root / "source.txt"
    source.write_text("keep", encoding="utf-8")
    protected = root / ".env"

    result = tools_files.manage_file_batch([
        {"operation": "move", "path": str(source), "destination": str(root / "target.txt")},
        {"operation": "write_text", "path": str(protected), "content": "not allowed"},
    ])

    assert result["batch_rejected"] is True
    assert "Protected path" in result["error"]
    assert folder_policy.list_access_requests() == []
    assert source.read_text(encoding="utf-8") == "keep"
    assert not protected.exists()


def test_batch_rejects_excluded_paths_before_showing_approval(monkeypatch, file_batch_root):
    root = file_batch_root
    _isolate_policy(monkeypatch, root)
    source = root / "source.txt"
    source.write_text("keep", encoding="utf-8")

    result = tools_files.manage_file_batch([
        {"operation": "move", "path": str(source), "destination": str(root / "node_modules" / "target.txt")},
    ])

    assert result["batch_rejected"] is True
    assert "Excluded path" in result["error"]
    assert folder_policy.list_access_requests() == []
    assert source.exists()


def test_batch_rejects_invalid_windows_paths_before_showing_approval(monkeypatch, file_batch_root):
    root = file_batch_root
    _isolate_policy(monkeypatch, root)
    source = root / "source.txt"
    source.write_text("keep", encoding="utf-8")

    result = tools_files.manage_file_batch([
        {"operation": "move", "path": str(source), "destination": str(root / "bad?.txt")},
    ])

    assert result["batch_rejected"] is True
    assert "Invalid Windows path component" in result["error"]
    assert folder_policy.list_access_requests() == []
    assert source.exists()


def test_rejected_batch_runs_no_operations_and_cannot_create_a_permanent_grant(monkeypatch, file_batch_root):
    root = file_batch_root
    _isolate_policy(monkeypatch, root)
    source = root / "source.txt"
    source.write_text("keep", encoding="utf-8")
    destination = root / "destination"
    pending = tools_files.manage_file_batch([
        {"operation": "create_folder", "path": str(destination)},
        {"operation": "move", "path": str(source), "destination": str(destination)},
    ])
    request = folder_policy.list_access_requests()[0]

    assert folder_policy.record_access_decision(request["request_id"], "add_folder") is None
    assert folder_policy.record_access_decision(request["request_id"], "reject") is not None
    result = folder_policy.process_access_decision(request["request_id"])

    assert result["state"] == "rejected"
    assert source.read_text(encoding="utf-8") == "keep"
    assert not destination.exists()
    assert folder_policy.authorize(source, "read") is None
    assert pending["request_id"] == request["request_id"]


def test_batch_rejects_move_before_its_destination_folder_is_created(monkeypatch, file_batch_root):
    root = file_batch_root
    _isolate_policy(monkeypatch, root)
    source = root / "source.txt"
    source.write_text("keep", encoding="utf-8")
    destination = root / "new-folder"

    result = tools_files.manage_file_batch([
        {"operation": "move", "path": str(source), "destination": str(destination)},
        {"operation": "create_folder", "path": str(destination)},
    ])

    assert result["batch_rejected"] is True
    assert "Create destination folder before" in result["error"]
    assert folder_policy.list_access_requests() == []
    assert source.exists()
    assert not destination.exists()


def test_batch_rejects_duplicate_destinations_before_showing_approval(monkeypatch, file_batch_root):
    root = file_batch_root
    _isolate_policy(monkeypatch, root)
    source_a = root / "a.txt"
    source_b = root / "b.txt"
    source_a.write_text("a", encoding="utf-8")
    source_b.write_text("b", encoding="utf-8")
    destination = root / "out.txt"

    result = tools_files.manage_file_batch([
        {"operation": "move", "path": str(source_a), "destination": str(destination)},
        {"operation": "move", "path": str(source_b), "destination": str(destination)},
    ])

    assert result["batch_rejected"] is True
    assert "same destination" in result["error"]
    assert folder_policy.list_access_requests() == []
    assert source_a.exists() and source_b.exists()


def test_batch_manifest_tampering_is_rejected_after_approval(monkeypatch, file_batch_root):
    root = file_batch_root
    _isolate_policy(monkeypatch, root)
    source_a = root / "source-a.txt"
    source_b = root / "source-b.txt"
    source_a.write_text("a", encoding="utf-8")
    source_b.write_text("b", encoding="utf-8")
    destination = root / "destination"

    pending = tools_files.manage_file_batch(_move_batch(source_a, source_b, destination))
    request = folder_policy.list_access_requests()[0]
    assert folder_policy.record_access_decision(request["request_id"], "allow_once")

    records = folder_policy._read_pending()
    records[request["request_id"]]["operations"][1]["destination"] = str(root / "tampered.txt")
    folder_policy._write_pending(records)
    result = folder_policy.process_access_decision(request["request_id"])

    assert result["state"] == "failed"
    assert result["result"]["ok"] is False
    assert "manifest" in result["result"]["error"]
    assert source_a.exists() and source_b.exists()
    assert not destination.exists()
    assert pending["manifest_hash"] != folder_policy.batch_manifest_hash(
        records[request["request_id"]]["operations"],
        records[request["request_id"]]["access"],
    )


def test_batch_decision_history_keeps_per_item_results(monkeypatch, file_batch_root):
    root = file_batch_root
    _isolate_policy(monkeypatch, root)
    source = root / "source.txt"
    source.write_text("content", encoding="utf-8")
    destination = root / "destination"
    pending = tools_files.manage_file_batch([
        {"operation": "create_folder", "path": str(destination)},
        {"operation": "move", "path": str(source), "destination": str(destination)},
    ])
    request = folder_policy.list_access_requests()[0]
    assert folder_policy.record_access_decision(request["request_id"], "allow_once")
    folder_policy.process_access_decision(request["request_id"])

    history = folder_policy.list_access_history()
    completed = next(row for row in reversed(history) if row.get("token") == pending["request_id"] and row.get("decision") == "executed")
    assert len(completed["result"]["items"]) == 2
    assert completed["result"]["items"][1]["ok"] is True


def test_unexpected_batch_authorization_failure_stops_without_another_prompt(monkeypatch, file_batch_root):
    root = file_batch_root
    _isolate_policy(monkeypatch, root)
    first = root / "first"
    second = root / "second"
    original_manage_file = tools_files.manage_file

    def fail_first_operation(operation, path, destination="", content=""):
        if Path(path) == first:
            return tools_files._ungranted_result(path, "write", "manage_file", {})
        return original_manage_file(operation, path, destination, content)

    monkeypatch.setattr(tools_files, "manage_file", fail_first_operation)
    pending = tools_files.manage_file_batch([
        {"operation": "create_folder", "path": str(first)},
        {"operation": "create_folder", "path": str(second)},
    ])
    request = folder_policy.list_access_requests()[0]
    assert folder_policy.record_access_decision(request["request_id"], "allow_once")

    result = folder_policy.process_access_decision(request["request_id"])

    assert result["state"] == "failed"
    assert not first.exists() and not second.exists()
    assert folder_policy.list_access_requests() == []
    assert result["result"]["items"][0]["error"].startswith("Unexpected nested file permission request")
    assert result["result"]["items"][1]["error"].startswith("Not run because the batch stopped")
    assert pending["request_id"] == request["request_id"]


def test_partial_move_batch_reports_exact_counts_and_is_not_audit_success(monkeypatch, file_batch_root):
    root = file_batch_root
    _isolate_policy(monkeypatch, root)
    monkeypatch.setattr(folder_policy, "authorize", lambda path, _operation: Path(path))
    audit_log = root / "jarvis-audit.jsonl"
    monkeypatch.setattr(tools, "AUDIT_LOG", audit_log)
    sources = [root / f"source-{index}.txt" for index in range(3)]
    destination = root / "destination"
    destination.mkdir()
    for index, source in enumerate(sources):
        source.write_text(f"item {index}", encoding="utf-8")

    original_manage_file = tools_files.manage_file

    def fail_one_move(operation, path, target="", content=""):
        if Path(path) == sources[1]:
            return {"ok": False, "error": "الملف قيد الاستخدام"}
        return original_manage_file(operation, path, target, content)

    monkeypatch.setattr(tools_files, "manage_file", fail_one_move)
    result = tools.execute_tool("manage_file_batch", {
        "operations": [
            {"operation": "move", "path": str(source), "destination": str(destination)}
            for source in sources
        ]
    })

    assert result["ok"] is False
    assert result["outcome"] == "partial"
    assert result["partial"] is True
    assert result["message"].startswith("نُقل 2 من 3، وفشل 1 بسبب الملف قيد الاستخدام.")
    assert str(sources[1]) in result["message"]
    assert not sources[0].exists() and sources[1].exists() and not sources[2].exists()

    audit = json.loads(audit_log.read_text(encoding="utf-8").splitlines()[-1])
    assert audit["tool"] == "manage_file_batch"
    assert audit["ok"] is False
    assert audit["outcome"] == "partial"
    assert "نُقل 2 من 3، وفشل 1" in audit["error"]
