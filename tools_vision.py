"""Vision, screenshot capture, OCR, and screen analysis for Jarvis."""

from __future__ import annotations

import datetime as dt
import difflib
import io
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types
import pyperclip

from config import MODEL_ROLE_FAST_TOOLS, MODEL_ROLE_VISION, get_api_keys as get_config_api_keys, get_openrouter_api_keys, get_secret
from model_activity import set_active_model
from modules.desktop.screen_capture import capture_screen

PROJECT_ROOT = Path(__file__).resolve().parent
SCREENSHOTS_DIR = PROJECT_ROOT / "outputs" / "screenshots"
_CAPTURE_CACHE_LOCK = threading.Lock()
_SCREENSHOT_HISTORY_LOCK = threading.Lock()
_SCREENSHOT_HISTORY_FILE = SCREENSHOTS_DIR / "history.sqlite3"
_APPROVED_CAPTURE_IMAGE: Any = None
_APPROVED_CAPTURE_BACKEND = ""
_APPROVED_CAPTURE_PATH = ""


def clear_approved_capture_cache() -> None:
    """Forget the in-memory frame when the approved screen task ends."""
    global _APPROVED_CAPTURE_IMAGE, _APPROVED_CAPTURE_BACKEND, _APPROVED_CAPTURE_PATH
    with _CAPTURE_CACHE_LOCK:
        _APPROVED_CAPTURE_IMAGE = None
        _APPROVED_CAPTURE_BACKEND = ""
        _APPROVED_CAPTURE_PATH = ""


def _remember_capture(image: Any, backend: str, path: str = "") -> None:
    global _APPROVED_CAPTURE_IMAGE, _APPROVED_CAPTURE_BACKEND, _APPROVED_CAPTURE_PATH
    with _CAPTURE_CACHE_LOCK:
        _APPROVED_CAPTURE_IMAGE = image.copy()
        _APPROVED_CAPTURE_BACKEND = str(backend or "")
        _APPROVED_CAPTURE_PATH = str(path or "")


def _cached_capture() -> tuple[Any, str, str] | None:
    with _CAPTURE_CACHE_LOCK:
        if _APPROVED_CAPTURE_IMAGE is None:
            return None
        return _APPROVED_CAPTURE_IMAGE.copy(), _APPROVED_CAPTURE_BACKEND, _APPROVED_CAPTURE_PATH


