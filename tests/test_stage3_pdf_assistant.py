import re
import tempfile
from pathlib import Path
from types import SimpleNamespace

from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

import tools_files


def _write_text_pdf(path: Path, pages: list[str], *, metadata: dict | None = None, outline: bool = False) -> Path:
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
        NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
    })
    font_ref = writer._add_object(font)
    for index, text in enumerate(pages):
        page = writer.add_blank_page(width=400, height=300)
        page[NameObject("/Rotate")] = NumberObject(index)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
        })
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 24 250 Td ({escaped}) Tj ET".encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    if metadata:
        writer.add_metadata(metadata)
    if outline:
        writer.add_outline_item("Chapter One", 0)
    with path.open("wb") as file:
        writer.write(file)
    return path


def _authorize_test_file(monkeypatch, file_path: Path):
    monkeypatch.setattr(
        tools_files,
        "_resolve_approved_path",
        lambda value, **_kwargs: file_path if Path(value) == file_path else None,
    )


def test_ungranted_pdf_requests_folder_access_and_executes_after_approval():
    temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
    try:
        path = _write_text_pdf(
            Path(temporary.name) / "lecture.pdf",
            ["A complete text lecture page with enough readable content to avoid OCR during approval."],
        )
        result = tools_files.read_pdf_document(str(path), mode="pages", pages="1")
        assert result["awaiting_approval"] is True

        import tools

        saved = tools.resolve_decision(result["request_id"], "allow_once")
        assert saved["ok"] is True
        executed = tools.resolve_decision(result["request_id"], True, execute=True)
        assert executed["state"] == "completed", executed
        assert executed["result"]["ok"] is True
        assert executed["result"]["pages"][0]["source"] == "text"
        assert "complete text lecture page" in executed["result"]["pages"][0]["content"]

        protected = tools_files.read_pdf_document(
            str(tools_files.PROJECT_ROOT / "work" / "lecture.pdf"),
            mode="overview",
        )
        assert protected["ok"] is False
        assert "awaiting_approval" not in protected
    finally:
        temporary.cleanup()


def test_pdf_overview_is_local_and_reports_scanned_likelihood(monkeypatch, tmp_path):
    text = "This lecture contains searchable text, equations, and enough words for a reliable preview."
    text_pdf = _write_text_pdf(
        tmp_path / "text.pdf",
        [text, "Second page includes additional written course material."],
        metadata={"/Title": "Course Notes", "/Author": "JARVIS Test"},
        outline=True,
    )
    scanned_pdf = PdfWriter()
    scanned_pdf.add_blank_page(width=300, height=300)
    scanned_pdf.add_blank_page(width=300, height=300)
    scanned_path = tmp_path / "scanned.pdf"
    with scanned_path.open("wb") as file:
        scanned_pdf.write(file)

    def reject_ocr(*_args, **_kwargs):
        raise AssertionError("Overview must not call Gemini.")

    monkeypatch.setattr(tools_files, "_gemini_pdf_ocr", reject_ocr)
    _authorize_test_file(monkeypatch, text_pdf)
    overview = tools_files.read_pdf_document(str(text_pdf), mode="overview")
    assert overview["page_count"] == 2
    assert overview["likely_scanned"] is False
    assert overview["metadata"] == {"title": "Course Notes", "author": "JARVIS Test"}
    assert overview["outline"][0] == {"title": "Chapter One", "page": 1}

    _authorize_test_file(monkeypatch, scanned_path)
    scanned = tools_files.read_pdf_document(str(scanned_path), mode="overview")
    assert scanned["page_count"] == 2
    assert scanned["likely_scanned"] is True


def test_pdf_search_matches_accents_arabic_and_english_with_one_based_pages(monkeypatch, tmp_path):
    path = _write_text_pdf(tmp_path / "mixed.pdf", ["", "", ""])
    extracted = {
        0: "Le Théorème du moment est important.",
        1: "محاضرة في الرياضيات",
        2: "English exam exercise",
    }

    def extract_for_test(page, *_args, **_kwargs):
        return extracted[int(page.get("/Rotate", 0))]

    from pypdf._page import PageObject

    monkeypatch.setattr(PageObject, "extract_text", extract_for_test)
    _authorize_test_file(monkeypatch, path)
    french = tools_files.read_pdf_document(str(path), mode="search", query="theoreme du moment")
    arabic = tools_files.read_pdf_document(str(path), mode="search", query="محاضرة")
    english = tools_files.read_pdf_document(str(path), mode="search", query="EXAM")
    assert french["matches"][0]["page"] == 1
    assert "Théorème" in french["matches"][0]["snippet"]
    assert arabic["matches"][0]["page"] == 2
    assert english["matches"][0]["page"] == 3


