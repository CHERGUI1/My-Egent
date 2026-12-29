"""Native concurrent HLS (.m3u8) downloader with per-segment retry, resume, live HUD progress, and local FFmpeg remux.

Separates unstable network segment fetching from local MP4 muxing so a single TCP reset
(e.g., Windows WSAECONNRESET -10054) retries that 1 segment cleanly instead of aborting
a 400+ MB download. Works generally across standard HLS VOD streams (muxed or split audio,
disguised extensions, optional AES-128 keys, optional fMP4 init maps, optional byte-ranges).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from modules.core.background_log import log_background_event

_ROOT_DIR = Path(__file__).resolve().parents[2]
_DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
_MAX_WORKERS = 4
_MAX_SEGMENT_RETRIES = 6
_SEGMENT_TIMEOUT_S = 20.0
_STALE_TMP_AGE_S = 24 * 3600


@dataclass
class _SegmentSpec:
    index: int
    url: str
    duration: float = 0.0
    byte_range: tuple[int, int] | None = None
    key_index: int | None = None
    map_index: int | None = None
    discontinuity: bool = False


@dataclass
class _KeySpec:
    method: str
    uri: str
    iv: str = ""
    raw_attrs: str = ""


@dataclass
class _ParsedPlaylist:
    media_url: str
    segments: list[_SegmentSpec] = field(default_factory=list)
    keys: list[_KeySpec] = field(default_factory=list)
    maps: list[str] = field(default_factory=list)
    target_duration: int = 10
    is_fmp4: bool = False
    drm_error: str = ""


def _work_dir(work_dir: Path | None = None) -> Path:
    if work_dir is not None:
        return Path(work_dir).expanduser().resolve()
    env_dir = os.environ.get("JARVIS_WORK_DIR")
    return Path(env_dir).expanduser().resolve() if env_dir else (_ROOT_DIR / "work").resolve()


def _prune_old_temp_dirs(base_tmp: Path) -> None:
    try:
        if not base_tmp.is_dir():
            return
        cutoff = time.time() - _STALE_TMP_AGE_S
        for child in base_tmp.iterdir():
            try:
                if child.is_dir() and child.stat().st_mtime < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
            except OSError:
                continue
    except OSError:
        pass


def _parse_attr_list(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in re.finditer(r'([A-Z0-9-]+)=("([^"]*)"|[^,]*)', raw):
        key = m.group(1).strip().upper()
        val = m.group(3) if m.group(3) is not None else m.group(2).strip()
        attrs[key] = val
    return attrs


@dataclass(frozen=True)
class QualitySpec:
    max_height: int | None  # None = unlimited (4K / best available)
    audio_only: bool = False
    label: str = "1080p"


def parse_quality_preference(quality: str = "") -> QualitySpec:
    """Parse user quality request. Default cap is 1080p (HD) unless higher (4K/best) or lower (720p/480p) is requested."""
    raw = str(quality or "").strip().casefold()
    if not raw or raw in {"default", "auto", "hd", "fhd", "fullhd", "full hd", "1080", "1080p"}:
        return QualitySpec(max_height=1080, audio_only=False, label="1080p")
    if any(tok in raw for tok in ("audio", "mp3", "m4a", "صوت")):
        return QualitySpec(max_height=None, audio_only=True, label="MP3 صوت")
    if any(tok in raw for tok in ("4k", "2160", "uhd", "best", "max", "highest", "أعلى", "اعلى", "أفضل")):
        return QualitySpec(max_height=None, audio_only=False, label="4K/الأعلى")
    if any(tok in raw for tok in ("2k", "1440")):
        return QualitySpec(max_height=1440, audio_only=False, label="1440p")
    m = re.search(r"(\d{3,4})\s*p?", raw)
    if m:
        h = int(m.group(1))
        if 144 <= h <= 4320:
            return QualitySpec(max_height=h, audio_only=False, label=f"{h}p")
    return QualitySpec(max_height=1080, audio_only=False, label="1080p")


def _select_best_variant(master_url: str, text: str, *, max_height: int | None = 1080) -> tuple[str, str, str]:
    """Select best video variant respecting max_height cap (default <=1080p), plus optional audio URI and label."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    audio_groups: dict[str, list[tuple[bool, str]]] = {}
    for ln in lines:
        if ln.startswith("#EXT-X-MEDIA:"):
            attrs = _parse_attr_list(ln.split(":", 1)[1])
            if attrs.get("TYPE", "").upper() == "AUDIO" and attrs.get("URI"):
                gid = attrs.get("GROUP-ID", "")
                is_def = attrs.get("DEFAULT", "").upper() == "YES"
                audio_groups.setdefault(gid, []).append((is_def, urljoin(master_url, attrs["URI"])))

    candidates: list[tuple[int, int, str, str]] = []
    for idx, ln in enumerate(lines):
        if not ln.startswith("#EXT-X-STREAM-INF:"):
            continue
        if idx + 1 >= len(lines) or lines[idx + 1].startswith("#"):
            continue
        attrs = _parse_attr_list(ln.split(":", 1)[1])
        res = attrs.get("RESOLUTION", "")
        height = 0
        if "x" in res.lower():
            try:
                height = int(res.lower().split("x")[1])
            except ValueError:
                height = 0
        try:
            bw = int(attrs.get("BANDWIDTH", "0") or 0)
        except ValueError:
            bw = 0
        var_url = urljoin(master_url, lines[idx + 1])
        audio_gid = attrs.get("AUDIO", "")
        audio_uri = ""
        if audio_gid and audio_gid in audio_groups:
            entries = sorted(audio_groups[audio_gid], key=lambda x: x[0], reverse=True)
            audio_uri = entries[0][1]
        candidates.append((height, bw, var_url, audio_uri))

    if not candidates:
        return master_url, "", ""

    chosen: tuple[int, int, str, str]
    if max_height is None:
        chosen = max(candidates, key=lambda c: (c[0], c[1]))
    else:
        known_heights = [c for c in candidates if c[0] > 0]
        within_cap = [c for c in known_heights if c[0] <= max_height]
        if within_cap:
            chosen = max(within_cap, key=lambda c: (c[0], c[1]))
        elif known_heights:
            # All available variants exceed cap (e.g. asked 480p when only 720p/1080p exist): pick lowest available.
            chosen = min(known_heights, key=lambda c: (c[0], c[1]))
        else:
            chosen = max(candidates, key=lambda c: (c[0], c[1]))

    label = f"{chosen[0]}p" if chosen[0] > 0 else ""
    return chosen[2], chosen[3], label


