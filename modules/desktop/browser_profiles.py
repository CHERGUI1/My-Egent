"""Read-only Chrome/Edge profile & bookmark discovery, profile launcher, and IDM CLI helper.

Security invariants (hard-enforced in code, never delegated to LLM prompts):
- NEVER touches `Login Data`, `Cookies`, `Network/Cookies`, `Web Data`, `Local Storage`,
  or any credential/session database.
- ONLY reads `Local State` (profile display name, email, folder name) and `Bookmarks`
  (bookmark titles, folders, and `http(s)` URLs).
- Only `http://` and `https://` URLs are allowed in profile launches and IDM downloads;
  `chrome://`, `edge://`, `file://`, `javascript:`, and `data:` are strictly rejected.
- Dedicated JARVIS automation profile binding is restricted to Google Chrome so the
  user's primary Microsoft Edge profile (holding passwords) stays strictly isolated.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_ROOT_DIR = Path(__file__).resolve().parents[2]

CHROME_EXE_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
)

EDGE_EXE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
)

IDM_EXE_CANDIDATES = (
    r"C:\Program Files (x86)\Internet Download Manager\IDMan.exe",
    r"C:\Program Files\Internet Download Manager\IDMan.exe",
)

_ALLOWED_BROWSERS = {"chrome", "edge"}


def _work_dir(work_dir: Path | None = None) -> Path:
    if work_dir is not None:
        return Path(work_dir).expanduser().resolve()
    env_dir = os.environ.get("JARVIS_WORK_DIR")
    return Path(env_dir).expanduser().resolve() if env_dir else (_ROOT_DIR / "work").resolve()


def _pref_file(work_dir: Path | None = None) -> Path:
    return _work_dir(work_dir) / "browser_profile_pref.json"


def _normalize_browser(browser: str) -> str:
    val = str(browser or "").strip().lower()
    if val in {"chrome", "google chrome", "google"}:
        return "chrome"
    if val in {"edge", "msedge", "microsoft edge"}:
        return "edge"
    if val in {"all", "both", ""}:
        return "all"
    return val


def _user_data_dir(browser: str, *, local_app_data: Path | None = None) -> Path | None:
    base = local_app_data if local_app_data is not None else Path(os.environ.get("LOCALAPPDATA", ""))
    if not str(base).strip():
        return None
    if browser == "chrome":
        return base / "Google" / "Chrome" / "User Data"
    if browser == "edge":
        return base / "Microsoft" / "Edge" / "User Data"
    return None


def _find_executable(browser: str) -> Path | None:
    candidates = CHROME_EXE_CANDIDATES if browser == "chrome" else EDGE_EXE_CANDIDATES
    for raw in candidates:
        path = Path(os.path.expandvars(raw)).expanduser()
        if path.is_file():
            return path
    return None


def _is_safe_http_url(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


# --- Dedicated Chrome Profile Preference ------------------------------------

def get_dedicated_chrome_profile(*, work_dir: Path | None = None) -> str:
    """Return the saved dedicated Chrome profile directory (e.g. 'Profile 2'), or ''."""
    env_prof = os.getenv("JARVIS_CHROME_PROFILE", "").strip()
    if env_prof:
        return env_prof
    try:
        data = json.loads(_pref_file(work_dir).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("chrome_profile_dir") or "").strip()
    except (OSError, json.JSONDecodeError):
        pass
    return ""


def _save_dedicated_chrome_profile(profile_dir: str, name: str, email: str, *, work_dir: Path | None = None) -> None:
    path = _pref_file(work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "browser": "chrome",
        "chrome_profile_dir": profile_dir,
        "name": name,
        "email": email,
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# --- Read-Only Local State Profile Discovery --------------------------------

def list_browser_profiles(
    browser: str = "all",
    *,
    local_app_data: Path | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """List Chrome and/or Edge profiles from read-only `Local State` metadata (zero credentials)."""
    norm = _normalize_browser(browser)
    targets = ["chrome", "edge"] if norm == "all" else ([norm] if norm in _ALLOWED_BROWSERS else [])
    if not targets:
        return {"ok": False, "error": "Unsupported browser. Use 'chrome', 'edge', or 'all'."}

    dedicated = get_dedicated_chrome_profile(work_dir=work_dir)
    profiles: list[dict[str, Any]] = []

    for bname in targets:
        udir = _user_data_dir(bname, local_app_data=local_app_data)
        if not udir or not udir.is_dir():
            continue
        local_state = udir / "Local State"
        if not local_state.is_file():
            continue
        try:
            raw = json.loads(local_state.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        info_cache = (raw.get("profile") or {}).get("info_cache") or {}
        if not isinstance(info_cache, dict):
            continue
        for prof_dir, meta in sorted(info_cache.items()):
            if not isinstance(meta, dict):
                continue
            display_name = str(meta.get("name") or meta.get("gaia_name") or prof_dir).strip()
            email = str(meta.get("user_name") or "").strip()
            profiles.append({
                "browser": bname,
                "profile_dir": str(prof_dir),
                "name": display_name,
                "email": email,
                "is_dedicated_jarvis_profile": (bname == "chrome" and bool(dedicated) and str(prof_dir) == dedicated),
            })

    return {
        "ok": True,
        "count": len(profiles),
        "dedicated_chrome_profile": dedicated,
        "profiles": profiles,
    }


def _match_profile(profiles: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    q = str(query or "").strip().casefold()
    if not q:
        return None
    for p in profiles:
        if q in {p["profile_dir"].casefold(), p["email"].casefold(), p["name"].casefold()}:
            return p
    for p in profiles:
        hay = f"{p['name']} {p['email']} {p['profile_dir']}".casefold()
        if q in hay:
            return p
    return None


def set_jarvis_chrome_profile(
    profile_query: str,
    *,
    local_app_data: Path | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Bind ONE dedicated Google Chrome profile for JARVIS web tasks (Edge is intentionally excluded)."""
    res = list_browser_profiles("chrome", local_app_data=local_app_data, work_dir=work_dir)
    if not res.get("ok"):
        return res
    profiles = res["profiles"]
    match = _match_profile(profiles, profile_query)
    if not match:
        available = ", ".join(
            f"{p['name']} ({p['email'] or p['profile_dir']})" for p in profiles
        ) or "none found"
        return {
            "ok": False,
            "error": f"Could not find Chrome profile matching '{profile_query}'. Available Chrome profiles: {available}.",
        }
    _save_dedicated_chrome_profile(match["profile_dir"], match["name"], match["email"], work_dir=work_dir)
    label = f"{match['name']} ({match['email']})" if match["email"] else match["name"]
    return {
        "ok": True,
        "browser": "chrome",
        "profile_dir": match["profile_dir"],
        "name": match["name"],
        "email": match["email"],
        "message": f"Dedicated JARVIS Chrome profile set to {label} [{match['profile_dir']}]. Microsoft Edge remains isolated.",
    }


