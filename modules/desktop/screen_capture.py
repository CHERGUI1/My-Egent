"""Shared desktop screenshot capture with independent fallback backends."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
import ctypes
from ctypes import wintypes


@dataclass
class ScreenCapture:
    image: Any
    backend: str


def capture_screen(active_window_only: bool = False) -> ScreenCapture:
    """Capture the active window or full virtual desktop using Windows fallbacks."""
    errors: list[str] = []

    try:
        from PIL import ImageGrab

        if active_window_only:
            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            rect = wintypes.RECT()
            if hwnd and user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                width, height = rect.right - rect.left, rect.bottom - rect.top
                if width > 0 and height > 0:
                    image = ImageGrab.grab(
                        bbox=(rect.left, rect.top, rect.right, rect.bottom),
                        all_screens=True,
                    )
                    if image.width > 0 and image.height > 0:
                        return ScreenCapture(image, "Pillow ImageGrab · active window")
            errors.append("Active-window bounds were unavailable; captured the full desktop instead")

        return ScreenCapture(ImageGrab.grab(all_screens=True), "Pillow ImageGrab")
    except Exception as exc:
        errors.append(f"ImageGrab: {type(exc).__name__}: {exc}")

    try:
        import pyautogui

        return ScreenCapture(pyautogui.screenshot(), "PyAutoGUI")
    except Exception as exc:
        errors.append(f"PyAutoGUI: {type(exc).__name__}: {exc}")

    try:
        import mss
        from PIL import Image

        with mss.mss() as capture:
            monitor = capture.monitors[0]
            shot = capture.grab(monitor)
            image = Image.frombytes("RGB", shot.size, shot.rgb)
        return ScreenCapture(image, "MSS")
    except Exception as exc:
        errors.append(f"MSS: {type(exc).__name__}: {exc}")

    raise RuntimeError("Screen capture failed. " + " | ".join(errors))

