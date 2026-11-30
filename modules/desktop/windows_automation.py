"""Windows UI Automation adapter using pywinauto's accessibility backend."""
from __future__ import annotations

import ctypes
from typing import Any


def _read_control_value(item: Any, info: Any) -> str:
    """Read text exposed by common UIA Value/Text patterns, without a screenshot."""
    if bool(getattr(info, "is_password", False)):
        return ""
    try:
        if bool(info.element.CurrentIsPassword):
            return ""
    except Exception:
        pass

    candidates: list[str] = []
    try:
        candidates.append(str(item.get_value() or ""))
    except Exception:
        pass
    try:
        value_pattern = item.iface_value
        candidates.append(str(value_pattern.CurrentValue or ""))
    except Exception:
        pass
    try:
        text_pattern = item.iface_text
        text_range = text_pattern.DocumentRange
        candidates.append(str(text_range.GetText(-1) or ""))
    except Exception:
        pass

    for candidate in candidates:
        cleaned = candidate.replace("\x00", "").strip()
        if cleaned:
            return cleaned[:12_000]
    return ""


def _active_window():
    try:
        from pywinauto import Desktop
    except ImportError as exc:
        raise RuntimeError("pywinauto is not installed. Install the project requirements, then restart JARVIS.") from exc

    handle = ctypes.windll.user32.GetForegroundWindow()
    if not handle:
        raise RuntimeError("Windows did not report a foreground application window.")
    return Desktop(backend="uia").window(handle=handle)


def find_open_windows(query: str, limit: int = 20) -> dict[str, Any]:
    """Find visible top-level windows matching an app or title without launching anything."""
    target = " ".join(str(query or "").casefold().split())
    if not target:
        return {"ok": False, "error": "Provide an app name or part of a window title to search for."}
    aliases = {
        "notepad": ("notepad", "bloc-notes", "مفكرة", "المفكرة", "نوت باد", "نوتباد"),
        "chrome": ("chrome", "google chrome"),
        "edge": ("edge", "microsoft edge"),
        "firefox": ("firefox",),
    }
    terms = next(
        (values for canonical, values in aliases.items() if canonical in target or any(alias in target for alias in values)),
        (target,),
    )
    try:
        from pywinauto import Desktop
        try:
            import psutil
        except ImportError:
            psutil = None

        matches = []
        for window in Desktop(backend="uia").windows(visible_only=True):
            try:
                info = window.element_info
                title = str(info.name or window.window_text() or "").strip()
                if not title:
                    continue
                process = ""
                if psutil is not None:
                    try:
                        process = psutil.Process(int(info.process_id)).name()
                    except Exception:
                        pass
                searchable = f"{title} {process}".casefold()
                if not any(term in searchable for term in terms):
                    continue
                matches.append({
                    "window_handle": int(window.handle),
                    "title": title[:240],
                    "process": process[:120],
                })
                if len(matches) >= max(1, min(int(limit), 50)):
                    break
            except Exception:
                continue
        return {
            "ok": True,
            "query": query,
            "count": len(matches),
            "windows": matches,
            "message": "Found existing visible app windows; none were launched or changed.",
        }
    except Exception as exc:
        return {"ok": False, "error": f"Could not search open Windows apps: {type(exc).__name__}: {exc}"}


def activate_open_window(window_handle: int) -> dict[str, Any]:
    """Bring one previously discovered visible window to the foreground."""
    try:
        from pywinauto import Desktop
        handle = int(window_handle)
        if handle <= 0 or not ctypes.windll.user32.IsWindow(handle):
            return {"ok": False, "error": "That window is no longer available. Search open windows again."}
        window = Desktop(backend="uia").window(handle=handle)
        if not window.is_visible():
            return {"ok": False, "error": "That window is no longer visible. Search open windows again."}
        window.set_focus()
        if int(ctypes.windll.user32.GetForegroundWindow()) != handle:
            return {
                "ok": False,
                "window": window.window_text(),
                "window_handle": handle,
                "error": "Windows did not bring the requested app to the foreground. Inspect the current foreground window before typing.",
            }
        return {
            "ok": True,
            "action_dispatched": True,
            "verification_required": False,
            "window": window.window_text(),
            "window_handle": handle,
            "foreground_verified": True,
            "message": "Activated the existing app window and verified that it is now in the foreground.",
        }
    except Exception as exc:
        return {"ok": False, "error": f"Could not activate the existing app window: {type(exc).__name__}: {exc}"}


def inspect_active_controls(limit: int = 80) -> dict[str, Any]:
    """Read named controls and accessible text from the foreground window without a screenshot."""
    try:
        window = _active_window()
        controls = []
        text_chunks: list[str] = []
        seen_text: set[str] = set()
        remaining_text = 12_000
        max_controls = max(1, min(int(limit), 150))
        scan_truncated = False
        for index, item in enumerate(window.descendants()):
            if index >= 1_500:
                scan_truncated = True
                break
            try:
                info = item.element_info
                if not info.is_visible:
                    continue
                control = {
                    "name": str(info.name or "")[:180],
                    "type": str(info.control_type or ""),
                    "enabled": bool(info.enabled),
                    "automation_id": str(info.automation_id or "")[:100],
                }
                control_type = str(info.control_type or "")
                value = _read_control_value(item, info) if control_type.casefold() in {"edit", "document", "text", "combobox"} else ""
                if value:
                    if remaining_text > 0:
                        value = value[:remaining_text]
                        control["value"] = value
                    else:
                        value = ""
                    if value and value not in seen_text:
                        text_chunks.append(value)
                        seen_text.add(value)
                        remaining_text -= len(value)
                if control["name"] or value:
                    if len(controls) < max_controls:
                        controls.append(control)
            except Exception:
                continue
        extracted_text = "\n".join(text_chunks)
        return {
            "ok": True,
            "window": window.window_text(),
            "controls": controls,
            "text_content": extracted_text,
            "text_content_truncated": remaining_text <= 0,
            "control_scan_truncated": scan_truncated,
            "message": "Read accessible control names and text values from the foreground window using Windows UI Automation; no screenshot was captured.",
        }
    except Exception as exc:
        return {"ok": False, "error": f"Could not inspect Windows UI controls: {type(exc).__name__}: {exc}"}


def activate_active_control(name: str, control_type: str = "") -> dict[str, Any]:
    """Click one uniquely matching enabled control in the foreground window."""
    target = name.strip()
    if not target:
        return {"ok": False, "error": "Provide the visible control name to activate."}
    try:
        window = _active_window()
        matches = []
        for item in window.descendants():
            try:
                info = item.element_info
                if not info.is_visible or not info.enabled or info.name.casefold() != target.casefold():
                    continue
                if control_type and str(info.control_type).casefold() != control_type.casefold():
                    continue
                matches.append(item)
            except Exception:
                continue
        if len(matches) != 1:
            return {"ok": False, "error": f"Expected one enabled control named '{target}', found {len(matches)}. Inspect the window and choose a unique name."}
        window.set_focus()
        matches[0].click_input()
        return {
            "ok": True,
            "action_dispatched": True,
            "verification_required": True,
            "window": window.window_text(),
            "control": target,
            "message": f"Sent a click to '{target}' through Windows UI Automation. The resulting UI state has not yet been verified.",
        }
    except Exception as exc:
        return {"ok": False, "error": f"Could not activate Windows UI control: {type(exc).__name__}: {exc}"}

