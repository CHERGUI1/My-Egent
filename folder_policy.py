"""Default-deny folder permissions shared by JARVIS file tools."""
from __future__ import annotations

import datetime as dt
import ctypes
import ctypes.wintypes
import json
import os
import shutil
import threading
import uuid
from contextvars import ContextVar
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
_PENDING_LOCK = threading.RLock()
_PENDING_REQUESTS: dict[str, dict[str, Any]] = {}
_TEMPORARY_ACCESS = threading.local()
_ACTIVE_TASK_CONTEXT: ContextVar[str] = ContextVar("jarvis_folder_task_context", default="")
LEVELS = {"read": 1, "read_write": 2, "full": 3}
KNOWN_FOLDER_IDS = {
    "desktop": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641",
    "documents": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
    "downloads": "374DE290-123F-4565-9164-39C4925E467B",
}


def _base() -> Path:
    root = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "JARVIS"
    return root.resolve()


def policy_path() -> Path:
    return _base() / "folder-permissions.json"


def _status_path() -> Path:
    return _base() / "folder-access-status.json"


def _pending_path() -> Path:
    return policy_path().parent / "folder-access-requests.json"


@contextmanager
def _pending_store_lock():
    """Serialize pending decision updates across dashboard and JARVIS processes."""
    lock_path = _pending_path().with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _PENDING_LOCK:
        with lock_path.open("a+b") as lock_file:
            if os.name == "nt":
                import msvcrt
                lock_file.seek(0)
                if lock_file.read(1) == b"":
                    lock_file.write(b"0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_pending() -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(_pending_path().read_text(encoding="utf-8"))
        rows = payload.get("requests", {}) if isinstance(payload, dict) else {}
        return {str(key): value for key, value in rows.items() if isinstance(value, dict)}
    except (OSError, ValueError, TypeError):
        return {}


def _write_pending(rows: dict[str, dict[str, Any]]) -> None:
    target = _pending_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps({"version": 1, "requests": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, target)


@contextmanager
def pending_task_context(task: str):
    token = _ACTIVE_TASK_CONTEXT.set(" ".join(str(task or "").split())[:2_000])
    try:
        yield
    finally:
        _ACTIVE_TASK_CONTEXT.reset(token)


def record_rejection(path: str | Path, operation: str) -> dict[str, str]:
    rejection = {
        "path": str(Path(path).expanduser().resolve()),
        "operation": str(operation),
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    target = _status_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    with _LOCK:
        temporary.write_text(json.dumps({"last_rejection": rejection}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, target)
    return rejection


def last_rejection() -> dict[str, str] | None:
    try:
        data = json.loads(_status_path().read_text(encoding="utf-8"))
        item = data.get("last_rejection") if isinstance(data, dict) else None
        if isinstance(item, dict) and all(isinstance(item.get(key), str) for key in ("path", "operation", "timestamp")):
            return {key: item[key] for key in ("path", "operation", "timestamp")}
    except (OSError, ValueError, TypeError):
        pass
    return None


def denial_message(path: str | Path) -> str:
    return f"المسار {Path(path).resolve()} غير ممنوح. يمكن للمستخدم إضافته من لوحة الصلاحيات."


def _known_folder_path(name: str) -> Path | None:
    """Resolve a Windows Known Folder (including OneDrive redirection)."""
    folder_id = KNOWN_FOLDER_IDS.get(name)
    if not folder_id or os.name != "nt":
        return None

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.wintypes.DWORD),
            ("Data2", ctypes.wintypes.WORD),
            ("Data3", ctypes.wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    import uuid as uuid_module
    parsed = uuid_module.UUID(folder_id)
    data = parsed.bytes_le
    guid = GUID.from_buffer_copy(data)
    result = ctypes.wintypes.LPWSTR()
    status = ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(result))
    if status != 0 or not result.value:
        return None
    try:
        return Path(result.value).resolve()
    finally:
        ctypes.windll.ole32.CoTaskMemFree(result)


def _default_grants() -> list[dict[str, Any]]:
    grants: list[dict[str, Any]] = []
    for name, level in (("desktop", "read_write"), ("documents", "read"), ("downloads", "read")):
        path = _known_folder_path(name)
        if path is not None and not _protected(path):
            normalized = str(path.resolve())
            if not any(item["path"].casefold() == normalized.casefold() for item in grants):
                grants.append({"path": normalized, "level": level, "expires_at": None})
    workspace = _base() / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    grants.append({"path": str(workspace.resolve()), "level": "full", "expires_at": None})
    return grants


def _protected(path: Path) -> bool:
    parts = [part.casefold() for part in path.parts]
    protected_parts = {"work", ".ssh", ".gnupg", ".aws", "credentials", "credential store", "login data", "cookies", "keychains", "webcache"}
    if any(part in protected_parts for part in parts):
        return True
    if path.name.casefold() in {".env", ".env.example", "id_rsa", "id_ed25519", "folder-permissions.json"}:
        return True
    browser_parts = {"google", "chrome", "chromium", "mozilla", "firefox", "edge", "brave-browser", "opera software", "vivaldi"}
    appdata_indexes = [index for index, part in enumerate(parts) if part == "appdata"]
    if any(any(part in browser_parts for part in parts[index + 1:]) for index in appdata_indexes):
        return True
    if any(
        parts[index:index + 2] in (["microsoft", "protect"], ["microsoft", "credentials"])
        for index in range(max(0, len(parts) - 1))
    ):
        return True
    try:
        path.relative_to(_base())
    except ValueError:
        return False
    try:
        path.relative_to(_base() / "workspace")
        return False
    except ValueError:
        return True


def _load() -> dict[str, Any]:
    target = policy_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("grants"), list):
            return data
    except (OSError, ValueError):
        if target.exists():
            return {"version": 1, "grants": []}
    data = {"version": 1, "grants": _default_grants()}
    _save(data["grants"])
    return data


def list_grants(*, include_expired: bool = False) -> list[dict[str, Any]]:
    now = dt.datetime.now(dt.timezone.utc)
    grants = []
    with _LOCK:
        for grant in _load()["grants"]:
            if not isinstance(grant, dict) or grant.get("level") not in LEVELS:
                continue
            expires = grant.get("expires_at")
            expired = False
            if expires:
                try:
                    if dt.datetime.fromisoformat(expires) <= now:
                        expired = True
                except (TypeError, ValueError):
                    expired = True
            if expired and not include_expired:
                continue
            item = dict(grant)
            item["status"] = "expired" if expired else "active"
            grants.append(item)
    return grants


def _save(grants: list[dict[str, Any]]) -> None:
    target = policy_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        backup_dir = _base() / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, backup_dir / f"folder-permissions-{dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.json")
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps({"version": 1, "grants": grants}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, target)


def add_grant(path: str, level: str, duration_minutes: int | None = None) -> dict[str, Any]:
    if not str(path or "").strip():
        raise ValueError("Choose an existing folder first.")
    if level not in LEVELS:
        raise ValueError("Permission must be read, read_write, or full.")
    requested = Path(os.path.expandvars(path)).expanduser()
    if not requested.is_absolute():
        raise ValueError("Folder paths must be absolute to avoid granting an unintended location.")
    folder = requested.resolve()
    if not folder.is_dir() or _protected(folder):
        raise ValueError("This folder is unavailable or permanently protected.")
    expires = None
    if duration_minutes is not None:
        if not 1 <= int(duration_minutes) <= 525600:
            raise ValueError("Duration must be between 1 minute and 365 days.")
        expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=int(duration_minutes))).isoformat()
    with _LOCK:
        grants = [g for g in _load()["grants"] if Path(str(g.get("path", ""))).resolve() != folder]
        grants.append({"path": str(folder), "level": level, "expires_at": expires})
        _save(grants)
    return {"path": str(folder), "level": level, "expires_at": expires}


def remove_grant(path: str) -> bool:
    folder = Path(os.path.expandvars(path)).expanduser().resolve()
    with _LOCK:
        grants = _load()["grants"]
        kept = [g for g in grants if Path(str(g.get("path", ""))).resolve() != folder]
        if len(kept) == len(grants):
            return False
        _save(kept)
    return True


def authorize(path: str | Path, operation: str = "read") -> Path | None:
    required = {"read": 1, "write": 2, "full": 3}.get(operation)
    if required is None:
        return None
    candidate = Path(path).expanduser().resolve()
    if _protected(candidate):
        return None
    temporary = getattr(_TEMPORARY_ACCESS, "entries", ())
    for root_text, level in temporary:
        if LEVELS.get(level, 0) < required:
            continue
        root = Path(root_text).resolve()
        try:
            candidate.relative_to(root)
            return candidate
        except ValueError:
            pass
        try:
            root.relative_to(candidate)
            return candidate
        except ValueError:
            continue
    for grant in list_grants():
        if LEVELS[grant["level"]] < required:
            continue
        root = Path(grant["path"]).resolve()
        try:
            candidate.relative_to(root)
            return candidate
        except ValueError:
            continue
    return None


def create_access_request(path: str | Path, operation: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
    target = Path(path).expanduser().resolve()
    level = {"read": "read", "write": "read_write", "full": "full"}.get(operation)
    if level is None or _protected(target):
        return None
    grant_root = target if target.is_dir() else target.parent
    requested_grant_root = grant_root
    while not grant_root.exists() and grant_root != grant_root.parent:
        grant_root = grant_root.parent
    if _protected(grant_root):
        return None
    # Preserve a pending decision for paths on unavailable drives or for
    # not-yet-created locations. "Allow once" can still attempt the exact
    # operation, while "Add folder" will validate the chosen root separately.
    if not grant_root.is_dir():
        grant_root = requested_grant_root
    request_id = uuid.uuid4().hex
    record = {
        "request_id": request_id,
        "path": str(target),
        "grant_path": str(grant_root.resolve()),
        "operation": operation,
        "level": level,
        "tool": tool,
        "arguments": dict(arguments),
        "original_task": _ACTIVE_TASK_CONTEXT.get(),
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "expires_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5)).isoformat(),
    }
    with _pending_store_lock():
        requests = _read_pending()
        for existing in requests.values():
            if existing.get("path") == record["path"] and existing.get("operation") == operation and existing.get("tool") == tool and existing.get("arguments") == record["arguments"]:
                return {key: existing[key] for key in ("request_id", "path", "operation", "level", "expires_at")}
        requests[request_id] = record
        _write_pending(requests)
        _PENDING_REQUESTS.clear()
        _PENDING_REQUESTS.update(requests)
    public = {key: record[key] for key in ("request_id", "path", "operation", "level", "expires_at")}
    try:
        from proactive_engine import enqueue_suggestion
        enqueue_suggestion("[PENDING_DECISION " + json.dumps({**public, "original_task": record["original_task"]}, ensure_ascii=False) + "]")
    except Exception:
        pass
    return public


def list_access_requests() -> list[dict[str, Any]]:
    now = dt.datetime.now(dt.timezone.utc)
    with _pending_store_lock():
        requests = _read_pending()
        expired = [key for key, value in requests.items() if dt.datetime.fromisoformat(value["expires_at"]) <= now]
        for key in expired:
            requests.pop(key, None)
        if expired:
            _write_pending(requests)
        _PENDING_REQUESTS.clear()
        _PENDING_REQUESTS.update(requests)
        return [{key: item[key] for key in ("request_id", "path", "grant_path", "operation", "level", "expires_at", "created_at", "tool")} for item in requests.values()]


def take_access_request(request_id: str) -> dict[str, Any] | None:
    with _pending_store_lock():
        requests = _read_pending()
        record = requests.pop(str(request_id or ""), None)
        if record:
            _write_pending(requests)
        _PENDING_REQUESTS.clear()
        _PENDING_REQUESTS.update(requests)
    if not record:
        return None
    if dt.datetime.fromisoformat(record["expires_at"]) <= dt.datetime.now(dt.timezone.utc):
        return None
    return record


def peek_access_request(request_id: str) -> dict[str, Any] | None:
    """Read a pending request without consuming its single-use decision."""
    with _pending_store_lock():
        requests = _read_pending()
        record = requests.get(str(request_id or ""))
        if not record:
            return None
        if dt.datetime.fromisoformat(record["expires_at"]) <= dt.datetime.now(dt.timezone.utc):
            requests.pop(str(request_id), None)
            _write_pending(requests)
            return None
        _PENDING_REQUESTS.clear()
        _PENDING_REQUESTS.update(requests)
        return dict(record)


@contextmanager
def temporary_access(path: str | Path, level: str):
    """Temporarily authorize only this target/subtree and its ancestors in this thread."""
    entries = list(getattr(_TEMPORARY_ACCESS, "entries", ()))
    entries.append((str(Path(path).resolve()), level))
    _TEMPORARY_ACCESS.entries = entries
    try:
        yield
    finally:
        entries.pop()
        _TEMPORARY_ACCESS.entries = entries


def queue_access_result(status: str, request: dict[str, Any], result: dict[str, Any] | None = None) -> None:
    import json as json_module
    try:
        from proactive_engine import enqueue_suggestion
        payload = {
            "status": status,
            "request_id": request.get("request_id", ""),
            "path": request.get("path", ""),
            "tool": request.get("tool", ""),
            "original_task": request.get("original_task", ""),
            "result": result,
        }
        enqueue_suggestion("[FOLDER_ACCESS_RESULT " + json_module.dumps(payload, ensure_ascii=False) + "]")
    except Exception:
        pass

