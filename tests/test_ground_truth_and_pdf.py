"""Tests for general binary write guard, LaTeX math formatting, PDF creation, and anti-hallucination."""

from __future__ import annotations

from pathlib import Path

from modules.desktop import hud_cards
from modules.desktop import math_format
import task_controller
import tools_files
import tools_web


def test_latex_to_unicode_formats_math_and_preserves_currency_and_snake_case():
    src = r"Pour dériver $f(x,y) = \frac{1}{x^2 + y^2}$: $\frac{\partial f}{\partial y} = -\frac{2y}{(x^2 + y^2)^2}$"
    out = math_format.latex_to_unicode(src)
    assert r"\frac" not in out
    assert r"\partial" not in out
    assert "∂f/∂y" in out
    assert "x²" in out

    # Currency & snake_case MUST NOT be corrupted!
    safe = "Price is $50 to $100.50 for user_name and file_1.pdf"
    assert math_format.latex_to_unicode(safe) == safe


def test_markdown_to_html_renders_stacked_fractions_tables_and_rtl():
    md = (
        "## القاعدة\n\n"
        "$$\\frac{\\partial f}{\\partial y} = -\\frac{2y}{(x^2 + y^2)^2}$$\n\n"
        "| Var | Value |\n|---|---|\n| $u_0$ | $x^2$ |\n"
    )
    html_out = math_format.markdown_to_html("Règle de la Chaîne", md)
    assert "<h1>" in html_out or '<h1 dir="auto">' in html_out
    assert 'class="frac"' in html_out
    assert "<table>" in html_out or '<table dir="auto">' in html_out
    assert "<sup>2</sup>" in html_out
    assert "<sub>0</sub>" in html_out


def test_hud_cards_prettifies_latex_but_never_touches_code_cards(tmp_path):
    res = hud_cards.push_card(
        card_type="flashcard",
        title=r"$\frac{\partial f}{\partial y}$",
        content=r"Formula: $\frac{\partial}{\partial y}(f(u)) = \frac{\partial f}{\partial u} \times \frac{\partial u}{\partial y}$",
        answer=r"$-\frac{2y}{(x^2+y^2)^2}$",
        work_dir=tmp_path,
    )
    assert res["ok"] is True
    assert r"\frac" not in res["card"]["question"]
    assert "×" in res["card"]["question"]
    assert r"\frac" not in res["card"]["answer"]

    code_res = hud_cards.push_card(
        card_type="code",
        title="Snippet",
        content=r"x = '\frac{1}{2}' # $HOME",
        work_dir=tmp_path,
    )
    assert code_res["ok"] is True
    assert r"\frac{1}{2}" in code_res["card"]["content"]

    # Ephemeral ground-truth slot must NOT evict 5 real user cards!
    for i in range(5):
        hud_cards.push_card(card_type="note", title=f"Real {i}", content=f"Body {i}", work_dir=tmp_path)
    hud_cards.push_card(
        card_type="note",
        title="Ground truth",
        content="Verified",
        card_id="jarvis_ground_truth",
        auto_close_seconds=10,
        work_dir=tmp_path,
    )
    active = hud_cards.list_cards(work_dir=tmp_path)
    real_cards = [c for c in active if c["id"] != "jarvis_ground_truth"]
    assert len(real_cards) == 5
    assert any(c["id"] == "jarvis_ground_truth" for c in active)


def test_general_binary_write_guard_blocks_all_binary_exts_before_approval():
    # .pdf -> blocks and guides directly to create_pdf_document
    r_pdf = tools_files.manage_file("write_text", "Desktop/test_corrupt.pdf", content="raw text")
    assert r_pdf["ok"] is False
    assert r_pdf.get("suggested_tool") == "create_pdf_document"
    assert not r_pdf.get("awaiting_approval")

    # .docx / .xlsx / .png / .zip -> blocks with capability_missing=True BEFORE folder approval
    for ext in (".docx", ".xlsx", ".png", ".zip"):
        r = tools_files.manage_file("write_text", f"Documents/ungranted_file{ext}", content="raw text")
        assert r["ok"] is False
        assert r.get("capability_missing") is True
        assert not r.get("awaiting_approval")

    # Batch preflight catches binary write too!
    b = tools_files.manage_file_batch([{"operation": "write_text", "path": "Desktop/bad.docx", "content": "hi"}])
    assert b["ok"] is False
    assert b.get("capability_missing") is True


def test_verify_result_rejects_corrupt_fake_pdf(tmp_path):
    fake_pdf = tmp_path / "fake.pdf"
    fake_pdf.write_text("This is NOT a real PDF", encoding="utf-8")
    res = task_controller.verify_result("create_pdf_document", {"ok": True, "output_path": str(fake_pdf)})
    assert res["ok"] is False
    assert res.get("verification_failed") is True

    real_pdf = tmp_path / "real.pdf"
    real_pdf.write_bytes(b"%PDF-1.4\n" + b"0" * 200)
    ok_res = task_controller.verify_result("create_pdf_document", {"ok": True, "output_path": str(real_pdf)})
    assert ok_res["ok"] is True


def test_save_research_report_handles_arabic_title(monkeypatch, tmp_path):
    monkeypatch.setattr(tools_web, "RESEARCH_REPORTS_DIR", tmp_path)
    res = tools_web.save_research_report("قاعدة الاشتقاق الجزئي", "محتوى تجريبي")
    assert res["ok"] is True
    assert Path(res["path"]).is_file()
    assert Path(res["path"]).is_absolute()


def test_create_pdf_from_content_builds_real_verified_pdf_with_accented_name(tmp_path):
    from modules.desktop.local_ocr import _find_headless_browser, _is_actual_pdf_file, create_pdf_from_content

    if _find_headless_browser() is None:
        return
    out_pdf = tmp_path / "Règle_Dérivation_Partielle.pdf"
    res = create_pdf_from_content(
        out_pdf,
        title="Règle de Dérivation Partielle — قاعدة الاشتقاق",
        content=r"Pour $f(x,y) = \frac{1}{x^2+y^2}$: $$\frac{\partial f}{\partial y} = -\frac{2y}{(x^2+y^2)^2}$$",
        work_dir=tmp_path,
    )
    assert res["ok"] is True, res
    assert out_pdf.is_file()
    assert _is_actual_pdf_file(out_pdf)
    assert res["size_kb"] > 1.0
