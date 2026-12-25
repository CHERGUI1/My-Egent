from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image
from pypdf import PdfWriter

from modules.core import tool_router
from modules.unishare import archiver, cli, inspector
import tools


def _make_minimal_pdf_bytes() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_minimal_png_bytes() -> bytes:
    img = Image.new("RGB", (240, 180), (20, 30, 60))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_minimal_pptx_bytes(slide_text: str = "Thermodynamique Chapitre 1") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ppt/presentation.xml", "<p:presentation xmlns:p='http://schemas.openxmlformats.org/presentationml/2006/main'/>")
        zf.writestr(
            "ppt/slides/slide1.xml",
            f"<p:sld xmlns:p='http://schemas.openxmlformats.org/presentationml/2006/main' xmlns:a='http://schemas.openxmlformats.org/drawingml/2006/main'>"
            f"<a:t>{slide_text}</a:t></p:sld>",
        )
    return buf.getvalue()


def test_inspector_magic_bytes_and_security_blocks() -> None:
    # 1. Valid PDF (blank page -> magic_ok=True, warn because scanned_no_text)
    pdf_rep = inspector.inspect_file_bytes(_make_minimal_pdf_bytes(), "cours1.pdf")
    assert pdf_rep["magic_ok"] is True
    assert pdf_rep["detected_type"] == "pdf"
    assert pdf_rep["pages"] == 1
    assert pdf_rep["verdict"] == "warn"

    # 2. Fake .pdf containing Windows PE executable -> strictly suspicious!
    exe_rep = inspector.inspect_file_bytes(b"MZ\x90\x00\x03\x00FAKE_EXE_PAYLOAD", "cours_malicious.pdf")
    assert exe_rep["magic_ok"] is False
    assert exe_rep["verdict"] == "suspicious"
    assert "executable_or_script_blocked" in exe_rep["flags"]

    # 3. Fake .pdf containing HTML -> suspicious!
    html_rep = inspector.inspect_file_bytes(b"<!DOCTYPE html><html><body>Phishing</body></html>", "td1.pdf")
    assert html_rep["magic_ok"] is False
    assert html_rep["verdict"] == "suspicious"

    # 4. Valid PNG & PPTX
    png_rep = inspector.inspect_file_bytes(_make_minimal_png_bytes(), "schema.png")
    assert png_rep["magic_ok"] is True and png_rep["verdict"] == "ok" and png_rep["dimensions"] == "240x180"

    pptx_rep = inspector.inspect_file_bytes(_make_minimal_pptx_bytes("Mecanique des fluides"), "slides.pptx")
    assert pptx_rep["magic_ok"] is True and pptx_rep["verdict"] == "ok"
    assert "Mecanique des fluides" in pptx_rep["snippet"]

    # 5. Extension mismatch (PNG disguised as .pdf)
    mis_rep = inspector.inspect_file_bytes(_make_minimal_png_bytes(), "fake.pdf")
    assert mis_rep["magic_ok"] is False and mis_rep["verdict"] == "suspicious"

    # 6. External YouTube URL checks
    yt_ok = inspector.inspect_external_url("https://www.youtube.com/watch?v=abc123", category="youtube")
    assert yt_ok["verdict"] == "ok"
    yt_bad = inspector.inspect_external_url("https://example.com/file", category="youtube")
    assert yt_bad["verdict"] == "warn"


