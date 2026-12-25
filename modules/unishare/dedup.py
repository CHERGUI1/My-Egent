"""Two-layer zero-token duplicate detector for UniShare (local backup + batch).

Layer 1 (`file_hash`): Exact SHA-256 of raw file bytes — catches 100% of identical
re-uploads even when renamed (e.g. `cours1.pdf` vs `meca_final_v2.pdf`).
Layer 2 (`text_hash`): SHA-256 of normalized extracted document text (>= 80 chars)
— catches re-compressed / re-saved PDFs (e.g. via iLovePDF / Word export).

Automatically indexes `UNISHARE_BACKUP_DIR` incrementally (mtime+size cached in
`work/unishare/hash_index.json`) so already-archived files are protected immediately.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from pathlib import Path
from typing import Any

from modules.unishare.inspector import inspect_file_bytes

_INDEX_LOCK = threading.RLock()
MIN_TEXT_HASH_CHARS = 80


def compute_file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_text_hash(text: str) -> str:
    """Hash aggressively normalized text (>= 80 alnum chars) to catch re-compressed PDFs."""
    low = str(text or "").lower()
    low = re.sub(r"\[page\s+\d+\]", " ", low)
    alnum = "".join(re.findall(r"[a-z0-9\u0621-\u064a]+", low))
    if len(alnum) < MIN_TEXT_HASH_CHARS:
        return ""
    return hashlib.sha256(alnum.encode("utf-8")).hexdigest()


def _empty_index() -> dict[str, Any]:
    return {"files": {}, "by_file_hash": {}, "by_text_hash": {}}


def load_hash_index(index_path: Path) -> dict[str, Any]:
    with _INDEX_LOCK:
        if index_path.is_file():
            try:
                data = json.loads(index_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {
                        "files": data.get("files") if isinstance(data.get("files"), dict) else {},
                        "by_file_hash": data.get("by_file_hash") if isinstance(data.get("by_file_hash"), dict) else {},
                        "by_text_hash": data.get("by_text_hash") if isinstance(data.get("by_text_hash"), dict) else {},
                    }
            except (OSError, json.JSONDecodeError):
                pass
        return _empty_index()


def save_hash_index(index_path: Path, index: dict[str, Any]) -> None:
    with _INDEX_LOCK:
        index_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = index_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, index_path)


def sync_backup_dir_index(backup_root: Path, index_path: Path) -> dict[str, Any]:
    """Incrementally index all archived files inside `UNISHARE_BACKUP_DIR` (skips unchanged files)."""
    with _INDEX_LOCK:
        index = load_hash_index(index_path)
        files_meta: dict[str, Any] = index["files"]
        by_fh: dict[str, Any] = index["by_file_hash"]
        by_th: dict[str, Any] = index["by_text_hash"]
        changed = False

        if backup_root.is_dir():
            for path in backup_root.rglob("*"):
                if not path.is_file() or path.name.endswith(".tmp"):
                    continue
                try:
                    st = path.stat()
                except OSError:
                    continue
                rel = str(path.relative_to(backup_root)).replace("\\", "/")
                cached = files_meta.get(rel)
                if (
                    isinstance(cached, dict)
                    and cached.get("size") == st.st_size
                    and abs(float(cached.get("mtime") or 0.0) - st.st_mtime) < 1.0
                ):
                    continue
                try:
                    data = path.read_bytes()
                except OSError:
                    continue
                fh = compute_file_hash(data)
                insp = inspect_file_bytes(data, file_name=path.name)
                th = compute_text_hash(str(insp.get("review_excerpt") or insp.get("snippet") or ""))
                entry = {
                    "rel_path": rel,
                    "file_name": path.name,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "file_hash": fh,
                    "text_hash": th,
                    "pages": insp.get("pages"),
                }
                files_meta[rel] = entry
                by_fh.setdefault(fh, {"source": "archive_backup", "rel_path": rel, "file_name": path.name})
                if th:
                    by_th.setdefault(th, {"source": "archive_backup", "rel_path": rel, "file_name": path.name, "pages": insp.get("pages")})
                changed = True

        if changed:
            save_hash_index(index_path, index)
        return index


def record_archived_hashes(
    index_path: Path,
    *,
    rel_path: str,
    file_name: str,
    resource_id: str,
    data: bytes,
) -> dict[str, str]:
    """Persist a newly archived file's SHA-256 and text_hash into the local dedup index."""
    fh = compute_file_hash(data)
    insp = inspect_file_bytes(data, file_name=file_name)
    th = compute_text_hash(str(insp.get("review_excerpt") or insp.get("snippet") or ""))
    with _INDEX_LOCK:
        index = load_hash_index(index_path)
        meta = {"source": "archive_backup", "resource_id": resource_id, "rel_path": rel_path, "file_name": file_name}
        index["by_file_hash"][fh] = meta
        if th:
            index["by_text_hash"][th] = {**meta, "pages": insp.get("pages")}
        save_hash_index(index_path, index)
    return {"file_hash": fh, "text_hash": th}


def find_duplicate(
    *,
    file_hash: str,
    text_hash: str,
    index: dict[str, Any],
    batch_file_hashes: dict[str, dict[str, Any]],
    batch_text_hashes: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Check exact SHA-256 first, then normalized text_hash against archive & current pending batch."""
    if file_hash:
        if file_hash in index.get("by_file_hash", {}):
            return {"kind": "exact_duplicate", "match": index["by_file_hash"][file_hash]}
        if file_hash in batch_file_hashes:
            return {"kind": "exact_duplicate", "match": batch_file_hashes[file_hash]}
    if text_hash:
        if text_hash in index.get("by_text_hash", {}):
            return {"kind": "possible_content_duplicate", "match": index["by_text_hash"][text_hash]}
        if text_hash in batch_text_hashes:
            return {"kind": "possible_content_duplicate", "match": batch_text_hashes[text_hash]}
    return None
