"""Local zero-token file inspector for UniShare pending uploads.

Validates real Magic Bytes (blocking executables/HTML/spoofed extensions),
verifies document integrity, and extracts a compact text snippet (~400 chars)
for PDF, DOCX, PPTX, legacy Office, and image files completely offline.
"""
from __future__ import annotations

import io
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

MAX_INSPECT_BYTES = 80 * 1024 * 1024  # 80 MB safety cap
SNIPPET_LIMIT = 400
REVIEW_EXCERPT_LIMIT = 2_400
REVIEW_EXCERPT_LIMIT_SHORT = 4_500
SHORT_PDF_FULL_READ_PAGES = 10
MAX_PDF_SCAN_PAGES = 12
MIN_MEANINGFUL_PAGE_CHARS = 35

_PRIORITY_PAGE_RE = re.compile(
    r"\b(?:sommaire|table\s+des\s+mati[eè]res|chapitre|module|cours|travaux\s+dirig[eé]s|"
    r"s[eé]rie\s+d['e]|td\s*n|examen|contr[oô]le|rattrapage|devoir|universit[eé]|fst|facult[eé]|"
    r"professeur|pr\.|prof\.|ann[eé]e\s+universitaire)\b",
    re.IGNORECASE,
)
_HEADER_TEXT_RE = re.compile(
    r"\b(?:module|mati[eè]re|fili[eè]re|semestre|ann[eé]e\s+universitaire|universit[eé]|fst|tronc\s+commun|deust|licence|master)\b",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b(20[1-3]\d\s*[-/]\s*20[1-3]\d|20[1-3]\d)\b")
_SEMESTER_RE = re.compile(r"\b(S[1-6]|semestre\s*[1-6])\b", re.IGNORECASE)
_TP_RE = re.compile(r"\b(?:tp\s*\d*|travaux\s+pratiques|compte\s+rendu\s+tp|manipulation\s+n)\b", re.IGNORECASE)
_CYCLE_RE = re.compile(r"\b(deust|tronc\s+commun|licence|lst|master|mst)\b", re.IGNORECASE)
_PROF_RE = re.compile(
    r"(?:Pr\.?|Prof\.?|Professeur|Enseignant|Par[ \t]+Pr\.?)[ \t]+([A-ZÀ-ÿ][A-Za-zÀ-ÿ'\-\.]+(?:[ \t]+[A-ZÀ-ÿ][A-Za-zÀ-ÿ'\-\.]+){0,2})",
    re.IGNORECASE,
)

# Dangerous executable/script headers we ALWAYS flag as suspicious
_DANGEROUS_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"MZ", "windows_pe_executable"),
    (b"\x7fELF", "elf_executable"),
    (b"#!", "shell_script"),
    (b"<!doctype html", "html_document"),
    (b"<html", "html_document"),
    (b"<script", "html_script"),
    (b"<?php", "php_script"),
)

_EXT_TO_FAMILY: dict[str, set[str]] = {
    ".pdf": {"pdf"},
    ".docx": {"docx"},
    ".pptx": {"pptx"},
    ".xlsx": {"xlsx"},
    ".doc": {"ole_office"},
    ".ppt": {"ole_office"},
    ".xls": {"ole_office"},
    ".png": {"png"},
    ".jpg": {"jpeg"},
    ".jpeg": {"jpeg"},
    ".webp": {"webp"},
    ".gif": {"gif"},
}

_ALLOWED_FAMILIES = {"pdf", "docx", "pptx", "ole_office", "png", "jpeg", "webp", "gif"}


