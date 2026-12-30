"""Offline Windows WinRT OCR (Arabic + French/Latin) & OpenCV Clean-White-PDF Document Engine for JARVIS.

Provides two high-impact local document capabilities with zero extra pip installs:
1. `extract_text_local`: Bilingual offline OCR (ar-SA + fr-FR merged by word bounding boxes)
   on images (.png/.jpg/.webp/.bmp/.tif) and PDFs (natively rasterized via Windows.Data.Pdf.PdfDocument).
   Supports optional `private_local=True` mode (saves locally + HUD card + clipboard without returning
   raw PII to cloud LLMs) while defaulting to returning clean text directly for maximum utility.
2. `clean_document_to_pdf`: Turns shadowed phone photos, dark screenshots, or photo-based PDFs
   into crisp CamScanner-grade pure-white readable PDFs via OpenCV illumination normalization + Pillow,
   preserving 100% of Arabic typography, tables, stamps, signatures, and math formulas.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from modules.core.background_log import log_background_event

_ROOT_DIR = Path(__file__).resolve().parents[2]
_PS1_SCRIPT = _ROOT_DIR / "scripts" / "winrt_ocr.ps1"
_PS51_EXE = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
_DOC_EXTS = _IMAGE_EXTS | {".pdf"}
_ARABIC_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_LATIN_DIGIT_RE = re.compile(r"[A-Za-zÀ-ÿ0-9]")


def _known_folder_path(folder_guid: str) -> Path | None:
    """Resolve real Windows Known Folder (e.g. OneDrive\\Desktop) via SHGetKnownFolderPath."""
    try:
        import ctypes
        import uuid

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        u = uuid.UUID(folder_guid)
        g = _GUID(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))
        ptr = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(ptr))
        if hr == 0 and ptr.value:
            res = Path(ptr.value)
            ctypes.windll.ole32.CoTaskMemFree(ptr)
            if res.is_dir():
                return res
    except Exception:
        pass
    return None


def _user_search_bases() -> dict[str, list[Path]]:
    home = Path.home()
    onedrive = Path(os.environ.get("OneDrive") or (home / "OneDrive"))
    real_desktop = _known_folder_path("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}")
    real_docs = _known_folder_path("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}")
    real_pics = _known_folder_path("{33E28130-4E1E-4676-835A-98395C3BC3BB}")
    real_dls = _known_folder_path("{374DE290-123F-4565-9164-39C4925E467B}")

    def _dedup(paths: list[Path | None]) -> list[Path]:
        out: list[Path] = []
        seen: set[str] = set()
        for p in paths:
            if p is None or not p.is_dir():
                continue
            key = str(p.resolve()).casefold()
            if key not in seen:
                seen.add(key)
                out.append(p)
        return out

    return {
        "desktop": _dedup([real_desktop, onedrive / "Desktop", onedrive / "Bureau", home / "Desktop"]),
        "documents": _dedup([real_docs, onedrive / "Documents", home / "Documents"]),
        "downloads": _dedup([real_dls, home / "Downloads"]),
        "pictures": _dedup([real_pics, onedrive / "Pictures", onedrive / "Images", home / "Pictures"]),
    }


def _try_with_ext_fallback(cand: Path) -> Path | None:
    if cand.is_file():
        return cand
    if cand.parent.is_dir() and cand.stem:
        # Handle common .jpg <-> .jpeg / .png confusion AND voice-STT spaces/underscores ("test 11" <-> "test11")
        stem_cf = cand.stem.casefold()
        stem_compact = re.sub(r"[\s_\-]+", "", stem_cf)
        for ext in (".jpeg", ".jpg", ".png", ".pdf", ".webp", ".bmp"):
            alt = cand.parent / f"{cand.stem}{ext}"
            if alt.is_file():
                return alt
        try:
            for item in cand.parent.iterdir():
                if not item.is_file() or item.suffix.lower() not in _DOC_EXTS:
                    continue
                item_cf = item.stem.casefold()
                if item_cf == stem_cf or re.sub(r"[\s_\-]+", "", item_cf) == stem_compact:
                    return item
        except OSError:
            pass
    return None


def _strip_known_prefix(norm_path: str) -> tuple[str | None, str]:
    """Match 'OneDrive/Desktop/foo', 'Desktop/foo', or 'C:/Users/x/Desktop/foo' -> (bucket, rel)."""
    m = re.match(
        r"^(?:[A-Za-z]:/Users/[^/]+/)?(?:OneDrive/)?(Desktop|Bureau|Documents|Downloads|Pictures)/(.*)$",
        norm_path,
        flags=re.I,
    )
    if not m:
        return None, norm_path
    raw_b = m.group(1).casefold()
    bucket = "desktop" if raw_b in {"desktop", "bureau"} else raw_b
    return bucket, m.group(2)


def _validate_local_file(raw_path: str) -> tuple[Path | None, str]:
    text = str(raw_path or "").strip().strip('"').strip("'")
    if not text:
        return None, "يرجى تحديد مسار ملف الصورة أو الـ PDF."
    if text.startswith("\\\\") or text.startswith("//"):
        return None, "مسارات الشبكة UNC محظورة لأسباب أمنية."

    norm = text.replace("\\", "/")
    bases = _user_search_bases()
    p = Path(text).expanduser()
    found: Path | None = None

    if p.is_absolute():
        found = _try_with_ext_fallback(p)
        if found is None:
            bucket, rel = _strip_known_prefix(norm)
            if bucket:
                for b in bases.get(bucket, []):
                    hit = _try_with_ext_fallback(b / rel)
                    if hit is not None:
                        found = hit
                        break
    else:
        bucket, rel = _strip_known_prefix(norm)
        if bucket:
            for b in bases.get(bucket, []):
                hit = _try_with_ext_fallback(b / rel)
                if hit is not None:
                    found = hit
                    break
        if found is None:
            all_bases = [*bases["desktop"], *bases["downloads"], *bases["documents"], *bases["pictures"], _ROOT_DIR]
            for b in all_bases:
                hit = _try_with_ext_fallback(b / p)
                if hit is not None:
                    found = hit
                    break

    if found is None:
        return None, f"الملف غير موجود: {text}"
    try:
        resolved = found.resolve(strict=True)
    except OSError:
        return None, f"الملف غير موجود: {text}"
    if not resolved.is_file():
        return None, f"المسار ليس ملفاً صالحاً: {resolved}"
    if resolved.suffix.lower() not in _DOC_EXTS:
        return None, f"الامتداد '{resolved.suffix}' غير مدعوم. الامتدادات المدعومة: PDF وPNG/JPG/WEBP/BMP/TIFF."
    return resolved, ""


def _parse_page_list(pages: str | list[int] | None, max_pages: int = 20) -> list[int]:
    if pages is None or pages == "":
        return []
    if isinstance(pages, list):
        out = [int(p) for p in pages if str(p).strip().isdigit() and int(p) >= 1]
        return sorted(set(out))[:max_pages]
    out_set: set[int] = set()
    for part in str(pages).replace(";", ",").split(","):
        tok = part.strip()
        if not tok:
            continue
        if "-" in tok:
            a_s, b_s = tok.split("-", 1)
            if a_s.strip().isdigit() and b_s.strip().isdigit():
                a, b = int(a_s.strip()), int(b_s.strip())
                if a <= b:
                    for n in range(a, min(b + 1, a + max_pages)):
                        if n >= 1:
                            out_set.add(n)
        elif tok.isdigit() and int(tok) >= 1:
            out_set.add(int(tok))
    return sorted(out_set)[:max_pages]


def _run_winrt_ps1(payload: dict[str, Any], *, timeout: int = 60) -> dict[str, Any]:
    ps_exe = str(_PS51_EXE) if _PS51_EXE.is_file() else (shutil.which("powershell") or "powershell.exe")
    if not _PS1_SCRIPT.is_file():
        return {"ok": False, "error": f"WinRT OCR helper script missing: {_PS1_SCRIPT}"}
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [
                ps_exe,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(_PS1_SCRIPT),
            ],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            creationflags=creationflags,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"انتهت مهلة معالجة WinRT OCR ({timeout}s). جرّب تحديد عدد صفحات أقل."}
    except OSError as exc:
        return {"ok": False, "error": f"تعذر تشغيل Windows PowerShell 5.1 لـ OCR: {exc}"}

    raw_out = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
    if raw_out:
        # Take the last JSON line in case any runtime warning printed before JSON
        for line in reversed(raw_out.splitlines()):
            line_s = line.strip()
            if line_s.startswith("{") and line_s.endswith("}"):
                try:
                    parsed = json.loads(line_s)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
    err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[:280]
    return {"ok": False, "error": err or f"WinRT OCR failed (exit {proc.returncode})."}


def _box_iou(a: dict[str, Any], b: dict[str, Any]) -> float:
    ax1, ay1 = float(a.get("x", 0)), float(a.get("y", 0))
    ax2, ay2 = ax1 + max(1.0, float(a.get("w", 1))), ay1 + max(1.0, float(a.get("h", 1)))
    bx1, by1 = float(b.get("x", 0)), float(b.get("y", 0))
    bx2, by2 = bx1 + max(1.0, float(b.get("w", 1))), by1 + max(1.0, float(b.get("h", 1)))
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    area_a = (ax2 - ax1) * (ay2 - ay1)
    area_b = (bx2 - bx1) * (by2 - by1)
    return inter / max(1.0, area_a + area_b - inter)


def _merge_bilingual_page(lang_results: dict[str, dict[str, Any]]) -> str:
    """Merge Arabic (ar-*) and French/English (fr-*/en-*) OCR results cleanly on bilingual pages."""
    if not lang_results:
        return ""
    if len(lang_results) == 1:
        only = next(iter(lang_results.values()))
        return str(only.get("text") or "").strip()

    ar_key = next((k for k in lang_results if k.lower().startswith("ar")), None)
    lat_key = next((k for k in lang_results if not k.lower().startswith("ar")), None)
    if not ar_key or not lat_key:
        best = max(lang_results.values(), key=lambda v: len(str(v.get("text") or "")))
        return str(best.get("text") or "").strip()

    ar_words = list(lang_results[ar_key].get("words") or [])
    lat_words = list(lang_results[lat_key].get("words") or [])

    if not ar_words:
        return str(lang_results[lat_key].get("text") or "").strip()
    if not lat_words:
        return str(lang_results[ar_key].get("text") or "").strip()

    # Check if page is purely Arabic or purely Latin to preserve native WinRT line breaks when unilingual
    ar_char_count = sum(len(_ARABIC_RE.findall(str(w.get("text") or ""))) for w in ar_words)
    lat_char_count = sum(len(re.findall(r"[A-Za-zÀ-ÿ]", str(w.get("text") or ""))) for w in lat_words)
    if ar_char_count == 0:
        return str(lang_results[lat_key].get("text") or "").strip()
    if lat_char_count < 3 and ar_char_count >= 10:
        return str(lang_results[ar_key].get("text") or "").strip()

    # Bilingual page: prefer Arabic words from ar-SA and Latin/digit words from fr-FR on overlapping boxes
    merged: list[dict[str, Any]] = []
    for w in ar_words:
        txt = str(w.get("text") or "").strip()
        if txt and _ARABIC_RE.search(txt):
            merged.append({**w, "text": txt, "is_ar": True})

    for w in lat_words:
        txt = str(w.get("text") or "").strip()
        if not txt or not _LATIN_DIGIT_RE.search(txt):
            continue
        if any(_box_iou(w, existing) > 0.42 for existing in merged):
            continue
        merged.append({**w, "text": txt, "is_ar": False})

    if not merged:
        return str(lang_results[ar_key].get("text") or lang_results[lat_key].get("text") or "").strip()

    # Group into horizontal lines by Y-center proximity
    merged.sort(key=lambda w: float(w.get("y", 0)) + float(w.get("h", 0)) / 2.0)
    lines: list[list[dict[str, Any]]] = []
    for w in merged:
        yc = float(w.get("y", 0)) + float(w.get("h", 0)) / 2.0
        h = max(8.0, float(w.get("h", 12)))
        placed = False
        for ln in reversed(lines[-4:]):
            ref_yc = sum(float(x.get("y", 0)) + float(x.get("h", 0)) / 2.0 for x in ln) / len(ln)
            ref_h = max(8.0, sum(float(x.get("h", 12)) for x in ln) / len(ln))
            if abs(yc - ref_yc) <= max(h, ref_h) * 0.65:
                ln.append(w)
                placed = True
                break
        if not placed:
            lines.append([w])

    out_lines: list[str] = []
    for ln in lines:
        ar_in_line = sum(1 for w in ln if w.get("is_ar"))
        rtl_line = ar_in_line >= (len(ln) - ar_in_line)
        ln.sort(key=lambda w: float(w.get("x", 0)), reverse=rtl_line)
        out_lines.append(" ".join(str(w["text"]) for w in ln))
    return "\n".join(out_lines).strip()


def extract_text_local(
    file_path: str,
    *,
    pages: str | list[int] | None = None,
    private_local: bool = False,
    save_txt: bool = False,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Run offline Windows WinRT OCR (Arabic + French/Latin) on an image or PDF file."""
    resolved, err = _validate_local_file(file_path)
    if resolved is None:
        return {"ok": False, "error": err}

    page_list = _parse_page_list(pages, max_pages=20)
    t0 = time.monotonic()
    res = _run_winrt_ps1(
        {
            "mode": "ocr",
            "path": str(resolved),
            "pages": page_list,
        },
        timeout=75,
    )
    if not res.get("ok"):
        log_background_event("local_ocr", "ocr_failed", ok=False, detail=str(res.get("error") or "")[:200], work_dir=work_dir)
        return {"ok": False, "error": str(res.get("error") or "فشل الـ OCR المحلي.")}

    raw_pages = res.get("pages") or []
    extracted_pages: list[dict[str, Any]] = []
    full_parts: list[str] = []
    for p in raw_pages:
        pnum = int(p.get("page") or 1)
        merged_txt = _merge_bilingual_page(p.get("languages") or {})
        extracted_pages.append({"page": pnum, "text": merged_txt})
        if merged_txt:
            if len(raw_pages) > 1:
                full_parts.append(f"--- صفحة {pnum} ---\n{merged_txt}")
            else:
                full_parts.append(merged_txt)

    full_text = "\n\n".join(full_parts).strip()
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    langs_used = list(res.get("languages") or [])

    saved_txt_path = ""
    if save_txt or private_local:
        txt_out = resolved.with_name(f"{resolved.stem}_ocr.txt")
        txt_out.write_text(full_text, encoding="utf-8")
        saved_txt_path = str(txt_out)

    log_background_event(
        "local_ocr",
        "ocr_completed",
        ok=True,
        detail=f"{resolved.name}: pages={len(extracted_pages)} chars={len(full_text)} langs={langs_used} ({elapsed_ms}ms)",
        work_dir=work_dir,
    )

    if private_local:
        hud_card_id = ""
        try:
            import pyperclip
            if full_text:
                pyperclip.copy(full_text)
        except Exception:
            pass
        try:
            from modules.desktop import hud_cards
            card_res = hud_cards.push_card(
                f"OCR: {resolved.name}",
                full_text[:2800] or "لم يتم العثور على نص واضح في الملف.",
                card_type="note",
                source="local_ocr",
                work_dir=work_dir,
            )
            if card_res.get("ok"):
                hud_card_id = str((card_res.get("card") or {}).get("id") or "")
        except Exception:
            pass
        return {
            "ok": True,
            "private_local": True,
            "path": str(resolved),
            "saved_path": saved_txt_path,
            "hud_card_id": hud_card_id,
            "page_count": int(res.get("page_count") or len(extracted_pages)),
            "pages_processed": len(extracted_pages),
            "char_count": len(full_text),
            "languages": langs_used,
            "message": f"تم استخراج النص محلياً بالكامل ({len(full_text)} حرفاً) وحفظه في {saved_txt_path} ونسخه للحافظة وعرضه على الشاشة دون إرساله للسحابة.",
        }

    return {
        "ok": True,
        "path": str(resolved),
        "saved_path": saved_txt_path,
        "page_count": int(res.get("page_count") or len(extracted_pages)),
        "pages_processed": len(extracted_pages),
        "languages": langs_used,
        "char_count": len(full_text),
        "text": full_text[:24_000],
        "pages": extracted_pages,
        "message": (
            f"تمت قراءة الملف محلياً عبر Windows OCR ({len(extracted_pages)} صفحة، {len(full_text)} حرفاً)."
            if full_text
            else "لم يتم العثور على نص مقروء داخل الصورة/الملف."
        ),
    }