def _parse_media_playlist(media_url: str, text: str) -> _ParsedPlaylist:
    pl = _ParsedPlaylist(media_url=media_url)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    cur_key_idx: int | None = None
    cur_map_idx: int | None = None
    cur_dur = 0.0
    cur_range: tuple[int, int] | None = None
    last_range_end = 0
    pending_disc = False

    for ln in lines:
        if ln.startswith("#EXT-X-TARGETDURATION:"):
            try:
                pl.target_duration = max(1, int(float(ln.split(":", 1)[1].strip())))
            except ValueError:
                pass
        elif ln.startswith("#EXT-X-KEY:"):
            raw = ln.split(":", 1)[1]
            attrs = _parse_attr_list(raw)
            method = attrs.get("METHOD", "NONE").upper()
            if method == "NONE":
                cur_key_idx = None
            elif method == "AES-128" and attrs.get("URI"):
                uri = urljoin(media_url, attrs["URI"])
                pl.keys.append(_KeySpec(method=method, uri=uri, iv=attrs.get("IV", ""), raw_attrs=raw))
                cur_key_idx = len(pl.keys) - 1
            else:
                pl.drm_error = f"البث مشفّر بنظام غير مدعوم ({method})."
                return pl
        elif ln.startswith("#EXT-X-MAP:"):
            attrs = _parse_attr_list(ln.split(":", 1)[1])
            if attrs.get("URI"):
                pl.maps.append(urljoin(media_url, attrs["URI"]))
                cur_map_idx = len(pl.maps) - 1
                pl.is_fmp4 = True
        elif ln.startswith("#EXT-X-DISCONTINUITY"):
            pending_disc = True
        elif ln.startswith("#EXTINF:"):
            try:
                cur_dur = float(ln.split(":", 1)[1].split(",", 1)[0].strip())
            except ValueError:
                cur_dur = 0.0
        elif ln.startswith("#EXT-X-BYTERANGE:"):
            spec = ln.split(":", 1)[1].strip()
            if "@" in spec:
                length_s, offset_s = spec.split("@", 1)
                length_i, offset_i = int(length_s), int(offset_s)
            else:
                length_i, offset_i = int(spec), last_range_end
            cur_range = (offset_i, offset_i + length_i - 1)
            last_range_end = offset_i + length_i
        elif not ln.startswith("#"):
            seg_url = urljoin(media_url, ln)
            pl.segments.append(
                _SegmentSpec(
                    index=len(pl.segments),
                    url=seg_url,
                    duration=cur_dur or float(pl.target_duration),
                    byte_range=cur_range,
                    key_index=cur_key_idx,
                    map_index=cur_map_idx,
                    discontinuity=pending_disc,
                )
            )
            cur_dur = 0.0
            cur_range = None
            pending_disc = False
    return pl


