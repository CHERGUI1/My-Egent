"""Universal media downloader powered by yt-dlp with shared <=1080p quality rules, cancelable HUD progress card, and zero browser cookie access.

Supports 1,000+ platforms natively (YouTube, Instagram Reels/Posts, TikTok, X/Twitter,
Facebook, Reddit, Vimeo, Twitch, SoundCloud, etc.) without third-party ad-heavy sites.
Honors JARVIS's security red lines: blocks private/LAN/internal URLs and NEVER reads
cookies or passwords from Edge or Chrome.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from modules.core.background_log import log_background_event
from modules.desktop.hls_downloader import QualitySpec, parse_quality_preference

_ROOT_DIR = Path(__file__).resolve().parents[2]

# Well-known video/social hosts where webpage URLs should route directly to yt-dlp
YTDLP_KNOWN_DOMAINS: tuple[str, ...] = (
    "youtube.com",
    "youtu.be",
    "music.youtube.com",
    "instagram.com",
    "instagr.am",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "facebook.com",
    "fb.watch",
    "reddit.com",
    "redd.it",
    "vimeo.com",
    "dailymotion.com",
    "dai.ly",
    "twitch.tv",
    "soundcloud.com",
    "pinterest.com",
    "pin.it",
    "streamable.com",
    "rumble.com",
    "kick.com",
    "bilibili.com",
    "threads.net",
    "threads.com",
    "snapchat.com",
    "linkedin.com",
    "bandcamp.com",
)


class _DownloadCancelled(Exception):
    """Raised inside yt-dlp progress hook when user clicks Cancel on the Desktop HUD card."""


def _is_safe_public_url(url: str) -> bool:
    raw = str(url or "").strip()
    try:
        parsed = urlparse(raw)
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    host = (parsed.hostname or "").strip().casefold()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    except ValueError:
        pass
    return True


def is_ytdlp_candidate_url(url: str) -> bool:
    """Return True when url belongs to a known video/social platform supported natively by yt-dlp."""
    if not _is_safe_public_url(url):
        return False
    host = (urlparse(url).hostname or "").strip().casefold()
    for dom in YTDLP_KNOWN_DOMAINS:
        if host == dom or host.endswith("." + dom):
            return True
    return False


def build_ytdlp_format_selector(qspec: QualitySpec) -> str:
    """Build a yt-dlp format selector honoring <=1080p default cap, explicit 720p/4K, or audio-only."""
    if qspec.audio_only:
        return "bestaudio/best"
    if qspec.max_height is None:
        return "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
    h = int(qspec.max_height)
    return (
        f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={h}]+bestaudio/"
        f"best[height<={h}][ext=mp4]/"
        f"best[height<={h}]/"
        "best"
    )


def _sanitize_stem(raw: str, fallback: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(raw or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._")[:120]
    return cleaned or fallback


def _is_ytdlp_installed() -> bool:
    try:
        import yt_dlp  # noqa: F401
        return True
    except ImportError:
        return False


def _friendly_ytdlp_error(raw_err: str) -> str:
    low = str(raw_err or "").casefold()
    if "live_stream_rejected" in low or "is a live" in low:
        return "هذا بث مباشر مستمر (Live Stream) وليس فيديو منتهياً، لذلك تم إيقاف التحميل لحماية مساحة القرص."
    if "login" in low or "sign in" in low or "cookies" in low or "private" in low or "age" in low:
        return "هذا المحتوى يتطلب تسجيل دخول أو أنه حساب خاص (جارفيس لا يقرأ كوكيز المتصفح حفاظاً على أمانك)."
    if "unsupported url" in low:
        return "هذا الرابط غير مدعوم مباشرة في yt-dlp؛ جرّب فتح الصفحة في كروم والتقاط البث عبر sniff_media."
    if "unavailable" in low or "removed" in low or "404" in low:
        return "الفيديو غير متاح أو تم حذفه من المصدر."
    if "geo" in low or "country" in low:
        return "الفيديو محجوب جغرافياً في هذه المنطقة."
    return str(raw_err or "خطأ غير معروف في yt-dlp")[:220]


def start_ytdlp_download(
    url: str,
    *,
    filename: str = "",
    folder: str = "",
    quality: str = "",
    work_dir: Path | None = None,
    blocking: bool = False,
    ydl_cls: Any = None,
) -> dict[str, Any]:
    """Download video or audio from YouTube/Instagram/TikTok/X/1000+ sites via yt-dlp with live HUD progress card."""
    clean_url = str(url or "").strip()
    if not _is_safe_public_url(clean_url):
        return {
            "ok": False,
            "error": "يُسمح فقط بروابط http/https عامة وصالحة (الروابط المحلية والداخلية محظورة).",
        }

    if ydl_cls is None:
        if not _is_ytdlp_installed():
            return {"ok": False, "error": "مكتبة yt-dlp غير مثبّتة في البيئة الافتراضية (.venv)."}
        import yt_dlp
        ydl_cls = yt_dlp.YoutubeDL

    qspec = parse_quality_preference(quality)
    fmt_selector = build_ytdlp_format_selector(qspec)
    dest_dir = Path(folder).expanduser().resolve() if str(folder or "").strip() else (Path.home() / "Downloads")
    dest_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_exe = shutil.which("ffmpeg")

    job_hash = hashlib.sha256(f"ytdlp|{clean_url}|{qspec.label}".encode("utf-8")).hexdigest()[:12]
    card_id = f"dl_yt_{job_hash}"

    try:
        from modules.desktop import hud_cards
    except Exception:
        hud_cards = None

    if hud_cards is not None:
        existing = hud_cards.find_active_download_card(card_id=card_id, work_dir=work_dir)
        if existing is not None:
            dm = existing.get("download_meta") or {}
            pct_now = float(dm.get("progress") or 0.0)
            return {
                "ok": True,
                "already_running": True,
                "downloader": "yt_dlp",
                "destination_path": str(dm.get("destination_path") or dest_dir),
                "quality": str(dm.get("quality") or qspec.label),
                "hud_card_id": existing.get("id", card_id),
                "message": f"هذا الرابط قيد التحميل بالفعل ({pct_now:.0f}%) في بطاقة سطح المكتب، لم أبدأ نسخة مكررة.",
            }

    host_label = (urlparse(clean_url).hostname or "media").replace("www.", "")
    display_title = _sanitize_stem(filename, f"{host_label}_{job_hash[:6]}")
    if hud_cards is not None:
        hud_cards.clear_download_cancel(card_id, work_dir=work_dir)

    state: dict[str, Any] = {
        "title": display_title,
        "quality": qspec.label,
        "destination_path": str(dest_dir),
        "last_pct": 0.0,
        "last_dl_mb": 0.0,
        "last_tot_mb": None,
        "last_push": 0.0,
    }

    def _push_dl_card(
        status: str,
        progress: float,
        *,
        dl_mb: float = 0.0,
        tot_mb: float | None = None,
        speed: float = 0.0,
        detail: str = "",
    ) -> None:
        if hud_cards is None:
            return
        try:
            hud_cards.push_card(
                str(state["title"])[:90],
                detail,
                card_type="download",
                card_id=card_id,
                source="downloader",
                download_meta={
                    "status": status,
                    "progress": round(max(0.0, min(100.0, progress)), 1),
                    "downloaded_mb": round(dl_mb, 1),
                    "total_mb": round(tot_mb, 1) if tot_mb else None,
                    "speed_mb_s": round(speed, 1),
                    "segments_done": None,
                    "segments_total": None,
                    "quality": str(state["quality"]),
                    "engine": "yt_dlp",
                    "destination_path": str(state["destination_path"]),
                    "detail": detail,
                },
                work_dir=work_dir,
            )
        except Exception:
            pass

    def _is_cancelled() -> bool:
        return bool(hud_cards is not None and hud_cards.is_download_cancelled(card_id, work_dir=work_dir))

    _push_dl_card("starting", 0.0, detail=f"جاري فحص الرابط عبر yt-dlp ({qspec.label})...")

    final_result: dict[str, Any] = {}

    def _run_job() -> None:
        t0 = time.monotonic()

        def _progress_hook(d: dict[str, Any]) -> None:
            if _is_cancelled():
                raise _DownloadCancelled("cancelled by user")
            st = str(d.get("status") or "")
            fname = str(d.get("filename") or "").strip()
            if fname:
                state["destination_path"] = fname
            if st == "downloading":
                dl_b = float(d.get("downloaded_bytes") or 0.0)
                tot_b = float(d.get("total_bytes") or d.get("total_bytes_estimate") or 0.0)
                spd_b = float(d.get("speed") or 0.0)
                pct = (dl_b / tot_b * 100.0) if tot_b > 0 else state["last_pct"]
                pct = min(99.0, max(0.0, pct))
                now = time.monotonic()
                if abs(pct - state["last_pct"]) < 1.0 and (now - state["last_push"]) < 2.0:
                    return
                if (now - state["last_push"]) < 1.0 and pct < 99.0:
                    return
                state["last_pct"] = pct
                state["last_dl_mb"] = dl_b / (1024 * 1024)
                state["last_tot_mb"] = (tot_b / (1024 * 1024)) if tot_b > 0 else None
                state["last_push"] = now
                _push_dl_card(
                    "downloading",
                    pct,
                    dl_mb=state["last_dl_mb"],
                    tot_mb=state["last_tot_mb"],
                    speed=spd_b / (1024 * 1024),
                )
            elif st == "finished":
                state["last_pct"] = 99.0
                _push_dl_card(
                    "muxing",
                    99.0,
                    dl_mb=state["last_dl_mb"],
                    tot_mb=state["last_tot_mb"],
                    detail="جاري الدمج والمعالجة النهائية...",
                )

        def _postprocessor_hook(d: dict[str, Any]) -> None:
            if _is_cancelled():
                raise _DownloadCancelled("cancelled by user")
            info = d.get("info_dict") or {}
            fp = str(info.get("filepath") or "").strip()
            if fp:
                state["destination_path"] = fp
            if d.get("status") == "started":
                _push_dl_card(
                    "muxing",
                    99.0,
                    dl_mb=state["last_dl_mb"],
                    tot_mb=state["last_tot_mb"],
                    detail="جاري الدمج النهائي عبر FFmpeg...",
                )

        clean_custom_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(filename or "").strip())
        clean_custom_name = re.sub(r"\.(mp4|mkv|webm|mp3|m4a)$", "", clean_custom_name, flags=re.I).strip(" ._")[:120]
        outtmpl = (
            str(dest_dir / f"{clean_custom_name}.%(ext)s")
            if clean_custom_name
            else str(dest_dir / "%(title).90B [%(id)s].%(ext)s")
        )

        def _reject_live_streams(info_dict: dict[str, Any], *, incomplete: bool = False) -> str | None:
            if info_dict.get("is_live") or str(info_dict.get("live_status") or "").lower() == "is_live":
                return "live_stream_rejected: cannot download ongoing 24/7 live stream"
            return None

        ydl_opts: dict[str, Any] = {
            "format": fmt_selector,
            "outtmpl": outtmpl,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "nocolor": True,
            "retries": 5,
            "fragment_retries": 6,
            "concurrent_fragment_downloads": 4,
            "windowsfilenames": True,
            "restrictfilenames": False,
            "match_filter": _reject_live_streams,
            "progress_hooks": [_progress_hook],
            "postprocessor_hooks": [_postprocessor_hook],
        }
        if ffmpeg_exe:
            ydl_opts["ffmpeg_location"] = str(Path(ffmpeg_exe).parent)
        if qspec.audio_only:
            ydl_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]
        else:
            ydl_opts["merge_output_format"] = "mp4"

        try:
            with ydl_cls(ydl_opts) as ydl:
                info = ydl.extract_info(clean_url, download=True)
                if _is_cancelled():
                    raise _DownloadCancelled("cancelled")
                if isinstance(info, dict) and (info.get("is_live") or str(info.get("live_status") or "").lower() == "is_live"):
                    raise ValueError("live_stream_rejected")
                if info is None:
                    raise ValueError("live_stream_rejected")

                actual_path = ""
                if isinstance(info, dict):
                    real_title = str(info.get("title") or "").strip()
                    if real_title and not clean_custom_name:
                        state["title"] = _sanitize_stem(real_title, state["title"])
                    height = info.get("height")
                    if height and not qspec.audio_only:
                        state["quality"] = f"{int(height)}p"
                    req_dls = info.get("requested_downloads") or []
                    if req_dls and isinstance(req_dls[0], dict):
                        actual_path = str(req_dls[0].get("filepath") or "").strip()
                    if not actual_path:
                        actual_path = str(info.get("_filename") or info.get("filepath") or "").strip()
                    if not actual_path and hasattr(ydl, "prepare_filename"):
                        try:
                            actual_path = str(ydl.prepare_filename(info) or "").strip()
                        except Exception:
                            pass
                if actual_path:
                    p = Path(actual_path)
                    if not p.is_file():
                        # Check merged .mp4 or extracted .mp3 sibling
                        alt = p.with_suffix(".mp3" if qspec.audio_only else ".mp4")
                        if alt.is_file():
                            actual_path = str(alt)
                    state["destination_path"] = actual_path

                dest_p = Path(str(state["destination_path"]))
                size_mb = round(dest_p.stat().st_size / (1024 * 1024), 1) if dest_p.is_file() else round(state["last_dl_mb"], 1)
                elapsed_total = int(time.monotonic() - t0)
                log_background_event(
                    "downloader",
                    "ytdlp_download_completed",
                    ok=True,
                    detail=f"{state['title']} ({state['quality']}, {size_mb:.1f} MB in {elapsed_total}s)",
                    work_dir=work_dir,
                )
                _push_dl_card(
                    "completed",
                    100.0,
                    dl_mb=size_mb,
                    tot_mb=size_mb or None,
                    detail=f"اكتمل في {elapsed_total}s",
                )
                final_result.update(
                    {
                        "ok": True,
                        "destination_path": str(state["destination_path"]),
                        "filename": dest_p.name if dest_p.suffix else str(state["title"]),
                        "quality": str(state["quality"]),
                        "size_mb": size_mb,
                    }
                )
        except _DownloadCancelled:
            log_background_event("downloader", "ytdlp_download_cancelled", ok=True, detail=str(state["title"]), work_dir=work_dir)
            _push_dl_card("cancelled", state["last_pct"], dl_mb=state["last_dl_mb"], detail="تم إلغاء التحميل.")
            final_result.update({"ok": False, "error": "cancelled"})
        except Exception as exc:
            friendly = _friendly_ytdlp_error(str(exc))
            log_background_event("downloader", "ytdlp_download_failed", ok=False, detail=f"{host_label}: {str(exc)[:220]}", work_dir=work_dir)
            _push_dl_card("failed", state["last_pct"], dl_mb=state["last_dl_mb"], detail=friendly)
            final_result.update({"ok": False, "error": friendly})
        finally:
            if hud_cards is not None:
                hud_cards.clear_download_cancel(card_id, work_dir=work_dir)

    log_background_event(
        "downloader",
        "ytdlp_download_started",
        ok=True,
        detail=f"{host_label} ({qspec.label}) -> {dest_dir}",
        work_dir=work_dir,
    )

    if blocking:
        _run_job()
        if not final_result.get("ok"):
            return {"ok": False, "error": final_result.get("error", "yt-dlp download failed")}
        return {
            "ok": True,
            "downloader": "yt_dlp",
            "destination_path": final_result["destination_path"],
            "filename": final_result["filename"],
            "quality": final_result["quality"],
            "size_mb": final_result["size_mb"],
            "hud_card_id": card_id,
            "message": f"اكتمل التحميل عبر yt-dlp بجودة {final_result['quality']} ({final_result['size_mb']} MB) في {final_result['destination_path']}.",
        }

    threading.Thread(target=_run_job, name=f"JarvisYTDLP-{job_hash}", daemon=True).start()
    return {
        "ok": True,
        "downloader": "yt_dlp",
        "destination_path": str(dest_dir),
        "filename": display_title,
        "quality": qspec.label,
        "hud_card_id": card_id,
        "message": (
            f"بدأ جارفيس التحميل مباشرة عبر yt-dlp من {host_label} بجودة {qspec.label} "
            f"إلى {dest_dir}. يمكنك متابعة شريط التقدم والسرعة في بطاقة التحميل على سطح المكتب."
        ),
    }