class _FakeSupabase:
    def __init__(self, *, pending: list[dict[str, Any]] | None = None, approved: list[dict[str, Any]] | None = None, files: dict[str, bytes] | None = None, fail_patch_ids: set[str] | None = None) -> None:
        self._pending = pending or []
        self._approved = approved or []
        self._files = files or {}
        self._fail_patch_ids = fail_patch_ids or set()
        self.events: list[tuple[str, Any]] = []

    def fetch_filieres_map(self) -> dict[str, dict[str, Any]]:
        return {
            "mip": {"id": "mip", "cycle_id": "deust", "name": "MIP"},
            "ge-gm": {"id": "ge-gm", "cycle_id": "deust", "name": "GE/GM"},
        }

    def fetch_pending_resources(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return self._pending[:limit]

    def fetch_approved_staged_resources(self, *, limit: int = 200) -> list[dict[str, Any]]:
        return self._approved[:limit]

    def download_storage_file(self, file_path: str) -> bytes:
        self.events.append(("download", file_path))
        return self._files[file_path]

    def mark_resource_archived(self, resource_id: str, external_url: str) -> dict[str, Any]:
        self.events.append(("patch_db", resource_id, external_url))
        if resource_id in self._fail_patch_ids:
            raise RuntimeError("DB constraint failed")
        return {"id": resource_id, "external_url": external_url, "file_path": None}

    def delete_storage_file(self, file_path: str) -> bool:
        self.events.append(("delete_storage", file_path))
        return True

    def close(self) -> None:
        pass


class _FakeDrive:
    def __init__(self) -> None:
        self.uploads: list[dict[str, Any]] = []

    def upload_public_file(self, *, folder_segments: list[str], file_name: str, data: bytes) -> dict[str, str]:
        fid = f"drive_{len(self.uploads) + 1}"
        self.uploads.append({"folder_segments": folder_segments, "file_name": file_name, "size": len(data)})
        return {"file_id": fid, "folder_id": "fld_leaf", "view_url": f"https://drive.google.com/file/d/{fid}/view"}


def test_check_pending_is_readonly_and_resolves_cycle(tmp_path: Path) -> None:
    pptx_data = _make_minimal_pptx_bytes("Cours Analyse 1")
    sb = _FakeSupabase(
        pending=[
            {
                "id": "res-1",
                "title": "Cours Analyse 1",
                "category": "courses",
                "specialization_id": "mip",
                "semester_id": "S1",
                "subject_id": "analyse-1",
                "file_path": "pending/analyse1.pptx",
                "external_url": None,
                "file_name": "analyse1.pptx",
                "file_size": len(pptx_data),
                "status": "pending",
            },
            {
                "id": "res-2",
                "title": "Fake Virus",
                "category": "exams",
                "specialization_id": "ge-gm",
                "semester_id": "S3",
                "subject_id": "thermodynamique",
                "file_path": "pending/bad.pdf",
                "external_url": None,
                "file_name": "bad.pdf",
                "file_size": 12,
                "status": "pending",
            },
        ],
        files={
            "pending/analyse1.pptx": pptx_data,
            "pending/bad.pdf": b"MZ\x90\x00MALWARE",
        },
    )
    res = archiver.check_pending(supabase=sb, work_dir=tmp_path)
    assert res["ok"] is True
    assert res["pending_count"] == 2
    assert res["summary_counts"]["ok"] == 1
    assert res["summary_counts"]["suspicious"] == 1
    assert res["items"][0]["cycle"] == "deust"
    # Strictly read-only: never patches DB or deletes storage!
    assert all(ev[0] == "download" for ev in sb.events)


def test_archive_approved_threshold_atomic_order_and_failure_safety(tmp_path: Path) -> None:
    pdf_a = _make_minimal_pdf_bytes()
    pdf_b = _make_minimal_pdf_bytes() + b"\n%second"
    rows = [
        {
            "id": "11111111-aaaa",
            "title": "TD1 Thermo",
            "category": "td",
            "specialization_id": "ge-gm",
            "semester_id": "S3",
            "subject_id": "thermodynamique",
            "file_path": "staged/td1.pdf",
            "external_url": None,
            "file_name": "td1.pdf",
            "status": "approved",
        },
        {
            "id": "22222222-bbbb",
            "title": "TD1 Thermo (fail DB)",
            "category": "td",
            "specialization_id": "ge-gm",
            "semester_id": "S3",
            "subject_id": "thermodynamique",
            "file_path": "staged/td1_fail.pdf",
            "external_url": None,
            "file_name": "td1.pdf",  # intentional filename collision test!
            "status": "approved",
        },
    ]
    files = {"staged/td1.pdf": pdf_a, "staged/td1_fail.pdf": pdf_b}

    # 1. Below threshold without force -> skipped cleanly
    sb_skip = _FakeSupabase(approved=rows, files=files)
    drv_skip = _FakeDrive()
    skipped = archiver.archive_approved(min_files=50, force=False, supabase=sb_skip, drive=drv_skip, work_dir=tmp_path, backup_dir=tmp_path / "backup")
    assert skipped["skipped_below_threshold"] is True
    assert skipped["archived_count"] == 0
    assert sb_skip.events == []

    # 2. Dry-run previews exact hierarchy without touching Drive/DB/backup
    dry = archiver.archive_approved(force=True, dry_run=True, supabase=sb_skip, drive=drv_skip, work_dir=tmp_path, backup_dir=tmp_path / "backup")
    assert dry["dry_run"] is True
    assert dry["preview"][0]["target_folder"] == "UniShare_Archive/deust/ge-gm/S3/thermodynamique/td"
    assert drv_skip.uploads == []

    # 3. Real run with force=True where resource #2 fails DB PATCH:
    #    - Resource #1 succeeds in exact order: download -> backup -> Drive -> patch_db -> delete_storage
    #    - Resource #2 NEVER deletes from Supabase Storage when patch_db fails!
    sb_real = _FakeSupabase(approved=rows, files=files, fail_patch_ids={"22222222-bbbb"})
    drv_real = _FakeDrive()
    backup_dir = tmp_path / "backup"
    out = archiver.archive_approved(force=True, supabase=sb_real, drive=drv_real, work_dir=tmp_path, backup_dir=backup_dir)

    assert out["archived_count"] == 1
    assert len(out["failed"]) == 1 and out["failed"][0]["id"] == "22222222-bbbb"

    # Local backups exist for BOTH without overwriting each other!
    b1 = backup_dir / "deust" / "ge-gm" / "S3" / "thermodynamique" / "td" / "td1.pdf"
    b2 = backup_dir / "deust" / "ge-gm" / "S3" / "thermodynamique" / "td" / "td1_22222222.pdf"
    assert b1.is_file() and b1.read_bytes() == pdf_a
    assert b2.is_file() and b2.read_bytes() == pdf_b

    # Strict atomic order for resource #1, and NO delete_storage for failed resource #2!
    assert sb_real.events == [
        ("download", "staged/td1.pdf"),
        ("patch_db", "11111111-aaaa", "https://drive.google.com/file/d/drive_1/view"),
        ("delete_storage", "staged/td1.pdf"),
        ("download", "staged/td1_fail.pdf"),
        ("patch_db", "22222222-bbbb", "https://drive.google.com/file/d/drive_2/view"),
    ]


def test_cli_status_json_and_jarvis_tool_router(capsys: Any) -> None:
    rc = cli.main(["status", "--json"])
    assert rc == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["ok"] is True
    assert "backup_dir" in captured

    assert "unishare_manager" in tools._VOICE_TOOL_NAMES
    all_decls = tools.TOOL_DECLARATIONS[0]["function_declarations"]
    r = tool_router.route_tools("يا جارفيس افحص الملفات المعلقة في يونيشير", all_decls)
    assert "unishare_manager" in r.allowed

    # Verify both modern sb_secret_ keys and legacy JWT service_role keys produce valid headers
    from modules.unishare.client import SupabaseRestClient

    c_new = SupabaseRestClient("https://example.supabase.co", "sb_secret_test123")
    assert c_new._headers() == {"apikey": "sb_secret_test123"}
    c_new.close()

    c_old = SupabaseRestClient("https://example.supabase.co", "eyJ.legacy.jwt")
    assert c_old._headers() == {"apikey": "eyJ.legacy.jwt", "Authorization": "Bearer eyJ.legacy.jwt"}
    c_old.close()
