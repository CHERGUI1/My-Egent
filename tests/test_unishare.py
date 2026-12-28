from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image
from pypdf import PdfWriter

from modules.core import tool_router
from modules.unishare import archiver, bulk_uploader, cli, dedup, inspector, reviewer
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


def test_local_signals_and_scanned_pdf_slicer() -> None:
    sig = inspector.extract_local_signals(
        "Université Abdelmalek Essaadi - FST Tanger\nModule: Mécanique des Solides S3\nPr. Benali\nExamen Session Normale 2020/2021",
        file_name="exam_meca.pdf",
    )
    assert sig["detected_year"] == "2020-2021"
    assert sig["detected_semester"] == "S3"
    assert sig["detected_professor"] == "Benali"
    assert sig["category_hint"] == "exams"

    # Build a 6-page blank (scanned) PDF and verify slicer cuts it to 3 pages
    w = PdfWriter()
    for _ in range(6):
        w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    sliced = inspector.slice_pdf_pages(buf.getvalue(), max_pages=3)
    from pypdf import PdfReader
    assert len(PdfReader(io.BytesIO(sliced)).pages) == 3


def test_smart_reviewer_detects_mismatches_handles_scanned_pdf_and_validates_apply(tmp_path: Path) -> None:
    pptx_meca = _make_minimal_pptx_bytes("Mécanique des Solides — Examen 2020-2021 Pr. Alami S2")
    scanned_pdf = _make_minimal_pdf_bytes()

    class _ReviewSupabase(_FakeSupabase):
        def fetch_subjects_catalog(self) -> list[dict[str, Any]]:
            return [
                {"id": "analyse-1", "name": "Analyse 1", "cycle_id": "deust", "specialization_id": "mip", "semester_id": "S1"},
                {"id": "mecanique-du-solide", "name": "Mécanique du Solide", "cycle_id": "deust", "specialization_id": "ge-gm", "semester_id": "S2"},
            ]

        def update_resource_review(self, resource_id: str, updates: dict[str, Any]) -> dict[str, Any]:
            self.events.append(("review_patch", resource_id, updates))
            return {"id": resource_id, **updates}

    sb = _ReviewSupabase(
        pending=[
            {
                "id": "r-mismatch",
                "title": "cc 2025",
                "category": "courses",
                "specialization_id": "mip",
                "semester_id": "S1",
                "subject_id": "analyse-1",
                "file_path": "pending/meca.pptx",
                "external_url": None,
                "file_name": "meca.pptx",
                "status": "pending",
            },
            {
                "id": "r-scanned",
                "title": "Examen Analyse",
                "category": "exams",
                "specialization_id": "mip",
                "semester_id": "S1",
                "subject_id": "analyse-1",
                "file_path": "pending/scan.pdf",
                "external_url": None,
                "file_name": "scan.pdf",
                "status": "pending",
            },
            {
                "id": "r-malware",
                "title": "Cours",
                "category": "courses",
                "specialization_id": "mip",
                "semester_id": "S1",
                "subject_id": "analyse-1",
                "file_path": "pending/evil.pdf",
                "external_url": None,
                "file_name": "evil.pdf",
                "status": "pending",
            },
        ],
        files={
            "pending/meca.pptx": pptx_meca,
            "pending/scan.pdf": scanned_pdf,
            "pending/evil.pdf": b"MZ\x90\x00MALWARE",
        },
    )

    ai_calls: list[dict[str, Any]] = []

    def fake_ai(prompt: str, *, attachment_bytes: bytes | None = None, attachment_mime: str = "") -> str:
        ai_calls.append({"has_attachment": attachment_bytes is not None, "mime": attachment_mime})
        if attachment_mime == "application/pdf":
            return json.dumps({
                "detected_module": "Analyse 1",
                "suggested_specialization_id": "mip",
                "suggested_semester_id": "S1",
                "suggested_subject_id": "analyse-1",
                "suggested_category": "exams",
                "detected_year": "2024-2025",
                "detected_professor": None,
                "suggested_title": "Examen Analyse 1 (2024-2025)",
                "recommendation": "approve",
                "confidence": "high",
                "reason": "امتحان تحليل 1 واضح ومطابق.",
            })
        return json.dumps({
            "detected_module": "Mécanique du Solide",
            "suggested_specialization_id": "ge-gm",
            "suggested_semester_id": "S2",
            "suggested_subject_id": "mecanique-du-solide",
            "suggested_category": "exams",
            "detected_year": "2020-2021",
            "detected_professor": "Alami",
            "suggested_title": "Examen Mécanique du Solide (2020-2021)",
            "recommendation": "fix_and_approve",
            "confidence": "high",
            "reason": "مرفوع خطأً في Analyse 1 وهو امتحان Mécanique du Solide لسنة 2020-2021.",
        })

    res = reviewer.review_pending(supabase=sb, ai_fn=fake_ai, work_dir=tmp_path)
    assert res["ok"] is True
    assert res["pending_count"] == 3
    # Malware file skipped AI completely (only 2 LLM calls for 3 items!)
    assert len(ai_calls) == 2
    # Scanned PDF automatically sent native application/pdf attachment!
    assert ai_calls[1]["has_attachment"] is True and ai_calls[1]["mime"] == "application/pdf"

    r_mis = res["items"][0]["review"]
    assert r_mis["recommendation"] == "fix_and_approve"
    assert r_mis["suggested_subject_id"] == "mecanique-du-solide"
    assert any("wrong_subject" in m for m in r_mis["mismatches"])
    assert any("wrong_year" in m for m in r_mis["mismatches"])
    assert any("wrong_category" in m for m in r_mis["mismatches"])

    assert res["items"][2]["review"]["recommendation"] == "reject"

    # apply_review_decision rejects hallucinated slug before touching DB!
    bad_apply = reviewer.apply_review_decision(
        "r-mismatch", "approve", subject_id="nonexistent-slug", supabase=sb, work_dir=tmp_path
    )
    assert bad_apply["ok"] is False
    assert not any(ev[0] == "review_patch" for ev in sb.events)

    # apply_review_decision succeeds with validated catalog slugs!
    ok_apply = reviewer.apply_review_decision(
        "r-mismatch",
        "approve",
        title="Examen Mécanique du Solide (2020-2021)",
        category="exams",
        specialization_id="ge-gm",
        semester_id="S2",
        subject_id="mecanique-du-solide",
        supabase=sb,
        work_dir=tmp_path,
    )
    assert ok_apply["ok"] is True
    assert ok_apply["applied_updates"]["status"] == "approved"
    assert ok_apply["applied_updates"]["subject_id"] == "mecanique-du-solide"


