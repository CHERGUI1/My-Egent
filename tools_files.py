"""File, directory, code-editing, and persistent memory tools for Jarvis."""

from __future__ import annotations

import difflib
import datetime as dt
import fnmatch
import io
import json
import os
import re
import shutil
import subprocess
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any

import folder_policy
from modules.core.background_log import log_background_event
from modules.desktop.paths import get_desktop_path

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_FILE_ROOT = PROJECT_ROOT
WORK_DIR = Path(os.environ.get("JARVIS_WORK_DIR") or PROJECT_ROOT / "work").expanduser().resolve()

EXCLUDED_DIRECTORIES = {
    ".git", ".venv", "__pycache__", "node_modules", "work", "$recycle.bin",
    "appdata", ".ssh", ".gnupg", ".aws",
}
EXCLUDED_FILENAMES = {".env", ".env.example", "id_rsa", "id_ed25519", "extra_keys.json"}
MAX_FILE_BYTES = 2_000_000
MAX_RESULTS = 30


def _approved_roots() -> list[Path]:
    return [Path(grant["path"]).resolve() for grant in folder_policy.list_grants()]


def _redirect_shadowed_known_folder(candidate: Path) -> Path:
    """When Windows redirects Desktop/Documents/etc. to OneDrive, remap ungranted bare/missing ~/Folder paths to it."""
    known_names = ("desktop", "documents", "downloads", "pictures", "videos", "music")
    try:
        resolved = candidate.resolve()
        for name in known_names:
            home_dir = (Path.home() / name.title()).resolve()
            real_dir = (
                get_desktop_path().resolve()
                if name == "desktop"
                else (folder_policy._known_folder_path(name) or home_dir).resolve()
            )
            if real_dir == home_dir:
                continue
            try:
                rel = resolved.relative_to(home_dir)
            except ValueError:
                continue
            # If the user explicitly granted ~/Folder, respect it.
            if folder_policy.authorize(resolved, "read") is not None:
                return resolved
            remapped = (real_dir / rel).resolve()
            # Only redirect the bare ~/Folder itself, OR a non-existent child path that exists/belongs on OneDrive\Folder.
            # Never redirect real existing files/subfolders inside ~/Folder (like a repo cloned on ~/Desktop).
            if resolved == home_dir:
                if folder_policy.authorize(real_dir, "read") is not None:
                    return real_dir
                return resolved
            if not resolved.exists() and (remapped.exists() or folder_policy.authorize(real_dir, "read") is not None):
                return remapped
            return resolved
    except OSError:
        pass
    return candidate


def _redirect_shadowed_desktop(candidate: Path) -> Path:
    return _redirect_shadowed_known_folder(candidate)


def _ungranted_target(value: str | None) -> Path:
    candidate = Path(os.path.expandvars(str(value or ".").strip())).expanduser()
    aliases = {name: name for name in ("desktop", "documents", "downloads", "pictures", "videos", "music")}
    if not candidate.is_absolute():
        parts = candidate.parts
        if parts and parts[0].casefold() in aliases:
            known = folder_policy._known_folder_path(aliases[parts[0].casefold()])
            base = known or (get_desktop_path() if parts[0].casefold() == "desktop" else Path.home() / parts[0].title())
            candidate = base / Path(*parts[1:])
        elif parts and parts[0].casefold() == "workspace":
            candidate = folder_policy._base() / "workspace" / Path(*parts[1:])
        elif parts and parts[0].casefold() == "outputs":
            candidate = folder_policy._base() / "outputs" / Path(*parts[1:])
        else:
            candidate = get_desktop_path() / candidate
    else:
        candidate = _redirect_shadowed_desktop(candidate)
    return candidate.resolve()


def _ungranted_result(path: str | Path, operation: str, tool: str, arguments: dict[str, Any], *, field: str = "path") -> dict[str, Any]:
    target = Path(path).resolve()
    if folder_policy.batch_file_access_active():
        folder_policy.record_rejection(target, operation)
        error = (
            f"المسار {target} محمي دائماً ولا يمكن منحه."
            if folder_policy._protected(target)
            else f"Batch authorization no longer covers {target}; remaining operations were stopped."
        )
        return {
            "ok": False,
            "batch_authorization_failed": True,
            "error": error,
        }
    expects_existing = field == "path" and (
        tool in {"read_text_file", "read_pdf_document", "open_file", "prepare_attachment", "list_files", "search_files"}
        or (tool == "manage_file" and str(arguments.get("operation", "")).lower() in {"copy", "move", "delete"})
    )
    if (
        expects_existing
        and not folder_policy._protected(target)
        and not any(part.lower() in EXCLUDED_DIRECTORIES for part in target.parts)
        and target.name.lower() not in EXCLUDED_FILENAMES
        and not target.exists()
        and (
            folder_policy.authorize(target, operation) is not None
            or folder_policy.authorize(target, "read") is not None
        )
    ):
        similar = _similar_entries(target.parent, target.name) if target.parent.is_dir() else []
        hint = f" — ملفات مشابهة موجودة في المجلد: {', '.join(similar)}" if similar else ""
        log_background_event(
            "tools_files",
            "file_not_found_in_granted_folder",
            ok=False,
            detail=f"Missing {target.name} in granted {target.parent.name} ({tool})",
            data={"path": str(target), "tool": tool, "similar_files": similar},
        )
        return {
            "ok": False,
            "file_not_found": True,
            "path": str(target),
            "similar_files": similar,
            "error": f"الملف أو المجلد غير موجود في المسار الممنوح: {target}{hint}",
        }
    folder_policy.record_rejection(target, operation)
    if folder_policy._protected(target):
        return {"ok": False, "error": f"المسار {target} محمي دائماً ولا يمكن منحه."}
    request = folder_policy.create_access_request(target, operation, tool, {**arguments, "_folder_requested_field": field})
    message = folder_policy.denial_message(target)
    if request is None:
        return {"ok": False, "error": message}
    return {"ok": False, "awaiting_approval": True, "request_id": request["request_id"], "error": "بانتظار قرار المستخدم."}


def execute_folder_access_request(request: dict[str, Any]) -> dict[str, Any]:
    """Execute one stored file operation inside a thread-local one-time grant."""
    tool = request.get("tool")
    if tool == "manage_file_batch":
        operations = request.get("operations")
        access = request.get("access")
        expected_hash = folder_policy.batch_manifest_hash(operations, access)
        if expected_hash != request.get("manifest_hash"):
            return {"ok": False, "error": "The approved file batch no longer matches its saved manifest."}
        prepared = _prepare_file_batch(operations, check_authorization=False)
        if not prepared.get("ok") or prepared["operations"] != operations:
            return {"ok": False, "error": prepared.get("error") or "The approved file batch changed before execution."}
        scopes = [(item["path"], item["level"]) for item in access]
        with folder_policy.temporary_access_many(scopes):
            return _execute_file_batch(operations)

    arguments = dict(request.get("arguments") or {})
    field = arguments.pop("_folder_requested_field", "path")
    arguments[field] = str(request["path"])
    with folder_policy.temporary_access(request["path"], str(request["level"])):
        if tool == "read_text_file":
            return read_text_file(str(arguments.get("path", request["path"])))
        if tool == "list_files":
            return list_files(str(arguments.get("path", request["path"])), str(arguments.get("pattern", "*")))
        if tool == "search_files":
            return search_files(str(arguments.get("query", "")), str(arguments.get("path", request["path"])))
        if tool == "manage_file":
            return manage_file(str(arguments.get("operation", "")), str(arguments.get("path", request["path"])), str(arguments.get("destination", "")), str(arguments.get("content", "")))
        if tool == "open_file":
            return open_file(str(arguments.get("path", request["path"])))
        if tool == "prepare_attachment":
            return prepare_attachment(str(arguments.get("path", request["path"])))
        if tool == "create_pdf_document":
            return create_pdf_document(
                str(arguments.get("output_path") or arguments.get("path") or request["path"]),
                title=str(arguments.get("title", "")),
                content=str(arguments.get("content", "")),
            )
    return {"ok": False, "error": "Unsupported pending file access operation."}


