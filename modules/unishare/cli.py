"""Standalone CLI for UniShare local automation (`python -m modules.unishare.cli`)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Ensure .env is loaded when invoked standalone from PowerShell or Task Scheduler
try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent.parent / ".env")
except Exception:
    pass

from modules.unishare.archiver import archive_approved, check_pending, get_unishare_status
from modules.unishare.bulk_uploader import edit_plan_item, get_current_plan, list_catalog, plan_folder, publish_plan
from modules.unishare.client import GoogleDriveArchiveClient, get_unishare_config
from modules.unishare.reviewer import apply_review_decision, review_pending


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(payload.get("message") or json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m modules.unishare.cli",
        description="UniShare local moderation & Google Drive archival CLI for J.A.R.V.I.S.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Check UniShare config, Drive OAuth, and backup readiness.")
    p_status.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_cat = sub.add_parser("list-catalog", help="List live UniShare filieres & subjects (with shared_group) from Supabase.")
    p_cat.add_argument("--cycle", dest="cycle_id", default=None, help="Filter by cycle (deust|licence|master).")
    p_cat.add_argument("--filiere", dest="specialization_id", default=None, help="Filter by specialization_id slug.")
    p_cat.add_argument("--semester", dest="semester_id", default=None, help="Filter by semester (S1..S6).")
    p_cat.add_argument("--query", default=None, help="Search substring across module IDs/names.")
    p_cat.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_auth = sub.add_parser("auth-drive", help="Run one-time Google Drive OAuth login and create UniShare_Archive root.")
    p_auth.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_chk = sub.add_parser("check-pending", help="Read-only Magic Bytes & snippet inspection of pending uploads.")
    p_chk.add_argument("--limit", type=int, default=30, help="Max pending rows to inspect (default 30).")
    p_chk.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_rev = sub.add_parser("review-pending", help="Smart catalog-grounded AI review of pending uploads (read-only).")
    p_rev.add_argument("--limit", type=int, default=20, help="Max pending rows to review (default 20).")
    p_rev.add_argument("--no-ai", action="store_true", help="Skip Gemini call and use local signals only.")
    p_rev.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_app = sub.add_parser("apply-review", help="Apply explicit approve/reject decision and optional metadata fixes.")
    p_app.add_argument("--id", required=True, dest="resource_id", help="Supabase resource UUID.")
    p_app.add_argument("--decision", required=True, choices=["approve", "reject"], help="Decision to apply.")
    p_app.add_argument("--title", default=None, help="Optional corrected title.")
    p_app.add_argument("--category", default=None, help="Optional corrected category (courses|td|exams|youtube).")
    p_app.add_argument("--filiere", dest="specialization_id", default=None, help="Optional corrected specialization_id slug.")
    p_app.add_argument("--semester", dest="semester_id", default=None, help="Optional corrected semester_id (S1..S6).")
    p_app.add_argument("--subject", dest="subject_id", default=None, help="Optional corrected subject_id slug.")
    p_app.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_plan = sub.add_parser("plan-folder", help="Scan & classify a local folder of files into a numbered upload plan (read-only).")
    p_plan.add_argument("folder", help="Path to local folder containing PDFs/Office/images.")
    p_plan.add_argument("--filiere", dest="preferred_filiere", default=None, help="Optional preferred filiere slug for shared_group modules.")
    p_plan.add_argument("--limit", type=int, default=60, help="Max files to inspect (default 60).")
    p_plan.add_argument("--no-ai", action="store_true", help="Skip Gemini classification and use local signals only.")
    p_plan.add_argument("--no-card", action="store_true", help="Do not display the Desktop HUD summary card.")
    p_plan.add_argument("--no-quarantine", action="store_true", help="Do not move missing-catalog (S2/S4) files into _UniShare_En_Attente.")
    p_plan.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_show = sub.add_parser("show-plan", help="Show the currently saved bulk folder upload plan.")
    p_show.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_edit = sub.add_parser("edit-plan", help="Edit one numbered item (#N) inside the saved bulk upload plan.")
    p_edit.add_argument("--num", required=True, type=int, help="1-based item number in the plan.")
    p_edit.add_argument("--status", default=None, choices=["ready", "needs_review", "rejected"], help="Optional new status.")
    p_edit.add_argument("--title", default=None, help="Optional corrected title.")
    p_edit.add_argument("--category", default=None, help="Optional corrected category (courses|td|exams).")
    p_edit.add_argument("--filiere", dest="specialization_id", default=None, help="Optional corrected specialization_id slug.")
    p_edit.add_argument("--semester", dest="semester_id", default=None, help="Optional corrected semester (S1..S6).")
    p_edit.add_argument("--subject", dest="subject_id", default=None, help="Optional corrected subject_id slug.")
    p_edit.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_pub = sub.add_parser("publish-plan", help="Publish approved plan items directly to Local Backup + Drive + Supabase.")
    p_pub.add_argument("--mode", default="ready", choices=["ready", "all_non_rejected"], help="Which bucket to publish (default ready).")
    p_pub.add_argument("--ids", default="", help="Comma-separated item numbers to publish (e.g. 1,2,3,6).")
    p_pub.add_argument("--exclude", default="", help="Comma-separated item numbers to exclude (e.g. 7).")
    p_pub.add_argument("--dry-run", action="store_true", help="Preview publish targets without uploading or inserting.")
    p_pub.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_arc = sub.add_parser("archive-approved", help="Backup + archive approved staged resources to Google Drive.")
    p_arc.add_argument("--min-files", type=int, default=50, help="Minimum approved files required unless --force (default 50).")
    p_arc.add_argument("--force", action="store_true", help="Archive immediately even if below --min-files.")
    p_arc.add_argument("--dry-run", action="store_true", help="Preview eligible files and target paths without mutating anything.")
    p_arc.add_argument("--limit", type=int, default=200, help="Max approved rows per batch (default 200).")
    p_arc.add_argument("--backup-dir", type=str, default="", help="Override local backup directory.")
    p_arc.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    args = parser.parse_args(argv)

    try:
        if args.command == "status":
            res = get_unishare_status()
        elif args.command == "list-catalog":
            res = list_catalog(
                cycle_id=args.cycle_id,
                specialization_id=args.specialization_id,
                semester_id=args.semester_id,
                query=args.query,
            )
        elif args.command == "auth-drive":
            cfg = get_unishare_config()
            drv = GoogleDriveArchiveClient(
                client_secret_path=cfg["client_secret_path"],
                token_path=cfg["token_path"],
                folder_cache_path=cfg["folder_cache_path"],
            )
            root_id = drv.ensure_folder_path([])
            res = {
                "ok": True,
                "root_folder": "UniShare_Archive",
                "root_folder_id": root_id,
                "token_path": cfg["token_path"],
                "message": f"✅ تم ربط Google Drive بنجاح وإنشاء/التحقق من مجلد UniShare_Archive (id={root_id}).",
            }
        elif args.command == "check-pending":
            res = check_pending(limit=args.limit)
        elif args.command == "review-pending":
            res = review_pending(limit=args.limit, use_ai=not bool(args.no_ai))
        elif args.command == "apply-review":
            res = apply_review_decision(
                args.resource_id,
                args.decision,
                title=args.title,
                category=args.category,
                specialization_id=args.specialization_id,
                semester_id=args.semester_id,
                subject_id=args.subject_id,
            )
        elif args.command == "plan-folder":
            res = plan_folder(
                args.folder,
                preferred_filiere=args.preferred_filiere,
                max_files=args.limit,
                use_ai=not bool(args.no_ai),
                show_card=not bool(args.no_card),
                auto_quarantine_missing=not bool(args.no_quarantine),
            )
        elif args.command == "show-plan":
            res = get_current_plan()
        elif args.command == "edit-plan":
            res = edit_plan_item(
                args.num,
                status=args.status,
                title=args.title,
                category=args.category,
                specialization_id=args.specialization_id,
                semester_id=args.semester_id,
                subject_id=args.subject_id,
            )
        elif args.command == "publish-plan":
            inc = [int(x.strip()) for x in args.ids.split(",") if x.strip().isdigit()] or None
            exc = [int(x.strip()) for x in args.exclude.split(",") if x.strip().isdigit()] or None
            res = publish_plan(
                mode=args.mode,
                item_numbers=inc,
                exclude_numbers=exc,
                dry_run=bool(args.dry_run),
            )
        elif args.command == "archive-approved":
            res = archive_approved(
                min_files=args.min_files,
                force=bool(args.force),
                dry_run=bool(args.dry_run),
                limit=args.limit,
                backup_dir=args.backup_dir or None,
            )
        else:
            res = {"ok": False, "error": f"Unknown command: {args.command}"}
    except Exception as exc:
        res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        _emit(res, getattr(args, "as_json", False))
        return 1

    _emit(res, getattr(args, "as_json", False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