def test_dedup_catches_renamed_exact_duplicate_and_recompressed_text_duplicate(tmp_path: Path) -> None:
    long_text = (
        "Universite Abdelmalek Essaadi FST Tanger Module Mecanique des Solides "
        "Chapitre 1 Cinematique du solide indeformable torseur cinematique vitesse et acceleration "
        "Exercice 1 Calcul du champ des vitesses dans un repere mobile"
    )
    orig_pptx = _make_minimal_pptx_bytes(long_text)
    # Different binary bytes (extra harmless XML comment inside zip) -> different SHA-256, SAME text_hash!
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ppt/presentation.xml", "<!-- recompressed --><p:presentation xmlns:p='http://schemas.openxmlformats.org/presentationml/2006/main'/>")
        zf.writestr(
            "ppt/slides/slide1.xml",
            f"<p:sld xmlns:p='http://schemas.openxmlformats.org/presentationml/2006/main' xmlns:a='http://schemas.openxmlformats.org/drawingml/2006/main'>"
            f"<a:t>{long_text}</a:t></p:sld>",
        )
    recompressed_pptx = buf.getvalue()
    assert orig_pptx != recompressed_pptx

    # Seed local UniShare_Backup with the original already-archived file
    backup_dir = tmp_path / "UniShare_Backup"
    archived_file = backup_dir / "deust" / "ge-gm" / "S2" / "mecanique-du-solide" / "courses" / "cours_meca_original.pptx"
    archived_file.parent.mkdir(parents=True, exist_ok=True)
    archived_file.write_bytes(orig_pptx)

    class _DedupSB(_FakeSupabase):
        def fetch_subjects_catalog(self) -> list[dict[str, Any]]:
            return [{"id": "mecanique-du-solide", "name": "Mécanique du Solide", "cycle_id": "deust", "specialization_id": "ge-gm", "semester_id": "S2"}]

    sb = _DedupSB(
        pending=[
            {
                "id": "dup-exact",
                "title": "Renamed Copy",
                "category": "courses",
                "specialization_id": "ge-gm",
                "semester_id": "S2",
                "subject_id": "mecanique-du-solide",
                "file_path": "pending/different_name_2026.pptx",
                "external_url": None,
                "file_name": "different_name_2026.pptx",
                "status": "pending",
            },
            {
                "id": "dup-recompressed",
                "title": "Recompressed Copy",
                "category": "courses",
                "specialization_id": "ge-gm",
                "semester_id": "S2",
                "subject_id": "mecanique-du-solide",
                "file_path": "pending/ilovepdf_compressed.pptx",
                "external_url": None,
                "file_name": "ilovepdf_compressed.pptx",
                "status": "pending",
            },
        ],
        files={
            "pending/different_name_2026.pptx": orig_pptx,
            "pending/ilovepdf_compressed.pptx": recompressed_pptx,
        },
    )

    ai_called = 0

    def fake_ai(_prompt: str, **_kw: Any) -> str:
        nonlocal ai_called
        ai_called += 1
        return json.dumps({
            "detected_module": "Mécanique du Solide",
            "suggested_specialization_id": "ge-gm",
            "suggested_semester_id": "S2",
            "suggested_subject_id": "mecanique-du-solide",
            "suggested_category": "courses",
            "suggested_title": "Cours Mécanique du Solide",
            "recommendation": "approve",
            "confidence": "high",
            "reason": "محتوى مطابق.",
        })

    rev = reviewer.review_pending(supabase=sb, ai_fn=fake_ai, work_dir=tmp_path, backup_dir=backup_dir)
    assert rev["ok"] is True
    # Exact duplicate rejected at ZERO LLM tokens (so AI was only called for the recompressed one!)
    assert ai_called == 1
    assert rev["items"][0]["review"]["recommendation"] == "reject"
    assert "exact_duplicate" in rev["items"][0]["review"]["mismatches"]
    assert "cours_meca_original.pptx" in rev["items"][0]["review"]["reason"]

    # Recompressed duplicate caught via text_hash and downgraded to manual_review!
    assert "possible_content_duplicate" in rev["items"][1]["review"]["mismatches"]
    assert rev["items"][1]["review"]["recommendation"] == "manual_review"