_BINARY_OR_CONTAINER_EXTS: frozenset[str] = frozenset({
    ".pdf", ".docx", ".xlsx", ".pptx",
    ".zip", ".rar", ".7z",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico",
    ".mp3", ".wav", ".mp4", ".mkv", ".avi",
    ".exe", ".dll", ".msi", ".db", ".sqlite", ".bin",
})

_GENERATOR_TOOL_BY_EXT: dict[str, str] = {
    ".pdf": "create_pdf_document",
}


def _guard_text_write_extension(path_val: str | Path) -> dict[str, Any] | None:
    """Block plain-text write/append/prepend into binary/container file formats (prevents corrupt files)."""
    ext = Path(str(path_val or "").strip().strip('"')).suffix.lower()
    if ext not in _BINARY_OR_CONTAINER_EXTS:
        return None
    suggested = _GENERATOR_TOOL_BY_EXT.get(ext, "")
    if suggested:
        return {
            "ok": False,
            "invalid_format_write": True,
            "suggested_tool": suggested,
            "error": (
                f"لا يمكن كتابة نص خام داخل ملف بامتداد '{ext}' لأن ذلك ينتج ملفاً تالفاً غير قابل للفتح. "
                f"استخدم الأداة المخصّصة `{suggested}` بدلاً من ذلك."
            ),
        }
    return {
        "ok": False,
        "invalid_format_write": True,
        "capability_missing": True,
        "error": (
            f"لا يمكن كتابة نص خام داخل ملف ثنائي بامتداد '{ext}'، ولا توجد حالياً أداة مخصّصة لتوليد ملفات '{ext}'. "
            "أخبر المستخدم بذلك بوضوح واقترح صيغة نصية/Markdown أو PDF بدلاً من إنشاء ملف تالف."
        ),
    }


_BATCH_PERMISSION = {"read": "read", "write": "read_write", "full": "full"}


def _resolve_batch_target(value: Any) -> tuple[Path | None, str]:
    raw = str(value or "").strip()
    if not raw or "\0" in raw:
        return None, "A file batch path is empty or contains a null character."
    try:
        candidate = Path(os.path.expandvars(raw)).expanduser()
        if os.name == "nt":
            if candidate.drive and not candidate.is_absolute():
                return None, f"Drive-relative paths are not valid in a file batch: {raw}"
            reserved = {"CON", "PRN", "AUX", "NUL"}
            for part in candidate.parts:
                if part == candidate.anchor:
                    continue
                if any(char in part for char in '<>:"|?*') or part.endswith((" ", ".")):
                    return None, f"Invalid Windows path component in file batch: {part}"
                stem = part.split(".", 1)[0].upper()
                if stem in reserved or re.fullmatch(r"(?:COM|LPT)[1-9]", stem):
                    return None, f"Reserved Windows device name in file batch: {part}"
        return _ungranted_target(raw), ""
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f"Invalid file batch path {raw}: {exc}"


def _prepare_file_batch(operations: Any, *, check_authorization: bool = True) -> dict[str, Any]:
    if not isinstance(operations, list) or not operations or len(operations) > 50:
        return {"ok": False, "error": "A file batch must contain between 1 and 50 operations."}

    normalized: list[dict[str, Any]] = []
    scopes: list[dict[str, str]] = []
    scheduled_destinations: set[str] = set()
    created_directories: dict[str, int] = {}
    future_directories: dict[str, int] = {}
    for index, raw in enumerate(operations):
        if isinstance(raw, dict) and str(raw.get("operation", "")).strip().lower() == "create_folder":
            raw_path = str(raw.get("path") or "").strip()
            if raw_path:
                path, error = _resolve_batch_target(raw_path)
                if not error and path is not None:
                    future_directories[str(path)] = index

    def reject_if_protected(path: Path) -> str | None:
        if folder_policy._protected(path):
            return f"Protected path in file batch: {path}"
        if path.name.casefold() in EXCLUDED_FILENAMES or any(part.casefold() in EXCLUDED_DIRECTORIES for part in path.parts):
            return f"Excluded path in file batch: {path}"
        return None

    def add_scope(path: Path, permission: str) -> None:
        level = _BATCH_PERMISSION[permission]
        scopes.append({"path": str(path), "level": level})

    for index, raw in enumerate(operations):
        if not isinstance(raw, dict):
            return {"ok": False, "error": f"File batch operation {index + 1} must be an object."}
        operation = str(raw.get("operation") or "").strip().lower()
        if operation not in {"create_folder", "write_text", "prepend_text", "append_text", "copy", "move", "delete"}:
            return {"ok": False, "error": f"Unsupported file batch operation at item {index + 1}: {operation or '(empty)'}"}
        raw_path = str(raw.get("path") or "").strip()
        if not raw_path:
            return {"ok": False, "error": f"File batch operation {index + 1} requires a path."}
        path, path_error = _resolve_batch_target(raw_path)
        if path_error or path is None:
            return {"ok": False, "error": path_error or f"Invalid path at item {index + 1}."}
        protected_error = reject_if_protected(path)
        if protected_error:
            return {"ok": False, "error": protected_error}

        item: dict[str, Any] = {"operation": operation, "path": str(path)}
        if operation == "create_folder":
            if path.exists() and not path.is_dir():
                return {"ok": False, "error": f"Cannot create a folder over an existing file: {path}"}
            created_directories[str(path)] = index
            add_scope(path, "write")
        elif operation in {"write_text", "prepend_text", "append_text"}:
            ext_err = _guard_text_write_extension(path)
            if ext_err is not None:
                return ext_err
            content = raw.get("content", "")
            if not isinstance(content, str) or len(content) > 1_000_000:
                return {"ok": False, "error": f"Invalid or oversized text content for {path}."}
            if path.exists() and not path.is_file():
                return {"ok": False, "error": f"Cannot write text to a non-file path: {path}"}
            item["content"] = content
            if raw.get("replace_all"):
                item["replace_all"] = True
            add_scope(path, "write")
        elif operation in {"copy", "move"}:
            if not path.is_file():
                return {"ok": False, "error": f"Source file does not exist or is not a file: {path}"}
            raw_destination = str(raw.get("destination") or "").strip()
            if not raw_destination:
                return {"ok": False, "error": f"{operation} requires a destination at item {index + 1}."}
            destination, destination_error = _resolve_batch_target(raw_destination)
            if destination_error or destination is None:
                return {"ok": False, "error": destination_error or f"Invalid destination at item {index + 1}."}
            protected_error = reject_if_protected(destination)
            if protected_error:
                return {"ok": False, "error": protected_error}
            destination_key = str(destination)
            pending_folder_index = future_directories.get(destination_key)
            if pending_folder_index is not None and pending_folder_index > index:
                return {"ok": False, "error": f"Create destination folder before moving or copying files into it: {destination}"}
            is_planned_folder = destination_key in created_directories
            future_parent = next(
                (
                    (Path(folder), folder_index)
                    for folder, folder_index in future_directories.items()
                    if Path(folder) in destination.parents and folder_index > index
                ),
                None,
            )
            if future_parent:
                return {"ok": False, "error": f"Create destination folder before moving or copying files into it: {future_parent[0]}"}
            if destination.is_dir() or is_planned_folder:
                destination = destination / path.name
            elif destination.exists() and not destination.is_file():
                return {"ok": False, "error": f"Destination is not a file or folder: {destination}"}
            elif not destination.exists():
                parent_ready = destination.parent.is_dir() or str(destination.parent) in created_directories
                if not parent_ready:
                    return {"ok": False, "error": f"Destination parent does not exist and is not created earlier in this batch: {destination.parent}"}
            protected_error = reject_if_protected(destination)
            if protected_error:
                return {"ok": False, "error": protected_error}
            if destination == path:
                return {"ok": False, "error": f"Cannot {operation} a file onto itself: {path}"}
            destination_key = str(destination).casefold() if os.name == "nt" else str(destination)
            if destination_key in scheduled_destinations:
                return {"ok": False, "error": f"Multiple file operations target the same destination: {destination}"}
            scheduled_destinations.add(destination_key)
            item["destination"] = str(destination)
            add_scope(path, "full" if operation == "move" else "read")
            add_scope(destination, "write")
        else:
            if not path.exists():
                return {"ok": False, "error": f"File or folder to delete does not exist: {path}"}
            add_scope(path, "full")

        normalized.append(item)

    if check_authorization:
        authorization_operation = {"read": "read", "read_write": "write", "full": "full"}
        missing = [
            item for item in scopes
            if folder_policy.authorize(item["path"], authorization_operation[item["level"]]) is None
        ]
    else:
        missing = []
    return {"ok": True, "operations": normalized, "access": scopes, "missing": missing}


