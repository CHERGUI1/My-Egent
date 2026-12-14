import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

from modules.core import task_orchestrator as orchestrator
from modules.core import telegram_service as tg


ROOT = Path(__file__).resolve().parents[1]


def _load_launcher():
    loader = importlib.machinery.SourceFileLoader("jarvis_launcher_mod", str(ROOT / "launcher.pyw"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_launcher_watches_modules_dashboard_and_root_sources():
    launcher = _load_launcher()
    watched = {path.resolve() for path in launcher._project_source_files(ROOT)}

    assert (ROOT / "main.py").resolve() in watched
    assert (ROOT / "conversation_history.py").resolve() in watched
    assert (ROOT / "modules" / "core" / "task_orchestrator.py").resolve() in watched
    assert (ROOT / "modules" / "core" / "telegram_service.py").resolve() in watched
    assert not any("tests" in path.parts for path in watched)


def test_launcher_restarts_process_when_nested_module_is_newer(monkeypatch, tmp_path):
    launcher = _load_launcher()
    pid_file = tmp_path / "jarvis.pid"
    pid_file.write_text("42424", encoding="utf-8")
    mod_file = tmp_path / "task_orchestrator.py"
    mod_file.write_text("# updated", encoding="utf-8")

    terminated = []

    class FakeProc:
        def cmdline(self):
            return ["python.exe", "main.py"]

        def create_time(self):
            return mod_file.stat().st_mtime - 60.0

        def terminate(self):
            terminated.append("terminate")

        def wait(self, timeout=None):
            return 0

        def kill(self):
            terminated.append("kill")

    monkeypatch.setattr(launcher.psutil, "Process", lambda _pid: FakeProc())
    restarted = launcher._restart_service_if_stale(pid_file, "main.py", (mod_file,))

    assert restarted is True
    assert terminated == ["terminate"]
    assert not pid_file.exists()


def test_start_and_stop_bat_lock_working_directory():
    for name in ("start_jarvis.bat", "stop_jarvis.bat"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert 'cd /d "%~dp0"' in text


def test_telegram_status_includes_git_version(tmp_path):
    version = tg._current_code_version(ROOT)
    assert len(version) == 7 and version != "unknown"
    status_text = tg._handle_slash_command("/status", work_dir=tmp_path)
    assert version in status_text


def test_groq_http_400_records_error_detail(monkeypatch):
    captured = []

    class _Fake400:
        status_code = 400
        headers = {}
        text = '{"error":{"message":"tool_use_failed","code":"tool_use_failed"}}'

    monkeypatch.setattr(orchestrator.httpx, "post", lambda *_a, **_kw: _Fake400())
    route = orchestrator.Route(provider="Groq", model="openai/gpt-oss-120b", key="gsk_fake", key_index=0)

    with pytest.raises(RuntimeError):
        orchestrator._run_openai_compatible(
            route,
            "close telegram",
            "",
            [],
            set(),
            endpoint_url="https://api.groq.com/openai/v1/chat/completions",
            provider_name="Groq",
            headers={},
            allow_all_selected_tools=True,
            timeout_s=5.0,
            on_provider_call=captured.append,
        )

    assert len(captured) == 1
    assert captured[0]["http_status"] == 400
    assert captured[0]["error_detail"] and "tool_use_failed" in captured[0]["error_detail"]