def _build_header_profiles(referer: str, origin: str, user_agent: str) -> list[tuple[str, dict[str, str]]]:
    ua = str(user_agent or "").strip() or _DEFAULT_BROWSER_UA
    base = {"User-Agent": ua, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    profiles: list[tuple[str, dict[str, str]]] = []
    if referer and origin:
        profiles.append(("with_origin", {**base, "Referer": referer, "Origin": origin}))
    if referer:
        profiles.append(("referer_only", {**base, "Referer": referer}))
    profiles.append(("ua_only", dict(base)))
    return profiles


def _pick_working_headers(
    client: httpx.Client,
    test_url: str,
    profiles: list[tuple[str, dict[str, str]]],
) -> tuple[str, dict[str, str], str]:
    statuses: list[str] = []
    for name, hdrs in profiles:
        try:
            with client.stream("GET", test_url, headers=hdrs, timeout=8.0) as resp:
                statuses.append(f"{name}={resp.status_code}")
                if resp.status_code in {200, 206}:
                    return name, hdrs, f"matched={name} ({','.join(statuses)})"
        except Exception as exc:
            statuses.append(f"{name}=err:{type(exc).__name__}")
    return profiles[0][0], profiles[0][1], f"all_rejected ({','.join(statuses)})"


def _fetch_bytes_with_retry(
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    *,
    byte_range: tuple[int, int] | None = None,
    retries: int = _MAX_SEGMENT_RETRIES,
) -> tuple[bool, bytes, str]:
    req_hdrs = dict(headers)
    if byte_range is not None:
        req_hdrs["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
    last_err = ""
    for attempt in range(retries):
        try:
            resp = client.get(url, headers=req_hdrs, timeout=_SEGMENT_TIMEOUT_S)
            if resp.status_code in {200, 206}:
                data = resp.content
                clen_raw = resp.headers.get("content-length")
                if clen_raw and clen_raw.isdigit() and len(data) < int(clen_raw):
                    last_err = f"truncated ({len(data)}/{clen_raw})"
                elif len(data) == 0:
                    last_err = "empty_body"
                else:
                    return True, data, ""
            elif resp.status_code in {401, 403, 404, 410}:
                last_err = f"HTTP {resp.status_code}"
                if attempt >= 1:
                    return False, b"", last_err
            else:
                last_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {str(exc)[:80]}"
        backoff = min(8.0, 0.5 * (2 ** attempt))
        time.sleep(backoff)
    return False, b"", last_err


def _write_local_playlist(
    pl: _ParsedPlaylist,
    out_m3u8: Path,
    seg_names: dict[int, str],
    key_names: dict[int, str],
    map_names: dict[int, str],
) -> int:
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{pl.target_duration}",
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    last_key: int | None = -1
    last_map: int | None = -1
    kept = 0
    for seg in pl.segments:
        fname = seg_names.get(seg.index)
        if not fname:
            continue
        if seg.discontinuity:
            lines.append("#EXT-X-DISCONTINUITY")
        if seg.key_index != last_key:
            last_key = seg.key_index
            if seg.key_index is None:
                lines.append("#EXT-X-KEY:METHOD=NONE")
            else:
                ks = pl.keys[seg.key_index]
                kfile = key_names[seg.key_index]
                iv_part = f",IV={ks.iv}" if ks.iv else ""
                lines.append(f'#EXT-X-KEY:METHOD={ks.method},URI="{kfile}"{iv_part}')
        if seg.map_index != last_map and seg.map_index is not None:
            last_map = seg.map_index
            mfile = map_names[seg.map_index]
            lines.append(f'#EXT-X-MAP:URI="{mfile}"')
        lines.append(f"#EXTINF:{seg.duration:.3f},")
        lines.append(fname)
        kept += 1
    lines.append("#EXT-X-ENDLIST")
    out_m3u8.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return kept


def _download_playlist_to_dir(
    client: httpx.Client,
    pl: _ParsedPlaylist,
    headers: dict[str, str],
    tmp_dir: Path,
    prefix: str,
    *,
    progress_cb: Any = None,
    cancel_check: Any = None,
    max_workers: int = _MAX_WORKERS,
) -> tuple[bool, Path | None, int, str]:
    """Download all keys, init maps, and segments for one playlist into tmp_dir and emit local .m3u8."""
    ext = ".m4s" if pl.is_fmp4 else ".ts"
    key_names: dict[int, str] = {}
    for idx, ks in enumerate(pl.keys):
        kfile = f"{prefix}key_{idx}.key"
        kpath = tmp_dir / kfile
        if not kpath.is_file() or kpath.stat().st_size == 0:
            ok, data, err = _fetch_bytes_with_retry(client, ks.uri, headers)
            if not ok:
                return False, None, 0, f"تعذر تحميل مفتاح فك التشفير ({err})"
            kpath.write_bytes(data)
        key_names[idx] = kfile

    map_names: dict[int, str] = {}
    for idx, murl in enumerate(pl.maps):
        mfile = f"{prefix}init_{idx}.mp4"
        mpath = tmp_dir / mfile
        if not mpath.is_file() or mpath.stat().st_size == 0:
            ok, data, err = _fetch_bytes_with_retry(client, murl, headers)
            if not ok:
                return False, None, 0, f"تعذر تحميل مقطع التهيئة ({err})"
            mpath.write_bytes(data)
        map_names[idx] = mfile

    total = len(pl.segments)
    if total == 0:
        return False, None, 0, "قائمة التشغيل فارغة (0 مقاطع)."

    seg_names: dict[int, str] = {}
    failed_segs: list[tuple[int, str]] = []
    done_count = 0
    bytes_done = 0
    lock = threading.Lock()
    abort_event = threading.Event()
    consec_403 = 0

    def _download_one(seg: _SegmentSpec) -> tuple[int, bool, int, str]:
        nonlocal consec_403
        if abort_event.is_set() or (cancel_check is not None and cancel_check()):
            abort_event.set()
            return seg.index, False, 0, "cancelled"
        fname = f"{prefix}seg_{seg.index:05d}{ext}"
        fpath = tmp_dir / fname
        if fpath.is_file() and fpath.stat().st_size > 0:
            return seg.index, True, fpath.stat().st_size, ""
        ok, data, err = _fetch_bytes_with_retry(client, seg.url, headers, byte_range=seg.byte_range)
        if not ok:
            if "403" in err or "401" in err:
                with lock:
                    consec_403 += 1
                    if consec_403 >= 5 and done_count == 0:
                        abort_event.set()
            return seg.index, False, 0, err
        part = tmp_dir / f"{fname}.part"
        part.write_bytes(data)
        os.replace(part, fpath)
        return seg.index, True, len(data), ""

    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, total))) as pool:
        futures = {pool.submit(_download_one, seg): seg for seg in pl.segments}
        for fut in as_completed(futures):
            idx, ok, nbytes, err = fut.result()
            if ok:
                seg_names[idx] = f"{prefix}seg_{idx:05d}{ext}"
                done_count += 1
                bytes_done += nbytes
            else:
                failed_segs.append((idx, err))
            if progress_cb is not None:
                progress_cb(done_count, total, bytes_done)
            if abort_event.is_set() or (cancel_check is not None and cancel_check()):
                abort_event.set()
                for f in futures:
                    f.cancel()
                break

    if cancel_check is not None and cancel_check():
        return False, None, bytes_done, "cancelled"
    if abort_event.is_set() or done_count == 0:
        sample_err = failed_segs[0][1] if failed_segs else "rejected"
        return False, None, bytes_done, f"السيرفر رفض تحميل المقاطع ({sample_err})"

    fail_ratio = len(failed_segs) / max(1, total)
    if fail_ratio > 0.05 and len(failed_segs) > 3:
        sample_err = failed_segs[0][1] if failed_segs else "network error"
        return False, None, bytes_done, f"فشل تحميل {len(failed_segs)}/{total} مقطعاً ({sample_err})"

    local_m3u8 = tmp_dir / f"{prefix}local.m3u8"
    kept = _write_local_playlist(pl, local_m3u8, seg_names, key_names, map_names)
    if kept == 0:
        return False, None, bytes_done, "لم يتم حفظ أي مقطع صالح."
    return True, local_m3u8, bytes_done, ""