def _whiten_page_cv2(img_bgr: Any, *, mode: str = "crisp_white") -> Any:
    """Turn a shadowed photo or dark scan into a crisp CamScanner-grade pure-white page while preserving Arabic glyphs & stamps."""
    import cv2
    import numpy as np

    h, w = img_bgr.shape[:2]
    # Kernel size proportional to page dimension so uneven shadows normalize without washing out bold headers
    k = max(21, int(min(h, w) * 0.045) | 1)
    k = min(k, 81)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))

    if mode == "bw_scan":
        gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
        dil = cv2.dilate(gray, kernel)
        bg = cv2.GaussianBlur(dil, (k, k), 0)
        norm = cv2.divide(gray, bg, scale=255)
        # Gentle white-floor stretch + light denoise
        clean = np.clip((norm.astype(np.float32) - 18.0) * (255.0 / 212.0), 0, 255).astype(np.uint8)
        clean = cv2.fastNlMeansDenoising(clean, None, h=6, templateWindowSize=7, searchWindowSize=15)
        return cv2.cvtColor(clean, cv2.COLOR_GRAY2RGB)

    # Default 'crisp_white': preserves blue/red ink, stamps, and diagrams while whitening paper background cleanly!
    channels = cv2.split(img_bgr)
    norm_channels = []
    for ch in channels:
        dil = cv2.dilate(ch, kernel)
        bg = cv2.GaussianBlur(dil, (k, k), 0)
        div = cv2.divide(ch, bg, scale=255)
        # Push near-white paper (above ~226) to crisp #FFFFFF while keeping dark ink sharp
        stretched = np.clip((div.astype(np.float32) - 12.0) * (255.0 / 218.0), 0, 255).astype(np.uint8)
        norm_channels.append(stretched)
    merged_bgr = cv2.merge(norm_channels)
    # Mild unsharp mask for razor-sharp Arabic & Latin edges
    blur = cv2.GaussianBlur(merged_bgr, (0, 0), sigmaX=1.0)
    sharp_bgr = cv2.addWeighted(merged_bgr, 1.25, blur, -0.25, 0)
    return cv2.cvtColor(sharp_bgr, cv2.COLOR_BGR2RGB)


