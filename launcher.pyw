"""Windows desktop launcher for Jarvis; manages background processes cleanly."""

from __future__ import annotations

import os
import subprocess
import sys
import ctypes
from pathlib import Path

import psutil
from notifier import notify

ROOT = Path(__file__).resolve().parent
WORK = ROOT / "work"
PID_FILE = WORK / "jarvis.pid"
PHONE_PID_FILE = WORK / "jarvis-phone.pid"
LIVE_PID_FILE = WORK / "jarvis-live.pid"
PET_PID_FILE = WORK / "jarvis-pet.pid"
QUICKBAR_PID_FILE = WORK / "jarvis-quickbar.pid"
WHATSAPP_PID_FILE = WORK / "jarvis-whatsapp.pid"
_LAUNCHER_MUTEX = None


def _claim_launcher_mutex() -> bool:
    """Serialize concurrent startup clicks so services are spawned once."""
    global _LAUNCHER_MUTEX
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\JarvisBackgroundLauncher")
        if not handle:
            return True
        if kernel32.GetLastError() == 183:
            kernel32.CloseHandle(handle)
            return False
        _LAUNCHER_MUTEX = handle
        return True
    except Exception:
        return True


def _matches_script(cmd_args: list[str], marker: str) -> bool:
    if not cmd_args or "-c" in cmd_args:
        return False
    marker_lower = marker.lower()
    for arg in cmd_args[1:]:
        if arg.startswith("-"):
            continue
        try:
            if Path(arg).name.lower() == marker_lower:
                return True
        except Exception:
            pass
    return False


def _already_running(pid_file: Path, marker: str) -> bool:
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            if psutil.pid_exists(pid):
                process = psutil.Process(pid)
                p_name = process.name().lower()
                if "python" in p_name or "node" in p_name:
                    if _matches_script(process.cmdline() or [], marker):
                        return True
            # PID file was stale or belongs to dead/unrelated process
            pid_file.unlink(missing_ok=True)
        except (OSError, ValueError, psutil.Error):
            try:
                pid_file.unlink(missing_ok=True)
            except OSError:
                pass

    # Secondary check: scan active python / node processes
    try:
        current_pid = os.getpid()
        for process in psutil.process_iter(("pid", "name", "cmdline")):
            if process.pid == current_pid:
                continue
            p_name = (process.info.get("name") or "").lower()
            if not ("python" in p_name or "node" in p_name):
                continue
            cmd_args = process.info.get("cmdline") or []
            if _matches_script(cmd_args, marker):
                try:
                    pid_file.write_text(str(process.pid), encoding="utf-8")
                except OSError:
                    pass
                return True
    except psutil.Error:
        pass

    # Final sweep: ensure non-running pid file is definitely purged
    pid_file.unlink(missing_ok=True)
    return False


def _project_source_files(root: Path = ROOT) -> tuple[Path, ...]:
    """Collect all runtime Python source files (root, modules/, dashboard/) and .env."""
    files: list[Path] = []
    for pattern in ("*.py", "*.pyw"):
        for path in root.glob(pattern):
            if not path.name.startswith("test_"):
                files.append(path)
    for sub in ("modules", "dashboard"):
        subdir = root / sub
        if subdir.is_dir():
            for path in subdir.rglob("*.py"):
                if "__pycache__" not in path.parts:
                    files.append(path)
    env_file = root / ".env"
    if env_file.is_file():
        files.append(env_file)
    return tuple(files)


def _restart_service_if_stale(pid_file: Path, marker: str, sources: tuple[Path, ...]) -> bool:
    """Reload a managed service when its source changed after it started. Returns True if restarted."""
    if not pid_file.is_file():
        return False
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        process = psutil.Process(pid)
        if not _matches_script(process.cmdline() or [], marker):
            return False
        newest_source = max((path.stat().st_mtime for path in sources if path.is_file()), default=0)
        if newest_source <= process.create_time() + 1:
            return False
        process.terminate()
        try:
            process.wait(timeout=4)
        except psutil.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        pid_file.unlink(missing_ok=True)
        try:
            from modules.core.background_log import log_background_event
            log_background_event("launcher", "service_restarted_stale", ok=True, detail=f"Restarted stale {marker} (pid={pid})")
        except Exception:
            pass
        return True
    except (OSError, ValueError, psutil.Error):
        # Let the normal stale-PID cleanup and process scan handle this case.
        return False