def _remux_local_playlists(
    ffmpeg_exe: str,
    video_m3u8: Path,
    audio_m3u8: Path | None,
    out_path: Path,
    *,
    cwd: Path,
    log_path: Path,
    audio_only: bool = False,
) -> tuple[bool, str]:
    """Remux already-downloaded local HLS playlists into a clean faststart MP4 (or MP3 if audio_only)."""
    cmd = [
        ffmpeg_exe,
        "-y",
        "-loglevel", "warning",
        "-fflags", "+discardcorrupt+genpts",
        "-err_detect", "ignore_err",
        "-allowed_extensions", "ALL",
        "-extension_picky", "0",
        "-i", (audio_m3u8.name if (audio_only and audio_m3u8 is not None) else video_m3u8.name),
    ]
    if audio_only:
        cmd.extend(["-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(out_path)])
    else:
        if audio_m3u8 is not None:
            cmd.extend([
                "-allowed_extensions", "ALL",
                "-extension_picky", "0",
                "-i", audio_m3u8.name,
                "-map", "0:v:0",
                "-map", "1:a:0",
            ])
        cmd.extend(["-c", "copy", "-movflags", "+faststart", str(out_path)])
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        cmd,
        cwd=str(cwd),
        shell=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
        timeout=600,
    )
    if res.stderr:
        with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(res.stderr)
    if res.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
        return True, ""

    # Fallback: if AAC bitstream filter choked on an upstream malformed audio frame, re-encode audio only (video stays -c:v copy, fast!)
    if res.stderr and ("aac_adtstoasc" in res.stderr or "ADTS" in res.stderr or "Invalid data" in res.stderr):
        cmd_retry = [
            ffmpeg_exe,
            "-y",
            "-loglevel", "warning",
            "-fflags", "+discardcorrupt+genpts",
            "-err_detect", "ignore_err",
            "-allowed_extensions", "ALL",
            "-extension_picky", "0",
            "-i", video_m3u8.name,
        ]
        if audio_m3u8 is not None:
            cmd_retry.extend([
                "-allowed_extensions", "ALL",
                "-extension_picky", "0",
                "-i", audio_m3u8.name,
                "-map", "0:v:0",
                "-map", "1:a:0",
            ])
        cmd_retry.extend(["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_path)])
        res2 = subprocess.run(
            cmd_retry,
            cwd=str(cwd),
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
            timeout=900,
        )
        if res2.stderr:
            with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
                fh.write("\n[audio-fallback]\n" + res2.stderr)
        if res2.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
            return True, ""
        tail = (res2.stderr or f"exit {res2.returncode}").strip().splitlines()[-1][:220]
        return False, tail

    tail = (res.stderr or f"exit {res.returncode}").strip().splitlines()[-1][:220]
    return False, tail


def start_hls_download(
    url: str,
    *,
    referer: str = "",
    origin: str = "",
    user_agent: str = "",
    filename: str = "",
    folder: str = "",
    quality: str = "",
    work_dir: Path | None = None,
    blocking: bool = False,
    max_workers: int = _MAX_WORKERS,
) -> dict[str, Any]:
    """Preflight an HLS stream and download it concurrently with quality cap (default <=1080p), cancel & HUD progress bar."""
    ffmpeg_exe = shutil.which("ffmpeg")
    if not ffmpeg_exe:
        return {"ok": False, "error": "FFmpeg was not found on PATH; cannot remux HLS stream."}

    qspec = parse_quality_preference(quality)
    dest_dir = Path(folder).expanduser().resolve() if str(folder or "").strip() else (Path.home() / "Downloads")
    dest_dir.mkdir(parents=True, exist_ok=True)
    clean_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(filename or "").strip())[:160]
    clean_name = re.sub(r"\s+", "_", clean_name).strip("._")
    ext_target = ".mp3" if qspec.audio_only else ".mp4"
    if not clean_name:
        clean_name = f"jarvis_video_{int(os.getpid())}_{int(time.time())}{ext_target}"
    elif qspec.audio_only:
        clean_name = re.sub(r"\.(mp4|mkv|webm|mp3|m4a)$", "", clean_name, flags=re.I) + ".mp3"
    elif not clean_name.lower().endswith((".mp4", ".mkv", ".webm")):
        clean_name += ".mp4"
    out_path = dest_dir / clean_name

    wdir = _work_dir(work_dir)
    base_tmp = wdir / "downloads_tmp"
    base_tmp.mkdir(parents=True, exist_ok=True)
    _prune_old_temp_dirs(base_tmp)
    job_hash = hashlib.sha256(f"{url}|{clean_name}|{qspec.label}".encode("utf-8")).hexdigest()[:12]
    card_id = f"dl_hls_{job_hash}"

    try:
        from modules.desktop import hud_cards
    except Exception:
        hud_cards = None

    # Duplicate download guard (prevents downloading the exact same episode/file twice simultaneously)
    if hud_cards is not None:
        existing = hud_cards.find_active_download_card(card_id=card_id, destination_path=str(out_path), work_dir=work_dir)
        if existing is not None:
            dm = existing.get("download_meta") or {}
            pct_now = float(dm.get("progress") or 0.0)
            return {
                "ok": True,
                "already_running": True,
                "downloader": "jarvis_hls",
                "destination_path": str(dm.get("destination_path") or out_path),
                "filename": clean_name,
                "hud_card_id": existing.get("id", card_id),
                "message": f"هذا الملف قيد التحميل بالفعل ({pct_now:.0f}%) في بطاقة سطح المكتب، لم أبدأ نسخة مكررة.",
            }

    tmp_dir = base_tmp / f"hls_{job_hash}"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    log_dir = wdir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"hls_dl_{int(time.time())}_{job_hash[:6]}.log"

    profiles = _build_header_profiles(referer, origin, user_agent)
    limits = httpx.Limits(max_connections=max_workers + 4, max_keepalive_connections=max_workers)

    # Synchronous fast preflight (2-4s): fetch playlist, pick variant <=1080p (or requested quality), verify segment headers!
    chosen_quality_label = qspec.label
    try:
        with httpx.Client(timeout=12.0, follow_redirects=True, limits=limits) as client:
            matched_pl_name, pl_hdrs, pl_diag = _pick_working_headers(client, url, profiles)
            resp = client.get(url, headers=pl_hdrs)
            if resp.status_code != 200 or "#EXTM3U" not in resp.text[:300]:
                return {"ok": False, "error": f"تعذر قراءة قائمة البث HLS (HTTP {resp.status_code})."}

            media_url = url
            audio_url = ""
            media_text = resp.text
            if "#EXT-X-STREAM-INF:" in media_text:
                media_url, audio_url, variant_lbl = _select_best_variant(url, media_text, max_height=qspec.max_height)
                if variant_lbl and not qspec.audio_only:
                    chosen_quality_label = variant_lbl
                r2 = client.get(media_url, headers=pl_hdrs)
                if r2.status_code != 200 or "#EXTM3U" not in r2.text[:300]:
                    return {"ok": False, "error": f"تعذر قراءة قائمة الجودة المختارة (HTTP {r2.status_code})."}
                media_text = r2.text

            video_pl = _parse_media_playlist(media_url, media_text)
            if video_pl.drm_error:
                return {"ok": False, "error": video_pl.drm_error}
            if not video_pl.segments:
                return {"ok": False, "error": "قائمة البث لا تحتوي على مقاطع فيديو صالحة."}

            audio_pl: _ParsedPlaylist | None = None
            if audio_url:
                ra = client.get(audio_url, headers=pl_hdrs)
                if ra.status_code == 200 and "#EXTM3U" in ra.text[:300]:
                    parsed_a = _parse_media_playlist(audio_url, ra.text)
                    if parsed_a.segments and not parsed_a.drm_error:
                        audio_pl = parsed_a

            probe_seg = video_pl.segments[1].url if len(video_pl.segments) > 1 else video_pl.segments[0].url
            seg_profile_name, seg_hdrs, seg_diag = _pick_working_headers(client, probe_seg, profiles)
            if "all_rejected" in seg_diag:
                log_background_event(
                    "downloader",
                    "hls_preflight_rejected",
                    ok=False,
                    detail=f"{clean_name}: {seg_diag}",
                    work_dir=work_dir,
                )
                return {
                    "ok": False,
                    "error": f"السيرفر رفض تحميل مقاطع الفيديو ({seg_diag}). قد يكون محمياً بجلسة المتصفح.",
                }
    except Exception as exc:
        return {"ok": False, "error": f"تعذر الاتصال بسيرفر البث قبل البدء: {exc}"}

    total_segs = (
        len(audio_pl.segments)
        if (qspec.audio_only and audio_pl is not None)
        else len(video_pl.segments) + (len(audio_pl.segments) if audio_pl else 0)
    )
    diag_header = (
        f"[jarvis-hls] host={urlparse(url).netloc.casefold()} quality={chosen_quality_label} segs={total_segs} "
        f"audio_split={bool(audio_pl)} pl_profile={matched_pl_name} seg_profile={seg_profile_name} "
        f"pl_diag={pl_diag} seg_diag={seg_diag}\n"
    )
    log_path.write_text(diag_header, encoding="utf-8")

    def _push_dl_card(
        status: str,
        progress: float,
        *,
        dl_mb: float = 0.0,
        speed: float = 0.0,
        segs_done: int = 0,
        detail: str = "",
    ) -> None:
        if hud_cards is None:
            return
        try:
            hud_cards.push_card(
                clean_name,
                detail,
                card_type="download",
                card_id=card_id,
                source="downloader",
                download_meta={
                    "status": status,
                    "progress": round(progress, 1),
                    "downloaded_mb": round(dl_mb, 1),
                    "total_mb": None,
                    "speed_mb_s": round(speed, 1),
                    "segments_done": segs_done,
                    "segments_total": total_segs,
                    "quality": chosen_quality_label,
                    "engine": "jarvis_hls",
                    "destination_path": str(out_path),
                    "detail": detail,
                },
                work_dir=work_dir,
            )
        except Exception:
            pass

    if hud_cards is not None:
        hud_cards.clear_download_cancel(card_id, work_dir=work_dir)
    _push_dl_card("starting", 0.0, segs_done=0, detail=f"جاري بدء التحميل ({chosen_quality_label})...")

    final_result: dict[str, Any] = {}

    def _is_cancelled() -> bool:
        return bool(hud_cards is not None and hud_cards.is_download_cancelled(card_id, work_dir=work_dir))

    def _run_job() -> None:
        t0 = time.monotonic()
        last_push = 0.0
        last_pct = -1
        video_segs_count = len(video_pl.segments)
        video_bytes_done = 0

        def _on_progress(done_local: int, _tot_local: int, bytes_local: int, *, offset_segs: int = 0, offset_bytes: int = 0) -> None:
            nonlocal last_push, last_pct
            if _is_cancelled():
                return
            done_all = offset_segs + done_local
            bytes_all = offset_bytes + bytes_local
            pct = int(min(99, round((done_all / max(1, total_segs)) * 100)))
            now = time.monotonic()
            if pct == last_pct and (now - last_push) < 2.5:
                return
            if (now - last_push) < 1.0 and pct < 99:
                return
            last_push = now
            last_pct = pct
            mb = bytes_all / (1024 * 1024)
            elapsed = max(0.5, now - t0)
            speed = mb / elapsed
            _push_dl_card("downloading", float(pct), dl_mb=mb, speed=speed, segs_done=done_all)

        try:
            with httpx.Client(timeout=_SEGMENT_TIMEOUT_S, follow_redirects=True, limits=limits) as dl_client:
                v_m3u8: Path | None = None
                a_m3u8: Path | None = None
                if qspec.audio_only and audio_pl is not None:
                    ok_a, a_m3u8, a_bytes, err_a = _download_playlist_to_dir(
                        dl_client,
                        audio_pl,
                        seg_hdrs,
                        tmp_dir,
                        "a_",
                        progress_cb=lambda d, t, b: _on_progress(d, t, b),
                        cancel_check=_is_cancelled,
                        max_workers=max_workers,
                    )
                    if err_a == "cancelled" or _is_cancelled():
                        shutil.rmtree(tmp_dir, ignore_errors=True)
                        _push_dl_card("cancelled", float(max(0, last_pct)), detail="تم إلغاء التحميل.")
                        final_result.update({"ok": False, "error": "cancelled"})
                        return
                    if not ok_a or a_m3u8 is None:
                        log_background_event("downloader", "hls_audio_failed", ok=False, detail=f"{clean_name}: {err_a}", work_dir=work_dir)
                        _push_dl_card("failed", float(max(0, last_pct)), detail=f"فشل تحميل الصوت: {err_a}")
                        final_result.update({"ok": False, "error": err_a})
                        return
                    v_m3u8 = a_m3u8
                    video_bytes_done = a_bytes
                else:
                    ok_v, v_m3u8, v_bytes, err_v = _download_playlist_to_dir(
                        dl_client,
                        video_pl,
                        seg_hdrs,
                        tmp_dir,
                        "v_",
                        progress_cb=lambda d, t, b: _on_progress(d, t, b, offset_segs=0, offset_bytes=0),
                        cancel_check=_is_cancelled,
                        max_workers=max_workers,
                    )
                    video_bytes_done = v_bytes
                    if err_v == "cancelled" or _is_cancelled():
                        shutil.rmtree(tmp_dir, ignore_errors=True)
                        _push_dl_card("cancelled", float(max(0, last_pct)), detail="تم إلغاء التحميل.")
                        final_result.update({"ok": False, "error": "cancelled"})
                        return
                    if not ok_v or v_m3u8 is None:
                        log_background_event("downloader", "hls_download_failed", ok=False, detail=f"{clean_name}: {err_v}", work_dir=work_dir)
                        _push_dl_card("failed", float(max(0, last_pct)), dl_mb=v_bytes / (1024 * 1024), detail=err_v)
                        final_result.update({"ok": False, "error": err_v})
                        return

                    if audio_pl is not None:
                        ok_a, a_m3u8, a_bytes, err_a = _download_playlist_to_dir(
                            dl_client,
                            audio_pl,
                            seg_hdrs,
                            tmp_dir,
                            "a_",
                            progress_cb=lambda d, t, b: _on_progress(d, t, b, offset_segs=video_segs_count, offset_bytes=video_bytes_done),
                            cancel_check=_is_cancelled,
                            max_workers=max_workers,
                        )
                        video_bytes_done += a_bytes
                        if err_a == "cancelled" or _is_cancelled():
                            shutil.rmtree(tmp_dir, ignore_errors=True)
                            _push_dl_card("cancelled", float(max(0, last_pct)), detail="تم إلغاء التحميل.")
                            final_result.update({"ok": False, "error": "cancelled"})
                            return
                        if not ok_a:
                            log_background_event("downloader", "hls_audio_failed", ok=False, detail=f"{clean_name}: {err_a}", work_dir=work_dir)
                            _push_dl_card("failed", float(max(0, last_pct)), detail=f"فشل تحميل مسار الصوت: {err_a}")
                            final_result.update({"ok": False, "error": err_a})
                            return

            if _is_cancelled():
                shutil.rmtree(tmp_dir, ignore_errors=True)
                _push_dl_card("cancelled", float(max(0, last_pct)), detail="تم إلغاء التحميل.")
                final_result.update({"ok": False, "error": "cancelled"})
                return

            _push_dl_card("muxing", 99.0, dl_mb=video_bytes_done / (1024 * 1024), segs_done=total_segs, detail="جاري الدمج النهائي السريع...")
            ok_mux, mux_err = _remux_local_playlists(
                ffmpeg_exe,
                v_m3u8,
                a_m3u8 if not qspec.audio_only else None,
                out_path,
                cwd=tmp_dir,
                log_path=log_path,
                audio_only=qspec.audio_only,
            )
            if not ok_mux:
                log_background_event("downloader", "hls_remux_failed", ok=False, detail=f"{clean_name}: {mux_err}", work_dir=work_dir)
                _push_dl_card("failed", 99.0, dl_mb=video_bytes_done / (1024 * 1024), detail=f"فشل الدمج النهائي: {mux_err}")
                final_result.update({"ok": False, "error": mux_err})
                return

            elapsed_total = int(time.monotonic() - t0)
            size_mb = round(out_path.stat().st_size / (1024 * 1024), 1)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            log_background_event(
                "downloader",
                "hls_download_completed",
                ok=True,
                detail=f"{clean_name} ({chosen_quality_label}, {size_mb:.1f} MB in {elapsed_total}s)",
                work_dir=work_dir,
            )
            _push_dl_card("completed", 100.0, dl_mb=size_mb, segs_done=total_segs, detail=f"اكتمل في {elapsed_total}s")
            final_result.update({"ok": True, "size_mb": size_mb, "quality": chosen_quality_label, "destination_path": str(out_path)})
        except Exception as exc:
            log_background_event("downloader", "hls_download_exception", ok=False, detail=f"{clean_name}: {exc}", work_dir=work_dir)
            _push_dl_card("failed", float(max(0, last_pct)), detail=f"خطأ غير متوقع أثناء التحميل: {exc}")
            final_result.update({"ok": False, "error": str(exc)})
        finally:
            if hud_cards is not None:
                hud_cards.clear_download_cancel(card_id, work_dir=work_dir)

    log_background_event(
        "downloader",
        "hls_download_started",
        ok=True,
        detail=f"{clean_name} ({chosen_quality_label}, {total_segs} segs, {seg_profile_name}) -> {out_path}",
        work_dir=work_dir,
    )

    if blocking:
        _run_job()
        if not final_result.get("ok"):
            return {"ok": False, "error": final_result.get("error", "HLS download failed")}
        return {
            "ok": True,
            "downloader": "jarvis_hls",
            "destination_path": str(out_path),
            "filename": clean_name,
            "quality": chosen_quality_label,
            "segments": total_segs,
            "size_mb": final_result.get("size_mb", 0.0),
            "hud_card_id": card_id,
            "message": f"اكتمل تحميل الفيديو بجودة {chosen_quality_label} ({final_result.get('size_mb', 0.0)} MB) في {out_path}.",
        }

    t = threading.Thread(target=_run_job, name=f"JarvisHLS-{job_hash}", daemon=True)
    t.start()
    return {
        "ok": True,
        "downloader": "jarvis_hls",
        "destination_path": str(out_path),
        "filename": clean_name,
        "quality": chosen_quality_label,
        "segments": total_segs,
        "hud_card_id": card_id,
        "message": (
            f"بدأ جارفيس التحميل المتوازي بجودة {chosen_quality_label} ({total_segs} مقطع) "
            f"إلى {out_path}. يمكنك متابعة شريط التقدم والسرعة في بطاقة التحميل على سطح المكتب."
        ),
    }