def _resolve_output_path(raw_output: str, source_resolved: Path, default_suffix: str) -> Path:
    text = str(raw_output or "").strip().strip('"').strip("'")
    if not text:
        return source_resolved.with_name(f"{source_resolved.stem}{default_suffix}")
    norm = text.replace("\\", "/")
    bases = _user_search_bases()
    p = Path(text).expanduser()
    bucket, rel = _strip_known_prefix(norm)
    if bucket and bases.get(bucket):
        out = bases[bucket][0] / rel
    elif p.is_absolute():
        out = p
    else:
        out = source_resolved.parent / p
    out = out.resolve()
    if out.suffix.lower() != ".pdf":
        out = out.with_suffix(".pdf")
    return out


def _is_actual_pdf_file(path: Path) -> bool:
    """Verify PDF magic bytes (%PDF-) so a misnamed JPEG/PNG with .pdf extension does not crash PdfDocument."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
        return head.startswith(b"%PDF-")
    except OSError:
        return path.suffix.lower() == ".pdf"


def _find_headless_browser() -> Path | None:
    candidates = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    for c in candidates:
        if c.is_file():
            return c
    for name in ("chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def _sanitize_html_fragment(raw_html: str) -> str:
    """Strip scripts/event handlers from model-generated semantic HTML before printing locally."""
    text = str(raw_html or "").strip()
    text = re.sub(r"^```(?:html)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    text = re.sub(r"<(script|iframe|object|embed|link|meta|style)[^>]*>.*?</\1>", "", text, flags=re.I | re.S)
    text = re.sub(r"<(script|iframe|object|embed|link|meta)[^>]*/?>", "", text, flags=re.I)
    text = re.sub(r"\son[a-z]+\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)", "", text, flags=re.I)
    text = re.sub(r"javascript\s*:", "", text, flags=re.I)
    return text.strip()


def _text_to_clean_html_blocks(text: str) -> str:
    import html as _html

    blocks: list[str] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        esc = _html.escape(line)
        if re.match(r"^(Exercice|Exercise|Partie|Chapitre|Module|Question|تمرين|الجزء|الفصل)\b", line, flags=re.I):
            blocks.append(f'<h2 dir="auto">{esc}</h2>')
        elif re.match(r"^[-•*]\s+", line):
            blocks.append(f'<p class="bullet" dir="auto">{esc}</p>')
        else:
            blocks.append(f'<p dir="auto">{esc}</p>')
    return "\n".join(blocks)


def _extract_non_thought_text(resp: Any) -> str:
    """Extract only final answer text from Gemini responses, strictly excluding internal thought parts."""
    try:
        cands = getattr(resp, "candidates", None) or []
        if cands:
            content = getattr(cands[0], "content", None)
            parts = getattr(content, "parts", None) or []
            clean_parts = [
                str(getattr(p, "text", "") or "")
                for p in parts
                if getattr(p, "text", None) and not getattr(p, "thought", False)
            ]
            if clean_parts:
                return "".join(clean_parts)
    except Exception:
        pass
    return str(getattr(resp, "text", "") or "")


def _looks_like_clean_html(fragment: str) -> bool:
    low = str(fragment or "").casefold()
    if len(low) < 40:
        return False
    if not any(tag in low for tag in ("<p", "<h1", "<h2", "<h3", "<div", "<table", "<ol", "<ul")):
        return False
    # Reject leaked chain-of-thought / scratchpad commentary
    if any(leak in low for leak in ("final check on the", "let's double check", "let me check the image", "* *final check")):
        return False
    return True


def _transcribe_page_to_html_gemini(page_rgb_pil: Any, *, work_dir: Path | None = None) -> str:
    """Use Gemini Vision (via config MODEL_ROLE_PRO/VISION + key failover) to faithfully transcribe a document photo into clean semantic HTML."""
    import io

    try:
        from config import MODEL_ROLE_PRO, MODEL_ROLE_VISION, get_api_keys
        from google import genai
        from google.genai import types
        from modules.core.routing_manager import get_quota_manager
    except Exception as exc:
        log_background_event("local_ocr", "typeset_gemini_import_error", ok=False, detail=str(exc)[:180], work_dir=work_dir)
        return ""

    keys = [k for k in (get_api_keys() or []) if k]
    if not keys:
        return ""

    # Resize to crisp <=1800px JPEG for high accuracy on dense exams/math with low token usage
    im = page_rgb_pil.copy()
    im.thumbnail((1800, 1800))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=88)
    img_bytes = buf.getvalue()

    prompt = (
        "Transcribe this photographed document/exam page FAITHFULLY and COMPLETELY into clean semantic HTML body tags ONLY "
        "(allowed tags: <h1>, <h2>, <h3>, <p>, <ul>, <ol>, <li>, <strong>, <em>, <sub>, <sup>, <table>, <tr>, <th>, <td>, <hr>, <div>, <span>). "
        "CRITICAL RULES:\n"
        "1. Transcribe EVERY single line, question, number, point value, header, footer, and table cell — NEVER omit or summarize anything.\n"
        "2. Preserve the EXACT original language(s) (French, Arabic, English — NEVER translate or confuse French with Arabic).\n"
        "3. Add dir=\"auto\" on top-level blocks. If the top header has a left French block and right Arabic block, place them cleanly in a <div class=\"doc-header\"> with <div class=\"hdr-left\"> and <div class=\"hdr-right\" dir=\"rtl\">.\n"
        "4. Reproduce ALL math/physics formulas accurately using Unicode (Ω, φ, ω, Δ, μ, ·, ×, ≤, ≥, √) with <sub>/<sup>, and for stacked fractions use: <span class=\"frac\"><span class=\"num\">A</span><span class=\"den\">B</span></span> (for example H(jω) = <span class=\"frac\"><span class=\"num\">Vs(jω)</span><span class=\"den\">Ve(jω)</span></span>).\n"
        "5. Reproduce tables using clean HTML <table><tr><th>...</th></tr><tr><td>...</td></tr></table> with exact rows and columns.\n"
        "6. If there is a hand-drawn or printed circuit/diagram/figure, insert a concise placeholder box: <div class=\"fig-note\">[Schéma / Figure : brief accurate description of components & values shown]</div>. Omit stylized unreadable emblem/seal glyphs rather than approximating them with random Greek symbols.\n"
        "7. Output ONLY the raw HTML fragment starting directly with an HTML tag (no <html>, no <head>, no <style>, no markdown ``` fences, no thinking or commentary)."
    )
    quota_manager = get_quota_manager()
    models = list(dict.fromkeys((MODEL_ROLE_PRO, MODEL_ROLE_VISION)))
    last_err = ""
    for key_index, api_key in enumerate(keys):
        for model in models:
            if not quota_manager.is_available("Gemini", model, key_index):
                continue
            try:
                client = genai.Client(api_key=api_key)
                if "gemini-3" in str(model).lower():
                    t_cfg = types.ThinkingConfig(include_thoughts=False, thinking_level=types.ThinkingLevel.MINIMAL)
                else:
                    t_cfg = types.ThinkingConfig(include_thoughts=False, thinking_budget=0)
                gen_cfg = types.GenerateContentConfig(
                    temperature=0.05,
                    max_output_tokens=8192,
                    thinking_config=t_cfg,
                )
                resp = client.models.generate_content(
                    model=model,
                    contents=[
                        types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"),
                        prompt,
                    ],
                    config=gen_cfg,
                )
                txt = _sanitize_html_fragment(_extract_non_thought_text(resp))
                if _looks_like_clean_html(txt):
                    quota_manager.record_success("Gemini", model, key_index)
                    return txt
                last_err = f"{model}: invalid_or_truncated_html (len={len(txt)})"
            except Exception as exc:
                safe_err = re.sub(r"(?:AIza|AQ\.)[^\s\"']+", "[REDACTED]", str(exc).replace(api_key, "[REDACTED]"))[:200]
                last_err = f"{model}: {safe_err}"
                response = getattr(exc, "response", None)
                status_code = getattr(response, "status_code", None) or getattr(exc, "code", None)
                quota_manager.record_failure("Gemini", model, key_index, safe_err, status_code=status_code)
                continue
    if last_err:
        log_background_event("local_ocr", "typeset_gemini_fallback", ok=False, detail=last_err[:220], work_dir=work_dir)
    return ""


def _build_a4_html(body_html: str) -> str:
    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<style>
@page {{ size: A4; margin: 12mm 15mm 12mm 15mm; }}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  background: #ffffff;
  color: #111827;
  font-family: "Segoe UI", "Calibri", "Arial", sans-serif;
  font-size: 10pt;
  line-height: 1.5;
}}
.doc-page {{ page-break-after: always; }}
.doc-page:last-child {{ page-break-after: auto; }}
.doc-header {{
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 14px;
  border-bottom: 1.5px solid #1f2937;
  padding-bottom: 6px;
  margin-bottom: 10px;
  font-size: 9pt;
}}
.hdr-left {{ text-align: left; }}
.hdr-right {{ text-align: right; direction: rtl; }}
h1 {{
  font-size: 15pt;
  font-weight: 700;
  margin: 0 0 10px 0;
  padding-bottom: 6px;
  border-bottom: 1.5px solid #1f2937;
  color: #0f172a;
}}
h2 {{
  font-size: 12pt;
  font-weight: 700;
  margin: 14px 0 6px 0;
  color: #111827;
  text-decoration: underline;
  text-underline-offset: 3px;
}}
h3 {{ font-size: 11pt; font-weight: 700; margin: 10px 0 4px 0; color: #1e293b; }}
p {{ margin: 0 0 8px 0; }}
ul, ol {{ margin: 4px 0 9px 0; padding-inline-start: 22px; }}
li {{ margin: 3px 0; }}
table {{ width: auto; min-width: 60%; margin: 10px auto; border-collapse: collapse; font-size: 10pt; }}
th, td {{ border: 1px solid #334155; padding: 5px 10px; text-align: center; }}
th {{ background: #f1f5f9; font-weight: 700; }}
td:first-child, th:first-child {{ text-align: start; }}
hr {{ border: none; border-top: 1px solid #cbd5e1; margin: 10px 0; }}
code {{
  font-family: "Consolas", "Courier New", monospace;
  background: #f1f5f9;
  padding: 1px 4px;
  border-radius: 3px;
  font-size: 0.92em;
}}
pre {{
  background: #f8fafc;
  border: 1px solid #cbd5e1;
  border-radius: 6px;
  padding: 10px 12px;
  overflow-x: auto;
  font-size: 9pt;
}}
pre code {{ background: transparent; padding: 0; }}
.math-inline {{ font-family: "Cambria Math", "Segoe UI Symbol", "Segoe UI", serif; }}
.math-block {{
  font-family: "Cambria Math", "Segoe UI Symbol", "Segoe UI", serif;
  font-size: 11.2pt;
  text-align: center;
  margin: 10px auto;
  padding: 8px 14px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  border-radius: 6px;
}}
.frac {{
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  vertical-align: middle;
  margin: 0 3px;
  font-size: 0.92em;
  line-height: 1.15;
}}
.frac .num {{ border-bottom: 1px solid #111827; padding: 0 4px 1px 4px; }}
.frac .den {{ padding: 1px 4px 0 4px; }}
.fig-note {{
  border: 1px dashed #64748b;
  background: #f8fafc;
  border-radius: 6px;
  padding: 9px 12px;
  margin: 10px 0;
  font-style: italic;
  color: #334155;
  font-size: 9.5pt;
}}
</style>
</head>
<body>
{body_html}
</body>
</html>"""