def test_shared_group_tronc_commun_does_not_flag_false_filiere_mismatch(tmp_path: Path) -> None:
    pptx_an1 = _make_minimal_pptx_bytes("Cours Analyse 1 MIP/GE-GM Chapitre 1 Nombres Reels")

    class _SharedSB(_FakeSupabase):
        def fetch_subjects_catalog(self) -> list[dict[str, Any]]:
            return [
                {"id": "analyse-1", "name": "Analyse 1", "cycle_id": "deust", "specialization_id": "mip", "semester_id": "S1", "shared_group": "deust-analyse-1"},
                {"id": "analyse-1", "name": "Analyse 1", "cycle_id": "deust", "specialization_id": "ge-gm", "semester_id": "S1", "shared_group": "deust-analyse-1"},
            ]

    sb = _SharedSB(
        pending=[{
            "id": "shared-1",
            "title": "Cours Analyse 1 Chapitre 1",
            "category": "courses",
            "specialization_id": "ge-gm",
            "semester_id": "S1",
            "subject_id": "analyse-1",
            "file_path": "pending/an1.pptx",
            "external_url": None,
            "file_name": "an1.pptx",
            "status": "pending",
        }],
        files={"pending/an1.pptx": pptx_an1},
    )

    # Even if AI suggests "mip" from the cover, shared_group=="deust-analyse-1" prevents false wrong_filiere!
    def fake_ai(_prompt: str, **_kw: Any) -> str:
        return json.dumps({
            "detected_module": "Analyse 1",
            "suggested_specialization_id": "mip",
            "suggested_semester_id": "S1",
            "suggested_subject_id": "analyse-1",
            "suggested_category": "courses",
            "suggested_title": "Cours Analyse 1 Chapitre 1",
            "recommendation": "approve",
            "confidence": "high",
            "reason": "مادة مشتركة صحيحة.",
        })

    out = reviewer.review_pending(supabase=sb, ai_fn=fake_ai, work_dir=tmp_path, backup_dir=tmp_path / "empty_bkp")
    assert out["ok"] is True
    r0 = out["items"][0]["review"]
    assert r0["mismatches"] == []
    assert r0["recommendation"] == "approve"
    assert r0["suggested_specialization_id"] == "ge-gm"