def _execute_file_batch(operations: list[dict[str, Any]]) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    successful = 0
    changed = 0
    for index, item in enumerate(operations):
        with folder_policy.batch_file_access_context():
            if item.get("replace_all"):
                result = manage_file(
                    item["operation"],
                    item["path"],
                    item.get("destination", ""),
                    item.get("content", ""),
                    replace_all=True,
                )
            else:
                result = manage_file(
                    item["operation"],
                    item["path"],
                    item.get("destination", ""),
                    item.get("content", ""),
                )
        stop_batch = bool(result.get("awaiting_approval") or result.get("batch_authorization_failed"))
        if stop_batch:
            result = {
                "ok": False,
                "error": f"Unexpected nested file permission request; the batch stopped: {result.get('error', '')}",
            }
        ok = bool(result.get("ok"))
        successful += int(ok)
        if ok and (item["operation"] != "create_folder" or result.get("created")):
            changed += 1
        results.append({
            "index": index + 1,
            "operation": item["operation"],
            "path": item["path"],
            "destination": item.get("destination", ""),
            "ok": ok,
            "message": str(result.get("message") or "")[:300],
            "error": str(result.get("error") or "")[:300],
        })
        if stop_batch:
            for skipped_index, skipped in enumerate(operations[index + 1:], start=index + 2):
                results.append({
                    "index": skipped_index,
                    "operation": skipped["operation"],
                    "path": skipped["path"],
                    "destination": skipped.get("destination", ""),
                    "ok": False,
                    "message": "",
                    "error": "Not run because the batch stopped after an unexpected permission request.",
                })
            break

    total = len(operations)
    is_move_batch = all(item["operation"] == "move" for item in operations)
    completion = f"نُقل {successful} من {total}" if is_move_batch else f"اكتملت {successful} من {total} عملية"
    if successful == total and changed == 0:
        return {"ok": False, "outcome": "no_effect", "items": results, "message": "لم يحدث أي تغيير في الملفات."}
    if successful == total:
        return {"ok": True, "items": results, "message": f"{completion}."}

    failed_items = [item for item in results if not item["ok"]]
    causes = list(dict.fromkeys(item["error"] or "سبب غير محدد" for item in failed_items))
    cause_summary = causes[0] if len(causes) == 1 else "أسباب متعددة"
    failed_list = "؛ ".join(
        f'{item["index"]}. {item["path"]}'
        + (f' -> {item["destination"]}' if item["destination"] else "")
        + f': {item["error"] or "سبب غير محدد"}'
        for item in failed_items
    )
    message = (
        f"{completion}، وفشل {len(failed_items)} بسبب {cause_summary}. "
        f"العناصر الفاشلة: {failed_list}"
    )
    if successful:
        return {"ok": False, "partial": True, "outcome": "partial", "items": results, "message": message}
    return {"ok": False, "outcome": "failed", "items": results, "message": message}


def manage_file_batch(operations: list[dict[str, Any]]) -> dict[str, Any]:
    """Preflight and execute a reviewed batch of file operations."""
    prepared = _prepare_file_batch(operations)
    if not prepared.get("ok"):
        out: dict[str, Any] = {"ok": False, "error": prepared["error"], "batch_rejected": True}
        for key in ("invalid_format_write", "capability_missing", "suggested_tool"):
            if key in prepared:
                out[key] = prepared[key]
        return out
    manifest = prepared["operations"]
    missing = prepared["missing"]
    if missing:
        request = folder_policy.create_batch_access_request(manifest, prepared["access"])
        if request is None:
            return {"ok": False, "error": "The file batch could not be prepared for approval.", "batch_rejected": True}
        return {
            "ok": False,
            "awaiting_approval": True,
            "request_id": request["request_id"],
            "manifest_hash": request["manifest_hash"],
            "operations": request["operations"],
            "error": "بانتظار قرار المستخدم بشأن دفعة الملفات كاملة.",
        }
    return _execute_file_batch(manifest)


def _resolve_approved_path(value: str | None, *, must_be_file: bool = False, permission: str = "read") -> Path | None:
    import context_store

    requested = (value or ".").strip()
    learned_folder = context_store.resolve_learned_alias("folder", requested)
    if learned_folder:
        requested = learned_folder
    candidate = Path(os.path.expandvars(requested)).expanduser()
    known = {"desktop", "downloads", "documents", "pictures", "videos", "music"}
    if not candidate.is_absolute() and candidate.parts and candidate.parts[0].casefold() in known:
        folder = folder_policy._known_folder_path(candidate.parts[0].casefold()) or (get_desktop_path() if candidate.parts[0].casefold() == "desktop" else Path.home() / candidate.parts[0].title())
        candidate = folder / Path(*candidate.parts[1:])
    elif not candidate.is_absolute() and candidate.parts and candidate.parts[0].casefold() == "outputs":
        candidate = folder_policy._base() / "outputs" / Path(*candidate.parts[1:])
    elif candidate.is_absolute():
        candidate = _redirect_shadowed_desktop(candidate)
    candidates = [candidate] if candidate.is_absolute() else [root / candidate for root in _approved_roots()]
    if not candidate.is_absolute() and not candidates:
        candidates = [DEFAULT_FILE_ROOT / candidate]
    outputs_root = (folder_policy._base() / "outputs").resolve()
    for item in candidates:
        resolved = item.resolve()
        if resolved.is_relative_to(outputs_root) and not resolved.is_relative_to(WORK_DIR):
            if not any(part.lower() in EXCLUDED_DIRECTORIES for part in resolved.relative_to(outputs_root).parts) and resolved.name.lower() not in EXCLUDED_FILENAMES:
                if not must_be_file or resolved.is_file():
                    return resolved
        study_override = str(os.environ.get("JARVIS_STUDY_INBOX_DIR", "")).strip()
        study_root = (
            Path(study_override).expanduser().resolve()
            if study_override
            else (Path.home() / "Documents" / "Jarvis_Study_Inbox").resolve()
        )
        if permission == "read" and not resolved.is_relative_to(WORK_DIR):
            try:
                rel = resolved.relative_to(study_root)
                if any(part.lower() in EXCLUDED_DIRECTORIES for part in rel.parts):
                    continue
                if resolved.name.lower() in EXCLUDED_FILENAMES:
                    continue
                if not must_be_file or resolved.is_file():
                    return resolved
            except ValueError:
                pass
        if any(part.lower() in EXCLUDED_DIRECTORIES for part in resolved.parts) or resolved.name.lower() in EXCLUDED_FILENAMES:
            continue
        authorized = folder_policy.authorize(resolved, permission)
        if authorized is not None and (not must_be_file or authorized.is_file()):
            return authorized
    return None