def detect_magic_type(data: bytes) -> tuple[str, list[str]]:
    """Detect real file format from Magic Bytes (never trusts file extension)."""
    if not data:
        return "empty", ["empty_file"]

    head = data[:512]
    head_low = head.lstrip().lower()
    for sig, label in _DANGEROUS_SIGNATURES:
        if sig in (b"MZ", b"\x7fELF", b"#!"):
            if head.startswith(sig):
                return label, ["executable_or_script_blocked"]
        elif head_low.startswith(sig):
            return label, ["executable_or_script_blocked"]

    if head.startswith(b"%PDF-"):
        return "pdf", []
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", []
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg", []
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp", []
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif", []
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "ole_office", []

    # ZIP-based OOXML formats (DOCX / PPTX / XLSX)
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = set(zf.namelist())
                if "word/document.xml" in names:
                    return "docx", []
                if "ppt/presentation.xml" in names:
                    return "pptx", []
                if "xl/workbook.xml" in names:
                    return "xlsx", []
                return "zip_archive", ["unsupported_zip_archive"]
        except zipfile.BadZipFile:
            return "corrupt_zip", ["corrupt_archive"]

    return "unknown", ["unknown_magic_bytes"]


def _clean_snippet(text: str, limit: int = SNIPPET_LIMIT) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def extract_local_signals(text: str, file_name: str = "") -> dict[str, Any]:
    """Extract deterministic zero-token hints (year, semester S1-S6, professor, category hint)."""
    combined = f"{file_name}\n{text}"
    year_match = _YEAR_RE.search(combined)
    detected_year = re.sub(r"\s+", "", year_match.group(1)).replace("/", "-") if year_match else None

    sem_match = _SEMESTER_RE.search(combined)
    detected_semester = None
    if sem_match:
        digits = re.search(r"[1-6]", sem_match.group(1))
        if digits:
            detected_semester = f"S{digits.group(0)}"

    prof_match = _PROF_RE.search(text)
    detected_professor = prof_match.group(1).strip(" .,:;") if prof_match else None

    low = combined.lower()
    is_tp = bool(_TP_RE.search(combined))
    detected_cycle = None
    cyc_match = _CYCLE_RE.search(combined)
    if cyc_match:
        c_tok = cyc_match.group(1).lower()
        if c_tok in {"deust", "tronc commun"} or c_tok.startswith("tronc"):
            detected_cycle = "deust"
        elif c_tok in {"licence", "lst"}:
            detected_cycle = "licence"
        elif c_tok in {"master", "mst"}:
            detected_cycle = "master"

    cat_hint = None
    if any(k in low for k in ("examen", "contrôle", "controle", "rattrapage", "ds ", "cc ", "cc-", "devoir surveillé", "session normale")):
        cat_hint = "exams"
    elif is_tp or any(k in low for k in ("travaux dirigés", "travaux diriges", "série de td", "serie de td", "td n", "td1", "td2", "td3", "exercice 1")):
        cat_hint = "td"
    elif any(k in low for k in ("chapitre", "sommaire", "table des matières", "polycopié", "cours de", "introduction")):
        cat_hint = "courses"

    return {
        "detected_year": detected_year,
        "detected_semester": detected_semester,
        "detected_cycle": detected_cycle,
        "detected_professor": detected_professor,
        "category_hint": cat_hint,
        "is_tp": is_tp,
    }


