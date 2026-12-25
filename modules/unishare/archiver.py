"""UniShare moderation & archival pipelines for J.A.R.V.I.S.

Two core workflows:
1. `check_pending(...)`: strictly read-only inspection of `status='pending'` rows
   using local Magic Bytes + PDF/DOCX/PPTX/Image validation (zero LLM tokens).
2. `archive_approved(...)`: atomic, non-destructive archival of approved staged rows:
   Download from Supabase Storage -> Save organized local backup ->
   Upload to Google Drive (`drive.file`) + set Anyone Reader ->
   Single PATCH DB update (`external_url=..., file_path=None`) ->
   Delete staged object from Supabase Storage ONLY after DB PATCH succeeds.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

from modules.core.background_log import log_background_event
from modules.unishare.client import (
    GoogleDriveArchiveClient,
    SupabaseRestClient,
    get_unishare_config,
)
from modules.unishare.dedup import (
    compute_file_hash,
    compute_text_hash,
    find_duplicate,
    merge_remote_hashes,
    record_archived_hashes,
    sync_backup_dir_index,
)
from modules.unishare.inspector import inspect_external_url, inspect_file_bytes

_WIN_FORBIDDEN_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def sanitize_segment(value: Any, fallback: str = "other") -> str:
    """Make a slug or filename safe for both Windows paths and Google Drive folders."""
    raw = str(value or "").strip()
    cleaned = _WIN_FORBIDDEN_RE.sub("-", raw).strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)[:120]
    return cleaned or fallback


def resolve_hierarchy(row: dict[str, Any], filieres_map: dict[str, dict[str, Any]]) -> list[str]:
    """Return `[cycle, specialization_id, semester_id, subject_id, category]` using clean slugs."""
    spec = sanitize_segment(row.get("specialization_id"), "general")
    filiere_rec = filieres_map.get(str(row.get("specialization_id") or "")) or {}
    cycle = sanitize_segment(filiere_rec.get("cycle_id"), "other")
    semester = sanitize_segment(row.get("semester_id"), "S0")
    subject = sanitize_segment(row.get("subject_id"), "misc")
    category = sanitize_segment(row.get("category"), "courses")
    return [cycle, spec, semester, subject, category]


def _safe_filename(row: dict[str, Any]) -> str:
    raw_name = str(row.get("file_name") or "").strip()
    if not raw_name and row.get("file_path"):
        raw_name = Path(str(row["file_path"])).name
    if not raw_name:
        raw_name = f"resource_{str(row.get('id') or 'file')[:8]}"
    cleaned = _WIN_FORBIDDEN_RE.sub("_", raw_name).strip(" .")
    return cleaned[:160] or f"resource_{str(row.get('id') or 'file')[:8]}"


def save_local_backup(
    backup_root: Path,
    segments: list[str],
    file_name: str,
    resource_id: str,
    data: bytes,
) -> Path:
    """Save a verified local backup copy without overwriting distinct files sharing a name."""
    target_dir = backup_root.joinpath(*segments)
    target_dir.mkdir(parents=True, exist_ok=True)
    candidate = target_dir / file_name
    if candidate.is_file():
        existing_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
        new_hash = hashlib.sha256(data).hexdigest()
        if existing_hash == new_hash:
            return candidate
        stem = candidate.stem
        suffix = candidate.suffix
        short_id = re.sub(r"[^A-Za-z0-9]", "", str(resource_id or ""))[:8] or "dup"
        candidate = target_dir / f"{stem}_{short_id}{suffix}"
    tmp = candidate.with_name(candidate.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, candidate)
    return candidate


def get_unishare_status(*, work_dir: Path | None = None) -> dict[str, Any]:
    """Return non-secret configuration & readiness diagnostics for UniShare automation."""
    cfg = get_unishare_config(work_dir)
    secret_ok = bool(cfg["client_secret_path"] and Path(cfg["client_secret_path"]).is_file())
    token_ok = Path(cfg["token_path"]).is_file()
    cache_ok = Path(cfg["folder_cache_path"]).is_file()
    return {
        "ok": True,
        "supabase_url": cfg["supabase_url"],
        "supabase_key_configured": bool(cfg["service_key"]),
        "bucket": cfg["bucket"],
        "drive_client_secret_configured": secret_ok,
        "drive_oauth_token_ready": token_ok,
        "folder_cache_present": cache_ok,
        "backup_dir": cfg["backup_dir"],
        "ready_for_check_pending": bool(cfg["supabase_url"] and cfg["service_key"]),
        "ready_for_archive": bool(cfg["supabase_url"] and cfg["service_key"] and (token_ok or secret_ok)),
    }


def check_pending(
    *,
    limit: int = 30,
    supabase: SupabaseRestClient | None = None,
    work_dir: Path | None = None,
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Read-only inspection of all pending UniShare uploads (Magic Bytes + local dedup + snippet)."""
    cfg = get_unishare_config(work_dir)
    backup_root = Path(backup_dir or cfg["backup_dir"]).expanduser().resolve()
    hash_index = sync_backup_dir_index(backup_root, Path(cfg["hash_index_path"]))
    batch_fh: dict[str, dict[str, Any]] = {}
    batch_th: dict[str, dict[str, Any]] = {}
    owns_client = supabase is None
    sb = supabase or SupabaseRestClient(cfg["supabase_url"], cfg["service_key"], bucket=cfg["bucket"])
    try:
        filieres = sb.fetch_filieres_map()
        remote_ok = False
        try:
            if hasattr(sb, "fetch_active_file_hashes"):
                remote_hashes = sb.fetch_active_file_hashes()
                remote_ok = True
            else:
                remote_hashes = {}
        except Exception:
            remote_hashes = {}
        hash_index = merge_remote_hashes(hash_index, remote_hashes, remote_authoritative=remote_ok)
        rows = sb.fetch_pending_resources(limit=limit)
        items: list[dict[str, Any]] = []
        counts = {"ok": 0, "warn": 0, "suspicious": 0}

        for row in rows:
            cycle, spec, sem, subj, cat = resolve_hierarchy(row, filieres)
            file_path = row.get("file_path")
            ext_url = row.get("external_url")
            fname = _safe_filename(row) if file_path else ""
            dup_info: dict[str, Any] | None = None
            file_hash = ""
            text_hash = ""

            if file_path:
                try:
                    raw_bytes = sb.download_storage_file(str(file_path))
                    report = inspect_file_bytes(raw_bytes, file_name=fname)
                    file_hash = compute_file_hash(raw_bytes)
                    text_hash = compute_text_hash(str(report.get("review_excerpt") or report.get("snippet") or ""))
                    dup_info = find_duplicate(
                        file_hash=file_hash,
                        text_hash=text_hash,
                        index=hash_index,
                        batch_file_hashes=batch_fh,
                        batch_text_hashes=batch_th,
                        exclude_resource_id=str(row.get("id") or ""),
                    )
                    if dup_info:
                        flags = list(report.get("flags") or [])
                        flags.append(dup_info["kind"])
                        report["flags"] = flags
                        if dup_info["kind"] == "exact_duplicate":
                            report["verdict"] = "suspicious"
                        elif report.get("verdict") == "ok":
                            report["verdict"] = "warn"
                    else:
                        batch_meta = {"source": "pending_batch", "resource_id": str(row.get("id") or ""), "title": str(row.get("title") or ""), "file_name": fname}
                        if file_hash:
                            batch_fh[file_hash] = batch_meta
                        if text_hash:
                            batch_th[text_hash] = batch_meta
                except Exception as exc:
                    report = {
                        "magic_ok": False,
                        "detected_type": "download_error",
                        "pages": 0,
                        "snippet": "",
                        "verdict": "suspicious",
                        "flags": [f"download_failed:{type(exc).__name__}"],
                    }
            elif ext_url:
                report = inspect_external_url(str(ext_url), category=cat)
            else:
                report = {
                    "magic_ok": False,
                    "detected_type": "missing",
                    "pages": 0,
                    "snippet": "",
                    "verdict": "suspicious",
                    "flags": ["no_file_or_url"],
                }

            verdict = str(report.get("verdict") or "warn")
            counts[verdict] = counts.get(verdict, 0) + 1
            item_rec: dict[str, Any] = {
                "id": str(row.get("id") or ""),
                "title": str(row.get("title") or ""),
                "category": cat,
                "cycle": cycle,
                "filiere": spec,
                "semester": sem,
                "subject": subj,
                "file_name": fname,
                "file_size": row.get("file_size"),
                "file_hash": file_hash or None,
                "external_url": ext_url,
                "created_at": row.get("created_at"),
                **report,
            }
            if dup_info:
                item_rec["duplicate_of"] = dup_info["match"]
            items.append(item_rec)

        log_background_event(
            "unishare",
            "check_pending",
            ok=True,
            detail=f"pending={len(items)} ok={counts['ok']} warn={counts['warn']} suspicious={counts['suspicious']}",
            work_dir=work_dir,
        )
        if not items:
            msg = "لا توجد ملفات جديدة معلّقة (pending) في UniShare حالياً."
        else:
            msg = (
                f"يوجد {len(items)} ملف/مورد معلّق في UniShare: "
                f"{counts['ok']} سليم، {counts['warn']} يحتاج انتباهاً، {counts['suspicious']} مشبوه/تالف."
            )
        return {
            "ok": True,
            "pending_count": len(items),
            "summary_counts": counts,
            "items": items,
            "message": msg,
        }
    finally:
        if owns_client:
            sb.close()