def _resolve_mutation_target(value: str, *, default_to_desktop: bool = True, permission: str = "write") -> Path | None:
    """Resolve an existing path or a safe not-yet-created target under user folders."""
    requested = str(value or "").strip().strip('"')
    if not requested:
        return None
    candidate = Path(os.path.expandvars(requested)).expanduser()
    if candidate.is_absolute():
        candidate = _redirect_shadowed_known_folder(candidate)
    if candidate.exists():
        return _resolve_approved_path(str(candidate), permission=permission)

    if not candidate.is_absolute():
        parts = candidate.parts
        known = {"desktop", "downloads", "documents", "pictures", "videos", "music"}
        if parts and parts[0].casefold() in known:
            folder = folder_policy._known_folder_path(parts[0].casefold()) or (get_desktop_path() if parts[0].casefold() == "desktop" else Path.home() / parts[0].title())
            candidate = folder / Path(*parts[1:])
        elif default_to_desktop:
            candidate = get_desktop_path() / candidate
        else:
            candidate = PROJECT_ROOT / candidate
    candidate = candidate.resolve()
    # If alias expansion (e.g. "Documents" -> OneDrive\Documents) resolved to an existing granted directory/file,
    # authorize it directly instead of climbing to its ungranted parent (e.g. OneDrive).
    if candidate.exists():
        return _resolve_approved_path(str(candidate), permission=permission)
    # Keep all missing path components.  The old code walked upward to the
    # nearest existing parent, then appended only candidate.name, silently
    # changing e.g. Desktop/a/b/file.txt into Desktop/file.txt.
    ancestor = candidate.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    approved_ancestor = _resolve_approved_path(str(ancestor), permission=permission)
    if approved_ancestor is None or not approved_ancestor.is_dir():
        return None
    try:
        missing_suffix = candidate.relative_to(ancestor)
    except ValueError:
        return None
    resolved = (approved_ancestor / missing_suffix).resolve()
    try:
        resolved.relative_to(approved_ancestor.resolve())
    except ValueError:
        return None
    if resolved.name.lower() in EXCLUDED_FILENAMES or any(part.lower() in EXCLUDED_DIRECTORIES for part in resolved.parts):
        return None
    return folder_policy.authorize(resolved, permission)


def _safe_text_file(path: Path) -> bool:
    if path.name.lower() in EXCLUDED_FILENAMES or any(part.lower() in EXCLUDED_DIRECTORIES for part in path.parts):
        return False
    try:
        return path.is_file() and path.stat().st_size <= MAX_FILE_BYTES and b"\0" not in path.read_bytes()[:4096]
    except OSError:
        return False


def _iter_safe_files(directory: Path):
    for root, directories, files in os.walk(directory):
        directories[:] = [
            item for item in directories
            if item.lower() not in EXCLUDED_DIRECTORIES
            and folder_policy.authorize(Path(root) / item, "read") is not None
        ]
        for filename in files:
            path = Path(root) / filename
            if _safe_text_file(path) and folder_policy.authorize(path, "read") is not None:
                yield path


def _backup_path(path: Path) -> Path | None:
    if not path.exists():
        return None
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "JARVIS"
    backup_dir = base / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')}-{uuid.uuid4().hex[:8]}-{path.name}"
    if path.is_dir():
        shutil.copytree(path, backup)
    else:
        shutil.copy2(path, backup)
    if not backup.exists():
        raise OSError("Backup verification failed.")
    return backup


def _move_to_jarvis_trash(path: Path) -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "JARVIS" / "trash"
    base.mkdir(parents=True, exist_ok=True)
    target = base / f"{dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')}-{uuid.uuid4().hex[:8]}-{path.name}"
    shutil.move(str(path), str(target))
    if not target.exists() or path.exists():
        raise OSError("Move to JARVIS trash could not be verified.")
    return target


# ------------------------------------------------------------
# Long-Term Persistent Memory Integration (context_store)
# ------------------------------------------------------------

def remember_fact(
    key: str,
    value: Any,
    kind: str = "fact",
    importance: int = 60,
    confirm_overwrite: bool = False,
    lock: bool | None = None,
) -> dict[str, Any]:
    """Store a permanent fact, preference, rule, or piece of knowledge in JARVIS's SQLite brain (locked-fact guarded)."""
    try:
        import context_store

        return context_store.remember_guarded(
            key,
            value,
            kind=kind,
            importance=importance,
            source="voice_tool",
            confirm_overwrite=bool(confirm_overwrite),
            lock=lock,
        )
    except Exception as exc:
        return {"ok": False, "error": f"Failed to record memory: {exc}"}


def recall_memory(query: str) -> dict[str, Any]:
    """Search and recall permanent facts, memories, and entity relations from JARVIS's memory banks."""
    try:
        import context_store
        from modules.core.memory_retrieval import retrieve_relations

        results = context_store.search_memories(query)
        relations = retrieve_relations(query, limit=5)
        if results or relations:
            lines = [f"• [{r['kind']}] {r['key']}: {r['value']}" for r in results]
            for rel in relations:
                lines.append(f"• [relation] ({rel['subject']}) —[{rel['predicate']}]→ ({rel['object']})")
            return {
                "ok": True,
                "count": len(results) + len(relations),
                "memories": results,
                "relations": relations,
                "message": "I recall the following from memory:\n" + "\n".join(lines),
            }
        return {"ok": True, "count": 0, "memories": [], "relations": [], "message": f"I found no recorded memories matching '{query}', sir."}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to recall memory: {exc}"}


def get_stored_memories(kind: str = "") -> dict[str, Any]:
    """List recent long-term memories."""
    try:
        import context_store
        memories = context_store.list_memories(kind=kind if kind else None)
        return {"ok": True, "count": len(memories), "memories": memories}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to list memories: {exc}"}


def remove_memory(key: str, kind: str = "fact", confirm_delete: bool = False) -> dict[str, Any]:
    """Delete a memory (locked core memories require confirm_delete=True)."""
    try:
        import context_store

        ok = context_store.delete_memory(key, kind=kind, confirm_delete=bool(confirm_delete))
        if not ok:
            existing = [m for m in context_store.list_memories(kind=kind, limit=100) if m.get("key") == key]
            if existing and existing[0].get("locked"):
                return {
                    "ok": False,
                    "locked": True,
                    "error": f"Memory '{key}' is locked. Ask the user to confirm deletion explicitly, then pass confirm_delete=true.",
                }
        return {"ok": ok, "message": f"Removed '{key}' from memory." if ok else f"Key '{key}' not found."}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to delete memory: {exc}"}


# ------------------------------------------------------------
# File Operations
# ------------------------------------------------------------

def _similar_entries(directory: Path, wanted_name: str, *, limit: int = 5) -> list[str]:
    """Return the closest visible filenames inside an already-authorized directory."""
    if not directory.is_dir():
        return []
    try:
        entries = [
            p.name for p in directory.iterdir()
            if p.name.casefold() not in EXCLUDED_FILENAMES and p.name.casefold() not in EXCLUDED_DIRECTORIES
        ]
    except OSError:
        return []
    if not entries:
        return []
    norm = lambda s: re.sub(r"[\W_]+", " ", s.casefold()).strip()  # noqa: E731
    wanted_norm = norm(wanted_name)
    wanted_tokens = [t for t in wanted_norm.split() if len(t) >= 2]
    scored: list[tuple[float, str]] = []
    for name in entries:
        n = norm(name)
        ratio = difflib.SequenceMatcher(None, wanted_norm, n).ratio()
        token_hits = sum(1 for tok in wanted_tokens if tok in n)
        score = ratio + token_hits * 0.35
        if score >= 0.45:
            scored.append((score, name))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [name for _score, name in scored[:limit]]


def _missing_inside_authorized_parent(raw_path: str | None, *, expect_dir: bool = False) -> dict[str, Any] | None:
    """Distinguish 'folder IS granted but file/subfolder does not exist' from 'folder NOT granted'."""
    target = _ungranted_target(raw_path)
    if folder_policy._protected(target):
        return None
    if any(part.lower() in EXCLUDED_DIRECTORIES for part in target.parts) or target.name.lower() in EXCLUDED_FILENAMES:
        return None
    ancestor = target if target.exists() else target.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if not ancestor.exists() or folder_policy.authorize(ancestor, "read") is None:
        return None
    if not target.exists():
        similar = _similar_entries(target.parent, target.name) if target.parent.is_dir() else []
        hint = f" — ملفات مشابهة موجودة في المجلد: {', '.join(similar)}" if similar else ""
        log_background_event(
            "tools_files",
            "file_not_found_in_granted_folder",
            ok=False,
            detail=f"Missing {target.name} in granted {ancestor.name}",
            data={"path": str(target), "similar_files": similar},
        )
        return {
            "ok": False,
            "file_not_found": True,
            "path": str(target),
            "similar_files": similar,
            "error": f"الملف أو المجلد غير موجود في المسار الممنوح: {target}{hint}",
        }
    if expect_dir and not target.is_dir():
        return {
            "ok": False,
            "file_not_found": True,
            "path": str(target),
            "error": f"المسار ليس مجلداً: {target}",
        }
    return None