def test_pdf_pages_cap_and_local_text_extraction(monkeypatch, tmp_path):
    sentence = "The lecture page contains enough local text to skip OCR and preserve extraction."
    path = _write_text_pdf(tmp_path / "many-pages.pdf", [f"{sentence} Page {i}." for i in range(1, 8)])
    _authorize_test_file(monkeypatch, path)
    result = tools_files.read_pdf_document(str(path), mode="pages", pages="1-7")
    assert result["ok"] is True
    assert result["selected_pages"] == [1, 2, 3, 4, 5]
    assert result["used_vision_ocr"] is False
    assert all(page["source"] == "text" for page in result["pages"])
    assert result["pages"][0]["content"].startswith("The lecture page")
    assert "only the first 5 unique pages" in result["note"]

    pdf_error = tools_files.read_text_file(str(path))
    assert pdf_error["error"] == "This file is a PDF document. Call read_pdf_document(path=...) with mode='overview', 'search', or 'pages' instead of read_text_file."


def test_scanned_pages_call_gemini_only_and_try_vision_then_fast_model(monkeypatch, tmp_path):
    path = PdfWriter()
    path.add_blank_page(width=300, height=300)
    scanned_path = tmp_path / "scan.pdf"
    with scanned_path.open("wb") as file:
        path.write(file)
    _authorize_test_file(monkeypatch, scanned_path)

    import config
    from google import genai
    from modules.core import routing_manager

    monkeypatch.setattr(config, "get_api_keys", lambda: ["AIzaStageThreeGeminiKey001"])
    monkeypatch.setattr(config, "MODEL_ROLE_VISION", "vision-model")
    monkeypatch.setattr(config, "MODEL_ROLE_FAST_TOOLS", "fast-model")
    monkeypatch.setattr(config, "get_openrouter_api_keys", lambda: (_ for _ in ()).throw(AssertionError("PDF data must not be sent to OpenRouter.")))
    calls = []

    class Quota:
        def __init__(self):
            self.failures = []
            self.successes = []

        def is_available(self, provider, model, key_index):
            return provider == "Gemini" and key_index == 0

        def record_failure(self, provider, model, key_index, error, status_code=None):
            self.failures.append((provider, model, key_index, error, status_code))

        def record_success(self, provider, model, key_index):
            self.successes.append((provider, model, key_index))

    quota = Quota()
    monkeypatch.setattr(routing_manager, "get_quota_manager", lambda: quota)

    class Models:
        def generate_content(self, *, model, contents, config):
            calls.append((model, contents, config))
            assert contents[1].inline_data.mime_type == "application/pdf"
            if model == "vision-model":
                error = RuntimeError("model unavailable")
                error.response = SimpleNamespace(status_code=404)
                raise error
            return SimpleNamespace(text="OCR text with $x^2$.")

    monkeypatch.setattr(genai, "Client", lambda **_kwargs: SimpleNamespace(models=Models()))
    result = tools_files.read_pdf_document(str(scanned_path), mode="pages", pages="1")
    assert result["ok"] is True
    assert result["used_vision_ocr"] is True
    assert result["pages"][0]["source"] == "vision_ocr"
    assert result["pages"][0]["content"] == "OCR text with $x^2$."
    assert [call[0] for call in calls] == ["vision-model", "fast-model"]
    assert len(quota.failures) == 1
    assert len(quota.successes) == 1


def test_pdf_tool_registration_privacy_and_study_routing():
    from modules.core.routing_manager import _PRIVATE_TOOLS
    from modules.core.task_orchestrator import SAFE_READ_ONLY_TOOLS, _selected_tool_declarations, _system_prompt
    from phone_dashboard import PHONE_ALLOWED_TOOL_NAMES
    from tools import TOOL_DECLARATIONS

    declarations = {
        item["name"]
        for group in TOOL_DECLARATIONS
        for item in group.get("function_declarations", [])
    }
    assert "read_pdf_document" in declarations
    assert "read_pdf_document" in SAFE_READ_ONLY_TOOLS
    assert "read_pdf_document" in _PRIVATE_TOOLS
    assert "read_pdf_document" in PHONE_ALLOWED_TOOL_NAMES
    _, allowed = _selected_tool_declarations("Summarize this course PDF lecture and explain the exam exercises.")
    assert "read_pdf_document" in allowed
    assert re.search(r"read_pdf_document.*overview.*search.*pages", _system_prompt("task", "", allowed), re.DOTALL)
