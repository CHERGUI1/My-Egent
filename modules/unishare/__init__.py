"""UniShare local automation package for J.A.R.V.I.S.

Provides:
- `check_pending`: Read-only Magic Bytes + local content inspection for pending uploads.
- `review_pending`: Catalog-grounded Smart AI Review against live `public.subjects`.
- `apply_review_decision`: Owner-authorized approve/reject + validated metadata patch.
- `archive_approved`: Atomic/idempotent pipeline (Supabase Storage -> Local Backup ->
  Google Drive `drive.file` -> Single PATCH DB update -> Storage cleanup).
- `cli`: Standalone JSON CLI (`python -m modules.unishare.cli <command> --json`).
"""
from __future__ import annotations

from modules.unishare.archiver import archive_approved, check_pending, get_unishare_status
from modules.unishare.reviewer import apply_review_decision, review_pending

__all__ = [
    "check_pending",
    "review_pending",
    "apply_review_decision",
    "archive_approved",
    "get_unishare_status",
]