# --- Read-Only Bookmarks Search ---------------------------------------------

def _walk_bookmark_nodes(node: dict[str, Any], folder: str, out: list[dict[str, str]]) -> None:
    if not isinstance(node, dict):
        return
    ntype = str(node.get("type") or "").lower()
    if ntype == "url":
        url = str(node.get("url") or "").strip()
        title = str(node.get("name") or "").strip()
        if _is_safe_http_url(url):
            out.append({"title": title, "url": url, "folder": folder})
        return
    children = node.get("children")
    if isinstance(children, list):
        name = str(node.get("name") or "").strip()
        next_folder = f"{folder}/{name}".strip("/") if name else folder
        for child in children:
            _walk_bookmark_nodes(child, next_folder, out)


def _normalize_search(text: str) -> str:
    val = re.sub(r"[\u064b-\u065f\u0670\u0640]", "", str(text or "")).casefold()
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ى", "ي"), ("ة", "ه")):
        val = val.replace(a, b)
    return " ".join(val.split())


def _compact_search(text: str) -> str:
    return re.sub(r"[\s._/-]+", "", _normalize_search(text))


def _read_profile_bookmarks(profile_path: Path) -> list[dict[str, str]]:
    """Read both local `Bookmarks` and Chrome signed-in `AccountBookmarks` (strictly read-only)."""
    entries: list[dict[str, str]] = []
    for fname, source_kind in (("AccountBookmarks", "account"), ("Bookmarks", "local")):
        bm_file = profile_path / fname
        if not bm_file.is_file():
            continue
        try:
            raw = json.loads(bm_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        roots = raw.get("roots") or {}
        if not isinstance(roots, dict):
            continue
        bucket: list[dict[str, str]] = []
        for root_node in roots.values():
            _walk_bookmark_nodes(root_node, "", bucket)
        for item in bucket:
            item["source"] = source_kind
            entries.append(item)
    return entries


def search_browser_bookmarks(
    query: str = "",
    *,
    browser: str = "all",
    profile: str = "",
    limit: int = 20,
    local_app_data: Path | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """List or search saved bookmark titles & http(s) URLs from `Bookmarks` and `AccountBookmarks`."""
    q = _normalize_search(query)
    q_compact = _compact_search(query)
    tokens = [t for t in re.split(r"[\s._/-]+", q) if len(t) >= 2] if q else []
    cap = max(1, min(int(limit or 20), 60))

    prof_res = list_browser_profiles(browser, local_app_data=local_app_data, work_dir=work_dir)
    if not prof_res.get("ok"):
        return prof_res

    profiles = prof_res["profiles"]
    if profile.strip():
        matched = _match_profile(profiles, profile)
        profiles = [matched] if matched else []

    # Prioritize the dedicated JARVIS Chrome profile first so its bookmarks rank cleanly.
    profiles.sort(key=lambda p: (0 if p.get("is_dedicated_jarvis_profile") else 1, p["browser"], p["profile_dir"]))

    scored: list[tuple[int, dict[str, str]]] = []
    seen_urls: set[str] = set()

    for prof in profiles:
        udir = _user_data_dir(prof["browser"], local_app_data=local_app_data)
        if not udir:
            continue
        entries = _read_profile_bookmarks(udir / prof["profile_dir"])
        for item in entries:
            dedup_key = f"{prof['browser']}:{prof['profile_dir']}:{item['url'].rstrip('/')}"
            if dedup_key in seen_urls:
                continue
            if not q:
                score = 10 if prof.get("is_dedicated_jarvis_profile") else 5
            else:
                hay = _normalize_search(f"{item['title']} {item['url']} {item['folder']}")
                hay_compact = _compact_search(f"{item['title']} {item['url']}")
                score = 0
                if q in hay:
                    score += 10
                if q_compact and len(q_compact) >= 3 and q_compact in hay_compact:
                    score += 10
                matched_tokens = sum(1 for tok in tokens if tok in hay or tok in hay_compact)
                if matched_tokens:
                    score += matched_tokens * 3
                    if len(tokens) > 1 and matched_tokens == len(tokens):
                        score += 6
                if score <= 0:
                    continue
                if prof.get("is_dedicated_jarvis_profile"):
                    score += 2
            seen_urls.add(dedup_key)
            scored.append((
                score,
                {
                    "title": item["title"],
                    "url": item["url"],
                    "folder": item["folder"],
                    "source": item.get("source", "local"),
                    "browser": prof["browser"],
                    "profile": prof["name"],
                    "profile_dir": prof["profile_dir"],
                },
            ))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    matches = [entry for _, entry in scored[:cap]]
    if not q:
        msg = f"Found {len(matches)} bookmark(s)." if matches else "No bookmarks found in the selected browser/profile."
    else:
        msg = f"Found {len(matches)} bookmark(s) matching '{query}'." if matches else f"No bookmarks matched '{query}'."
    return {
        "ok": True,
        "query": query,
        "count": len(matches),
        "matches": matches,
        "message": msg,
    }


# --- Safe Profile Launcher --------------------------------------------------

def open_in_browser_profile(
    url: str = "",
    *,
    browser: str = "chrome",
    profile: str = "",
    local_app_data: Path | None = None,
    work_dir: Path | None = None,
    popen_fn: Any = None,
    exe_override: Path | None = None,
) -> dict[str, Any]:
    """Open Chrome or Edge directly in a specific profile (and optional http(s) URL)."""
    bname = _normalize_browser(browser)
    if bname not in _ALLOWED_BROWSERS:
        return {"ok": False, "error": "Specify browser='chrome' or browser='edge'."}

    clean_url = str(url or "").strip()
    if clean_url and not _is_safe_http_url(clean_url):
        return {"ok": False, "error": "Only complete http:// or https:// URLs are allowed (internal browser pages and local file URLs are blocked)."}

    exe = exe_override if exe_override is not None else _find_executable(bname)
    if exe is None or not Path(exe).is_file():
        return {"ok": False, "error": f"{bname.title()} executable was not found on this PC."}

    prof_dir = ""
    prof_label = ""
    prof_query = str(profile or "").strip()
    if not prof_query and bname == "chrome":
        prof_query = get_dedicated_chrome_profile(work_dir=work_dir)

    if prof_query:
        listed = list_browser_profiles(bname, local_app_data=local_app_data, work_dir=work_dir)
        matched = _match_profile(listed.get("profiles") or [], prof_query) if listed.get("ok") else None
        if matched:
            prof_dir = matched["profile_dir"]
            prof_label = matched["email"] or matched["name"]
        else:
            # Allow explicit Chromium profile dir names like "Default" or "Profile 2"
            if re.fullmatch(r"(?:Default|Profile \d+)", prof_query):
                prof_dir = prof_query
                prof_label = prof_query
            else:
                return {"ok": False, "error": f"No {bname.title()} profile matched '{prof_query}'. List profiles first."}

    cmd = [str(exe)]
    if prof_dir:
        cmd.append(f"--profile-directory={prof_dir}")
    if clean_url:
        cmd.append(clean_url)

    launcher = popen_fn or subprocess.Popen
    try:
        proc = launcher(cmd, shell=False)
        return {
            "ok": True,
            "launched": True,
            "browser": bname,
            "profile_dir": prof_dir or "default",
            "profile": prof_label or prof_dir or "default",
            "url": clean_url,
            "pid": getattr(proc, "pid", None),
            "message": (
                f"Opened {clean_url} in {bname.title()} ({prof_label or prof_dir or 'default profile'})."
                if clean_url
                else f"Opened {bname.title()} ({prof_label or prof_dir or 'default profile'})."
            ),
        }
    except OSError as exc:
        return {"ok": False, "error": f"Failed to launch {bname.title()}: {exc}"}


# --- Safe Internet Download Manager (IDM) CLI Helper ------------------------

def find_idm_executable() -> Path | None:
    env_idm = os.getenv("JARVIS_IDM_PATH", "").strip()
    candidates = [env_idm, *IDM_EXE_CANDIDATES] if env_idm else list(IDM_EXE_CANDIDATES)
    for raw in candidates:
        if not raw:
            continue
        p = Path(os.path.expandvars(raw)).expanduser()
        if p.is_file():
            return p
    return None


def _probe_download_url(url: str) -> tuple[bool, int, str]:
    """Quick 2.5s probe returning (is_direct_file, status_code, content_type)."""
    try:
        import httpx
        with httpx.Client(timeout=2.5, follow_redirects=True) as client:
            resp = client.head(url)
            ctype = str(resp.headers.get("content-type") or "").casefold()
            if resp.status_code in {200, 206}:
                return ("text/html" not in ctype), resp.status_code, ctype
            if resp.status_code in {404, 410, 401, 403}:
                # Some servers reject HEAD with 403/405; double check with Range GET
                resp2 = client.get(url, headers={"Range": "bytes=0-0"})
                ctype2 = str(resp2.headers.get("content-type") or "").casefold()
                if resp2.status_code in {200, 206}:
                    return ("text/html" not in ctype2), resp2.status_code, ctype2
                return False, resp2.status_code, ctype2
            resp2 = client.get(url, headers={"Range": "bytes=0-0"})
            ctype2 = str(resp2.headers.get("content-type") or "").casefold()
            if resp2.status_code in {200, 206}:
                return ("text/html" not in ctype2), resp2.status_code, ctype2
            return False, resp2.status_code, ctype2
    except Exception:
        return True, 0, ""  # Transient/unreachable probe -> let IDM attempt directly


def _probe_direct_without_referer(url: str) -> tuple[bool, int]:
    ok, code, _ctype = _probe_download_url(url)
    return ok, code


_DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)


def _preflight_hls_headers(
    url: str,
    *,
    referer: str = "",
    origin: str = "",
    user_agent: str = "",
) -> tuple[bool, bool, str]:
    """Probe the first real HLS segment to choose the working header profile (with_origin / referer_only / ua_only).

    Returns (use_referer, use_origin, diagnostic_summary). Never blocks valid streams on transient errors.
    """
    from urllib.parse import urljoin

    ua = user_agent or _DEFAULT_BROWSER_UA
    base_hdrs: dict[str, str] = {"User-Agent": ua, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    if referer:
        base_hdrs["Referer"] = referer
    if origin:
        base_hdrs["Origin"] = origin

    try:
        import httpx

        with httpx.Client(timeout=4.0, follow_redirects=True) as client:
            r = client.get(url, headers=base_hdrs)
            if r.status_code != 200 or "#EXTM3U" not in r.text[:250]:
                return bool(referer), bool(origin), f"playlist_http={r.status_code}"
            lines = [ln.strip() for ln in r.text.splitlines() if ln.strip()]
            media_url = url
            # If master playlist, pick the highest-bandwidth variant playlist
            if any(ln.startswith("#EXT-X-STREAM-INF:") for ln in lines):
                best_bw = -1
                best_u = ""
                for idx, ln in enumerate(lines):
                    if ln.startswith("#EXT-X-STREAM-INF:") and idx + 1 < len(lines) and not lines[idx + 1].startswith("#"):
                        m = re.search(r"BANDWIDTH=(\d+)", ln)
                        bw = int(m.group(1)) if m else 0
                        if bw >= best_bw:
                            best_bw = bw
                            best_u = urljoin(url, lines[idx + 1])
                if best_u:
                    r2 = client.get(best_u, headers=base_hdrs)
                    if r2.status_code == 200 and "#EXTM3U" in r2.text[:250]:
                        media_url = best_u
                        lines = [ln.strip() for ln in r2.text.splitlines() if ln.strip()]

            # Find first 2 segment URLs; test seg[1] if present (catches CDNs where seg 0 passes and seg 1+ 403s)
            seg_urls = [urljoin(media_url, ln) for ln in lines if not ln.startswith("#")]
            if not seg_urls:
                return bool(referer), bool(origin), "no_segments_parsed"
            probe_seg = seg_urls[1] if len(seg_urls) > 1 else seg_urls[0]
            seg_host = urlparse(probe_seg).netloc.casefold()

            profiles: list[tuple[str, bool, bool]] = []
            if referer and origin:
                profiles.append(("with_origin", True, True))
            if referer:
                profiles.append(("referer_only", True, False))
            profiles.append(("ua_only", False, False))

            statuses: list[str] = []
            for pname, use_ref, use_orig in profiles:
                hdrs = {"User-Agent": ua, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
                if use_ref and referer:
                    hdrs["Referer"] = referer
                if use_orig and origin:
                    hdrs["Origin"] = origin
                try:
                    with client.stream("GET", probe_seg, headers=hdrs) as sr:
                        statuses.append(f"{pname}={sr.status_code}")
                        if sr.status_code in {200, 206}:
                            return use_ref, use_orig, f"seg_host={seg_host} matched={pname} ({','.join(statuses)})"
                except Exception as exc:
                    statuses.append(f"{pname}=err:{type(exc).__name__}")
            return bool(referer), bool(origin), f"seg_host={seg_host} all_rejected ({','.join(statuses)})"
    except Exception as exc:
        return bool(referer), bool(origin), f"preflight_skipped={type(exc).__name__}"


def _log_has_fatal_segment_errors(log_path: Path) -> tuple[bool, str]:
    """Detect when FFmpeg is stuck skipping segments due to 403/401/404 instead of downloading."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, ""
    err_403 = text.count("HTTP error 403")
    err_401 = text.count("HTTP error 401")
    seg_fail = text.count("Failed to open segment")
    if err_403 >= 4 and seg_fail >= 4:
        return True, f"HTTP 403 Forbidden على مقاطع الفيديو ({seg_fail} مقاطع مرفوضة من السيرفر)"
    if err_401 >= 4 and seg_fail >= 4:
        return True, f"HTTP 401 Unauthorized على مقاطع الفيديو ({seg_fail} مقاطع مرفوضة)"
    if seg_fail >= 8:
        last_line = next((ln for ln in reversed(text.splitlines()) if "HTTP error" in ln or "Failed to open" in ln), "Failed to open segments")
        return True, last_line[:180]
    return False, ""


def _download_via_ffmpeg(
    url: str,
    *,
    referer: str = "",
    origin: str = "",
    user_agent: str = "",
    filename: str = "",
    folder: str = "",
    popen_fn: Any = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Download/remux HLS (.m3u8) or Referer-protected stream locally via FFmpeg with preflight, HUD progress & 403 abort."""
    import shutil
    import threading
    import time
    from modules.core.background_log import log_background_event

    ffmpeg_exe = shutil.which("ffmpeg")
    if not ffmpeg_exe:
        return {"ok": False, "error": "FFmpeg was not found on PATH; cannot download HLS (.m3u8) stream."}

    dest_dir = Path(folder).expanduser().resolve() if str(folder or "").strip() else (Path.home() / "Downloads")
    dest_dir.mkdir(parents=True, exist_ok=True)
    clean_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(filename or "").strip())[:160]
    clean_name = re.sub(r"\s+", "_", clean_name).strip("._")
    if not clean_name:
        clean_name = f"jarvis_video_{int(os.getpid())}_{int(time.time())}.mp4"
    elif not clean_name.lower().endswith((".mp4", ".mkv", ".webm")):
        clean_name += ".mp4"
    out_path = dest_dir / clean_name

    effective_ua = str(user_agent or "").strip() or _DEFAULT_BROWSER_UA
    use_ref = bool(referer)
    use_orig = bool(origin)
    preflight_info = "skipped_test"
    if popen_fn is None:
        use_ref, use_orig, preflight_info = _preflight_hls_headers(
            url, referer=referer, origin=origin, user_agent=effective_ua
        )

    hdr_lines: list[str] = ["Accept: */*", "Accept-Language: en-US,en;q=0.9"]
    if use_ref and referer:
        hdr_lines.append(f"Referer: {referer}")
    if use_orig and origin:
        hdr_lines.append(f"Origin: {origin}")

    cmd = [
        ffmpeg_exe,
        "-y",
        "-loglevel", "warning",
        "-icy", "0",
        "-http_seekable", "0",
        "-http_persistent", "0",
        "-allowed_extensions", "ALL",
        "-extension_picky", "0",
        "-user_agent", effective_ua,
        "-headers", "\r\n".join(hdr_lines) + "\r\n",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-i", url,
        "-c", "copy",
        "-movflags", "+faststart",
        str(out_path),
    ]

    # Unit-test path (custom popen_fn stub)
    if popen_fn is not None:
        try:
            proc = popen_fn(cmd, shell=False)
            return {
                "ok": True,
                "downloader": "ffmpeg",
                "destination_path": str(out_path),
                "filename": clean_name,
                "pid": getattr(proc, "pid", None),
                "message": f"بدأ جارفيس تحميل البث ودمجه بنفسه عبر FFmpeg إلى {out_path} (وليس عبر IDM لأن البث من نوع HLS).",
            }
        except OSError as exc:
            return {"ok": False, "error": f"Could not start FFmpeg download: {exc}"}

    log_dir = _work_dir(work_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"ffmpeg_dl_{int(time.time())}.log"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    url_host = urlparse(url).netloc.casefold()
    ref_host = urlparse(referer).netloc.casefold() if referer else ""
    diag_line = (
        f"[jarvis-dl] host={url_host} has_ref={bool(referer)} ref_host={ref_host} "
        f"use_ref={use_ref} use_orig={use_orig} custom_ua={bool(user_agent)} preflight={preflight_info}\n"
    )
    try:
        log_fh = open(log_path, "wb")
        log_fh.write(diag_line.encode("utf-8", errors="replace"))
        log_fh.flush()
        proc = subprocess.Popen(cmd, shell=False, stdout=subprocess.DEVNULL, stderr=log_fh, creationflags=creationflags)
    except OSError as exc:
        return {"ok": False, "error": f"Could not start FFmpeg download: {exc}"}

    # Verify FFmpeg stays alive & does not immediately hit 403 segment loop (up to 4s)
    started_at = time.monotonic()
    while time.monotonic() - started_at < 4.0:
        rc = proc.poll()
        if rc is not None:
            try:
                log_fh.close()
            except Exception:
                pass
            err_tail = ""
            try:
                err_tail = " | ".join(log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:])[:300]
            except Exception:
                err_tail = f"exit code {rc}"
            if rc == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                size_mb = round(out_path.stat().st_size / (1024 * 1024), 1)
                return {
                    "ok": True,
                    "downloader": "ffmpeg",
                    "destination_path": str(out_path),
                    "filename": clean_name,
                    "size_mb": size_mb,
                    "message": f"اكتمل تحميل الفيديو عبر FFmpeg ({size_mb} MB) في {out_path}.",
                }
            log_background_event("downloader", "ffmpeg_start_failed", ok=False, detail=f"rc={rc} {err_tail}", work_dir=work_dir)
            return {"ok": False, "error": f"FFmpeg failed to download stream (exit {rc}): {err_tail or 'stream rejected'}"}
        if out_path.is_file() and out_path.stat().st_size > 16_384:
            break
        try:
            log_fh.flush()
        except Exception:
            pass
        fatal, fatal_reason = _log_has_fatal_segment_errors(log_path)
        if fatal:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                log_fh.close()
            except Exception:
                pass
            try:
                if out_path.is_file() and out_path.stat().st_size < 4096:
                    out_path.unlink(missing_ok=True)
            except OSError:
                pass
            log_background_event("downloader", "ffmpeg_aborted_403", ok=False, detail=f"{clean_name}: {fatal_reason} | {preflight_info}", work_dir=work_dir)
            return {
                "ok": False,
                "error": (
                    f"السيرفر رفض تحميل مقاطع الفيديو ({fatal_reason}). "
                    "هذا البث محمي بجلسة المتصفح أو Cloudflare ضد التحميل الخارجي عبر FFmpeg."
                ),
            }
        time.sleep(0.25)

    # Push dedicated Desktop Download HUD card & monitor in background until completion
    card_id = f"dl_{proc.pid}"
    try:
        from modules.desktop import hud_cards
    except Exception:
        hud_cards = None

    def _push_ff_card(status: str, progress: float, *, dl_mb: float = 0.0, speed: float = 0.0, detail: str = "") -> None:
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
                    "segments_done": None,
                    "segments_total": None,
                    "quality": "",
                    "engine": "ffmpeg",
                    "destination_path": str(out_path),
                    "detail": detail,
                },
                work_dir=work_dir,
            )
        except Exception:
            pass

    if hud_cards is not None:
        hud_cards.clear_download_cancel(card_id, work_dir=work_dir)
    _push_ff_card("starting", 0.0, detail="جاري التحميل المباشر عبر FFmpeg...")

    def _monitor_download() -> None:
        t0 = time.monotonic()
        last_pushed_mb = -1.0
        last_push_t = t0
        try:
            while True:
                rc = proc.poll()
                size_mb = 0.0
                try:
                    if out_path.is_file():
                        size_mb = out_path.stat().st_size / (1024 * 1024)
                except OSError:
                    pass
                elapsed = max(1, int(time.monotonic() - t0))
                if rc is None:
                    if hud_cards is not None and hud_cards.is_download_cancelled(card_id, work_dir=work_dir):
                        try:
                            proc.terminate()
                            proc.wait(timeout=2)
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                        _push_ff_card("cancelled", 0.0, dl_mb=size_mb, detail="تم إلغاء التحميل.")
                        break
                    # Abort zombie 403 / 0.0 MB segment-skipping downloads quickly!
                    if size_mb < 0.05 and elapsed >= 6:
                        try:
                            log_fh.flush()
                        except Exception:
                            pass
                        fatal, fatal_reason = _log_has_fatal_segment_errors(log_path)
                        if fatal:
                            try:
                                proc.terminate()
                                proc.wait(timeout=2)
                            except Exception:
                                try:
                                    proc.kill()
                                except Exception:
                                    pass
                            try:
                                if out_path.is_file() and out_path.stat().st_size < 4096:
                                    out_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                            log_background_event("downloader", "ffmpeg_aborted_403", ok=False, detail=f"{clean_name}: {fatal_reason} | {preflight_info}", work_dir=work_dir)
                            _push_ff_card("failed", 0.0, dl_mb=0.0, detail=f"توقف التحميل: {fatal_reason}")
                            break

                    now_t = time.monotonic()
                    rounded_mb = round(size_mb, 1)
                    if rounded_mb != last_pushed_mb or (now_t - last_push_t) >= 6.0:
                        last_pushed_mb = rounded_mb
                        last_push_t = now_t
                        _push_ff_card("downloading", min(95.0, 5.0 + size_mb * 0.2), dl_mb=size_mb, speed=size_mb / elapsed)
                    time.sleep(2.5)
                    continue
                if rc == 0 and size_mb > 0.05:
                    log_background_event("downloader", "ffmpeg_download_completed", ok=True, detail=f"{clean_name} ({size_mb:.1f} MB)", work_dir=work_dir)
                    _push_ff_card("completed", 100.0, dl_mb=size_mb, detail=f"اكتمل في {elapsed}s")
                else:
                    err_msg = f"exit {rc}"
                    try:
                        log_fh.flush()
                        lines = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                        if lines:
                            err_msg = lines[-1][:220]
                    except Exception:
                        pass
                    log_background_event("downloader", "ffmpeg_download_failed", ok=False, detail=f"{clean_name}: {err_msg}", work_dir=work_dir)
                    _push_ff_card("failed", 0.0, dl_mb=size_mb, detail=f"فشل التحميل: {err_msg}")
                break
        finally:
            try:
                log_fh.close()
            except Exception:
                pass
            if hud_cards is not None:
                hud_cards.clear_download_cancel(card_id, work_dir=work_dir)

    threading.Thread(target=_monitor_download, name=f"JarvisDL-{proc.pid}", daemon=True).start()
    log_background_event("downloader", "ffmpeg_download_started", ok=True, detail=f"{clean_name} -> {out_path} | {preflight_info}", work_dir=work_dir)
    return {
        "ok": True,
        "downloader": "ffmpeg",
        "destination_path": str(out_path),
        "filename": clean_name,
        "pid": proc.pid,
        "hud_card_id": card_id,
        "message": (
            f"بدأ جارفيس تحميل الفيديو ودمجه بنفسه عبر FFmpeg (وليس IDM لأن البث HLS) إلى {out_path}. "
            "ستظهر بطاقة متابعة حية للتقدم على سطح المكتب."
        ),
    }