def list_files(path: str = ".", pattern: str = "*") -> dict[str, Any]:
    directory = _resolve_approved_path(path)
    if directory is None or not directory.is_dir():
        missing = _missing_inside_authorized_parent(path, expect_dir=True)
        if missing is not None:
            return missing
        return _ungranted_result(_ungranted_target(path), "read", "list_files", {"path": path, "pattern": pattern})

    selected = []
    started = time.monotonic()
    timed_out = False

    for root, directories, filenames in os.walk(directory, topdown=True, onerror=lambda _error: None):
        directories[:] = [
            name for name in directories
            if name.lower() not in EXCLUDED_DIRECTORIES and not name.startswith(".")
            and folder_policy.authorize(Path(root) / name, "read") is not None
        ]
        for filename in filenames:
            if filename.lower() in EXCLUDED_FILENAMES or not fnmatch.fnmatch(filename.lower(), pattern.lower()):
                continue
            item = Path(root) / filename
            try:
                if item.is_file() and folder_policy.authorize(item, "read") is not None:
                    selected.append({"path": str(item), "size_bytes": item.stat().st_size})
            except OSError:
                continue

            if len(selected) >= MAX_RESULTS:
                break
            if time.monotonic() - started >= 8.0:
                timed_out = True
                break

        if len(selected) >= MAX_RESULTS or timed_out:
            break
        if time.monotonic() - started >= 8.0:
            timed_out = True
            break

    return {
        "ok": True,
        "root": str(directory),
        "files": selected,
        "truncated": len(selected) >= MAX_RESULTS or timed_out,
        "scan_limited": timed_out,
    }


def search_files(query: str, path: str = ".") -> dict[str, Any]:
    directory = _resolve_approved_path(path)
    if directory is None or not directory.is_dir():
        missing = _missing_inside_authorized_parent(path, expect_dir=True)
        if missing is not None:
            return missing
        return _ungranted_result(_ungranted_target(path), "read", "search_files", {"query": query, "path": path})

    try:
        pattern = re.compile(query, re.IGNORECASE)
    except re.error:
        pattern = re.compile(re.escape(query), re.IGNORECASE)

    matches = []
    for file_path in _iter_safe_files(directory):
        try:
            with file_path.open("r", encoding="utf-8", errors="replace") as handle:
                for number, line in enumerate(handle, 1):
                    if pattern.search(line):
                        matches.append({"path": str(file_path), "line": number, "excerpt": line.strip()[:300]})
                        if len(matches) >= MAX_RESULTS:
                            return {"ok": True, "matches": matches, "truncated": True}
        except OSError:
            continue

    return {"ok": True, "matches": matches, "truncated": False}


def read_text_file(path: str) -> dict[str, Any]:
    file_path = _resolve_approved_path(path, must_be_file=True)
    if file_path is None:
        missing = _missing_inside_authorized_parent(path, expect_dir=False)
        if missing is not None:
            return missing
        return _ungranted_result(_ungranted_target(path), "read", "read_text_file", {"path": path})
    if file_path.suffix.casefold() == ".pdf":
        return {
            "ok": False,
            "error": "This file is a PDF document. Call read_pdf_document(path=...) with mode='overview', 'search', or 'pages' instead of read_text_file.",
        }
    if not _safe_text_file(file_path):
        return {"ok": False, "error": "File is unavailable, too large, binary, secret, or permanently protected."}
    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
        return {"ok": True, "path": str(file_path), "content": content[:20_000], "truncated": len(content) > 20_000}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def _accent_fold(text: str) -> str:
    return _accent_fold_with_offsets(text)[0]


def _accent_fold_with_offsets(text: str) -> tuple[str, list[int]]:
    folded = []
    offsets = []
    for index, character in enumerate(text):
        for decomposed in unicodedata.normalize("NFKD", character):
            if unicodedata.combining(decomposed):
                continue
            for normalized in decomposed.casefold():
                folded.append(normalized)
                offsets.append(index)
    return "".join(folded), offsets


def _pdf_text_snippet(text: str, query: str, context: int = 130) -> str:
    folded_text, offsets = _accent_fold_with_offsets(text)
    folded_query = _accent_fold(query)
    folded_index = folded_text.find(folded_query) if folded_query else -1
    if folded_index < 0:
        return text[:260]
    index = offsets[folded_index]
    query_end = offsets[min(folded_index + len(folded_query) - 1, len(offsets) - 1)] + 1
    start = max(0, index - context)
    end = min(len(text), query_end + context)
    snippet = text[start:end]
    return ("…" if start else "") + snippet + ("…" if end < len(text) else "")


def _pdf_page_text(reader: Any, page_number: int) -> str:
    return reader.pages[page_number - 1].extract_text() or ""


def _save_pdf_resume_checkpoint(file_path: Path, clean_mode: str, selected_pages: list[int] | None = None) -> None:
    try:
        from modules.core.companion_notebook import save_checkpoint

        detail = f"pages {selected_pages}" if clean_mode == "pages" else "overview"
        result = save_checkpoint(
            "study_pdf",
            title=file_path.name,
            path=str(file_path),
            detail=detail,
        )
        if not result.get("ok"):
            print("[pdf-reader] Could not save study checkpoint.")
    except Exception as exc:
        print(f"[pdf-reader] Checkpoint save failed: {type(exc).__name__}.")


def _pdf_outline(reader: Any, limit: int = 40) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []

    def visit(items: Any) -> None:
        if len(entries) >= limit:
            return
        if isinstance(items, list):
            for item in items:
                visit(item)
                if len(entries) >= limit:
                    break
            return
        title = str(getattr(items, "title", "") or "").strip()
        if not title:
            return
        entry: dict[str, Any] = {"title": title}
        try:
            page_number = reader.get_destination_page_number(items)
            if page_number is not None and page_number >= 0:
                entry["page"] = page_number + 1
        except Exception:
            pass
        entries.append(entry)

    try:
        visit(reader.outline)
    except Exception:
        return []
    return entries


def _parse_pdf_pages(value: str, page_count: int) -> tuple[list[int], bool, str | None]:
    requested = value.strip() or ("1-2" if page_count > 1 else "1")
    selected: list[int] = []
    truncated = False
    for token in re.split(r"[,;\s]+", requested):
        if not token:
            continue
        match = re.fullmatch(r"(\d+)\s*-\s*(\d+)", token)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            if start < 1 or end < start or end > page_count:
                return [], False, f"Invalid page range '{token}'; pages must be within 1..{page_count}."
            if not truncated:
                for page_number in range(start, end + 1):
                    if page_number not in selected:
                        selected.append(page_number)
                        if len(selected) > 5:
                            truncated = True
                            break
        elif token.isdigit():
            page_number = int(token)
            if page_number < 1 or page_number > page_count:
                return [], False, f"Invalid page number '{token}'; pages must be within 1..{page_count}."
            if not truncated and page_number not in selected:
                selected.append(page_number)
                if len(selected) > 5:
                    truncated = True
        else:
            return [], False, f"Invalid page selector '{token}'. Use page numbers and ranges such as '1-3,5'."
    if not selected:
        return [], False, "Select at least one PDF page."
    return selected[:5], truncated, None