def test_bulk_folder_plan_usb_safe_supabase_dedup_edit_and_direct_publish(tmp_path: Path) -> None:
    from modules.desktop import hud_cards

    inbox = tmp_path / "UniShare_Inbox"
    inbox.mkdir()
    good_pptx = _make_minimal_pptx_bytes("Cours Analyse 1 Chapitre 1 Topologie FST 2025")
    ambig_pptx = _make_minimal_pptx_bytes("TD exercices rapides sans details")
    already_in_db_pptx = _make_minimal_pptx_bytes("Ancien fichier deja publie et deplace sur USB")

    (inbox / "01_cours_an1.pptx").write_bytes(good_pptx)
    (inbox / "02_td_ambig.pptx").write_bytes(ambig_pptx)
    (inbox / "03_already_published_usb.pptx").write_bytes(already_in_db_pptx)
    (inbox / "04_corrupt.pdf").write_bytes(b"MZ\x90\x00MALWARE")

    already_hash = dedup.compute_file_hash(already_in_db_pptx)

    class _BulkSB(_FakeSupabase):
        def __init__(self) -> None:
            super().__init__()
            self.inserted: list[dict[str, Any]] = []

        def fetch_subjects_catalog(self) -> list[dict[str, Any]]:
            return [
                {"id": "analyse-1", "name": "Analyse 1", "cycle_id": "deust", "specialization_id": "mip", "semester_id": "S1", "shared_group": "deust-analyse-1"},
            ]

        def fetch_active_file_hashes(self) -> dict[str, dict[str, Any]]:
            # File #3 exists in Supabase even though local UniShare_Backup is 100% EMPTY (moved to USB!)
            return {already_hash: {"source": "supabase_db", "resource_id": "old-99", "title": "Old Published", "file_name": "old.pptx"}}

        def insert_approved_resource(self, **kwargs: Any) -> dict[str, Any]:
            rec = {"id": f"new-{len(self.inserted) + 1}", **kwargs}
            self.inserted.append(rec)
            return rec

    sb = _BulkSB()
    drv = _FakeDrive()
    ai_calls = 0

    def fake_ai(prompt: str, **_kw: Any) -> str:
        nonlocal ai_calls
        ai_calls += 1
        if "02_td_ambig" in prompt:
            return json.dumps({
                "specialization_id": "mip",
                "semester_id": "S1",
                "subject_id": "analyse-1",
                "category": "td",
                "title": "TD Analyse 1",
                "is_academic": True,
                "confidence": "medium",
                "reason": "العنوان غير محدد ويحتاج تأكيداً.",
            })
        return json.dumps({
            "specialization_id": "mip",
            "semester_id": "S1",
            "subject_id": "analyse-1",
            "category": "courses",
            "title": "Cours Analyse 1 - Chapitre 1 (2025)",
            "is_academic": True,
            "confidence": "high",
            "reason": "درس واضح ومطابق.",
        })

    # Local backup dir is intentionally EMPTY (simulating moved to USB)!
    empty_backup = tmp_path / "Empty_Backup_Moved_To_USB"
    plan_res = bulk_uploader.plan_folder(
        str(inbox),
        supabase=sb,
        ai_fn=fake_ai,
        work_dir=tmp_path,
        backup_dir=empty_backup,
        show_card=True,
    )
    assert plan_res["ok"] is True
    # Only 2 AI calls (files #3 duplicate-in-Supabase & #4 malware skipped at 0 tokens!)
    assert ai_calls == 2
    assert plan_res["counts"] == {"ready": 1, "needs_review": 1, "rejected": 2}

    # Verify ONE consolidated interactive Desktop HUD Card was created!
    cards = hud_cards.list_cards(work_dir=tmp_path)
    assert len(cards) == 1 and cards[0]["id"] == bulk_uploader.BULK_CARD_ID
    assert cards[0]["type"] == "unishare_plan"
    assert len(cards[0]["plan_items"]) == 4
    assert cards[0]["plan_items"][0]["selected"] is True
    assert "#1" in cards[0]["content"] and "#2" in cards[0]["content"] and "#3" in cards[0]["content"]

    # Toggle checkbox selection on ready item #1 (unselect then re-select), and block incomplete rejected item #4
    t_off = bulk_uploader.toggle_plan_item_selection(1, work_dir=tmp_path)
    assert t_off["ok"] is True and t_off["selected"] is False
    t_on = bulk_uploader.toggle_plan_item_selection(1, work_dir=tmp_path)
    assert t_on["ok"] is True and t_on["selected"] is True
    t_bad = bulk_uploader.toggle_plan_item_selection(4, work_dir=tmp_path)
    assert t_bad["ok"] is False

    # Edit item #2 -> fixes title and promotes from needs_review to ready!
    ed = bulk_uploader.edit_plan_item(
        2,
        title="TD1 Analyse 1 - FST",
        supabase=sb,
        work_dir=tmp_path,
        show_card=True,
    )
    assert ed["ok"] is True and ed["item"]["status"] == "ready"
    assert ed["counts"]["ready"] == 2

    # Publish all ready items (#1 & #2) directly to Local Backup + Drive + Supabase (approved)!
    pub = bulk_uploader.publish_plan(
        mode="ready",
        supabase=sb,
        drive=drv,
        work_dir=tmp_path,
        backup_dir=empty_backup,
        show_card=True,
    )
    assert pub["ok"] is True and pub["published_count"] == 2 and pub["failed"] == []
    assert len(drv.uploads) == 2
    assert len(sb.inserted) == 2
    assert sb.inserted[0]["file_hash"] == dedup.compute_file_hash(good_pptx)
    assert sb.inserted[1]["title"] == "TD1 Analyse 1 - FST"
    assert (empty_backup / "deust" / "mip" / "S1" / "analyse-1" / "courses" / "01_cours_an1.pptx").is_file()


def test_resolve_folder_path_handles_onedrive_desktop_and_prefixes(tmp_path: Path, monkeypatch: Any) -> None:
    fake_onedrive_desk = tmp_path / "OneDrive" / "Desktop"
    fst_dir = fake_onedrive_desk / "fst"
    fst_dir.mkdir(parents=True)

    import modules.desktop.paths as dpaths
    monkeypatch.setattr(dpaths, "get_desktop_path", lambda: fake_onedrive_desk)

    assert bulk_uploader._resolve_folder_path("Desktop/FST") == fst_dir.resolve()
    assert bulk_uploader._resolve_folder_path("FST") == fst_dir.resolve()
    assert bulk_uploader._resolve_folder_path("سطح المكتب/fst") == fst_dir.resolve()


def test_publish_plan_lock_prevents_concurrent_race_and_reconciles_existing(tmp_path: Path) -> None:
    import threading

    f1 = tmp_path / "doc1.pptx"
    f1.write_bytes(_make_minimal_pptx_bytes("Analyse 3 Chapitre 2"))
    f1_hash = dedup.compute_file_hash(f1.read_bytes())

    plan_path = tmp_path / "unishare" / "bulk_plan.json"
    bulk_uploader._save_plan(
        plan_path,
        {
            "folder": str(tmp_path),
            "created_at": 1.0,
            "counts": {"ready": 1, "needs_review": 0, "rejected": 0, "published": 0},
            "items": [
                {
                    "num": 1,
                    "local_path": str(f1),
                    "file_name": "doc1.pptx",
                    "status": "ready",
                    "selected": True,
                    "cycle": "deust",
                    "specialization_id": "mip",
                    "semester_id": "S3",
                    "subject_id": "analyse-3",
                    "category": "courses",
                    "title": "Analyse 3 Ch2",
                }
            ],
        },
    )

    class _AlreadyInDB(_FakeSupabase):
        def fetch_active_file_hashes(self) -> dict[str, dict[str, Any]]:
            return {f1_hash: {"source": "supabase_db", "resource_id": "existing-77", "title": "Analyse 3 Ch2"}}

    # 1. If lock is held by an in-flight publish, a second overlapping call exits immediately (zero race!)
    assert bulk_uploader._PUBLISH_LOCK.acquire(blocking=False)
    try:
        res_locked = bulk_uploader.publish_plan(supabase=_AlreadyInDB(), drive=_FakeDrive(), work_dir=tmp_path, show_card=False)
        assert res_locked["ok"] is True
        assert res_locked.get("already_running") is True
    finally:
        bulk_uploader._PUBLISH_LOCK.release()

    # 2. If item already exists in Supabase, reconcile as already_published (NOT failed!) and persist status
    res = bulk_uploader.publish_plan(supabase=_AlreadyInDB(), drive=_FakeDrive(), work_dir=tmp_path, show_card=False)
    assert res["ok"] is True
    assert res["failed"] == []
    assert res["already_published_count"] == 1
    reloaded = bulk_uploader.get_current_plan(work_dir=tmp_path)
    assert reloaded["items"][0]["status"] == "published"
    assert reloaded["items"][0]["resource_id"] == "existing-77"
    assert threading.active_count() >= 1