def main() -> None:
    if not _claim_launcher_mutex():
        return
    WORK.mkdir(exist_ok=True)
    started_any = False

    # Use python.exe for long-running services. pythonw.exe can terminate the
    # HTTP dashboard silently on some Windows/WebView installations; CREATE_NO_WINDOW
    # still keeps the service console hidden while preserving normal server I/O.
    python_exec = ROOT / ".venv" / "Scripts" / "python.exe"
    executable = str(python_exec) if python_exec.is_file() else sys.executable
    flags = subprocess.CREATE_NO_WINDOW
    bg_env = {**os.environ, "JARVIS_BG": "1"}

    watched_sources = _project_source_files(ROOT)
    managed_services: list[tuple[str, Path, str]] = [
        ("main.py", PID_FILE, "main.py"),
        ("phone_dashboard.py", PHONE_PID_FILE, "phone_dashboard.py"),
        ("phone_live_bridge.py", LIVE_PID_FILE, "phone_live_bridge.py"),
        ("jarvis_pet.pyw", PET_PID_FILE, "jarvis_pet.pyw"),
    ]
    if os.getenv("JARVIS_QUICK_BAR_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}:
        if (ROOT / "quick_bar.pyw").is_file():
            managed_services.append(("quick_bar.pyw", QUICKBAR_PID_FILE, "quick_bar.pyw"))

    for script, pid_file, marker in managed_services:
        if script in ("phone_dashboard.py", "main.py", "quick_bar.pyw"):
            _restart_service_if_stale(pid_file, marker, watched_sources)
        if not _already_running(pid_file, marker):
            process = subprocess.Popen(
                [executable, "-u", str(ROOT / script)],
                cwd=ROOT,
                env=bg_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            pid_file.write_text(str(process.pid), encoding="utf-8")
            started_any = True

    # Standalone WhatsApp Multi-Device Bridge
    whatsapp_server = ROOT / "whatsapp-bridge" / "server.js"
    _restart_service_if_stale(WHATSAPP_PID_FILE, "server.js", (whatsapp_server,))
    if whatsapp_server.is_file() and not _already_running(WHATSAPP_PID_FILE, "server.js"):
        try:
            try:
                from modules.whatsapp.companion import get_or_create_bridge_token
                bg_env["JARVIS_WHATSAPP_BRIDGE_TOKEN"] = get_or_create_bridge_token()
            except Exception:
                pass
            log_fp = (WORK / "jarvis-whatsapp.log").open("a", encoding="utf-8")
            node_proc = subprocess.Popen(
                ["node", "server.js"],
                cwd=ROOT / "whatsapp-bridge",
                env=bg_env,
                stdout=log_fp,
                stderr=log_fp,
                creationflags=flags,
            )
            WHATSAPP_PID_FILE.write_text(str(node_proc.pid), encoding="utf-8")
            started_any = True
        except Exception as exc:
            print(f"[launcher] Failed to start whatsapp bridge: {exc}")

    if started_any:
        notify("Jarvis Starting", "Jarvis desktop assistant is starting in the background...")

    # Startup social briefing & Cloud Queue sync: runs after background services settle (15 seconds delay)
    import threading, time
    def _run_startup_tasks():
        time.sleep(15)
        try:
            import sys as _sys
            if str(ROOT) not in _sys.path:
                _sys.path.insert(0, str(ROOT))
            # 1. Sync any tasks queued while PC was turned off
            try:
                import cloud_sync_worker
                cloud_sync_worker.sync_and_execute_cloud_tasks()
            except Exception as ce:
                print(f"[launcher] Cloud sync warning: {ce}")

            # 2. Run startup social inbox briefing
            import social_manager
            social_manager.run_startup_social_briefing()
        except Exception as exc:
            print(f"[launcher] Startup briefing / cloud sync failed: {exc}")

    threading.Thread(target=_run_startup_tasks, daemon=True, name="startup-tasks").start()


if __name__ == "__main__":
    main()