def _render_html_to_pdf_browser(html_doc: str, out_pdf: Path) -> tuple[bool, str]:
    browser = _find_headless_browser()
    if browser is None:
        return False, "لم يتم العثور على Chrome أو Edge لطباعة الـ PDF."
    tmp_dir = Path(tempfile.mkdtemp(prefix="jarvis_typeset_"))
    try:
        prof_dir = tmp_dir / "prof"
        html_file = tmp_dir / "document.html"
        tmp_pdf = tmp_dir / "output.pdf"
        html_file.write_text(html_doc, encoding="utf-8")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = [
            str(browser),
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={prof_dir}",
            "--no-pdf-header-footer",
            f"--print-to-pdf={tmp_pdf}",
            html_file.as_uri(),
        ]
        res = subprocess.run(
            cmd,
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
            timeout=35,
        )
        if res.returncode == 0 and _is_actual_pdf_file(tmp_pdf) and tmp_pdf.stat().st_size > 500:
            out_pdf.parent.mkdir(parents=True, exist_ok=True)
            staging = out_pdf.with_name(f".{out_pdf.stem}.{os.getpid()}.tmp")
            try:
                shutil.copy2(tmp_pdf, staging)
                os.replace(staging, out_pdf)
            finally:
                if staging.exists():
                    staging.unlink(missing_ok=True)
            if _is_actual_pdf_file(out_pdf):
                return True, ""
            return False, "تعذر التحقق من توقيع ملف الـ PDF بعد الحفظ."
        err = (res.stderr or b"").decode("utf-8", errors="replace").strip()[:220]
        return False, err or f"exit {res.returncode}"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def create_pdf_from_content(
    out_pdf: Path,
    *,
    title: str = "",
    content: str = "",
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Render Markdown/text/LaTeX content into a verified A4 PDF at an already-authorized Path."""
    from modules.desktop.math_format import markdown_to_html

    t0 = time.monotonic()
    body_html = markdown_to_html(title, content)
    if not body_html.strip():
        return {"ok": False, "error": "محتوى ملف الـ PDF فارغ."}
    full_html = _build_a4_html(f'<section class="doc-page">{body_html}</section>')
    ok_pdf, pdf_err = _render_html_to_pdf_browser(full_html, out_pdf)
    if not ok_pdf:
        log_background_event("local_ocr", "create_pdf_failed", ok=False, detail=pdf_err[:200], work_dir=work_dir)
        return {"ok": False, "error": f"تعذر إنشاء ملف الـ PDF: {pdf_err}"}

    size_kb = round(out_pdf.stat().st_size / 1024, 1)
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    log_background_event(
        "local_ocr",
        "create_pdf_ok",
        ok=True,
        detail=f"{out_pdf.name} ({size_kb}KB, {elapsed_ms}ms)",
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "path": str(out_pdf),
        "output_path": str(out_pdf),
        "size_kb": size_kb,
        "verified_pdf": True,
        "message": f"تم إنشاء ملف PDF صالح ومنسّق ({size_kb} KB) في {out_pdf}.",
    }


def _typeset_document_to_pdf(
    resolved: Path,
    out_pdf: Path,
    *,
    pages: str | list[int] | None = None,
    use_gemini: bool = True,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Extract and re-typeset an image or scanned PDF onto brand-new crisp white selectable-text A4 PDF pages."""
    import cv2
    import numpy as np
    from PIL import Image

    t0 = time.monotonic()
    page_images: list[tuple[int, Image.Image]] = []
    tmp_dir: Path | None = None
    try:
        if _is_actual_pdf_file(resolved):
            tmp_dir = Path(tempfile.mkdtemp(prefix="jarvis_pdf_ts_"))
            page_list = _parse_page_list(pages, max_pages=12)
            render_res = _run_winrt_ps1(
                {
                    "mode": "render_pdf",
                    "path": str(resolved),
                    "pages": page_list,
                    "out_dir": str(tmp_dir),
                    "scale": 2.0,
                },
                timeout=75,
            )
            if not render_res.get("ok"):
                return {"ok": False, "error": str(render_res.get("error") or "تعذر تحويل صفحات الـ PDF.")}
            for item in render_res.get("rendered") or []:
                pnum = int(item.get("page") or 1)
                with Image.open(str(item["path"])) as im:
                    page_images.append((pnum, im.convert("RGB").copy()))
        else:
            data = np.fromfile(str(resolved), dtype=np.uint8)
            bgr = cv2.imdecode(data, cv2.IMREAD_COLOR)
            if bgr is not None:
                rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                page_images.append((1, Image.fromarray(rgb).convert("RGB")))
            else:
                with Image.open(resolved) as im:
                    page_images.append((1, im.convert("RGB").copy()))

        if not page_images:
            return {"ok": False, "error": "تعذر تحميل صفحات الوثيقة لإعادة تنسيقها."}

        # Pre-fetch offline WinRT OCR as fallback (or when use_gemini=False)
        offline_pages_map: dict[int, str] = {}
        html_sections: list[str] = []
        used_engine = "winrt_ocr"

        for pnum, pil_im in page_images:
            frag = _transcribe_page_to_html_gemini(pil_im, work_dir=work_dir) if use_gemini else ""
            if frag:
                used_engine = "gemini_typeset"
            else:
                if not offline_pages_map:
                    ocr_res = extract_text_local(str(resolved), pages=[p for p, _ in page_images], work_dir=work_dir)
                    if ocr_res.get("ok"):
                        for op in ocr_res.get("pages") or []:
                            offline_pages_map[int(op.get("page") or 1)] = str(op.get("text") or "")
                frag = _text_to_clean_html_blocks(offline_pages_map.get(pnum, ""))
            if frag:
                html_sections.append(f'<section class="doc-page">{frag}</section>')

        if not html_sections:
            return {"ok": False, "error": "لم يتم استخراج أي نص لإعادة تنسيقه في الصفحة البيضاء."}

        full_html = _build_a4_html("".join(html_sections))

        ok_pdf, pdf_err = _render_html_to_pdf_browser(full_html, out_pdf)
        if not ok_pdf:
            return {"ok": False, "error": f"تعذر طباعة الصفحة المنسّقة إلى PDF: {pdf_err}"}

        size_kb = round(out_pdf.stat().st_size / 1024, 1)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        log_background_event(
            "local_ocr",
            "typeset_pdf_created",
            ok=True,
            detail=f"{resolved.name} -> {out_pdf.name} ({len(html_sections)}p, {used_engine}, {size_kb} KB, {elapsed_ms}ms)",
            work_dir=work_dir,
        )
        return {
            "ok": True,
            "source_path": str(resolved),
            "output_path": str(out_pdf),
            "pages": len(html_sections),
            "size_kb": size_kb,
            "mode": "typeset",
            "engine": used_engine,
            "message": f"تم استخراج المحتوى وإعادة كتابته وتنسيقه في ملف PDF أبيض ناصع وقابل للتحديد ({len(html_sections)} صفحة، {size_kb} KB) في {out_pdf}.",
        }
    finally:
        for _, im in page_images:
            try:
                im.close()
            except Exception:
                pass
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def clean_document_to_pdf(
    file_path: str,
    *,
    output_path: str = "",
    pages: str | list[int] | None = None,
    mode: str = "typeset",
    use_gemini: bool = True,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Turn a photo/screenshot/scanned PDF (or Markdown/text note) into a clean A4 white PDF."""
    # Support .md / .txt inputs cleanly via the shared HTML->PDF renderer without loading cv2/PIL!
    raw_in = str(file_path or "").strip().strip('"')
    if Path(raw_in).suffix.lower() in {".md", ".markdown", ".txt"}:
        import tools_files as _tf

        src_txt = _tf._resolve_approved_path(raw_in, must_be_file=True, permission="read")
        if src_txt is None:
            return _tf._ungranted_result(_tf._ungranted_target(raw_in), "read", "read_text_file", {"path": raw_in})
        text_body = src_txt.read_text(encoding="utf-8", errors="replace")
        out_spec = str(output_path or "").strip() or str(src_txt.with_suffix(".pdf"))
        return _tf.create_pdf_document(out_spec, title=src_txt.stem.replace("_", " "), content=text_body)

    import cv2
    import numpy as np
    from PIL import Image

    resolved, err = _validate_local_file(file_path)
    if resolved is None:
        return {"ok": False, "error": err}

    clean_mode = str(mode or "typeset").strip().lower()
    if clean_mode not in {"typeset", "crisp_white", "bw_scan"}:
        clean_mode = "typeset"

    suffix_tag = "_typed.pdf" if clean_mode == "typeset" else "_clean.pdf"
    out_pdf = _resolve_output_path(output_path, resolved, suffix_tag)
    out_pdf.parent.mkdir(parents=True, exist_ok=True)

    if clean_mode == "typeset":
        return _typeset_document_to_pdf(
            resolved,
            out_pdf,
            pages=pages,
            use_gemini=use_gemini,
            work_dir=work_dir,
        )

    t0 = time.monotonic()
    pil_pages: list[Image.Image] = []
    tmp_dir: Path | None = None
    try:
        if _is_actual_pdf_file(resolved):
            tmp_dir = Path(tempfile.mkdtemp(prefix="jarvis_pdf_clean_"))
            page_list = _parse_page_list(pages, max_pages=20)
            render_res = _run_winrt_ps1(
                {
                    "mode": "render_pdf",
                    "path": str(resolved),
                    "pages": page_list,
                    "out_dir": str(tmp_dir),
                    "scale": 2.2,
                },
                timeout=75,
            )
            if not render_res.get("ok"):
                return {"ok": False, "error": str(render_res.get("error") or "تعذر تحويل صفحات الـ PDF.")}
            rendered = render_res.get("rendered") or []
            if not rendered:
                return {"ok": False, "error": "لم يتم العثور على صفحات لتحويلها."}
            for item in rendered:
                img_path = Path(str(item["path"]))
                data = np.fromfile(str(img_path), dtype=np.uint8)
                bgr = cv2.imdecode(data, cv2.IMREAD_COLOR)
                if bgr is None:
                    continue
                rgb = _whiten_page_cv2(bgr, mode=clean_mode)
                pil_pages.append(Image.fromarray(rgb).convert("RGB"))
        else:
            # Handle Unicode paths safely on Windows via np.fromfile + cv2.imdecode
            data = np.fromfile(str(resolved), dtype=np.uint8)
            bgr = cv2.imdecode(data, cv2.IMREAD_COLOR)
            if bgr is None:
                # Fallback via Pillow for exotic webp/formats
                with Image.open(resolved) as im:
                    rgb_in = np.array(im.convert("RGB"))
                    bgr = cv2.cvtColor(rgb_in, cv2.COLOR_RGB2BGR)
            rgb = _whiten_page_cv2(bgr, mode=clean_mode)
            pil_pages.append(Image.fromarray(rgb).convert("RGB"))

        if not pil_pages:
            return {"ok": False, "error": "تعذر قراءة الصورة أو صفحات الـ PDF."}

        pil_pages[0].save(
            str(out_pdf),
            "PDF",
            resolution=200.0,
            save_all=True,
            append_images=pil_pages[1:],
        )
    finally:
        for im in pil_pages:
            try:
                im.close()
            except Exception:
                pass
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    size_kb = round(out_pdf.stat().st_size / 1024, 1)
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    log_background_event(
        "local_ocr",
        "clean_pdf_created",
        ok=True,
        detail=f"{resolved.name} -> {out_pdf.name} ({len(pil_pages)}p, {size_kb} KB, {elapsed_ms}ms)",
        work_dir=work_dir,
    )
    return {
        "ok": True,
        "source_path": str(resolved),
        "output_path": str(out_pdf),
        "pages": len(pil_pages),
        "size_kb": size_kb,
        "mode": clean_mode,
        "message": f"تم تنظيف الوثيقة وتحويلها إلى PDF أبيض ناصع ({len(pil_pages)} صفحة، {size_kb} KB) في {out_pdf}.",
    }
