"""Default-deny folder permissions shared by JARVIS file tools."""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
LEVELS = {"read": 1, "read_write": 2, "full": 3}


def _base() -> Path:
    root = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "JARVIS"
    return root.resolve()


def policy_path() -> Path:
    return _base() / "folder-permissions.json"


def _protected(path: Path) -> bool:
    parts = [part.casefold() for part in path.parts]
    protected_parts = {"work", "appdata", ".ssh", ".gnupg", ".aws", "credentials", "credential store", "login data", "cookies", "keychains"}
    if any(part in protected_parts for part in parts):
        return True
    if path.name.casefold() in {".env", ".env.example", "id_rsa", "id_ed25519", "folder-permissions.json"}:
        return True
    try:
        path.relative_to(_base())
        return True
    except ValueError:
        return False


def _load() -> dict[str, Any]:
    target = policy_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("grants"), list):
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "grants": []}


def list_grants() -> list[dict[str, Any]]:
    now = dt.datetime.now(dt.timezone.utc)
    grants = []
    with _LOCK:
        for grant in _load()["grants"]:
            if not isinstance(grant, dict) or grant.get("level") not in LEVELS:
                continue
            expires = grant.get("expires_at")
            if expires:
                try:
                    if dt.datetime.fromisoformat(expires) <= now:
                        continue
                except (TypeError, ValueError):
                    continue
            grants.append(dict(grant))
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