_HALLUCINATED_PLACEHOLDER_IDS = ("dqw4w9wgxcq",)


def _fetch_live_chrome_tab_url() -> tuple[str, str]:
    """Read the real active Chrome ASAMPTO tab (url, title) via Chrome Bridge in ~2ms (zero script injection)."""
    try:
        from modules.desktop.chrome_bridge import chrome_action

        res = chrome_action("ensure")
        if isinstance(res, dict) and res.get("ok"):
            return str(res.get("url") or "").strip(), str(res.get("title") or "").strip()
    except Exception as exc:
        try:
            from modules.core.background_log import log_background_event
            log_background_event("downloader", "fetch_tab_url_failed", ok=False, detail=str(exc)[:180])
        except Exception:
            pass
    return "", ""


def download_with_idm(
    url: str = "",
    *,
    media_id: str = "",
    filename: str = "",
    folder: str = "",
    quality: str = "",
    engine: str = "",
    use_current_tab: bool = False,
    start_now: bool = False,
    idm_override: Path | None = None,
    popen_fn: Any = None,
    probe_fn: Any = None,
) -> dict[str, Any]:
    """Download via yt-dlp (YouTube/Instagram/TikTok/X/etc.), concurrent HLS engine (m3u8), or IDM (direct files)."""
    clean_url = str(url or "").strip()
    eng = str(engine or "").strip().lower()
    media_meta: dict[str, Any] | None = None
    tab_title = ""

    # Anti-hallucination guard: LLMs frequently invent 'dQw4w9WgXcQ' when asked to download "this video".
    is_placeholder = any(tok in clean_url.casefold() for tok in _HALLUCINATED_PLACEHOLDER_IDS)
    wants_active_tab = (
        bool(use_current_tab)
        or clean_url.casefold() in {"current", "active", "this", "current_tab", "active_tab"}
        or (not clean_url and not str(media_id or "").strip())
    )
    if (wants_active_tab or is_placeholder) and not str(media_id or "").strip() and popen_fn is None:
        live_url, live_title = _fetch_live_chrome_tab_url()
        if is_placeholder:
            # Only allow dQw4w9WgXcQ if the user is ACTUALLY viewing that exact video in Chrome!
            if live_url and "dqw4w9wgxcq" not in live_url.casefold():
                clean_url = live_url
                tab_title = live_title
            elif not live_url:
                return {
                    "ok": False,
                    "error": (
                        "تم رفض الرابط العشوائي المخمّن (dQw4w9WgXcQ). "
                        "افتح الفيديو المطلوب في كروم أو أعطني الرابط الحقيقي وسأحمّله فوراً."
                    ),
                }
        elif live_url:
            clean_url = live_url
            tab_title = live_title
        else:
            return {
                "ok": False,
                "error": "لم أتمكن من قراءة رابط التبويب الحالي في كروم ASAMPTO. تأكد أن الإضافة متصلة أو أعطني الرابط مباشرة.",
            }

    if str(media_id or "").strip():
        from modules.desktop.chrome_bridge import resolve_media_handle
        media_meta = resolve_media_handle(str(media_id).strip())
        if not media_meta:
            return {"ok": False, "error": f"Unknown or expired media_id '{media_id}'. Run browser_control(action='sniff_media') again."}
        clean_url = str(media_meta.get("url") or "").strip()

    if not _is_safe_http_url(clean_url):
        return {"ok": False, "error": "Only complete http:// or https:// download URLs (or a valid media_id) are allowed."}

    effective_filename = str(filename or "").strip() or str((media_meta or {}).get("title") or "").strip() or tab_title

    # Route social/video webpage URLs (YouTube, Instagram, TikTok, X, Reddit, Facebook, etc.) directly to yt-dlp
    if not media_meta and popen_fn is None and eng != "idm":
        from modules.desktop.ytdlp_downloader import is_ytdlp_candidate_url, start_ytdlp_download

        if eng in {"yt_dlp", "yt-dlp", "ytdlp"} or is_ytdlp_candidate_url(clean_url):
            return start_ytdlp_download(
                clean_url,
                filename=effective_filename if filename else "",
                folder=folder,
                quality=quality,
            )

        # If user said "download this video" on a non-yt-dlp streaming page, sniff the active Chrome tab automatically!
        if wants_active_tab and ".m3u8" not in urlparse(clean_url).path.casefold():
            try:
                from modules.desktop.chrome_bridge import chrome_action, resolve_media_handle

                sniff_res = chrome_action("sniff_media", extra={"auto_play": True})
                handles = (sniff_res.get("media") or []) if isinstance(sniff_res, dict) else []
                if handles:
                    first_id = str(handles[0].get("media_id") or "").strip()
                    resolved = resolve_media_handle(first_id) if first_id else None
                    if resolved:
                        media_meta = resolved
                        clean_url = str(resolved.get("url") or "").strip()
                        effective_filename = str(filename or "").strip() or str(resolved.get("title") or "").strip() or tab_title
            except Exception:
                pass

    is_hls = (
        ".m3u8" in urlparse(clean_url).path.casefold()
        or bool(media_meta and str(media_meta.get("kind") or "") in {"hls", "hls_variant"})
    )
    if is_hls:
        # Never hand an .m3u8 playlist to IDMan.exe CLI (it would download a 2KB text file).
        if popen_fn is None:
            from modules.desktop.hls_downloader import start_hls_download

            return start_hls_download(
                clean_url,
                referer=str((media_meta or {}).get("referer") or ""),
                origin=str((media_meta or {}).get("origin") or ""),
                user_agent=str((media_meta or {}).get("user_agent") or ""),
                filename=effective_filename,
                folder=folder,
                quality=quality,
            )
        return _download_via_ffmpeg(
            clean_url,
            referer=str((media_meta or {}).get("referer") or ""),
            origin=str((media_meta or {}).get("origin") or ""),
            user_agent=str((media_meta or {}).get("user_agent") or ""),
            filename=effective_filename,
            folder=folder,
            popen_fn=popen_fn,
        )

    # For captured direct videos with Referer, verify IDM won't hit 403 Forbidden without Referer
    if media_meta and media_meta.get("referer"):
        checker = probe_fn or _probe_direct_without_referer
        ok_direct, status_code = checker(clean_url)
        if not ok_direct and status_code in {401, 403}:
            return _download_via_ffmpeg(
                clean_url,
                referer=str(media_meta.get("referer") or ""),
                origin=str(media_meta.get("origin") or ""),
                user_agent=str(media_meta.get("user_agent") or ""),
                filename=effective_filename,
                folder=folder,
                popen_fn=popen_fn,
            )
    elif not media_meta:
        # Guard raw LLM-supplied URLs against hallucinated 404s or HTML webpages (never send HTML pages to IDM!)
        if probe_fn is not None:
            ok_direct, status_code = probe_fn(clean_url)
            ctype = "text/html" if (not ok_direct and status_code in {200, 206}) else ""
        else:
            ok_direct, status_code, ctype = _probe_download_url(clean_url)
        if not ok_direct:
            if "text/html" in ctype:
                return {
                    "ok": False,
                    "error": (
                        "This URL is an HTML webpage, not a direct downloadable video/file. "
                        "Open the video Watch/player page and run browser_control(action='sniff_media', auto_play=True) "
                        "to capture real media streams as a media_id."
                    ),
                }
            if status_code >= 400:
                return {
                    "ok": False,
                    "error": (
                        f"Download URL returned HTTP {status_code} (not downloadable). "
                        "Never guess URLs — run browser_control(action='sniff_media', auto_play=True) on the video player page."
                    ),
                }

    exe = idm_override if idm_override is not None else find_idm_executable()
    if exe is None or not Path(exe).is_file():
        return {"ok": False, "error": "Internet Download Manager (IDMan.exe) was not found on this PC."}

    cmd = [str(exe), "/d", clean_url]
    clean_folder = str(folder or "").strip()
    if clean_folder:
        target_dir = Path(clean_folder).expanduser().resolve()
        if not target_dir.is_dir():
            return {"ok": False, "error": f"Download destination folder does not exist: {clean_folder}"}
        cmd.extend(["/p", str(target_dir)])

    clean_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(filename or "").strip())[:180]
    if clean_name:
        cmd.extend(["/f", clean_name])

    if start_now:
        cmd.append("/n")

    launcher = popen_fn or subprocess.Popen
    try:
        proc = launcher(cmd, shell=False)
        return {
            "ok": True,
            "downloader": "idm",
            "media_id": str(media_id or ""),
            "filename": clean_name,
            "folder": clean_folder,
            "start_now": bool(start_now),
            "pid": getattr(proc, "pid", None),
            "message": (
                "Sent the download to IDM and started downloading."
                if start_now
                else "Sent the download to IDM (confirmation dialog opened)."
            ),
        }
    except OSError as exc:
        return {"ok": False, "error": f"Could not launch IDM: {exc}"}


def browser_profiles_action(
    action: str,
    *,
    browser: str = "all",
    profile: str = "",
    query: str = "",
    url: str = "",
    limit: int = 12,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Unified tool entry point for voice and task orchestrator."""
    act = str(action or "").strip().lower()
    if act == "list_profiles":
        return list_browser_profiles(browser=browser or "all", work_dir=work_dir)
    if act == "set_chrome_profile":
        return set_jarvis_chrome_profile(profile or query, work_dir=work_dir)
    if act in {"search_bookmarks", "list_bookmarks"}:
        q = "" if act == "list_bookmarks" else (query or url)
        return search_browser_bookmarks(q, browser=browser or "all", profile=profile, limit=limit, work_dir=work_dir)
    if act == "open_profile_url":
        chosen_browser = "chrome" if _normalize_browser(browser) == "all" else browser
        return open_in_browser_profile(url=url, browser=chosen_browser, profile=profile, work_dir=work_dir)
    return {
        "ok": False,
        "error": f"Unknown browser_profiles action: '{act}'. Use list_profiles, set_chrome_profile, list_bookmarks, search_bookmarks, or open_profile_url.",
    }