def archive_approved(
    *,
    min_files: int = 50,
    force: bool = False,
    dry_run: bool = False,
    limit: int = 200,
    supabase: SupabaseRestClient | None = None,
    drive: GoogleDriveArchiveClient | None = None,
    work_dir: Path | None = None,
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Archive approved staged Supabase resources to Local Backup + Google Drive, then clean Staging."""
    cfg = get_unishare_config(work_dir)
    backup_root = Path(backup_dir or cfg["backup_dir"]).expanduser().resolve()
    owns_sb = supabase is None
    sb = supabase or SupabaseRestClient(cfg["supabase_url"], cfg["service_key"], bucket=cfg["bucket"])
    drv = drive or GoogleDriveArchiveClient(
        client_secret_path=cfg["client_secret_path"],
        token_path=cfg["token_path"],
        folder_cache_path=cfg["folder_cache_path"],
    )

    try:
        filieres = sb.fetch_filieres_map()
        rows = sb.fetch_approved_staged_resources(limit=limit)
        eligible_count = len(rows)

        if not force and eligible_count < max(1, int(min_files)):
            return {
                "ok": True,
                "eligible_count": eligible_count,
                "min_files": int(min_files),
                "archived_count": 0,
                "skipped_below_threshold": True,
                "dry_run": bool(dry_run),
                "archived": [],
                "failed": [],
                "backup_dir": str(backup_root),
                "message": f"عدد الملفات المعتمدة الجاهزة للأرشفة حالياً هو {eligible_count} فقط (الحد المطلوب {min_files}). استخدم --force للتشغيل الفوري.",
            }

        if dry_run:
            preview = [
                {
                    "id": str(r.get("id") or ""),
                    "title": str(r.get("title") or ""),
                    "file_name": _safe_filename(r),
                    "target_folder": "/".join(["UniShare_Archive", *resolve_hierarchy(r, filieres)]),
                }
                for r in rows
            ]
            return {
                "ok": True,
                "eligible_count": eligible_count,
                "archived_count": 0,
                "skipped_below_threshold": False,
                "dry_run": True,
                "preview": preview,
                "failed": [],
                "backup_dir": str(backup_root),
                "message": f"[معاينة فقط] سيتم أرشفة {eligible_count} ملف إلى الباك أب المحلي وGoogle Drive.",
            }

        archived_items: list[dict[str, Any]] = []
        failed_items: list[dict[str, Any]] = []

        for row in rows:
            rid = str(row.get("id") or "")
            file_path = str(row.get("file_path") or "").strip()
            segments = resolve_hierarchy(row, filieres)
            fname = _safe_filename(row)

            try:
                # Step 1: Download from private Supabase Storage staging bucket
                data = sb.download_storage_file(file_path)
                if not data:
                    raise ValueError("Downloaded 0 bytes from Supabase Storage.")

                # Step 2: Save organized local backup on PC first & record SHA-256/text_hash in dedup index
                local_path = save_local_backup(backup_root, segments, fname, rid, data)
                computed_fh = compute_file_hash(data)
                try:
                    rel_backup = str(local_path.relative_to(backup_root)).replace("\\", "/")
                    record_archived_hashes(
                        Path(cfg["hash_index_path"]),
                        rel_path=rel_backup,
                        file_name=local_path.name,
                        resource_id=rid,
                        data=data,
                    )
                except Exception:
                    pass

                # Step 3: Upload to Google Drive under UniShare_Archive/{cycle}/{filiere}/{semester}/{subject}/{category}/
                # and enable Anyone with the link (Reader)
                drive_res = drv.upload_public_file(
                    folder_segments=segments,
                    file_name=local_path.name,
                    data=data,
                )
                view_url = drive_res["view_url"]

                # Step 4: Single atomic PATCH (external_url = drive_url, file_path = NULL, plus backfill file_hash if absent)
                # Respects `resources_file_or_link` XOR CHECK constraint!
                backfill_hash = None if row.get("file_hash") else computed_fh
                try:
                    sb.mark_resource_archived(rid, view_url, file_hash=backfill_hash)
                except TypeError:
                    sb.mark_resource_archived(rid, view_url)

                # Step 5: ONLY after DB update succeeded, delete temp object from Supabase Storage
                storage_deleted = False
                cleanup_warning = ""
                try:
                    storage_deleted = sb.delete_storage_file(file_path)
                except Exception as del_exc:
                    cleanup_warning = f"storage_delete_failed:{type(del_exc).__name__}: {del_exc}"

                rec: dict[str, Any] = {
                    "id": rid,
                    "title": str(row.get("title") or ""),
                    "file_name": local_path.name,
                    "local_backup": str(local_path),
                    "drive_file_id": drive_res["file_id"],
                    "external_url": view_url,
                    "storage_deleted": storage_deleted,
                }
                if cleanup_warning:
                    rec["warning"] = cleanup_warning
                archived_items.append(rec)
            except Exception as exc:
                failed_items.append({
                    "id": rid,
                    "title": str(row.get("title") or ""),
                    "file_path": file_path,
                    "error": f"{type(exc).__name__}: {exc}",
                })

        log_background_event(
            "unishare",
            "archive_approved",
            ok=(len(failed_items) == 0),
            detail=f"eligible={eligible_count} archived={len(archived_items)} failed={len(failed_items)}",
            work_dir=work_dir,
        )
        msg = f"تمت أرشفة {len(archived_items)} من أصل {eligible_count} ملف إلى الباك أب المحلي وGoogle Drive."
        if failed_items:
            msg += f" تعذّر أرشفة {len(failed_items)} ملف (لم تُحذف من Supabase حفاظاً عليها)."

        return {
            "ok": len(failed_items) == 0 or len(archived_items) > 0,
            "eligible_count": eligible_count,
            "archived_count": len(archived_items),
            "skipped_below_threshold": False,
            "dry_run": False,
            "archived": archived_items,
            "failed": failed_items,
            "backup_dir": str(backup_root),
            "message": msg,
        }
    finally:
        if owns_sb:
            sb.close()
