from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest


_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_PROJECT_WORK_DIR = (_PROJECT_ROOT / "work").resolve()
_TEST_ROOT = Path(tempfile.mkdtemp(prefix="jarvis-pytest-")).resolve()
_TEST_WORK_DIR = _TEST_ROOT / "work"

os.environ["JARVIS_WORK_DIR"] = str(_TEST_WORK_DIR)
os.environ["JARVIS_PENDING_CONFIRMATIONS_FILE"] = str(_TEST_WORK_DIR / "pending_confirmations.json")
os.environ["JARVIS_PERMISSION_HISTORY_PATH"] = str(_TEST_WORK_DIR / "jarvis-permissions.jsonl")
os.environ["LOCALAPPDATA"] = str(_TEST_ROOT / "localappdata")


def _redirect_work_path(path: Path, test_work_dir: Path) -> Path | None:
    for source_root in (_PROJECT_WORK_DIR, _TEST_WORK_DIR):
        try:
            relative = path.resolve().relative_to(source_root)
        except ValueError:
            continue
        return test_work_dir / relative
    return None


@pytest.fixture(autouse=True)
def isolate_work_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    test_work_dir = tmp_path / "work"
    test_work_dir.mkdir()
    monkeypatch.setenv("JARVIS_WORK_DIR", str(test_work_dir))
    monkeypatch.setenv("JARVIS_PENDING_CONFIRMATIONS_FILE", str(test_work_dir / "pending_confirmations.json"))
    monkeypatch.setenv("JARVIS_PERMISSION_HISTORY_PATH", str(test_work_dir / "jarvis-permissions.jsonl"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    # Real launches are mocked in tests; don't wait out the process-verification timeout.
    monkeypatch.setenv("JARVIS_LAUNCH_VERIFY", "0")

    for module in tuple(sys.modules.values()):
        if module is sys.modules.get(__name__):
            continue
        namespace = getattr(module, "__dict__", None)
        if not isinstance(namespace, dict):
            continue
        for name, value in tuple(namespace.items()):
            if isinstance(value, Path):
                redirected = _redirect_work_path(value, test_work_dir)
                if redirected is not None:
                    monkeypatch.setattr(module, name, redirected, raising=False)

    routing_manager = sys.modules.get("modules.core.routing_manager")
    quota_manager = getattr(routing_manager, "_QUOTA_MANAGER", None)
    if quota_manager is not None:
        state_file = getattr(quota_manager, "_state_file", None)
        if isinstance(state_file, Path):
            redirected = _redirect_work_path(state_file, test_work_dir)
            if redirected is not None:
                monkeypatch.setattr(quota_manager, "_state_file", redirected)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    shutil.rmtree(_TEST_ROOT, ignore_errors=True)
