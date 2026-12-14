"""Shared desktop screenshot capture with multi-monitor awareness and independent fallbacks."""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from modules.core.background_log import log_background_event

_DPI_INITIALIZED = False


def _ensure_dpi_aware() -> None:
    """Enable Windows per-monitor DPI awareness once so window/cursor coordinates match physical pixels."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or os.name != "nt":
        return
    _DPI_INITIALIZED = True
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


@dataclass
class ScreenCapture:
    image: Any
    backend: str
    monitor_index: int | None = None
    monitor_label: str = ""


def _mss_context():
    import mss

    factory = getattr(mss, "MSS", None) or mss.mss
    return factory()


def list_monitors() -> list[dict[str, Any]]:
    """Return physical monitors detected on this PC (1-indexed, excluding virtual combined index 0)."""
    try:
        with _mss_context() as capture:
            raw = list(capture.monitors or [])
        result: list[dict[str, Any]] = []
        for idx, mon in enumerate(raw[1:], start=1):
            left = int(mon.get("left", 0))
            top = int(mon.get("top", 0))
            width = int(mon.get("width", 0))
            height = int(mon.get("height", 0))
            is_primary = bool(mon.get("is_primary")) if "is_primary" in mon else (left == 0 and top == 0)
            tag = "Primary" if is_primary else f"Secondary"
            result.append({
                "index": idx,
                "left": left,
                "top": top,
                "width": width,
                "height": height,
                "is_primary": is_primary,
                "label": f"Monitor {idx} · {width}×{height} ({tag})",
            })
        return result
    except Exception:
        return []


def configured_screenshot_monitor() -> str:
    """Read the user's preferred screenshot capture mode from settings or environment."""
    env_val = str(os.getenv("JARVIS_SCREENSHOT_MONITOR", "") or "").strip().lower()
    try:
        from dashboard.settings import _load_settings
        saved = str(_load_settings().get("screenshot_monitor") or "").strip().lower()
        if saved:
            return saved
    except Exception:
        pass
    return env_val or "active_monitor"


def _foreground_window_rect() -> tuple[int, int, int, int] | None:
    if os.name != "nt":
        return None
    _ensure_dpi_aware()
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        if (rect.right - rect.left) <= 0 or (rect.bottom - rect.top) <= 0:
            return None
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        return None


def _cursor_position() -> tuple[int, int] | None:
    if os.name != "nt":
        return None
    _ensure_dpi_aware()
    try:
        pt = wintypes.POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except Exception:
        pass
    return None


def _pick_monitor_for_point(x: int, y: int, monitors: list[dict[str, Any]]) -> dict[str, Any] | None:
    for mon in monitors:
        if mon["left"] <= x < mon["left"] + mon["width"] and mon["top"] <= y < mon["top"] + mon["height"]:
            return mon
    return None