def slice_pdf_pages(data: bytes, *, max_pages: int = 3) -> bytes:
    """Slice up to the first `max_pages` of a scanned PDF into a lightweight PDF for native Gemini Vision."""
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter()
    for idx in range(min(len(reader.pages), max(1, max_pages))):
        writer.add_page(reader.pages[idx])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def extract_scanned_pdf_vision_payload(
    data: bytes,
    *,
    max_pages: int = 3,
    max_bytes: int = 4 * 1024 * 1024,
) -> tuple[bytes | None, str]:
    """Guarantee a compact visual attachment (`application/pdf` or compressed `image/jpeg`) for scanned/hybrid PDFs.

    1. Try slicing up to `max_pages` (falling back to 2, then 1 page) if within `max_bytes`.
    2. If even a 1-page PDF exceeds `max_bytes` (e.g. high-res phone scan), extract the largest
       embedded page image via pypdf and compress/resize it cleanly via Pillow to JPEG (~150 KB).
    """
    candidates: list[int] = []
    for k in (max(1, int(max_pages)), 2, 1):
        if k <= max(1, int(max_pages)) and k not in candidates:
            candidates.append(k)

    for k in candidates:
        try:
            sliced = slice_pdf_pages(data, max_pages=k)
            if sliced and len(sliced) <= max_bytes:
                return sliced, "application/pdf"
        except Exception:
            break

    # Fallback for huge single-page photo PDFs: extract embedded image from Page 1 & compress with Pillow
    try:
        from PIL import Image
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if not reader.pages:
            return None, ""
        best_img_bytes = b""
        for p_idx in range(min(len(reader.pages), 2)):
            for img_obj in getattr(reader.pages[p_idx], "images", []):
                raw_img = getattr(img_obj, "data", b"") or b""
                if len(raw_img) > len(best_img_bytes):
                    best_img_bytes = raw_img
            if best_img_bytes:
                break
        if best_img_bytes:
            im = Image.open(io.BytesIO(best_img_bytes))
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            elif im.mode == "L":
                im = im.convert("RGB")
            im.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=78, optimize=True)
            jpeg_bytes = out.getvalue()
            if jpeg_bytes and len(jpeg_bytes) <= max_bytes:
                return jpeg_bytes, "image/jpeg"
    except Exception:
        pass
    return None, ""


def _inspect_pdf(data: bytes) -> dict[str, Any]:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                return {"pages": 0, "snippet": "", "review_excerpt": "", "sampled_pages": [], "flags": ["encrypted_pdf"]}
        pages = len(reader.pages)
        if pages == 0:
            return {"pages": 0, "snippet": "", "review_excerpt": "", "sampled_pages": [], "flags": ["empty_pdf"]}

        meta_parts: list[str] = []
        meta = reader.metadata
        if meta:
            for key, label in (("/Title", "PDF Title"), ("/Subject", "PDF Subject"), ("/Author", "PDF Author")):
                val = str(meta.get(key) or "").strip()
                if val and len(val) <= 140:
                    meta_parts.append(f"{label}: {val}")

        # Adaptive Reading Strategy:
        # - Short PDFs (1..10 pages: exams, TDs, TPs, corriges, or accidental foreign docs):
        #   read ALL pages so nothing important (or non-FST content) on pages 3..10 is missed!
        # - Long PDFs (>10 pages: lecture courses / polycopies):
        #   smart sampling of Page 1 (head+tail), TOC/priority pages, and the final page.
        is_short_pdf = pages <= SHORT_PDF_FULL_READ_PAGES
        scan_limit = pages if is_short_pdf else min(pages, MAX_PDF_SCAN_PAGES)
        excerpt_cap = REVIEW_EXCERPT_LIMIT_SHORT if is_short_pdf else REVIEW_EXCERPT_LIMIT
        collected: list[tuple[int, str, bool]] = []
        total_chars = 0
        page1_clean_txt = ""
        page1_has_images = False
        try:
            page1_has_images = len(list(reader.pages[0].images)) > 0
        except Exception:
            page1_has_images = False
        for idx in range(scan_limit):
            try:
                raw_txt = reader.pages[idx].extract_text() or ""
            except Exception:
                continue
            clean_txt = re.sub(r"\s+", " ", raw_txt).strip()
            if idx == 0:
                page1_clean_txt = clean_txt
            if len(clean_txt) < MIN_MEANINGFUL_PAGE_CHARS:
                if (idx == 0 or is_short_pdf) and clean_txt:
                    collected.append((idx + 1, clean_txt, bool(_PRIORITY_PAGE_RE.search(clean_txt))))
                    total_chars += len(clean_txt)
                continue
            is_priority = bool(_PRIORITY_PAGE_RE.search(clean_txt))
            collected.append((idx + 1, clean_txt, is_priority))
            total_chars += len(clean_txt)

            if not is_short_pdf:
                if len(collected) >= 2 and total_chars >= 700 and any(p[2] for p in collected):
                    break
                if len(collected) >= 4 or total_chars >= excerpt_cap:
                    break

        # For long PDFs, also peek at the last page if not already collected (often holds date/footer/module)
        if not is_short_pdf and pages > scan_limit and len(collected) < 5:
            try:
                last_txt = re.sub(r"\s+", " ", reader.pages[pages - 1].extract_text() or "").strip()
                if len(last_txt) >= MIN_MEANINGFUL_PAGE_CHARS:
                    collected.append((pages, last_txt, bool(_PRIORITY_PAGE_RE.search(last_txt))))
            except Exception:
                pass

        sampled_pages = [p[0] for p in collected]
        ordered = collected if is_short_pdf else sorted(collected, key=lambda p: (not p[2], p[0]))
        excerpt_blocks: list[str] = []
        if meta_parts:
            excerpt_blocks.append(" | ".join(meta_parts))
        per_page_other = 480 if is_short_pdf else 650
        for pno, ptxt, _ in ordered:
            # Word-exported PDFs frequently store Page 1 headers/footers (Module, Filière, Année, Prof)
            # at the VERY END of the page content stream! Always keep BOTH head and tail of Page 1.
            if pno == 1:
                if len(ptxt) <= 1150:
                    chunk = ptxt
                else:
                    chunk = f"{ptxt[:600]} ... {ptxt[-500:]}"
            else:
                chunk = ptxt[:per_page_other]
            excerpt_blocks.append(f"[Page {pno}] {chunk}")
        review_excerpt = _clean_snippet(" \n ".join(excerpt_blocks), limit=excerpt_cap)
        snippet = _clean_snippet(" ".join(p[1] for p in collected[:2]), limit=SNIPPET_LIMIT)

        flags: list[str] = []
        if not collected:
            flags.append("scanned_no_text")
        elif page1_has_images and not _HEADER_TEXT_RE.search(page1_clean_txt):
            # Hybrid PDF (e.g., Word export where the university/module banner is an embedded image):
            # trigger lightweight 1-page visual attachment so Gemini reads the header image too!
            flags.append("page1_image_header")
        return {
            "pages": pages,
            "snippet": snippet,
            "review_excerpt": review_excerpt,
            "sampled_pages": sampled_pages,
            "flags": flags,
        }
    except Exception as exc:
        return {"pages": 0, "snippet": "", "review_excerpt": "", "sampled_pages": [], "flags": [f"corrupt_pdf:{type(exc).__name__}"]}


