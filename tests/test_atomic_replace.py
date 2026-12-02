"""Tests for Windows-safe atomic JSON replace with retry and unique temp files."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import folder_policy
import tools


def test_atomic_write_retries_when_reader_holds_target_and_succeeds(tmp_path, monkeypatch):
    target = tmp_path / "folder-access-requests.json"
    target.write_text('{"version": 1, "requests": {}}', encoding="utf-8")

    real_replace = folder_policy.os.replace
    attempts = {"count": 0}
    holding = threading.Event()
    release = threading.Event()

    def reader():
        with target.open("r", encoding="utf-8") as fh:
            holding.set()
            release.wait(timeout=2)
            _ = fh.read()

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    holding.wait(timeout=2)

    def flaky_replace(src, dst):
        attempts["count"] += 1
        if attempts["count"] <= 3:
            raise PermissionError(5, "Access is denied", str(src), 5, str(dst))
        release.set()
        return real_replace(src, dst)

    monkeypatch.setattr(folder_policy.os, "replace", flaky_replace)
    ok = folder_policy._atomic_write_json(target, {"version": 1, "requests": {"r1": {"state": "ok"}}})
    t.join(timeout=2)

    assert ok is True
    assert attempts["count"] == 4
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["requests"]["r1"]["state"] == "ok"


def test_concurrent_writers_do_not_collide(tmp_path):
    target = tmp_path / "concurrent.json"
    errors: list[Exception] = []

    def writer(worker_id: int):
        try:
            for step in range(25):
                ok = folder_policy._atomic_write_json(target, {"worker": worker_id, "step": step})
                assert ok is True
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    data = json.loads(target.read_text(encoding="utf-8"))
    assert "worker" in data and "step" in data
    leftovers = list(tmp_path.glob("*.tmp*"))
    assert leftovers == []


def test_exhausted_retries_logs_error_without_crashing(tmp_path, monkeypatch, capsys):
    target = tmp_path / "locked.json"
    monkeypatch.setattr(folder_policy, "_REPLACE_BACKOFF_SECONDS", (0.001, 0.001, 0.001))

    def always_fail(src, dst):
        raise PermissionError(5, "Locked", str(src), 5, str(dst))

    monkeypatch.setattr(folder_policy.os, "replace", always_fail)
    ok = folder_policy._atomic_write_json(target, {"ok": True})
    out = capsys.readouterr().out
    assert ok is False
    assert str(target) in out
    assert "PermissionError" in out
    assert list(tmp_path.glob("*.tmp*")) == []


def test_tools_write_pending_confirmations_retries_without_crashing(tmp_path, monkeypatch, capsys):
    target = tmp_path / "pending_confirmations.json"
    monkeypatch.setattr(tools, "PENDING_CONFIRMATIONS_FILE", target)
    monkeypatch.setattr(tools, "_REPLACE_BACKOFF_SECONDS", (0.001, 0.001))

    real_replace = tools.os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(5, "Busy", str(src), 5, str(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(tools.os, "replace", flaky_replace)
    tools._write_pending_confirmation_rows({"tok1": {"name": "manage_file", "arguments": {}}})
    assert calls["n"] == 2
    assert json.loads(target.read_text(encoding="utf-8"))["tok1"]["name"] == "manage_file"