def test_v191_catalog_shared_group_dedup_msi_ranking_and_remote_authoritative_reset(tmp_path: Path) -> None:
    subjects = [
        {"cycle_id": "deust", "specialization_id": "ginfo", "semester_id": "S3", "id": "analyse-3", "name": "Analyse 3", "shared_group": "s3-analyse-3"},
        {"cycle_id": "deust", "specialization_id": "gmsi", "semester_id": "S3", "id": "analyse-3", "name": "Analyse 3", "shared_group": "s3-analyse-3"},
        {"cycle_id": "deust", "specialization_id": "gphys", "semester_id": "S3", "id": "analyse-3", "name": "Analyse 3", "shared_group": "s3-analyse-3"},
        {"cycle_id": "deust", "specialization_id": "gmsi", "semester_id": "S3", "id": "mecanique-solides", "name": "Mécanique des Solides", "shared_group": "s3-mecanique-solides"},
        {"cycle_id": "deust", "specialization_id": "gphys", "semester_id": "S3", "id": "mecanique-solides", "name": "Mécanique des Solides", "shared_group": "s3-mecanique-solides"},
        {"cycle_id": "deust", "specialization_id": "gmsi", "semester_id": "S1", "id": "langues-etrangeres", "name": "Langues Étrangères", "shared_group": "s1-langues-etrangeres"},
        {"cycle_id": "deust", "specialization_id": "gmsi", "semester_id": "S3", "id": "langues-etrangeres", "name": "Langues Étrangères (Anglais)", "shared_group": "s3-langues-etrangeres"},
    ]

    class _V191SB(_FakeSupabase):
        def fetch_filieres_map(self) -> dict[str, dict[str, Any]]:
            return {
                "ginfo": {"id": "ginfo", "cycle_id": "deust", "name": "Génie Informatique"},
                "gmsi": {"id": "gmsi", "cycle_id": "deust", "name": "Génie Mécanique & Systèmes Industriels"},
                "gphys": {"id": "gphys", "cycle_id": "deust", "name": "Génie Physique"},
            }

        def fetch_subjects_catalog(self) -> list[dict[str, Any]]:
            return subjects

    sb = _V191SB()

    # 1. list_catalog returns dynamic filieres + shared_with siblings
    cat = bulk_uploader.list_catalog(specialization_id="gmsi", query="solides", supabase=sb, work_dir=tmp_path)
    assert cat["ok"] is True
    assert cat["total_filieres"] == 3 and cat["total_subjects"] == 7
    assert len(cat["subjects"]) == 1
    assert cat["subjects"][0]["id"] == "mecanique-solides"
    assert cat["subjects"][0]["shared_with"] == ["gmsi", "gphys"]

    # 2. select_relevant_subjects collapses repeated shared_groups and ranks MSI -> mecanique-solides #1!
    cands = reviewer.select_relevant_subjects(subjects, submitted_spec="gmsi", query_text="TD 4 MSI S3")
    an3_rows = [c for c in cands if c["id"] == "analyse-3"]
    assert len(an3_rows) == 1 and an3_rows[0]["specialization_id"] == "gmsi"
    assert an3_rows[0]["_shared_siblings"] == ["ginfo", "gmsi", "gphys"]
    assert cands[0]["id"] == "mecanique-solides"

    # 3. remote_authoritative=True ignores stale local hash_index entries after Supabase resources reset!
    stale_local = {
        "files": {},
        "by_file_hash": {"abc123": {"source": "archive_backup", "resource_id": "deleted-old-1"}},
        "by_text_hash": {"txt999": {"source": "archive_backup", "resource_id": "deleted-old-1"}},
    }
    clean_lookup = dedup.merge_remote_hashes(stale_local, {}, remote_authoritative=True)
    assert clean_lookup["by_file_hash"] == {}
    assert clean_lookup["by_text_hash"] == {}