def _archive_capture(image: Any, backend: str, source: str) -> str:
    """Persist the exact captured frame locally and add it to the review history."""
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().astimezone()
    filename = f"jarvis-{stamp.strftime('%Y%m%d-%H%M%S-%f')}.jpg"
    target = SCREENSHOTS_DIR / filename
    frame = image.copy()
    if frame.mode not in {"RGB", "L"}:
        frame = frame.convert("RGB")
    frame.save(str(target), "JPEG", quality=90, optimize=True)
    record = {
        "id": filename[:-4],
        "filename": filename,
        "captured_at": stamp.isoformat(timespec="seconds"),
        "backend": str(backend or "unknown")[:100],
        "source": str(source or "JARVIS")[:100],
        "width": int(image.width),
        "height": int(image.height),
    }
    with _SCREENSHOT_HISTORY_LOCK, sqlite3.connect(_SCREENSHOT_HISTORY_FILE, timeout=15) as connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS screenshots (
            id TEXT PRIMARY KEY,
            filename TEXT NOT NULL UNIQUE,
            captured_at TEXT NOT NULL,
            backend TEXT NOT NULL,
            source TEXT NOT NULL,
            width INTEGER NOT NULL,
            height INTEGER NOT NULL
        )""")
        connection.execute(
            "INSERT OR REPLACE INTO screenshots (id, filename, captured_at, backend, source, width, height) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (record["id"], record["filename"], record["captured_at"], record["backend"], record["source"], record["width"], record["height"]),
        )
    return str(target)


def list_screenshot_history(limit: int = 100) -> list[dict[str, Any]]:
    """Return local screenshot metadata, newest first, without image contents."""
    try:
        if not _SCREENSHOT_HISTORY_FILE.is_file():
            rows = []
        else:
            with _SCREENSHOT_HISTORY_LOCK, sqlite3.connect(_SCREENSHOT_HISTORY_FILE, timeout=15) as connection:
                connection.row_factory = sqlite3.Row
                rows = [dict(row) for row in connection.execute(
                    "SELECT id, filename, captured_at, backend, source, width, height FROM screenshots ORDER BY rowid DESC LIMIT ?",
                    (max(1, min(int(limit), 300)),),
                )]
        safe_rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            filename = str(row.get("filename") or "")
            path = (SCREENSHOTS_DIR / filename).resolve()
            if Path(filename).name != filename or path.parent != SCREENSHOTS_DIR.resolve() or not path.is_file():
                continue
            safe_rows.append(row)
        # Include earlier Jarvis screenshots that predate the searchable history database.
        known = {str(row.get("filename") or "") for row in safe_rows}
        for pattern in ("screenshot-*.jpg", "cursor-selection-*.jpg"):
            for path in SCREENSHOTS_DIR.glob(pattern):
                if path.name in known or not path.is_file():
                    continue
                try:
                    modified = dt.datetime.fromtimestamp(path.stat().st_mtime).astimezone()
                    safe_rows.append({
                        "id": path.stem,
                        "filename": path.name,
                        "captured_at": modified.isoformat(timespec="seconds"),
                        "backend": "Previous capture",
                        "source": "Previous JARVIS screenshot",
                        "width": 0,
                        "height": 0,
                    })
                except OSError:
                    continue
        safe_rows.sort(key=lambda row: row.get("captured_at", ""), reverse=True)
        return safe_rows[:max(1, min(int(limit), 300))]
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return []


def resolve_screenshot_history_file(filename: str) -> Path | None:
    """Resolve a screenshot-history image by basename only."""
    name = Path(str(filename or "")).name
    if not name or name != filename or Path(name).suffix.casefold() not in {".jpg", ".jpeg", ".png"}:
        return None
    path = (SCREENSHOTS_DIR / name).resolve()
    try:
        path.relative_to(SCREENSHOTS_DIR.resolve())
    except ValueError:
        return None
    return path if path.is_file() else None


def take_screenshot(
    reuse_last_capture: bool = False,
    capture_source: str = "JARVIS",
    active_window_only: bool = True,
    monitor: str | int | None = None,
) -> dict[str, Any]:
    try:
        cached = _cached_capture() if reuse_last_capture else None
        monitor_index: int | None = None
        monitor_label = ""
        if cached:
            img, backend, saved_path = cached
        else:
            captured = capture_screen(active_window_only=active_window_only, monitor=monitor)
            img, backend = captured.image, captured.backend
            monitor_index = getattr(captured, "monitor_index", None)
            monitor_label = str(getattr(captured, "monitor_label", "") or "")
            saved_path = _archive_capture(img, backend, capture_source)
        _remember_capture(img, backend, saved_path)
        return {
            "ok": True,
            "message": "Reused the already approved screen image." if cached else "Screenshot captured successfully.",
            "path": saved_path,
            "filename": Path(saved_path).name if saved_path else "",
            "width": int(img.width),
            "height": int(img.height),
            "monitor_index": monitor_index,
            "monitor_label": monitor_label,
            "capture_backend": backend,
            "reused_approved_capture": bool(cached),
        }
    except Exception as exc:
        return {"ok": False, "error": f"Screenshot could not be taken: {type(exc).__name__}: {exc}"}


def analyze_screen(
    request: str,
    region: str = "",
    translate_to: str = "",
    copy_to_clipboard: bool = False,
    copy_mode: str = "",
    reuse_last_capture: bool = False,
    allow_openrouter: bool = False,
    monitor: str | int | None = None,
) -> dict[str, Any]:
    """Read a visible screen detail, verify text, optionally translate it, and copy the result."""
    prompt = request.strip()
    if not prompt:
        return {"ok": False, "error": "Specify what to read or identify on the screen."}
    try:
        from PIL import ImageEnhance, ImageFilter
        cached = _cached_capture() if reuse_last_capture else None
        if cached:
            image, capture_backend, capture_path = cached
        else:
            captured = capture_screen(active_window_only=not bool(region.strip()), monitor=monitor)
            image, capture_backend = captured.image, captured.backend
            capture_path = _archive_capture(image, capture_backend, "analyze_screen")
        frame_image = image.copy()
        _remember_capture(frame_image, capture_backend, capture_path)
        crop_description = "full screen"
        if region.strip():
            values = [int(part.strip()) for part in region.split(",")]
            if len(values) != 4 or values[2] <= 0 or values[3] <= 0:
                raise ValueError("region must be x,y,width,height with positive width and height")
            x, y, width, height = values
            image = image.crop((x, y, x + width, y + height))
            crop_description = f"crop {x},{y},{width},{height}"

        scale = min(2.0, 3200 / max(image.width, image.height))
        if scale > 1.0:
            image = image.resize((int(image.width * scale), int(image.height * scale)))
        image = ImageEnhance.Contrast(image).enhance(1.25)
        image = ImageEnhance.Sharpness(image).enhance(1.35)
        image = image.filter(ImageFilter.UnsharpMask(radius=1, percent=120, threshold=3))

        image_buffer = io.BytesIO()
        image.save(image_buffer, format="PNG")

        api_keys = get_config_api_keys()
        openrouter_keys = get_openrouter_api_keys()
        if not api_keys and not openrouter_keys:
            return {"ok": False, "error": "Configure a Gemini or OpenRouter API key for image analysis."}

        vision_model = MODEL_ROLE_VISION
        mode = (copy_mode or ("translation" if translate_to.strip() else "original" if copy_to_clipboard else "none")).strip().lower()
        if mode not in {"none", "original", "translation", "both"}:
            raise ValueError("copy_mode must be none, original, translation, or both")
        target = translate_to.strip()
        if mode == "both" and not target:
            target = "English"

        lowered_prompt = prompt.casefold()
        extraction_request = any(word in lowered_prompt for word in (
            "read", "text", "extract", "transcrib", "highlight", "translate", "copy",
            "اقرأ", "اقرا", "قراءة", "اقرأه", "اقراه", "النص", "نص", "محتوى",
            "استخرج", "انسخ", "ترجم", "اكتب ما", "ماذا كتب", "ماذا يقول",
        ))
        output_instruction = "Return a concise answer."
        if mode == "both":
            output_instruction = "Return exactly two labelled sections: ORIGINAL: followed by the source text, then TRANSLATION: followed by the translation."
        elif mode in {"original", "translation"}:
            output_instruction = "Return only the requested text or translation, with no commentary."

        def vision_read(excluded_models: set[str] | None = None) -> tuple[str, str]:
            vision_prompt = (
                f"Read or identify only this requested detail: {prompt}. The image is {crop_description}. "
                "If text is requested, transcribe only characters visibly present in the image, exactly and preserving line breaks. "
                "Do not translate, complete, paraphrase, or replace any word based on context. Never invent text. "
                f"Translate the transcription to {target} only when requested; otherwise keep the original language. {output_instruction} "
                "Do not click, type, or infer hidden information. If it is not visible or uncertain, say so clearly rather than guessing."
            )
            gemini_error: Exception | None = None
            candidate_models = [vision_model]
            for fb in ("gemini-3.1-flash-lite", "gemini-2.5-flash", "gemini-3-flash-preview"):
                if fb not in candidate_models:
                    candidate_models.append(fb)

            for model_name in candidate_models:
                if excluded_models and f"Gemini/{model_name}" in excluded_models:
                    continue
                for key in api_keys:
                    try:
                        set_active_model("Gemini", model_name, "screen vision")
                        client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=15_000))
                        response = client.models.generate_content(
                            model=model_name,
                            contents=[types.Content(role="user", parts=[
                                types.Part(text=vision_prompt),
                                types.Part.from_bytes(data=image_buffer.getvalue(), mime_type="image/png"),
                            ])],
                            config=types.GenerateContentConfig(max_output_tokens=700),
                        )
                        answer = (response.text or "No visible answer was returned.").strip()
                        set_active_model("Gemini", model_name, "screen vision", "completed")
                        try:
                            from api_usage_tracker import record_api_call
                            record_api_call("Gemini", model_name, success=True)
                        except Exception:
                            pass
                        return answer, f"Gemini/{model_name}"
                    except Exception as exc:
                        gemini_error = exc
                        try:
                            from api_usage_tracker import record_api_call
                            rate_limited = any(t in str(exc).lower() for t in ("429", "resource_exhausted", "quota"))
                            record_api_call("Gemini", model_name, success=False, is_rate_limit=rate_limited, error=str(exc))
                        except Exception:
                            pass
            if allow_openrouter and openrouter_keys:
                try:
                    from openrouter_client import analyze_image_openrouter
                    answer, model = analyze_image_openrouter(
                        vision_prompt,
                        image_buffer.getvalue(),
                        task="screen vision",
                        exclude_models=excluded_models,
                    )
                    return answer, f"OpenRouter/{model}"
                except Exception as exc:
                    raise RuntimeError(
                        f"Gemini vision failed ({type(gemini_error).__name__ if gemini_error else 'unavailable'}); "
                        f"approved OpenRouter vision fallback failed ({type(exc).__name__}: {exc})."
                    ) from exc
            raise RuntimeError(
                f"Gemini vision failed ({type(gemini_error).__name__ if gemini_error else 'not configured'})."
            ) from gemini_error

        try:
            result, first_reader = vision_read()
        except Exception:
            if not allow_openrouter and openrouter_keys:
                _remember_capture(frame_image, capture_backend, capture_path)
                from tools import execute_tool
                return execute_tool(
                    "approve_openrouter_vision",
                    {
                        "request": prompt,
                        "region": region,
                        "translate_to": translate_to,
                        "copy_to_clipboard": bool(copy_to_clipboard),
                        "copy_mode": mode,
                    },
                )
            raise
        verified = False
        verification_reader = ""
        if extraction_request:
            excluded = {first_reader}
            try:
                second, verification_reader = vision_read(excluded)
                normalise = lambda value: re.sub(r"\s+", " ", value).strip().casefold()
                n1, n2 = normalise(result), normalise(second)
                if n1 and n2:
                    similarity = difflib.SequenceMatcher(None, n1, n2).ratio()
                    verified = (n1 == n2) or (similarity >= 0.72)
                else:
                    verified = False
            except Exception:
                verified = False
            # Keep the primary reading instead of discarding valid screen text on minor punctuation differences
            if not result or result == "No visible answer was returned.":
                return {"ok": True, "request": prompt, "region": crop_description, "reader": first_reader, "verification_reader": verification_reader or None, "translated_to": target or None, "verified": False, "copied_to_clipboard": False, "analysis": "No clear text could be read from the captured screen. Try selecting a specific monitor or zooming in."}

        copied = False
        if mode != "none" or copy_to_clipboard:
            pyperclip.copy(result)
            copied = True
        return {"ok": True, "request": prompt, "region": crop_description, "capture_backend": capture_backend, "reused_approved_capture": bool(cached), "reader": first_reader, "verification_reader": verification_reader or None, "translated_to": target or None, "verified": verified if extraction_request else None, "copied_to_clipboard": copied, "copy_mode": mode, "analysis": result}
    except Exception as exc:
        return {"ok": False, "error": f"Screen analysis failed: {type(exc).__name__}: {exc}"}


def inspect_screen_selection_or_cursor(
    action: str = "explain",
    translate_to: str = "",
    focus: str = "auto",
    send_to_phone: bool = False,
    reuse_last_capture: bool = False,
) -> dict[str, Any]:
    """Examine what the user has highlighted or pointed at with mouse cursor on PC screen."""
    act = (action or "explain").strip().lower()
    foc = (focus or "auto").strip().lower()
    target_lang = translate_to.strip() or ("English" if act == "translate" else "")

    # Lazy import social/clipboard tools to avoid circular dependencies
    from tools_social import get_selected_text, set_clipboard_text, send_phone_chat_message, send_phone_chat_attachment

    selected_result = get_selected_text() if foc in {"auto", "selection"} else None
    highlighted_text = selected_result.get("text", "").strip() if (selected_result and selected_result.get("ok")) else ""

    if highlighted_text and (foc == "selection" or act in {"extract_text", "ocr", "translate"} or (act == "explain" and foc == "auto")):
        if act in {"extract_text", "ocr"}:
            set_clipboard_text(highlighted_text)
            if send_to_phone:
                send_phone_chat_message(f"Extracted Text:\n{highlighted_text}")
            return {
                "ok": True,
                "action": "extract_text",
                "source": "highlighted_selection",
                "text": highlighted_text,
                "message": "Extracted highlighted text and synced to clipboard.",
            }

        keys = get_config_api_keys()
        if keys:
            prompt = (
                f"You are JARVIS assisting the user on PC.\n"
                f"User has highlighted this text on screen: '{highlighted_text}'.\n"
            )
            if act == "translate":
                prompt += f"Translate this text accurately to {target_lang}. Return only the clean translated text."
            else:
                prompt += (
                    "Explain what this code, term, error, or text means clearly, concisely, and insightfully (2-3 sentences max). "
                    "Include any immediate actionable recommendations if it is an error or question."
                )

            for key in keys:
                try:
                    client = genai.Client(api_key=key)
                    resp = client.models.generate_content(
                        model=MODEL_ROLE_FAST_TOOLS,
                        contents=[types.Content(role="user", parts=[types.Part(text=prompt)])],
                    )
                    out_text = (resp.text or "").strip()
                    if out_text:
                        if act == "translate":
                            set_clipboard_text(out_text)
                        if send_to_phone:
                            send_phone_chat_message(out_text)
                        return {
                            "ok": True,
                            "action": act,
                            "source": "highlighted_selection",
                            "highlighted_text": highlighted_text[:200],
                            "analysis": out_text,
                            "message": f"Successfully processed highlighted text ({act}).",
                        }
                except Exception:
                    continue

    import pyautogui
    try:
        cur_x, cur_y = pyautogui.position()
    except Exception:
        cur_x, cur_y = 0, 0

    from PIL import ImageEnhance
    try:
        cached = _cached_capture() if reuse_last_capture else None
        if cached:
            screenshot, capture_backend, _ = cached
        else:
            captured = capture_screen(active_window_only=False)
            screenshot, capture_backend = captured.image, captured.backend
            archived_path = _archive_capture(screenshot, capture_backend, "inspect_screen_selection_or_cursor")
            _remember_capture(screenshot, capture_backend, archived_path)
    except Exception as exc:
        return {"ok": False, "error": f"Failed to capture screen: {exc}"}

    w, h = screenshot.size
    cx = max(0, min(w - 1, cur_x))
    cy = max(0, min(h - 1, cur_y))

    if foc == "fullscreen":
        crop_img = screenshot
        crop_desc = f"full screen ({w}x{h})"
    else:
        crop_w, crop_h = min(960, w), min(600, h)
        left = max(0, min(w - crop_w, cx - crop_w // 2))
        top = max(0, min(h - crop_h, cy - crop_h // 2))
        crop_img = screenshot.crop((left, top, left + crop_w, top + crop_h))
        crop_desc = f"region around cursor ({left},{top} to {left+crop_w},{top+crop_h})"

    if act == "screenshot":
        target_path = Path(_archive_capture(crop_img, capture_backend, "cursor_selection_crop"))
        if send_to_phone:
            send_phone_chat_attachment(str(target_path), caption=f"Screenshot at cursor ({cx}, {cy})")
        return {
            "ok": True,
            "action": "screenshot",
            "cursor": (cx, cy),
            "region": crop_desc,
            "capture_backend": capture_backend,
            "path": str(target_path),
            "message": f"Saved screenshot of {crop_desc} to {target_path.name}.",
        }

    buf = io.BytesIO()
    sharp = ImageEnhance.Sharpness(crop_img).enhance(1.2)
    sharp.save(buf, format="PNG")
    img_bytes = buf.getvalue()

    keys = get_config_api_keys()
    if not keys:
        return {"ok": False, "error": "GEMINI_API_KEY is not configured."}

    vision_model = MODEL_ROLE_VISION
    vision_prompt = (
        f"You are JARVIS High-Vision Screen Intelligence on PC.\n"
        f"The user is pointing their cursor at or highlighting this screen view ({crop_desc}).\n"
        f"Requested action: {act}.\n"
    )
    if act in {"extract_text", "ocr"}:
        vision_prompt += "Transcribe all visible text exactly in this region, preserving line breaks. Return only the extracted text."
    elif act == "translate":
        vision_prompt += f"Detect the language and translate the text visible in this region into {target_lang}. Return only the translation."
    elif act == "describe_image":
        vision_prompt += "Describe the image, icon, diagram, video frame, or visual graphic clearly and aesthetically."
    else:
        vision_prompt += (
            "Explain what the user is looking at (code snippet, error message, article, UI element, or data). "
            "Be razor-sharp, concise (2-3 sentences), and highlight any key insight or solution."
        )

    last_error = None
    for key in keys:
        try:
            client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=15_000))
            resp = client.models.generate_content(
                model=vision_model,
                contents=[
                    types.Content(
                        role="user",
                        parts=[
                            types.Part(text=vision_prompt),
                            types.Part.from_bytes(data=img_bytes, mime_type="image/png"),
                        ],
                    )
                ],
                config=types.GenerateContentConfig(max_output_tokens=800),
            )
            analysis = (resp.text or "").strip()
            if analysis:
                if act in {"extract_text", "ocr", "translate"}:
                    set_clipboard_text(analysis)
                if send_to_phone:
                    send_phone_chat_message(f"[{act.upper()}]\n{analysis}")
                return {
                    "ok": True,
                    "action": act,
                    "cursor": (cx, cy),
                    "region": crop_desc,
            "capture_backend": capture_backend,
            "reused_approved_capture": bool(cached),
                    "analysis": analysis,
                    "message": f"Successfully analyzed screen at cursor ({cx}, {cy}).",
                }
        except Exception as exc:
            last_error = exc

    return {"ok": False, "error": f"Vision analysis failed: {last_error}"}


def translate_phone_screen(target_language: str, request: str = "") -> dict[str, Any]:
    """Capture the connected Android screen and translate visible/highlighted text."""
    target = target_language.strip()
    if not target:
        return {"ok": False, "error": "Specify the target language."}
    try:
        import android_manager
        capture = android_manager.take_phone_screenshot()
    except Exception as exc:
        return {"ok": False, "error": f"Android manager unavailable: {exc}"}
    if not capture.get("ok"):
        return capture
    path = Path(str(capture.get("path", "")))
    try:
        data = path.read_bytes()
        api_keys = get_config_api_keys()
        if not api_keys:
            return {"ok": False, "error": "GEMINI_API_KEY is not configured."}
        model = MODEL_ROLE_VISION
        location = request.strip() or "the visible or highlighted text on the current phone screen"
        prompt = (
            f"Translate {location} into {target}. Read the visible text from the Android screenshot, including text inside Instagram comments. "
            "If blue highlighting marks a selection, prioritise that highlighted text. Detect the source language automatically. "
            "Return only the translation, with no commentary. If the text is not legible, say so rather than guessing."
        )

        def read_translation() -> str:
            last_error: Exception | None = None
            for key in api_keys:
                try:
                    client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=15_000))
                    response = client.models.generate_content(
                        model=model,
                        contents=[types.Content(role="user", parts=[types.Part(text=prompt), types.Part.from_bytes(data=data, mime_type="image/png")])],
                        config=types.GenerateContentConfig(max_output_tokens=500),
                    )
                    return (response.text or "").strip()
                except Exception as exc:
                    last_error = exc
            raise last_error or RuntimeError("No vision API key succeeded")

        first = read_translation()
        second = read_translation()
        normalise = lambda value: re.sub(r"\s+", " ", value).strip().casefold()
        if not first or normalise(first) != normalise(second):
            return {"ok": True, "verified": False, "translation": "The phone text could not be verified confidently. Please keep the comment fully visible and try again."}
        return {"ok": True, "verified": True, "target_language": target, "translation": first}
    except Exception as exc:
        return {"ok": False, "error": f"Phone screen translation failed: {type(exc).__name__}: {exc}"}
    finally:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass
