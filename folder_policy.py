"""Default-deny folder permissions shared by JARVIS file tools."""
from __future__ import annotations

import datetime as dt
import ctypes
import ctypes.wintypes
import hashlib
import json
import os
import shutil
import threading
import time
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
_ACTIVE_TASK_ID: ContextVar[str] = ContextVar("jarvis_folder_task_id", default="")
_BATCH_FILE_ACCESS: ContextVar[bool] = ContextVar("jarvis_batch_file_access", default=False)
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


def _permission_history_path() -> Path:
    configured = os.environ.get("JARVIS_PERMISSION_HISTORY_PATH")
    return Path(configured).expanduser().resolve() if configured else Path(__file__).resolve().parent / "work" / "jarvis-permissions.jsonl"


@contextmanager
def _pending_store_lock():
    """Serialize pending decision updates across dashboard and JARVIS processes."""
    lock_path = _pending_path().with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _PENDING_LOCK:
        if os.name == "nt":
            try:
                with lock_path.open("xb") as initial_lock:
                    initial_lock.write(b"0")
                    initial_lock.flush()
            except FileExistsError:
                pass
            with lock_path.open("r+b") as lock_file:
                import msvcrt
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    lock_file.seek(0)
                    if lock_file.read(1) == b"":
                        lock_file.seek(0)
                        lock_file.write(b"0")
                        lock_file.flush()
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            with lock_path.open("a+b") as lock_file:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_pending() -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(_pending_path().read_text(encoding="utf-8"))
        rows = payload.get("requests", {}) if isinstance(payload, dict) else {}
        return {str(key): value for key, value in rows.items() if isinstance(value, dict)}
    except (OSError, ValueError, TypeError):
        return {}


_REPLACE_BACKOFF_SECONDS = (0.01, 0.02, 0.03, 0.05, 0.07, 0.09, 0.12, 0.15, 0.18)


def _atomic_write_json(target: Path, payload: Any) -> bool:
    """Write JSON atomically using a unique temp file and retry on Windows PermissionError."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(
        f"{target.stem}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    )
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(len(_REPLACE_BACKOFF_SECONDS) + 1):
        try:
            os.replace(temporary, target)
            return True
        except PermissionError as exc:
            if attempt >= len(_REPLACE_BACKOFF_SECONDS):
                print(f"[folder-policy] Failed to replace {target}: {type(exc).__name__}: {exc}")
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
                return False
            time.sleep(_REPLACE_BACKOFF_SECONDS[attempt])
    return False


def _write_pending(rows: dict[str, dict[str, Any]]) -> None:
    _atomic_write_json(_pending_path(), {"version": 1, "requests": rows})


@contextmanager
def pending_task_context(task: str, task_id: str = ""):
    token = _ACTIVE_TASK_CONTEXT.set(" ".join(str(task or "").split())[:2_000])
    task_id_token = _ACTIVE_TASK_ID.set(str(task_id or "")[:128])
    try:
        yield
    finally:
        _ACTIVE_TASK_ID.reset(task_id_token)
        _ACTIVE_TASK_CONTEXT.reset(token)


@contextmanager
def batch_file_access_context():
    token = _BATCH_FILE_ACCESS.set(True)
    try:
        yield
    finally:
        _BATCH_FILE_ACCESS.reset(token)


def batch_file_access_active() -> bool:
    return _BATCH_FILE_ACCESS.get()


def _record_access_event(request: dict[str, Any], decision: str, result: dict[str, Any] | None = None) -> None:
    """Append content-free folder decision history while sharing the policy lock."""
    arguments = {
        "path": str(request.get("path", ""))[:1_000],
        "operation": str(request.get("operation", ""))[:40],
    }
    row: dict[str, Any] = {
        "timestamp": dt.datetime.now().astimezone().isoformat(),
        "token": str(request.get("request_id", ""))[:64],
        "tool": str(request.get("tool", "folder_access"))[:80],
        "arguments": arguments,
        "decision": decision,
        "source": "folder_access",
    }
    if result is not None:
        row["result"] = {
            "ok": bool(result.get("ok")),
            "summary": str(result.get("error") or result.get("message") or ("Operation completed." if result.get("ok") else "Operation failed."))[:300],
        }
        if request.get("kind") == "batch" and isinstance(result.get("items"), list):
            row["result"]["items"] = [
                {
                    key: (str(item.get(key) or "")[:1_000] if key in {"operation", "path", "destination", "message", "error"} else item.get(key))
                    for key in ("index", "operation", "path", "destination", "ok", "message", "error")
                    if key in item
                }
                for item in result["items"][:50]
                if isinstance(item, dict)
            ]
    target = _permission_history_path()
    try:
        with _pending_store_lock():
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[folder-policy] Permission history could not be recorded: {exc}")


def list_access_history(limit: int = 500) -> list[dict[str, Any]]:
    try:
        lines = _permission_history_path().read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, min(int(limit), 1_000)):]
        return [row for line in lines if isinstance((row := json.loads(line)), dict) and row.get("source") == "folder_access"]
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return []


def record_rejection(path: str | Path, operation: str) -> dict[str, str]:
    rejection = {
        "path": str(Path(path).expanduser().resolve()),
        "operation": str(operation),
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    target = _status_path()
    with _LOCK:
        _atomic_write_json(target, {"last_rejection": rejection})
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
    if path.name.casefold() in {".env", ".env.example", "id_rsa", "id_ed25519", "extra_keys.json", "folder-permissions.json"}:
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
    _atomic_write_json(target, {"version": 1, "grants": grants})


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
    if _BATCH_FILE_ACCESS.get():
        return None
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
        "original_task_id": _ACTIVE_TASK_ID.get(),
        "state": "pending",
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "expires_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5)).isoformat(),
    }
    saved_record: dict[str, Any] | None = None
    with _pending_store_lock():
        requests = _read_pending()
        for existing in requests.values():
            active_state = existing.get("state", "pending") in {"pending", "approved", "decided", "processing"}
            not_expired = dt.datetime.fromisoformat(existing.get("expires_at", "1970-01-01T00:00:00+00:00")) > dt.datetime.now(dt.timezone.utc)
            if active_state and not_expired and existing.get("path") == record["path"] and existing.get("operation") == operation:
                return {key: existing[key] for key in ("request_id", "path", "operation", "level", "expires_at")}
        requests[request_id] = record
        _write_pending(requests)
        # Read the atomically replaced file back before publishing an event.
        saved_record = _read_pending().get(request_id)
        _PENDING_REQUESTS.clear()
        _PENDING_REQUESTS.update(requests)
    if saved_record is None:
        return None
    _record_access_event(saved_record, "requested")
    public = {key: saved_record[key] for key in ("request_id", "path", "operation", "level", "expires_at")}
    try:
        from proactive_engine import enqueue_suggestion
        enqueue_suggestion("[PENDING_DECISION " + json.dumps({**public, "original_task": saved_record["original_task"]}, ensure_ascii=False) + "]")
    except Exception:
        pass
    return public


def _normalize_batch_access(access: list[dict[str, str]]) -> list[dict[str, str]]:
    strongest: dict[str, str] = {}
    for item in access:
        path = str(Path(item["path"]).expanduser().resolve())
        level = str(item["level"])
        if level not in LEVELS:
            raise ValueError(f"Unknown batch permission level: {level}")
        if path not in strongest or LEVELS[level] > LEVELS[strongest[path]]:
            strongest[path] = level
    return [{"path": path, "level": strongest[path]} for path in sorted(strongest, key=str.casefold)]


def batch_manifest_hash(operations: list[dict[str, Any]], access: list[dict[str, str]]) -> str:
    payload = {"operations": operations, "access": _normalize_batch_access(access)}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def create_batch_access_request(operations: list[dict[str, Any]], access: list[dict[str, str]]) -> dict[str, Any] | None:
    if not operations or not access:
        return None
    manifest = json.loads(json.dumps(operations, ensure_ascii=False))
    scopes = _normalize_batch_access(access)
    if any(item["level"] not in LEVELS or _protected(Path(item["path"])) for item in scopes):
        return None
    if any(_protected(Path(operation[field])) for operation in manifest for field in ("path", "destination") if operation.get(field)):
        return None
    manifest_hash = batch_manifest_hash(manifest, scopes)
    request_id = uuid.uuid4().hex
    record = {
        "request_id": request_id,
        "path": str(manifest[0]["path"]),
        "grant_path": scopes[0]["path"],
        "operation": "batch",
        "level": "batch",
        "tool": "manage_file_batch",
        "arguments": {"operations": manifest},
        "kind": "batch",
        "operations": manifest,
        "access": scopes,
        "manifest_hash": manifest_hash,
        "original_task": _ACTIVE_TASK_CONTEXT.get(),
        "original_task_id": _ACTIVE_TASK_ID.get(),
        "state": "pending",
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "expires_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5)).isoformat(),
    }
    with _pending_store_lock():
        requests = _read_pending()
        for existing in requests.values():
            active_state = existing.get("state", "pending") in {"pending", "approved", "decided", "processing"}
            not_expired = dt.datetime.fromisoformat(existing.get("expires_at", "1970-01-01T00:00:00+00:00")) > dt.datetime.now(dt.timezone.utc)
            if active_state and not_expired and existing.get("manifest_hash") == manifest_hash:
                return _public_access_request(existing)
        requests[request_id] = record
        _write_pending(requests)
        saved = _read_pending().get(request_id)
        _PENDING_REQUESTS.clear()
        _PENDING_REQUESTS.update(requests)
    if saved is None:
        return None
    _record_access_event(saved, "requested")
    public = _public_access_request(saved)
    try:
        from proactive_engine import enqueue_suggestion
        notice = {key: public[key] for key in ("request_id", "path", "operation", "level", "expires_at", "manifest_hash")}
        notice.update({"kind": "batch", "original_task": saved["original_task"]})
        enqueue_suggestion("[PENDING_DECISION " + json.dumps(notice, ensure_ascii=False) + "]")
    except Exception:
        pass
    return public


def _public_access_request(item: dict[str, Any]) -> dict[str, Any]:
    keys = ("request_id", "path", "operation", "level", "expires_at")
    public = {key: item[key] for key in keys}
    if item.get("kind") == "batch":
        public.update({
            "kind": "batch",
            "operations": item.get("operations", []),
            "manifest_hash": item.get("manifest_hash", ""),
        })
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
        result = []
        for item in requests.values():
            if item.get("state", "pending") != "pending":
                continue
            row = {key: item[key] for key in ("request_id", "path", "grant_path", "operation", "level", "expires_at", "created_at", "tool")}
            if item.get("kind") == "batch":
                row.update({"kind": "batch", "operations": item.get("operations", []), "manifest_hash": item.get("manifest_hash", "")})
            result.append(row)
        return result


def list_decided_access_request_ids() -> list[tuple[str, str]]:
    """List folder requests whose panel decision is awaiting JARVIS execution."""
    with _pending_store_lock():
        requests = _read_pending()
        _PENDING_REQUESTS.clear()
        _PENDING_REQUESTS.update(requests)
    return [
        (request_id, str(item.get("decision", "")))
        for request_id, item in requests.items()
        if item.get("state") in {"approved", "rejected", "executed", "decided", "processing"}
        and item.get("decision") in {"allow_once", "add_folder", "reject"}
        and not item.get("result_queued", False)
        and not _worker_claim_is_live(item)
    ]


def _worker_claim_is_live(item: dict[str, Any]) -> bool:
    """Keep a live worker's claim exclusive, but allow another process to recover it."""
    try:
        pid = int(item.get("claimed_by_pid", 0))
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = (ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD)
            kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
            kernel32.CloseHandle.argtypes = (ctypes.wintypes.HANDLE,)
            kernel32.CloseHandle.restype = ctypes.wintypes.BOOL
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            kernel32.CloseHandle(handle)
            return True
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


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