def test_cross_process_publish_lock_and_409_conflict_reconciliation(tmp_path: Path) -> None:
    lock_file = tmp_path / "unishare" / "publish.lock"
    l1 = bulk_uploader._CrossProcessPublishLock(lock_file)
    l2 = bulk_uploader._CrossProcessPublishLock(lock_file)
    assert l1.try_acquire() is True
    assert bulk_uploader.is_publish_in_progress(work_dir=tmp_path) is True
    assert l2.try_acquire() is False
    l1.release()
    assert bulk_uploader.is_publish_in_progress(work_dir=tmp_path) is False
    assert l2.try_acquire() is True
    l2.release()

    # Verify HTTP 409 Conflict on insert_approved_resource reconciles cleanly as already_published (NOT failed!)
    f1 = tmp_path / "race.pptx"
    f1.write_bytes(_make_minimal_pptx_bytes("Algorithmique et Programmation 2 TD2"))
    plan_path = tmp_path / "unishare" / "bulk_plan.json"
    bulk_uploader._save_plan(
        plan_path,
        {
            "folder": str(tmp_path),
            "created_at": 1.0,
            "counts": {"ready": 1, "needs_review": 0, "rejected": 0, "published": 0},
            "items": [
                {
                    "num": 1,
                    "local_path": str(f1),
                    "file_name": "race.pptx",
                    "status": "ready",
                    "selected": True,
                    "cycle": "deust",
                    "specialization_id": "gmsi",
                    "semester_id": "S3",
                    "subject_id": "algo-prog-2",
                    "category": "td",
                    "title": "TD 2 Corrigé - Algorithmique & Programmation 2",
                }
            ],
        },
    )

    class _Conflict409SB(_FakeSupabase):
        def insert_approved_resource(self, **_kwargs: Any) -> dict[str, Any]:
            class _FakeResp:
                status_code = 409

            err = RuntimeError("409 Conflict")
            err.response = _FakeResp()  # type: ignore[attr-defined]
            raise err

    res = bulk_uploader.publish_plan(
        supabase=_Conflict409SB(),
        drive=_FakeDrive(),
        work_dir=tmp_path,
        backup_dir=tmp_path / "bkp",
        show_card=False,
    )
    assert res["ok"] is True
    assert res["failed"] == []
    assert res["already_published_count"] == 1
    assert bulk_uploader.get_current_plan(work_dir=tmp_path)["items"][0]["status"] == "published"


def test_inspector_preserves_word_tail_header_on_long_page_one() -> None:
    # Simulate a Word-exported PDF whose Module/Year/Prof header sits at the end of Page 1 (>900 chars in)
    body = ("Exercice 1: #include <stdio.h> int main() { int T[100]; return 0; } " * 18).strip()
    tail_header = "Professeure : Sanae KHALI ISSA Tronc Commun GEGM, GMSI Module : Algorithmique & Programmation 2 Annee Universitaire : 2025/2026 Travaux diriges n2"
    full_page1 = f"{body} {tail_header}"
    assert len(full_page1) > 1150

    from unittest.mock import patch

    class _FakePage:
        images: list[Any] = []

        def extract_text(self) -> str:
            return full_page1

    class _FakeReader:
        is_encrypted = False
        metadata = None
        pages = [_FakePage()]

    with patch("pypdf.PdfReader", return_value=_FakeReader()):
        out = inspector._inspect_pdf(b"%PDF-1.4 dummy")
    assert "Algorithmique & Programmation 2" in out["review_excerpt"]
    assert "2025/2026" in out["review_excerpt"]
    sig = inspector.extract_local_signals(out["review_excerpt"], file_name="TD2 Corrigé.pdf")
    assert sig["detected_year"] == "2025-2026"
    assert sig["category_hint"] == "td"