def _single_pdf_page_bytes(reader: Any, page_number: int) -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_page(reader.pages[page_number - 1])
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _gemini_pdf_ocr(reader: Any, page_number: int, api_keys: list[str], quota_manager: Any) -> tuple[str | None, str | None]:
    if not api_keys:
        return None, "Gemini keys are unavailable for scanned PDF OCR."

    from google import genai
    from google.genai import types
    from config import MODEL_ROLE_FAST_TOOLS, MODEL_ROLE_VISION

    page_bytes = _single_pdf_page_bytes(reader, page_number)
    prompt = (
        f"Transcribe all visible text on this PDF page (original document page {page_number}). "
        "Preserve mathematical equations in clean LaTeX using $...$ or $$...$$. "
        "Describe diagrams concisely in the document's language. Do not invent missing or unclear content."
    )
    part = types.Part.from_bytes(data=page_bytes, mime_type="application/pdf")
    last_error = ""
    models = list(dict.fromkeys((MODEL_ROLE_VISION, MODEL_ROLE_FAST_TOOLS)))
    for key_index, api_key in enumerate(api_keys):
        for model in models:
            if not quota_manager.is_available("Gemini", model, key_index):
                continue
            try:
                client = genai.Client(api_key=api_key)
                response = client.models.generate_content(
                    model=model,
                    contents=[prompt, part],
                    config=types.GenerateContentConfig(max_output_tokens=4096),
                )
                quota_manager.record_success("Gemini", model, key_index)
                return str(response.text or ""), None
            except Exception as exc:
                response = getattr(exc, "response", None)
                status_code = getattr(response, "status_code", None)
                if status_code is None:
                    code = getattr(exc, "code", None)
                    status_code = code if isinstance(code, int) else None
                safe_error = str(exc).replace(api_key, "[REDACTED]")
                safe_error = re.sub(r"(?:AIza|AQ\.)[^\s\"']+", "[REDACTED]", safe_error)[:240]
                quota_manager.record_failure(
                    "Gemini",
                    model,
                    key_index,
                    safe_error,
                    status_code=status_code,
                )
                last_error = type(exc).__name__
    detail = f"Gemini vision OCR failed for all available keys ({last_error})." if last_error else (
        "Gemini keys are unavailable for scanned PDF OCR."
    )
    return None, detail


def read_pdf_document(
    path: str,
    mode: str = "overview",
    pages: str = "",
    query: str = "",
    force_vision: bool = False,
) -> dict[str, Any]:
    arguments = {
        "path": path,
        "mode": mode,
        "pages": pages,
        "query": query,
        "force_vision": bool(force_vision),
    }
    file_path = _resolve_approved_path(path, must_be_file=True)
    if file_path is None:
        return _ungranted_result(
            _ungranted_target(path),
            "read",
            "read_pdf_document",
            arguments,
        )
    if file_path.suffix.casefold() != ".pdf":
        return {"ok": False, "error": "Only PDF documents can be read with read_pdf_document."}
    if file_path.name.lower() in EXCLUDED_FILENAMES:
        return {"ok": False, "error": "File is permanently protected."}
    try:
        if file_path.stat().st_size > 50 * 1024 * 1024:
            return {"ok": False, "error": "PDF exceeds the 50 MB limit."}
    except OSError:
        return {"ok": False, "error": "PDF file is unavailable."}

    from pypdf import PdfReader

    try:
        reader = PdfReader(str(file_path))
    except Exception as exc:
        return {"ok": False, "error": f"Could not read PDF document ({type(exc).__name__})."}
    try:
        if reader.is_encrypted:
            try:
                decrypted = reader.decrypt("")
            except Exception:
                decrypted = 0
            if not decrypted:
                return {"ok": False, "error": "PDF is password-protected."}
        page_count = len(reader.pages)
        clean_mode = mode.strip().lower() or (
            "search" if query.strip() else "pages" if pages.strip() else "overview"
        )
        if clean_mode == "overview":
            sampled_pages = [
                _pdf_page_text(reader, page_number)
                for page_number in range(1, min(page_count, 3) + 1)
            ]
            sample = "\n\n".join(sampled_pages[:2])[:600]
            non_whitespace_lengths = [len("".join(text.split())) for text in sampled_pages]
            average_chars = sum(non_whitespace_lengths) / len(non_whitespace_lengths) if non_whitespace_lengths else 0
            metadata = reader.metadata
            document_metadata = {}
            for name in ("title", "author"):
                value = getattr(metadata, name, None) if metadata else None
                if value:
                    document_metadata[name] = str(value)
            _save_pdf_resume_checkpoint(file_path, "overview")
            return {
                "ok": True,
                "path": str(file_path),
                "page_count": page_count,
                "metadata": document_metadata,
                "outline": _pdf_outline(reader),
                "sample_preview": sample,
                "likely_scanned": average_chars < 40,
            }

        if clean_mode == "search":
            if not query.strip():
                return {"ok": False, "error": "Provide a query when mode='search'."}
            matches = []
            scanned_pages = 0
            for page_number in range(1, page_count + 1):
                text = _pdf_page_text(reader, page_number)
                if len("".join(text.split())) < 40:
                    scanned_pages += 1
                if query.casefold() in text.casefold() or _accent_fold(query) in _accent_fold(text):
                    matches.append({
                        "page": page_number,
                        "snippet": _pdf_text_snippet(text, query),
                    })
            result = {
                "ok": True,
                "page_count": page_count,
                "query": query,
                "match_count": len(matches),
                "matches": matches[:15],
            }
            if not matches and page_count and scanned_pages > page_count / 2:
                result["hint"] = "This PDF appears scanned (image-only); use mode='pages' with specific page numbers to read it with Gemini Vision."
            return result

        if clean_mode != "pages":
            return {"ok": False, "error": "Choose mode='overview', 'search', or 'pages'."}
        selected_pages, pages_truncated, page_error = _parse_pdf_pages(pages, page_count)
        if page_error:
            return {"ok": False, "error": page_error}
        local_texts = {
            page_number: _pdf_page_text(reader, page_number)
            for page_number in selected_pages
        }
        vision_pages = [
            page_number for page_number in selected_pages
            if force_vision or len("".join(local_texts[page_number].split())) < 40
        ]
        ocr_results: dict[int, str] = {}
        ocr_sources: dict[int, str] = {}
        ocr_errors = []
        if vision_pages:
            # Local-first offline Windows WinRT OCR (saves Gemini Free Tier quota when not force_vision)
            remaining_vision_pages = list(vision_pages)
            if not force_vision:
                try:
                    from modules.desktop.local_ocr import extract_text_local

                    local_res = extract_text_local(str(file_path), pages=vision_pages)
                    if local_res.get("ok"):
                        for item in local_res.get("pages") or []:
                            pnum = int(item.get("page") or 0)
                            ptxt = str(item.get("text") or "").strip()
                            if pnum in remaining_vision_pages and len("".join(ptxt.split())) >= 30:
                                ocr_results[pnum] = ptxt
                                ocr_sources[pnum] = "local_ocr"
                        remaining_vision_pages = [p for p in remaining_vision_pages if p not in ocr_results]
                except Exception:
                    pass

            if remaining_vision_pages:
                from config import get_api_keys
                from modules.core.routing_manager import get_quota_manager

                api_keys = get_api_keys()
                quota_manager = get_quota_manager()
                for page_number in remaining_vision_pages:
                    text, error = _gemini_pdf_ocr(reader, page_number, api_keys, quota_manager)
                    if error:
                        ocr_errors.append(f"Page {page_number}: {error}")
                    elif text is not None:
                        ocr_results[page_number] = text
                        ocr_sources[page_number] = "vision_ocr"

        output_pages = []
        remaining_chars = 24_000
        truncated_content = False
        for page_number in selected_pages:
            source = ocr_sources.get(page_number, "vision_ocr" if page_number in ocr_results else "text")
            content = ocr_results.get(page_number, local_texts[page_number])
            if len(content) > remaining_chars:
                content = content[:remaining_chars]
                truncated_content = True
            remaining_chars -= len(content)
            output_pages.append({
                "page": page_number,
                "source": source,
                "content": content,
            })
        local_text_available = any(text.strip() for text in local_texts.values())
        if vision_pages and not ocr_results and ocr_errors and not local_text_available:
            return {
                "ok": False,
                "error": ocr_errors[0].split(": ", 1)[-1],
                "path": str(file_path),
                "page_count": page_count,
                "selected_pages": selected_pages,
                "used_vision_ocr": True,
            }
        result = {
            "ok": True,
            "path": str(file_path),
            "page_count": page_count,
            "selected_pages": selected_pages,
            "used_vision_ocr": bool(vision_pages),
            "pages": output_pages,
        }
        notes = []
        if pages_truncated:
            notes.append("The request included more than 5 pages; only the first 5 unique pages were processed.")
        if ocr_errors:
            notes.extend(ocr_errors)
        if truncated_content:
            notes.append("Returned page text was capped at 24,000 characters.")
        if notes:
            result["note"] = " ".join(notes)
        if result["ok"]:
            _save_pdf_resume_checkpoint(file_path, "pages", selected_pages)
        return result
    finally:
        close = getattr(reader, "close", None)
        if callable(close):
            close()


