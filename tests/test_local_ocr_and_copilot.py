"""End-to-end tests for offline WinRT OCR, OpenCV clean-white PDF engine, and Web Co-Pilot actions."""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from modules.desktop import hud_cards
from modules.desktop import local_ocr as lo


def _make_shadowed_doc(path: Path) -> Path:
    img = Image.new("RGB", (900, 320), (195, 190, 180))
    arr = np.array(img, dtype=np.float32)
    grad = np.linspace(0.62, 1.0, 900)[None, :, None]
    img = Image.fromarray(np.clip(arr * grad, 0, 255).astype(np.uint8))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 34)
    except Exception:
        font = ImageFont.load_default()
    draw.text((60, 70), "Universite Hassan II - Casablanca", fill=(25, 25, 30), font=font)
    draw.text((60, 145), "Attestation de Scolarite 2026", fill=(20, 40, 120), font=font)
    img.save(path)
    return path


def test_offline_ocr_and_clean_white_pdf_end_to_end(tmp_path):
    src_img = _make_shadowed_doc(tmp_path / "shadow_scan.png")

    # 1. Default local OCR extracts text directly for JARVIS/Gemini
    r_ocr = lo.extract_text_local(str(src_img), work_dir=tmp_path / "work")
    assert r_ocr["ok"] is True, r_ocr
    assert "Casablanca" in r_ocr["text"]
    assert "2026" in r_ocr["text"]

    # 2. Clean shadowed image to freshly typed selectable-text A4 white PDF ('typeset' mode, offline fallback)
    r_typed = lo.clean_document_to_pdf(str(src_img), mode="typeset", use_gemini=False, work_dir=tmp_path / "work")
    assert r_typed["ok"] is True, r_typed
    typed_pdf = Path(r_typed["output_path"])
    assert typed_pdf.is_file() and typed_pdf.stat().st_size > 2000
    from pypdf import PdfReader
    extracted_from_typed = PdfReader(str(typed_pdf)).pages[0].extract_text()
    assert "Casablanca" in extracted_from_typed

    # 3. Clean shadowed image to crisp pure-white CamScanner PDF ('crisp_white' mode)
    r_pdf = lo.clean_document_to_pdf(str(src_img), mode="crisp_white", work_dir=tmp_path / "work")
    assert r_pdf["ok"] is True, r_pdf
    out_pdf = Path(r_pdf["output_path"])
    assert out_pdf.is_file() and out_pdf.stat().st_size > 2000

    # 4. OCR the generated image-PDF natively via Windows.Data.Pdf.PdfDocument
    r_pdf_ocr = lo.extract_text_local(str(out_pdf), work_dir=tmp_path / "work")
    assert r_pdf_ocr["ok"] is True, r_pdf_ocr
    assert "Casablanca" in r_pdf_ocr["text"]

    # 5. Clean a PDF directly into a fresh B&W scan PDF
    r_reclean = lo.clean_document_to_pdf(str(out_pdf), output_path=str(tmp_path / "recleaned.pdf"), mode="bw_scan", work_dir=tmp_path / "work")
    assert r_reclean["ok"] is True, r_reclean
    assert Path(r_reclean["output_path"]).is_file()

    # 6. Extension fallback (.jpg -> .jpeg) + voice-STT space normalization ("exam 10" -> "exam10") work automatically
    jpeg_file = tmp_path / "exam10.jpeg"
    jpeg_file.write_bytes(src_img.read_bytes())
    resolved_jpg, err_jpg = lo._validate_local_file(str(tmp_path / "exam 10.jpg"))
    assert resolved_jpg == jpeg_file.resolve() and not err_jpg
    out_od = lo._resolve_output_path("OneDrive/Desktop/out11.pdf", jpeg_file, "_typed.pdf")
    assert "OneDrive" in str(out_od) and str(out_od).endswith("out11.pdf")

    # 7. Optional private_local=True keeps raw text out of tool return and pushes HUD card + .txt
    priv_work = tmp_path / "priv_work"
    r_priv = lo.extract_text_local(str(src_img), private_local=True, work_dir=priv_work)
    assert r_priv["ok"] is True
    assert "text" not in r_priv
    assert Path(r_priv["saved_path"]).is_file()
    assert "Casablanca" in Path(r_priv["saved_path"]).read_text(encoding="utf-8")
    cards = hud_cards.list_cards(work_dir=priv_work)
    assert len(cards) == 1 and "Casablanca" in cards[0]["content"]


def test_local_ocr_security_rejects_unc_and_bad_ext(tmp_path):
    r_unc = lo.extract_text_local(r"\\attacker.example\share\secret.pdf")
    assert r_unc["ok"] is False

    bad_file = tmp_path / "notes.exe"
    bad_file.write_text("nope", encoding="utf-8")
    r_ext = lo.extract_text_local(str(bad_file))
    assert r_ext["ok"] is False


def test_copilot_and_ocr_tools_registered_and_routed():
    import tools
    from modules.core import tool_router

    all_decls = [d for group in tools.TOOL_DECLARATIONS for d in group["function_declarations"]]
    names = {d["name"] for d in all_decls}
    assert "local_ocr" in names
    assert "clean_document_to_pdf" in names
    assert "browser_control" in tools._VOICE_TOOL_NAMES

    bc_decl = next(d for d in all_decls if d["name"] == "browser_control")
    bc_props = bc_decl["parameters"]["properties"]
    assert "label" in bc_props and "fields" in bc_props and "submit_ref" in bc_props

    r_doc = tool_router.route_tools("حول لي صورة الـ PDF هذه إلى صفحة بيضاء نظيفة واستخرج النص", all_decls)
    doc_names = {d["name"] for d in r_doc.declarations}
    assert "clean_document_to_pdf" in doc_names
    assert "local_ocr" in doc_names

    r_web = tool_router.route_tools("أرشدني في هذا الموقع واملأ الاستمارة", all_decls)
    web_names = {d["name"] for d in r_web.declarations}
    assert "browser_control" in web_names
    assert "show_desktop_card" in web_names


def test_gemini_thought_part_stripping_and_html_validator():
    from types import SimpleNamespace

    fake_resp = SimpleNamespace(
        text="leaked thinking",
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[
                        SimpleNamespace(text="Final check on the formula...", thought=True),
                        SimpleNamespace(text='<h2 dir="auto">Exercice 3</h2><p dir="auto">H(jω) = 1</p>', thought=False),
                    ]
                )
            )
        ],
    )
    extracted = lo._extract_non_thought_text(fake_resp)
    assert "Final check" not in extracted
    assert lo._looks_like_clean_html(extracted) is True
    assert lo._looks_like_clean_html('* *Final check on the "2. Calculer..."* 2. Calculer') is False