def test_single_source_of_truth_pagination_and_honest_partial_failure_declaration(tmp_path: Path) -> None:
    from modules.desktop import hud_cards

    # 1. Build a 60-item plan simulating 120 total files in folder (50 published + 10 rejected)
    items = []
    for i in range(1, 61):
        st = "rejected" if i <= 10 else "published"
        items.append({
            "num": i,
            "file_name": f"doc_{i:02d}.pdf",
            "title": f"Cours Analyse {i}",
            "status": st,
            "selected": False,
            "specialization_id": "gmsi" if st == "published" else None,
            "semester_id": "S3" if st == "published" else None,
            "subject_id": "analyse-3" if st == "published" else None,
            "category": "courses",
        })
    plan_path = tmp_path / "unishare" / "bulk_plan.json"
    plan = {
        "folder": str(tmp_path),
        "created_at": 1.0,
        "total_in_folder": 120,
        "remaining_in_folder": 60,
        "ui_page": 1,
        "counts": {},
        "items": items,
    }
    bulk_uploader._recompute_counts(plan)
    bulk_uploader._save_plan(plan_path, plan)
    bulk_uploader._push_plan_hud_card(plan, work_dir=tmp_path)

    cards = hud_cards.list_cards(work_dir=tmp_path)
    assert len(cards) == 1
    card = cards[0]
    # Page 1 carries only 15 lightweight rows, YET plan_summary reports exact truth (50 published, 10 rejected, 60 remaining)!
    assert len(card["plan_items"]) == bulk_uploader.DEFAULT_PAGE_SIZE
    ps = card["plan_summary"]
    assert ps["total_in_folder"] == 120
    assert ps["total_in_plan"] == 60
    assert ps["remaining_in_folder"] == 60
    assert ps["counts"]["published"] == 50
    assert ps["counts"]["rejected"] == 10
    assert ps["page"] == 1 and ps["total_pages"] == 4
    assert ps["showing_from"] == 1 and ps["showing_to"] == 15

    # Switch to page 3 -> renders #31..#45 while aggregate counts remain 50/10!
    pg3 = bulk_uploader.set_plan_page(3, work_dir=tmp_path)
    assert pg3["ok"] is True and pg3["page"] == 3
    card3 = hud_cards.list_cards(work_dir=tmp_path)[0]
    assert card3["plan_items"][0]["num"] == 31
    assert card3["plan_items"][-1]["num"] == 45
    assert card3["plan_summary"]["counts"]["published"] == 50

    # 2. Honest failure declaration on partial publish failure (1 succeeds, 1 fails -> ok=False, partial=True, last_error persisted!)
    good_f = tmp_path / "ok.pptx"
    good_f.write_bytes(_make_minimal_pptx_bytes("Cours Analyse 3"))
    missing_f = tmp_path / "missing_deleted.pdf"
    p_fail = {
        "folder": str(tmp_path),
        "created_at": 2.0,
        "total_in_folder": 2,
        "remaining_in_folder": 0,
        "ui_page": 1,
        "counts": {},
        "items": [
            {
                "num": 1,
                "local_path": str(good_f),
                "file_name": "ok.pptx",
                "status": "ready",
                "selected": True,
                "cycle": "deust",
                "specialization_id": "gmsi",
                "semester_id": "S3",
                "subject_id": "analyse-3",
                "category": "courses",
                "title": "Cours - Analyse 3",
            },
            {
                "num": 2,
                "local_path": str(missing_f),
                "file_name": "missing_deleted.pdf",
                "status": "ready",
                "selected": True,
                "cycle": "deust",
                "specialization_id": "gmsi",
                "semester_id": "S3",
                "subject_id": "analyse-3",
                "category": "courses",
                "title": "TD - Analyse 3",
            },
        ],
    }
    bulk_uploader._save_plan(plan_path, p_fail)

    class _InsertOKSB(_FakeSupabase):
        def insert_approved_resource(self, **kwargs: Any) -> dict[str, Any]:
            return {"id": "pub-1", **kwargs}

    pub = bulk_uploader.publish_plan(
        supabase=_InsertOKSB(),
        drive=_FakeDrive(),
        work_dir=tmp_path,
        backup_dir=tmp_path / "bkp",
        show_card=True,
    )
    assert pub["ok"] is False
    assert pub["partial"] is True
    assert pub["published_count"] == 1
    assert pub["failed_count"] == 1
    assert "نشر جزئي" in pub["message"] and "#2" in pub["message"]
    final_card = hud_cards.list_cards(work_dir=tmp_path)[0]
    assert final_card["plan_summary"]["counts"]["published"] == 1
    assert final_card["plan_summary"]["counts"]["failed"] == 1
    assert final_card["plan_items"][1]["last_error"]


