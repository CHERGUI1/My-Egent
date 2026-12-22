"""Cleanly terminate running Jarvis desktop and phone dashboard instances."""

from __future__ import annotations

import os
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


def _kill_pid(pid_file: Path, name: str) -> bool:
    killed = False
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            p = psutil.Process(pid)
            if p.is_running():
                p.terminate()
                try:
                    p.wait(timeout=2)
                except psutil.TimeoutExpired:
                    p.kill()
                killed = True
        except (OSError, ValueError, psutil.Error):
            pass
        finally:
            try:
                pid_file.unlink(missing_ok=True)
            except OSError:
                pass

    # Clean search across all running python/pythonw/node processes
    current_pid = os.getpid()
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if proc.pid == current_pid:
                continue
            if proc.info["name"] and proc.info["name"].lower() in ("python.exe", "pythonw.exe", "node.exe"):
                cmd = " ".join(proc.cmdline()).lower()
                if name.lower() in cmd:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except psutil.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2)
                    killed = True
        except (psutil.Error, OSError):
            continue

    return killed


def main() -> None:
    import sys
    keep_dashboard = "--keep-dashboard" in sys.argv

    launcher_killed = _kill_pid(WORK / "jarvis-launcher.pid", "launcher.pyw")
    main_killed = _kill_pid(PID_FILE, "main.py")
    phone_killed = False if keep_dashboard else _kill_pid(PHONE_PID_FILE, "phone_dashboard.py")
    live_killed = _kill_pid(LIVE_PID_FILE, "phone_live_bridge.py")
    pet_killed = _kill_pid(PET_PID_FILE, "jarvis_pet.pyw")
    quickbar_killed = False if keep_dashboard else _kill_pid(QUICKBAR_PID_FILE, "quick_bar.pyw")
    whatsapp_killed = False if keep_dashboard else _kill_pid(WHATSAPP_PID_FILE, "server.js")
    if launcher_killed or main_killed or phone_killed or live_killed or pet_killed or quickbar_killed or whatsapp_killed:
        try:
            from modules.core.background_log import log_background_event
            log_background_event(
                "stop_jarvis",
                "services_stopped",
                ok=True,
                detail=f"main={main_killed} phone={phone_killed} launcher={launcher_killed}",
            )
        except Exception:
            pass
        if keep_dashboard:
            notify("Jarvis Assistant Paused", "Voice assistant and background processes stopped; dashboard remains active.")
            print("Jarvis voice assistant stopped (dashboard kept alive).")
        else:
            notify("Jarvis Offline", "Jarvis voice assistant, phone dashboard, and WhatsApp bridge stopped.")
            print("Jarvis processes terminated successfully.")
    else:
        notify("Jarvis", "Jarvis assistant is not running.")
        print("No running Jarvis instances found.")


if __name__ == "__main__":
    main()
