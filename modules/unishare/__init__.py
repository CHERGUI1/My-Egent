"""UniShare local automation package for J.A.R.V.I.S.

Provides:
- `check_pending`: Read-only Magic Bytes + local/Supabase dedup inspection.
- `review_pending`: Catalog-grounded Smart AI Review against live `public.subjects`.
- `apply_review_decision`: Owner-authorized approve/reject + validated metadata patch.
- `plan_folder` / `edit_plan_item` / `publish_plan`: Bulk local folder scan, single HUD card review, and direct publish.
- `archive_approved`: Atomic/idempotent archival pipeline (Supabase Storage -> Backup -> Drive -> DB -> Storage cleanup).
- `cli`: Standalone JSON CLI (`python -m modules.unishare.cli <command> --json`).
"""
from __future__ import annotations

from modules.unishare.archiver import archive_approved, check_pending, get_unishare_status
from modules.unishare.bulk_uploader import edit_plan_item, get_current_plan, plan_folder, publish_plan
from modules.unishare.reviewer import apply_review_decision, review_pending

__all__ = [
    "check_pending",
    "review_pending",
    "apply_review_decision",
    "plan_folder",
    "get_current_plan",
    "edit_plan_item",
    "publish_plan",
    "archive_approved",
    "get_unishare_status",
]
