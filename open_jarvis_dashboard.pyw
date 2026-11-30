"""Open the native PC companion UI without showing a console window."""

from __future__ import annotations

import os
import subprocess
import time
import threading
import ctypes
import socket
import sys
from pathlib import Path
from urllib.parse import quote

from config import PHONE_TOKEN

ROOT = Path.cwd() if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
_COMPANION_MUTEX = None


def _claim_single_instance() -> bool:
    """Allow only one native companion window at a time."""
    global _COMPANION_MUTEX
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\JarvisCompanionWindow")
        if not handle:
            return True
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _COMPANION_MUTEX = handle  # keep the mutex alive until this process exits
        return True
    except Exception:
        return True


def _wait_for_bridge(timeout: float = 25.0) -> bool:
    """Wait until the local Jarvis HTTP bridge is accepting connections."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", 8765), timeout=0.4):
                return True
        except OSError:
            time.sleep(0.25)
    return False
def _token() -> str:
    return PHONE_TOKEN


def _brave() -> str | None:
    candidates = [
        os.getenv("BRAVE_PATH", ""),
        os.path.expandvars(r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"),
    ]
    return next((path for path in candidates if path and Path(path).is_file()), None)


def main() -> None:
    if not _claim_single_instance():
        return
    launcher = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    if not launcher.is_file():
        launcher = ROOT / ".venv" / "Scripts" / "python.exe"
    if launcher.is_file():
        subprocess.Popen([str(launcher), str(ROOT / "launcher.pyw")], cwd=ROOT, creationflags=subprocess.CREATE_NO_WINDOW)
    if not _wait_for_bridge():
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("JARVIS Companion", "Jarvis could not start its local bridge on port 8765.")
        root.destroy()
        return
    token = _token()
    # Keep the legacy panel available at /desktop while opening the new
    # Overview by default for the current UI evaluation.
    url = "http://127.0.0.1:8765/desktop-next"
    if token:
        url += "?token=" + quote(token, safe="")
    try:
        import webview
        window = webview.create_window(
            "J.A.R.V.I.S. Companion",
            url,
            width=1240,
            height=860,
            min_size=(900, 620),
            resizable=True,
            text_select=True,
        )
        # Register Ctrl+Shift+J as a Windows-wide summon key.  This is a
        # native OS hotkey, not a keylogger or a polling hook.
        def hotkey_loop() -> None:
            user32 = ctypes.windll.user32
            MOD_CONTROL, MOD_SHIFT, WM_HOTKEY = 0x0002, 0x0004, 0x0312
            if not user32.RegisterHotKey(None, 0x4A, MOD_CONTROL | MOD_SHIFT, ord("J")):
                return
            try:
                msg = ctypes.wintypes.MSG()
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if msg.message == WM_HOTKEY:
                        try:
                            window.restore()
                            window.show()
                        except Exception:
                            pass
            finally:
                user32.UnregisterHotKey(None, 0x4A)
        threading.Thread(target=hotkey_loop, daemon=True).start()
        webview.start(gui="edgechromium", debug=False)
    except Exception:
        # Do not silently open another browser. The dedicated app requires
        # the Windows WebView2 runtime; show a clear native error instead.
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("JARVIS Companion", "The desktop window could not start. Install or repair Microsoft Edge WebView2 Runtime, then try again.")
        root.destroy()


if __name__ == "__main__":
    main()