def test_short_pdf_reads_all_pages_pillow_vision_fallback_and_anti_force_fit_s4_quarantine(tmp_path: Path) -> None:
    from unittest.mock import patch
    from PIL import Image

    # 1. Short PDF (8 pages <= 10) reads ALL 8 pages (catches content on page 7!)
    class _ShortPage:
        def __init__(self, idx: int) -> None:
            self._idx = idx
            self.images: list[Any] = []

        def extract_text(self) -> str:
            if self._idx == 6:
                return "Page 7 Footer: FST Tanger - Module Analyse 3 - Exercice final 2024-2025 " + ("x " * 30)
            return f"Page {self._idx + 1} contenu d exercice de mathematiques universitaires " + ("y " * 25)

    class _ShortReader:
        is_encrypted = False
        metadata = None
        pages = [_ShortPage(i) for i in range(8)]

    with patch("pypdf.PdfReader", return_value=_ShortReader()):
        short_out = inspector._inspect_pdf(b"%PDF-1.4 short8")
    assert short_out["sampled_pages"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert "Page 7 Footer" in short_out["review_excerpt"]

    # 2. Large scanned PDF (> max_bytes) falls back to Pillow compressed JPEG instead of blind None!
    img = Image.new("RGB", (2000, 1500), color=(240, 240, 240))
    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")
    big_png = img_buf.getvalue()

    class _FakeImgObj:
        data = big_png

    class _HugeScanPage:
        images = [_FakeImgObj()]

    class _HugeScanReader:
        pages = [_HugeScanPage()]

    with patch("modules.unishare.inspector.slice_pdf_pages", return_value=b"X" * 5_000_000), patch(
        "pypdf.PdfReader", return_value=_HugeScanReader()
    ):
        payload, mime = inspector.extract_scanned_pdf_vision_payload(b"%PDF-1.4 huge", max_pages=3, max_bytes=4_000_000)
    assert payload is not None and mime == "image/jpeg" and len(payload) < 500_000

    # 3. Anti-Force-Fit Guard + TP prefix guard + S4 Waiting-Folder Quarantine + Foreign doc rejection!
    inbox = tmp_path / "Old_FST_Archive"
    inbox.mkdir()
    s4_elec = inbox / "Chapitre 1 Reseau Monophase S4.pdf"
    tp_file = inbox / "permitivity tp.pptx"
    junk_file = inbox / "facture_maroc_telecom.pptx"
    s4_elec.write_bytes(_make_minimal_pptx_bytes("DEUST GMSI S4 Module Electrotechnique Reseau Monophase"))
    # Rename extension to pptx so magic matches cleanly in unit test
    s4_pptx = inbox / "Chapitre 1 Reseau Monophase S4.pptx"
    s4_elec.rename(s4_pptx)
    tp_file.write_bytes(_make_minimal_pptx_bytes("TP Electromagnetisme Mesure de permittivite S3"))
    junk_file.write_bytes(_make_minimal_pptx_bytes("Facture Telecom 250 DH Client Mohamed"))

    class _PrecisionSB(_FakeSupabase):
        def fetch_filieres_map(self) -> dict[str, dict[str, Any]]:
            return {
                "gphys": {"id": "gphys", "cycle_id": "deust", "name": "Génie Physique"},
                "lst-gel": {"id": "lst-gel", "cycle_id": "licence", "name": "LST Génie Électrique"},
            }

        def fetch_subjects_catalog(self) -> list[dict[str, Any]]:
            return [
                {"cycle_id": "deust", "specialization_id": "gphys", "semester_id": "S3", "id": "electromagnetisme", "name": "Électromagnétisme", "shared_group": "s3-electromagnetisme"},
                {"cycle_id": "licence", "specialization_id": "lst-gel", "semester_id": "S5", "id": "machines-electriques", "name": "Machines Électriques", "shared_group": None},
            ]

    def deceptive_ai(prompt: str, **_kw: Any) -> str:
        if "Reseau Monophase" in prompt:
            # Simulate LLM trying to FORCE-FIT an S4 Electrotechnique file into LST S5 Machines Electriques with HIGH confidence!
            return json.dumps({
                "detected_module": "Électrotechnique",
                "detected_cycle": "deust",
                "exact_catalog_match": True,
                "specialization_id": "lst-gel",
                "semester_id": "S4",
                "subject_id": "machines-electriques",
                "category": "courses",
                "title": "Cours - Électrotechnique : Réseau Monophasé",
                "is_academic": True,
                "confidence": "high",
                "reason": "قريب من الآلات الكهربائية.",
            })
        if "permitivity" in prompt:
            return json.dumps({
                "detected_module": "Électromagnétisme",
                "detected_cycle": "deust",
                "exact_catalog_match": True,
                "specialization_id": "gphys",
                "semester_id": "S3",
                "subject_id": "electromagnetisme",
                "category": "td",
                "title": "Cours - Électromagnétisme : Permittivité",
                "is_academic": True,
                "confidence": "high",
                "reason": "عمل تطبيقي في الكهرومغناطيسية.",
            })
        return json.dumps({
            "detected_module": None,
            "exact_catalog_match": False,
            "specialization_id": None,
            "semester_id": None,
            "subject_id": None,
            "category": "courses",
            "title": "Facture",
            "is_academic": False,
            "confidence": "high",
            "reason": "فاتورة ليست مادة جامعية.",
        })

    res = bulk_uploader.plan_folder(
        str(inbox),
        supabase=_PrecisionSB(),
        ai_fn=deceptive_ai,
        work_dir=tmp_path,
        backup_dir=tmp_path / "empty_bkp",
        show_card=False,
        auto_quarantine_missing=True,
    )
    assert res["ok"] is True
    by_name = {it["file_name"]: it for it in res["items"]}

    # Force-fit S4 Electrotechnique MUST be blocked from ready, moved to _UniShare_En_Attente/S4, and suggested!
    it_s4 = by_name["Chapitre 1 Reseau Monophase S4.pptx"]
    assert it_s4["status"] == "needs_review"
    assert it_s4["selected"] is False
    assert "missing_catalog_module" in it_s4["flags"]
    assert not s4_pptx.exists()
    waiting_dest = inbox / bulk_uploader.WAITING_DIR_NAME / "S4" / s4_pptx.name
    assert waiting_dest.is_file()
    assert res["quarantined_count"] == 1
    assert any(s["semester"] == "S4" and s["module"] == "Électrotechnique" for s in res["missing_catalog_suggestions"])

    # TP file gets automatic "TP - " prefix (never "Cours - ") and stays ready!
    it_tp = by_name["permitivity tp.pptx"]
    assert it_tp["status"] == "ready"
    assert it_tp["title"].startswith("TP - ")

    # Foreign invoice is rejected (NOT quarantined into S2/S4 waiting folder!)
    it_junk = by_name["facture_maroc_telecom.pptx"]
    assert it_junk["status"] == "rejected"
    assert junk_file.is_file()

    # Re-scanning inbox automatically ignores `_UniShare_En_Attente`!
    res2 = bulk_uploader.plan_folder(
        str(inbox),
        supabase=_PrecisionSB(),
        ai_fn=deceptive_ai,
        work_dir=tmp_path,
        backup_dir=tmp_path / "empty_bkp",
        show_card=False,
    )
    assert len(res2["items"]) == 2
    assert all(bulk_uploader.WAITING_DIR_NAME not in it["rel_path"] for it in res2["items"])