def open_file(path: str) -> dict[str, Any]:
    file_path = _resolve_approved_path(path, must_be_file=True)
    if file_path is None:
        return _ungranted_result(_ungranted_target(path), "read", "open_file", {"path": path})
    if file_path.name.lower() in EXCLUDED_FILENAMES:
        return {"ok": False, "error": "File is permanently protected."}
    try:
        os.startfile(str(file_path))  # type: ignore[attr-defined]
        return {"ok": True, "message": f"Opened {file_path.name}.", "path": str(file_path)}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def prepare_attachment(path: str) -> dict[str, Any]:
    file_path = _resolve_approved_path(path, must_be_file=True)
    if file_path is None:
        return _ungranted_result(_ungranted_target(path), "read", "prepare_attachment", {"path": path})
    if file_path.name.lower() in EXCLUDED_FILENAMES:
        return {"ok": False, "error": "File is permanently protected."}
    try:
        return {
            "ok": True,
            "message": "Attachment is ready for app selection; no data has been uploaded or sent.",
            "path": str(file_path),
            "name": file_path.name,
            "size_bytes": file_path.stat().st_size,
        }
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def create_pdf_document(
    output_path: str,
    title: str = "",
    content: str = "",
) -> dict[str, Any]:
    """Create a real, verified A4 PDF document from Markdown/text/LaTeX math inside an authorized folder."""
    raw_out = str(output_path or "").strip().strip('"')
    clean_content = str(content or "").strip()
    if not clean_content:
        return {"ok": False, "error": "محتوى ملف الـ PDF فارغ — يرجى تمرير النص أو المعادلات لإنشاء الملف."}
    if len(clean_content) > 500_000:
        return {"ok": False, "error": "المحتوى أكبر من الحد المسموح به لإنشاء PDF (500 KB)."}

    if not raw_out:
        slug = re.sub(r'[<>:"/\\|?*]+', "_", str(title or "document").strip())[:60].strip("._ ") or "document"
        raw_out = f"Desktop/{slug}.pdf"
    elif not raw_out.lower().endswith(".pdf"):
        raw_out = raw_out + ".pdf"

    target = _resolve_mutation_target(raw_out, default_to_desktop=True, permission="write")
    if target is None:
        return _ungranted_result(
            _ungranted_target(raw_out),
            "write",
            "create_pdf_document",
            {"output_path": raw_out, "title": title, "content": clean_content},
            field="output_path",
        )

    from modules.desktop.local_ocr import create_pdf_from_content

    return create_pdf_from_content(target, title=title, content=clean_content)


def manage_file(
    operation: str,
    path: str,
    destination: str = "",
    content: str = "",
    replace_all: bool = False,
) -> dict[str, Any]:
    """Perform one confirmed personal-file mutation; path safety and overwrite protection are enforced here."""
    op = str(operation or "").strip().lower()
    if op not in {"create_folder", "write_text", "prepend_text", "append_text", "copy", "move", "delete"}:
        return {"ok": False, "error": f"Unsupported file operation: {op}"}

    if op in {"write_text", "prepend_text", "append_text"}:
        ext_err = _guard_text_write_extension(path)
        if ext_err is not None:
            return ext_err

    if op in {"create_folder", "write_text", "prepend_text", "append_text"}:
        source = _resolve_mutation_target(path, permission="write")
    else:
        source = _resolve_approved_path(path, must_be_file=op in {"copy", "move"}, permission="full" if op in {"move", "delete"} else "read")

    target: Path | None = None
    if op in {"copy", "move"}:
        target = _resolve_mutation_target(destination, permission="write")
        if source is not None and target is not None and target.is_dir():
            target = target / source.name
        if target is not None:
            target = folder_policy.authorize(target, "write")
        if source is None or target is None:
            if source is None:
                denied_path = _ungranted_target(path)
                requested_field = "path"
                requested_level = "full" if op == "move" else "read"
            else:
                denied_path = _ungranted_target(destination)
                requested_field = "destination"
                requested_level = "write"
            return _ungranted_result(denied_path, requested_level, "manage_file", {"operation": op, "path": path, "destination": destination, "content": content}, field=requested_field)

    if source is None:
        operation_level = "full" if op == "delete" else "write"
        args: dict[str, Any] = {"operation": op, "path": path, "destination": destination, "content": content}
        if replace_all:
            args["replace_all"] = True
        return _ungranted_result(_ungranted_target(path), operation_level, "manage_file", args)

    try:
        if op == "create_folder":
            existed = source.is_dir()
            source.mkdir(parents=True, exist_ok=True)
            if not source.is_dir():
                return {"ok": False, "error": f"Folder verification failed: {source}"}
            return {"ok": True, "operation": op, "path": str(source), "created": not existed, "message": f"Folder {'already existed' if existed else 'created'} at {source}"}
        elif op in {"write_text", "prepend_text", "append_text"}:
            if len(content) > 1_000_000:
                return {"ok": False, "error": "Text content is limited to 1 MB."}
            existing_text = source.read_text(encoding="utf-8", errors="replace") if source.is_file() else ""
            if op == "write_text":
                # Refuse destructive replacement of an existing non-empty file unless the caller
                # preserved the existing content or explicitly requested replace_all=True.
                if source.is_file() and existing_text.strip() and not bool(replace_all) and existing_text.strip() not in content:
                    line_count = len(existing_text.splitlines())
                    log_background_event(
                        "manage_file",
                        "destructive_overwrite_blocked",
                        ok=False,
                        detail=f"Blocked destructive write_text on {source.name}",
                        data={
                            "path": str(source),
                            "existing_lines": line_count,
                            "existing_chars": len(existing_text),
                            "new_chars": len(content),
                        },
                    )
                    return {
                        "ok": False,
                        "destructive_overwrite_blocked": True,
                        "path": str(source),
                        "existing_lines": line_count,
                        "existing_chars": len(existing_text),
                        "error": (
                            f"Refused destructive overwrite of existing non-empty file ({line_count} lines, {len(existing_text)} chars): {source}. "
                            "Read the file first with read_text_file, use prepend_text or append_text to add content without erasing, "
                            "or pass replace_all=true only if the user explicitly asked to replace the entire file."
                        ),
                    }
                final_content = content
            elif op == "prepend_text":
                if existing_text:
                    sep = "" if (not content or content.endswith("\n") or existing_text.startswith("\n")) else "\n"
                    final_content = content + sep + existing_text
                else:
                    final_content = content
            else:  # append_text
                if existing_text:
                    sep = "" if (not content or existing_text.endswith("\n") or content.startswith("\n")) else "\n"
                    final_content = existing_text + sep + content
                else:
                    final_content = content
            if len(final_content) > 1_000_000:
                return {"ok": False, "error": "Resulting text content exceeds the 1 MB limit."}
            backup = _backup_path(source)
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(final_content, encoding="utf-8")
            if not source.is_file() or source.read_text(encoding="utf-8") != final_content:
                return {"ok": False, "error": f"File verification failed after writing: {source}"}
            log_background_event(
                "manage_file",
                op,
                ok=True,
                detail=f"Verified {op} on {source.name}",
                data={
                    "path": str(source),
                    "backup": str(backup) if backup else None,
                    "replace_all": bool(replace_all),
                    "chars": len(final_content),
                },
            )
            return {"ok": True, "operation": op, "path": str(source), "backup": str(backup) if backup else None, "message": f"File written and verified at {source}"}
        elif op == "copy":
            backup = _backup_path(target)
            if source.is_dir():
                shutil.copytree(source, target, dirs_exist_ok=True)
            else:
                shutil.copy2(source, target)
            if not target.exists():
                return {"ok": False, "error": f"Copy verification failed; destination was not found: {target}"}
            return {"ok": True, "operation": op, "path": str(target), "source": str(source), "destination": str(target), "backup": str(backup) if backup else None, "message": f"Copied and verified at {target}"}
        elif op == "move":
            _backup_path(source)
            _backup_path(target)
            actual_target = Path(shutil.move(str(source), str(target)))
            if not actual_target.exists() or source.exists():
                return {"ok": False, "error": f"Move verification failed. Source exists: {source.exists()}; destination exists: {actual_target.exists()}"}
            return {"ok": True, "operation": op, "path": str(actual_target), "source": str(source), "destination": str(actual_target), "message": f"Moved and verified at {actual_target}"}
        elif op == "delete":
            backup = _backup_path(source)
            trashed = _move_to_jarvis_trash(source)
            if source.exists():
                return {"ok": False, "error": f"Delete verification failed; the path still exists: {source}"}
            return {"ok": True, "operation": op, "path": str(source), "backup": str(backup) if backup else None, "trash_path": str(trashed), "message": f"Moved to JARVIS trash: {source}"}
    except OSError as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def check_phone_inbox() -> dict[str, Any]:
    inbox = Path(os.getenv("JARVIS_PHONE_INBOX", str(get_desktop_path() / "from phone"))).expanduser().resolve()
    if not inbox.is_dir():
        return {"ok": True, "items": []}
    items = []
    for item in sorted(inbox.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:50]:
        if item.is_file():
            items.append({"name": item.name, "path": str(item), "size_bytes": item.stat().st_size})
    return {"ok": True, "items": items, "message": f"{len(items)} item(s) in the phone inbox. Content remains untouched."}