def _inspect_docx(data: bytes) -> dict[str, Any]:
    try:
        from docx import Document

        doc = Document(io.BytesIO(data))
        paras = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
        snippet = _clean_snippet(" ".join(paras[:12]))
        flags = ["empty_document"] if not snippet else []
        return {"pages": None, "paragraphs": len(paras), "snippet": snippet, "flags": flags}
    except Exception as exc:
        return {"pages": None, "snippet": "", "flags": [f"corrupt_docx:{type(exc).__name__}"]}


def _inspect_pptx(data: bytes) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            slide_names = sorted(
                n for n in zf.namelist()
                if re.match(r"^ppt/slides/slide\d+\.xml$", n)
            )
            texts: list[str] = []
            for sname in slide_names[:3]:
                root = ET.fromstring(zf.read(sname))
                for elem in root.iter():
                    if elem.tag.endswith("}t") and elem.text:
                        texts.append(elem.text.strip())
            snippet = _clean_snippet(" ".join(t for t in texts if t))
            flags = ["empty_presentation"] if not slide_names else ([] if snippet else ["slides_no_text"])
            return {"pages": len(slide_names), "snippet": snippet, "flags": flags}
    except Exception as exc:
        return {"pages": 0, "snippet": "", "flags": [f"corrupt_pptx:{type(exc).__name__}"]}


def _inspect_image(data: bytes) -> dict[str, Any]:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            img.verify()
        with Image.open(io.BytesIO(data)) as img2:
            w, h = img2.size
            fmt = str(img2.format or "").lower()
        flags: list[str] = []
        if w < 100 or h < 100:
            flags.append("tiny_image")
        return {"pages": 1, "dimensions": f"{w}x{h}", "snippet": f"Image {fmt.upper()} ({w}x{h})", "flags": flags}
    except Exception as exc:
        return {"pages": 0, "snippet": "", "flags": [f"corrupt_image:{type(exc).__name__}"]}


def inspect_file_bytes(data: bytes, file_name: str = "") -> dict[str, Any]:
    """Run full local Magic Bytes + structural + text inspection on raw uploaded bytes."""
    size = len(data)
    ext = Path(str(file_name or "")).suffix.lower()
    detected, flags = detect_magic_type(data)
    flags = list(flags)

    if size == 0:
        return {
            "magic_ok": False,
            "detected_type": "empty",
            "pages": 0,
            "snippet": "",
            "verdict": "suspicious",
            "flags": ["empty_file"],
        }

    if size > MAX_INSPECT_BYTES:
        flags.append("oversized_file")

    # Extension spoofing check
    expected_families = _EXT_TO_FAMILY.get(ext)
    if ext and expected_families and detected not in expected_families:
        flags.append(f"extension_mismatch:{ext}->{detected}")

    magic_ok = detected in _ALLOWED_FAMILIES and "executable_or_script_blocked" not in flags and not any(
        f.startswith("extension_mismatch:") for f in flags
    )

    detail: dict[str, Any] = {"pages": None, "snippet": "", "flags": []}
    if detected == "pdf":
        detail = _inspect_pdf(data)
    elif detected == "docx":
        detail = _inspect_docx(data)
    elif detected == "pptx":
        detail = _inspect_pptx(data)
    elif detected in {"png", "jpeg", "webp", "gif"}:
        detail = _inspect_image(data)
    elif detected == "ole_office":
        detail = {"pages": None, "snippet": "Legacy Microsoft Office document (.doc/.ppt)", "flags": []}

    flags.extend(detail.get("flags") or [])

    severe_markers = (
        "empty_file",
        "executable_or_script_blocked",
        "unknown_magic_bytes",
        "unsupported_zip_archive",
        "corrupt_",
        "extension_mismatch:",
        "empty_pdf",
    )
    if not magic_ok or any(any(m in f for m in severe_markers) for f in flags):
        verdict = "suspicious"
    elif flags:
        verdict = "warn"
    else:
        verdict = "ok"

    excerpt_text = str(detail.get("review_excerpt") or detail.get("snippet") or "")
    signals = extract_local_signals(excerpt_text, file_name=file_name)

    out: dict[str, Any] = {
        "magic_ok": bool(magic_ok and not any(f.startswith("corrupt_") for f in flags)),
        "detected_type": detected,
        "pages": detail.get("pages"),
        "snippet": str(detail.get("snippet") or ""),
        "review_excerpt": excerpt_text,
        "sampled_pages": detail.get("sampled_pages") or [],
        "signals": signals,
        "verdict": verdict,
        "flags": flags,
    }
    if detail.get("dimensions"):
        out["dimensions"] = detail["dimensions"]
    return out


def inspect_external_url(url: str, category: str = "") -> dict[str, Any]:
    """Validate an external resource URL (e.g., YouTube or Google Drive link)."""
    raw = str(url or "").strip()
    parsed = urlparse(raw)
    flags: list[str] = []
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        flags.append("invalid_url")
    host = parsed.netloc.lower()
    if category == "youtube" and not any(h in host for h in ("youtube.com", "youtu.be")):
        flags.append("non_youtube_url_in_youtube_category")
    return {
        "magic_ok": not flags,
        "detected_type": "external_url",
        "pages": None,
        "snippet": raw[:SNIPPET_LIMIT],
        "verdict": "suspicious" if "invalid_url" in flags else ("warn" if flags else "ok"),
        "flags": flags,
    }
