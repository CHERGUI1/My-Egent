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


def _inspect_pdf(data: bytes) -> dict[str, Any]:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                return {"pages": 0, "snippet": "", "flags": ["encrypted_pdf"]}
        pages = len(reader.pages)
        if pages == 0:
            return {"pages": 0, "snippet": "", "flags": ["empty_pdf"]}
        chunks: list[str] = []
        for idx in range(min(pages, 2)):
            try:
                txt = reader.pages[idx].extract_text() or ""
                if txt.strip():
                    chunks.append(txt.strip())
            except Exception:
                continue
        snippet = _clean_snippet("\n".join(chunks))
        flags: list[str] = []
        if not snippet:
            flags.append("scanned_no_text")
        return {"pages": pages, "snippet": snippet, "flags": flags}
    except Exception as exc:
        return {"pages": 0, "snippet": "", "flags": [f"corrupt_pdf:{type(exc).__name__}"]}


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

    out: dict[str, Any] = {
        "magic_ok": bool(magic_ok and not any(f.startswith("corrupt_") for f in flags)),
        "detected_type": detected,
        "pages": detail.get("pages"),
        "snippet": str(detail.get("snippet") or ""),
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