# ------------------------------------------------------------
# Coding and Self-Update Workspaces
# ------------------------------------------------------------

def prepare_project_change(project_path: str, request: str, test_command: str = "") -> dict[str, Any]:
    """Create a non-destructive coding workspace with a Git checkpoint and test result."""
    project = _resolve_approved_path(project_path)
    if project is None or not project.is_dir() or not (project / ".git").is_dir():
        return {"ok": False, "error": "Project must be an approved existing Git repository."}
    if not request.strip():
        return {"ok": False, "error": "Describe the coding change."}

    allowed_tests = ("pytest", "python -m pytest", "npm test", "cargo test", "dotnet test", "gradle test")
    command = test_command.strip() or ""
    if command and not any(command.lower().startswith(prefix) for prefix in allowed_tests):
        return {"ok": False, "error": "Test command is not on the safe project test allowlist."}

    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    workspace = WORK_DIR / "project-changes" / timestamp
    try:
        workspace.mkdir(parents=True, exist_ok=False)
        status = subprocess.run(["git", "-C", str(project), "status", "--short"], capture_output=True, text=True, timeout=15, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        diff = subprocess.run(["git", "-C", str(project), "diff", "--binary"], capture_output=True, text=True, timeout=30, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        (workspace / "REQUEST.md").write_text(f"# Requested change\n\n{request.strip()}\n\nLive files were not changed by this preparation step.\n", encoding="utf-8")
        (workspace / "BASE_STATUS.txt").write_text(status.stdout[-20_000:], encoding="utf-8")
        (workspace / "BASE_DIFF.patch").write_text(diff.stdout[-1_000_000:], encoding="utf-8")

        test_result = "NOT_RUN"
        if command:
            completed = subprocess.run(command, cwd=project, capture_output=True, text=True, timeout=180, shell=True, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            test_result = f"RETURN_CODE={completed.returncode}\nSTDOUT\n{completed.stdout[-20_000:]}\nSTDERR\n{completed.stderr[-20_000:]}"
        (workspace / "TEST_RESULT.txt").write_text(test_result, encoding="utf-8")

        return {"ok": True, "workspace": str(workspace), "project": str(project), "checkpoint": str(workspace / "BASE_DIFF.patch"), "tests": "passed" if command and "RETURN_CODE=0" in test_result else ("not_run" if not command else "failed"), "message": "Coding workspace prepared. Review the patch and approve any live edits separately."}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}


def prepare_self_update(request: str) -> dict[str, Any]:
    """Create a non-live copy for future code-agent changes and verify syntax."""
    request = request.strip()
    if not request:
        return {"ok": False, "error": "Describe the requested improvement."}

    destination = WORK_DIR / "self-updates" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        destination.mkdir(parents=True, exist_ok=False)
        project_root = Path(__file__).parent
        for source in project_root.glob("*.py"):
            if source.name != "usage_overlay.py":
                shutil.copy2(source, destination / source.name)

        (destination / "CHANGE_REQUEST.md").write_text(f"# Requested change\n\n{request}\n\nThis workspace is isolated. Tests must pass before review. Never replace the live copy automatically.\n", encoding="utf-8")

        compile_targets = [destination / name for name in ("main.py", "tools.py", "mcp_bridge.py", "phone_dashboard.py", "phone_live_bridge.py") if (destination / name).is_file()]
        failures = []
        for target in compile_targets:
            try:
                import py_compile
                py_compile.compile(str(target), doraise=True)
            except Exception as exc:
                failures.append(f"{target.name}: {exc}")

        (destination / "TEST_RESULT.txt").write_text(
            "PASS\n" if not failures else "FAIL\n" + "\n".join(failures), encoding="utf-8"
        )
        if failures:
            return {"ok": False, "workspace": str(destination), "error": "Self-update gate failed compilation.", "failures": failures}
        return {"ok": True, "workspace": str(destination), "tests": "passed", "message": "Isolated self-update workspace prepared and compilation gate passed; no live files were changed."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def diagnose_project(project_path: str, focus: str) -> dict[str, Any]:
    """Collect a compact, read-only diagnosis context for Jarvis's coding loop."""
    project = _resolve_approved_path(project_path)
    if project is None or not project.is_dir():
        return {"ok": False, "error": "Project folder is not inside an approved Jarvis folder."}
    files = []
    for root, directories, names in os.walk(project):
        directories[:] = [d for d in directories if d.lower() not in EXCLUDED_DIRECTORIES]
        for name in names:
            p = Path(root) / name
            if p.suffix.lower() in {".py", ".kt", ".java", ".js", ".ts", ".tsx", ".html", ".css", ".json", ".md"}:
                files.append(str(p.relative_to(project)))
    files = sorted(files)[:500]
    status = subprocess.run(["git", "-C", str(project), "status", "--short"], capture_output=True, text=True, timeout=15, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) if (project / ".git").is_dir() else None
    return {"ok": True, "project": str(project), "focus": focus.strip(), "git_status": (status.stdout[-12000:] if status else "Not a Git repository"), "source_files": files, "next_step": "Review this evidence, then propose an exact edit and test command before requesting confirmation."}


def apply_code_edit(file_path: str, old_text: str, new_text: str, reason: str) -> dict[str, Any]:
    """Apply one exact source replacement with a recoverable backup."""
    path = _resolve_approved_path(file_path, must_be_file=True)
    if path is None or path.name.lower() in {".env", "secrets.json"} or path.suffix.lower() not in {".py", ".kt", ".java", ".js", ".ts", ".tsx", ".html", ".css", ".json", ".md"}:
        return {"ok": False, "error": "Only existing approved source/document files may be edited."}
    if not old_text or old_text == new_text:
        return {"ok": False, "error": "Provide distinct exact old_text and new_text."}
    try:
        original = path.read_text(encoding="utf-8")
        count = original.count(old_text)
        if count != 1:
            return {"ok": False, "error": f"Exact edit anchor matched {count} times; nothing was changed."}
        backup_dir = WORK_DIR / "edit-backups" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_dir.mkdir(parents=True, exist_ok=False)
        backup = backup_dir / path.name
        backup.write_text(original, encoding="utf-8")
        path.write_text(original.replace(old_text, new_text, 1), encoding="utf-8")
        return {"ok": True, "file": str(path), "backup": str(backup), "reason": reason.strip(), "message": "Exact edit applied and backup created. Run the relevant test before considering the task complete."}
    except Exception as exc:
        return {"ok": False, "error": f"Edit failed: {exc}"}