def _pick_active_monitor(monitors: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not monitors:
        return None
    if len(monitors) == 1:
        return monitors[0]
    rect = _foreground_window_rect()
    if rect is not None:
        cx = (rect[0] + rect[2]) // 2
        cy = (rect[1] + rect[3]) // 2
        found = _pick_monitor_for_point(cx, cy, monitors)
        if found is not None:
            return found
    pos = _cursor_position()
    if pos is not None:
        found = _pick_monitor_for_point(pos[0], pos[1], monitors)
        if found is not None:
            return found
    return next((m for m in monitors if m.get("is_primary")), monitors[0])


def _normalize_monitor_spec(monitor: str | int | None, active_window_only: bool) -> str:
    if monitor is not None and str(monitor).strip():
        raw = str(monitor).strip().lower()
    else:
        pref = configured_screenshot_monitor()
        # Preserve explicit active_window_only=False when user asks for full desktop and hasn't pinned a specific monitor
        if not active_window_only and pref == "active_window":
            raw = "active_monitor"
        else:
            raw = pref

    aliases = {
        "auto": "active_monitor",
        "active": "active_monitor",
        "current": "active_monitor",
        "window": "active_window",
        "foreground": "active_window",
        "primary": "1",
        "main": "1",
        "secondary": "2",
        "second": "2",
        "both": "all",
        "full": "all",
        "all_screens": "all",
    }
    raw = aliases.get(raw, raw)
    if raw.startswith("monitor_") or raw.startswith("monitor "):
        suffix = raw.replace("monitor_", "").replace("monitor ", "").strip()
        if suffix.isdigit():
            return suffix
    if raw in {"active_monitor", "active_window", "all"} or raw.isdigit():
        return raw
    return "active_monitor"


def _grab_mss_region(region: dict[str, int], backend_label: str, monitor_index: int | None = None, monitor_label: str = "") -> ScreenCapture:
    from PIL import Image

    with _mss_context() as capture:
        shot = capture.grab(region)
        image = Image.frombytes("RGB", shot.size, shot.rgb)
    return ScreenCapture(image=image, backend=backend_label, monitor_index=monitor_index, monitor_label=monitor_label)


def capture_screen(active_window_only: bool = False, monitor: str | int | None = None) -> ScreenCapture:
    """Capture the requested monitor, active monitor, active window, or full virtual desktop."""
    _ensure_dpi_aware()
    mode = _normalize_monitor_spec(monitor, active_window_only=active_window_only)
    errors: list[str] = []

    # 1. Explicit physical monitor ("1", "2", ...) or smart "active_monitor" via MSS (native per-monitor clarity)
    if mode == "active_monitor" or mode.isdigit():
        try:
            monitors = list_monitors()
            chosen: dict[str, Any] | None = None
            if mode.isdigit() and monitors:
                idx = int(mode)
                chosen = next((m for m in monitors if m["index"] == idx), None)
                if chosen is None:
                    errors.append(f"Monitor {idx} not found (detected {len(monitors)}); fell back to active monitor")
                    chosen = _pick_active_monitor(monitors)
            elif monitors:
                chosen = _pick_active_monitor(monitors)

            if chosen is not None:
                region = {
                    "left": chosen["left"],
                    "top": chosen["top"],
                    "width": chosen["width"],
                    "height": chosen["height"],
                }
                cap = _grab_mss_region(
                    region,
                    backend_label=f"MSS · {chosen['label']}",
                    monitor_index=chosen["index"],
                    monitor_label=chosen["label"],
                )
                log_background_event(
                    "screen_capture",
                    "captured",
                    ok=True,
                    detail=f"mode={mode} monitor={chosen['index']} size={cap.image.width}x{cap.image.height}",
                    data={"mode": mode, "monitor_index": chosen["index"], "width": cap.image.width, "height": cap.image.height},
                )
                return cap
        except Exception as exc:
            errors.append(f"MSS monitor capture: {type(exc).__name__}: {exc}")

    # 2. Active window capture (clamped safely to virtual desktop bounds so Windows 11 shadow borders never fail)
    if mode == "active_window":
        rect = _foreground_window_rect()
        if rect is not None:
            left, top, right, bottom = rect
            # Trim invisible Windows 10/11 maximized drop-shadow overhang if clamped outside virtual monitor
            try:
                monitors = list_monitors()
                if monitors:
                    v_left = min(m["left"] for m in monitors)
                    v_top = min(m["top"] for m in monitors)
                    v_right = max(m["left"] + m["width"] for m in monitors)
                    v_bottom = max(m["top"] + m["height"] for m in monitors)
                    left = max(v_left, left)
                    top = max(v_top, top)
                    right = min(v_right, right)
                    bottom = min(v_bottom, bottom)
            except Exception:
                pass
            width, height = right - left, bottom - top
            if width > 10 and height > 10:
                try:
                    cap = _grab_mss_region(
                        {"left": left, "top": top, "width": width, "height": height},
                        backend_label="MSS · active window",
                    )
                    log_background_event(
                        "screen_capture",
                        "captured",
                        ok=True,
                        detail=f"mode=active_window size={cap.image.width}x{cap.image.height}",
                        data={"mode": "active_window", "width": cap.image.width, "height": cap.image.height},
                    )
                    return cap
                except Exception as exc:
                    errors.append(f"MSS active window: {type(exc).__name__}: {exc}")
                try:
                    from PIL import ImageGrab

                    image = ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)
                    if image.width > 0 and image.height > 0:
                        return ScreenCapture(image, "Pillow ImageGrab · active window")
                except Exception as exc:
                    errors.append(f"ImageGrab active window: {type(exc).__name__}: {exc}")
        else:
            errors.append("Active-window bounds unavailable")

    # 3. Full virtual desktop ("all") or fallback backends
    try:
        with _mss_context() as capture:
            virtual = capture.monitors[0]
            shot = capture.grab(virtual)
            from PIL import Image

            image = Image.frombytes("RGB", shot.size, shot.rgb)
        log_background_event(
            "screen_capture",
            "captured",
            ok=True,
            detail=f"mode={mode} fallback=all_screens size={image.width}x{image.height}",
            data={"mode": mode, "width": image.width, "height": image.height},
        )
        return ScreenCapture(image, "MSS · All Monitors", monitor_index=0, monitor_label="All Monitors")
    except Exception as exc:
        errors.append(f"MSS: {type(exc).__name__}: {exc}")

    try:
        from PIL import ImageGrab

        image = ImageGrab.grab(all_screens=True)
        return ScreenCapture(image, "Pillow ImageGrab · All Monitors", monitor_index=0, monitor_label="All Monitors")
    except Exception as exc:
        errors.append(f"ImageGrab: {type(exc).__name__}: {exc}")

    try:
        import pyautogui

        return ScreenCapture(pyautogui.screenshot(), "PyAutoGUI")
    except Exception as exc:
        errors.append(f"PyAutoGUI: {type(exc).__name__}: {exc}")

    log_background_event("screen_capture", "capture_failed", ok=False, detail=" | ".join(errors)[:240])
    raise RuntimeError("Screen capture failed. " + " | ".join(errors))