def record_access_decision(request_id: str, decision: str) -> dict[str, Any] | None:
    """Persist a panel decision for the JARVIS process to consume exactly once."""
    if decision not in {"allow_once", "add_folder", "reject"}:
        return None
    clean_id = str(request_id or "")
    now = dt.datetime.now(dt.timezone.utc)
    decided: dict[str, Any] | None = None
    with _pending_store_lock():
        requests = _read_pending()
        record = requests.get(clean_id)
        if not record or record.get("state", "pending") != "pending":
            return None
        if record.get("kind") == "batch" and decision == "add_folder":
            return None
        if dt.datetime.fromisoformat(record["expires_at"]) <= now:
            requests.pop(clean_id, None)
            _write_pending(requests)
            _PENDING_REQUESTS.clear()
            _PENDING_REQUESTS.update(requests)
            return None
        record["state"] = "rejected" if decision == "reject" else "approved"
        record["decision"] = decision
        record["decided_at"] = now.isoformat()
        record["claimed_by_pid"] = None
        requests[clean_id] = record
        _write_pending(requests)
        _PENDING_REQUESTS.clear()
        _PENDING_REQUESTS.update(requests)
        decided = dict(record)
    _record_access_event(decided, "rejected" if decision == "reject" else "approved")
    return decided


def claim_access_decision(request_id: str | None = None) -> dict[str, Any] | None:
    """Atomically claim the oldest decision so only the JARVIS worker executes it."""
    now = dt.datetime.now(dt.timezone.utc)
    expired: dict[str, Any] | None = None
    claimed: dict[str, Any] | None = None
    changed = False
    with _pending_store_lock():
        requests = _read_pending()
        for candidate_id, record in requests.items():
            if request_id is not None and candidate_id != str(request_id):
                continue
            if record.get("state") not in {"approved", "rejected", "executed", "decided", "processing"}:
                continue
            if record.get("result_queued", False) or _worker_claim_is_live(record):
                continue
            if dt.datetime.fromisoformat(record["expires_at"]) <= now:
                record["state"] = "expired"
                record["completed_at"] = now.isoformat()
                expired = dict(record)
                changed = True
                continue
            record["claimed_at"] = now.isoformat()
            record["claimed_by_pid"] = os.getpid()
            requests[candidate_id] = record
            claimed = dict(record)
            changed = True
            break
        if changed:
            _write_pending(requests)
            _PENDING_REQUESTS.clear()
            _PENDING_REQUESTS.update(requests)
    if expired:
        _record_access_event(expired, "expired", {"ok": False, "error": "Access decision expired before execution."})
    return claimed


def _bounded_access_result(result: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for key in ("ok", "error", "message", "content", "path", "operation", "files", "matches", "characters", "truncated", "partial", "outcome", "items"):
        if key not in result:
            continue
        value = result[key]
        if key == "items" and isinstance(value, list):
            safe[key] = [
                {
                    field: (str(item.get(field) or "")[:1_000] if field in {"operation", "path", "destination", "message", "error"} else item.get(field))
                    for field in ("index", "operation", "path", "destination", "ok", "message", "error")
                    if field in item
                }
                for item in value[:50]
                if isinstance(item, dict)
            ]
        if isinstance(value, str):
            safe[key] = value[:1_500]
        elif isinstance(value, bool) or value is None or isinstance(value, (int, float)):
            safe[key] = value
        elif isinstance(value, list) and key != "items":
            safe[key] = [str(item)[:300] for item in value[:12]]
    return safe


def complete_access_decision(request_id: str, terminal_state: str, result: dict[str, Any]) -> dict[str, Any] | None:
    if terminal_state not in {"executed", "completed", "rejected", "failed", "no_effect"}:
        raise ValueError("Invalid folder decision terminal state.")
    safe_result = _bounded_access_result(result)
    safe_result["ok"] = bool(result.get("ok"))
    safe_result["error"] = str(result.get("error") or result.get("message") or ("Operation completed." if result.get("ok") else "Operation failed."))[:300]
    finalized: dict[str, Any] | None = None
    with _pending_store_lock():
        requests = _read_pending()
        record = requests.get(str(request_id or ""))
        if not record or record.get("state") not in {"approved", "rejected", "executed", "decided", "processing"}:
            return None
        if terminal_state != "rejected":
            record["state"] = "executed"
        record["completed_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        record["result"] = safe_result
        record["claimed_by_pid"] = os.getpid()
        requests[str(request_id)] = record
        _write_pending(requests)
        _PENDING_REQUESTS.clear()
        _PENDING_REQUESTS.update(requests)
        finalized = dict(record)
    if terminal_state == "rejected":
        decision_name = "rejected"
    elif terminal_state == "no_effect" or result.get("outcome") == "no_effect":
        decision_name = "no_effect"
    elif terminal_state == "completed" or result.get("ok"):
        decision_name = "executed"
    else:
        decision_name = "execution_failed"
    _record_access_event(finalized, decision_name, safe_result)
    return finalized


def process_next_access_decision() -> dict[str, Any] | None:
    """Claim, execute, record, and enqueue one decision in the JARVIS process."""
    request = claim_access_decision()
    return process_claimed_access_decision(request)


def process_access_decision(request_id: str) -> dict[str, Any] | None:
    """Process one specific decision claimed by the unified resolver."""
    return process_claimed_access_decision(claim_access_decision(str(request_id)))


def process_claimed_access_decision(request: dict[str, Any] | None) -> dict[str, Any] | None:
    """Execute a claimed request and write its terminal history and queue event."""
    if request is None:
        return None
    decision = request.get("decision")
    if request.get("state") == "executed":
        result = dict(request.get("result") or {"ok": False, "error": "Operation result is unavailable."})
        terminal = "executed"
        finalized = request
    elif decision == "reject":
        result: dict[str, Any] = {"ok": False, "error": "رُفض طلب الوصول؛ لم يُنفَّذ الإجراء."}
        terminal = "rejected"
    else:
        try:
            if decision == "add_folder":
                add_grant(str(request["grant_path"]), str(request["level"]))
            from tools_files import execute_folder_access_request
            result = execute_folder_access_request(request)
            terminal = "executed"
        except Exception as exc:
            result = {"ok": False, "error": str(exc)[:300]}
            terminal = "failed"
    if request.get("state") != "executed":
        finalized = complete_access_decision(request["request_id"], terminal, result)
        if finalized is None:
            return None
    queue_status = "رُفض" if terminal == "rejected" else (
        "لم يحدث تغيير" if result.get("outcome") == "no_effect" else ("نُفِّذ" if result.get("ok") else "فشل التنفيذ")
    )
    queued = queue_access_result(queue_status, finalized, result)
    if queued:
        with _pending_store_lock():
            requests = _read_pending()
            current = requests.get(request["request_id"])
            if current:
                current["result_queued"] = True
                requests[request["request_id"]] = current
                _write_pending(requests)
                finalized = dict(current)
    else:
        # A later poll may retry notification without repeating the operation.
        with _pending_store_lock():
            requests = _read_pending()
            current = requests.get(request["request_id"])
            if current:
                current["result_queued"] = False
                current["claimed_by_pid"] = None
                requests[request["request_id"]] = current
                _write_pending(requests)
                finalized = dict(current)
    response_state = "rejected" if terminal == "rejected" else (
        "no_effect" if result.get("outcome") == "no_effect" else ("completed" if result.get("ok") else "failed")
    )
    return {"request": finalized, "decision": decision, "state": response_state, "result": _bounded_access_result(result)}


@contextmanager
def temporary_access(path: str | Path, level: str):
    """Temporarily authorize only this target/subtree and its ancestors in this thread."""
    with temporary_access_many([(path, level)]):
        yield


@contextmanager
def temporary_access_many(entries: list[tuple[str | Path, str]]):
    """Temporarily authorize a fixed set of paths for one operation batch."""
    additions = [
        (str(Path(path).expanduser().resolve()), str(level))
        for path, level in entries
    ]
    previous = list(getattr(_TEMPORARY_ACCESS, "entries", ()))
    _TEMPORARY_ACCESS.entries = previous + additions
    try:
        yield
    finally:
        _TEMPORARY_ACCESS.entries = previous


def queue_access_result(status: str, request: dict[str, Any], result: dict[str, Any] | None = None) -> bool:
    import json as json_module
    try:
        from proactive_engine import enqueue_suggestion
        payload = {
            "status": status,
            "request_id": request.get("request_id", ""),
            "path": request.get("path", ""),
            "tool": request.get("tool", ""),
            "decision": request.get("decision", ""),
            "status": status,
            "original_task": request.get("original_task", ""),
            "result": _bounded_access_result(result or {}),
        }
        queued = enqueue_suggestion("[PENDING_RESULT " + json_module.dumps(payload, ensure_ascii=False) + "]")
        return queued is not False
    except Exception:
        return False

