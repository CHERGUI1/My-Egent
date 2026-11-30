"""
Video Studio API Handler for the Jarvis Companion Panel.
Manages audio uploads, still previews, and background render jobs.
"""
from __future__ import annotations

import base64
import json
import math
import mimetypes
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from video_engine.studio import render_neon_stickman, render_neon_still, render_athar

_ROOT = Path(__file__).resolve().parent.parent
_UPLOADS_DIR = Path(__file__).resolve().parent / "uploads"
_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
_OUT_DIR = Path(__file__).resolve().parent / "out"
_OUT_DIR.mkdir(parents=True, exist_ok=True)

# Shared Job State
_LOCK = threading.Lock()
_CURRENT_JOB: dict[str, Any] = {
    "running": False,
    "progress": 0,
    "stage": "idle",
    "log": "Ready for creation.",
    "error": None,
    "output_path": None,
    "engine": None,
    "updated_at": 0,
}


def _probe_audio_duration(file_path: str) -> float:
    """Probe audio duration in seconds using ffprobe."""
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", file_path],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return round(float(res.stdout.strip()), 2)
    except Exception:
        return 0.0


def list_audio_files() -> list[dict[str, Any]]:
    """List uploaded audio files."""
    files = []
    # Check uploads dir and engines public folders
    search_dirs = [
        _UPLOADS_DIR,
        _ROOT / "work" / "audio",
        Path(__file__).resolve().parent / "engines" / "athar_remotion" / "public",
        Path(__file__).resolve().parent / "engines" / "neon_stickman",
    ]
    seen = set()
    for sdir in search_dirs:
        if not sdir.is_dir():
            continue
        for f in sorted(sdir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if f.is_file() and f.suffix.lower() in (".mp3", ".wav", ".m4a") and f.name not in seen:
                seen.add(f.name)
                sz_mb = round(f.stat().st_size / (1024 * 1024), 2)
                dur = _probe_audio_duration(str(f))
                files.append({
                    "name": f.name,
                    "path": str(f.resolve()),
                    "size_mb": sz_mb,
                    "duration": dur,
                    "updated_at": int(f.stat().st_mtime),
                })
    return files


def save_audio_upload(filename: str, b64_content: str) -> dict[str, Any]:
    """Save an uploaded audio file from base64 content."""
    clean_name = re.sub(r"[^\w\-.]", "_", filename).strip("_") or "audio.mp3"
    if not clean_name.lower().endswith((".mp3", ".wav", ".m4a")):
        clean_name += ".mp3"

    dest = _UPLOADS_DIR / clean_name
    try:
        raw = base64.b64decode(b64_content)
        dest.write_bytes(raw)
        dur = _probe_audio_duration(str(dest))
        return {
            "ok": True,
            "path": str(dest.resolve()),
            "name": clean_name,
            "duration": dur,
            "size_mb": round(len(raw) / (1024 * 1024), 2),
        }
    except Exception as e:
        return {"ok": False, "error": f"Failed to save audio: {e}"}


def generate_stills(audio_path: str = None, times: list[float] = None, titles: list[str] = None) -> dict[str, Any]:
    """Generate still PNG previews and return them as base64 data URLs."""
    times = times or [1.0, 5.0, 16.0, 26.0, 32.0]
    res = render_neon_still(times=times, audio_path=audio_path, titles=titles)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error", "Failed to generate previews")}

    previews = []
    for p in res.get("outputs", []):
        if os.path.isfile(p):
            try:
                b64 = base64.b64encode(Path(p).read_bytes()).decode("utf-8")
                # extract timestamp from filename f_01.00.png
                m = re.search(r"f_(\d+\.\d+)", Path(p).name)
                t_val = float(m.group(1)) if m else 0.0
                previews.append({
                    "time": t_val,
                    "data_url": f"data:image/png;base64,{b64}",
                    "path": p,
                })
            except Exception:
                pass
    return {"ok": True, "previews": previews}


def _run_render_worker(
    engine: str,
    audio_path: str,
    titles: list[str],
    scene_times: list[float],
    composition: str,
):
    global _CURRENT_JOB
    with _LOCK:
        _CURRENT_JOB["running"] = True
        _CURRENT_JOB["stage"] = "rendering"
        _CURRENT_JOB["progress"] = 5
        _CURRENT_JOB["log"] = f"Initializing render on {engine}..."
        _CURRENT_JOB["error"] = None
        _CURRENT_JOB["output_path"] = None
        _CURRENT_JOB["engine"] = engine
        _CURRENT_JOB["updated_at"] = time.time()

    _log_buffer = [f"Starting render on engine: {engine}..."]

    def _on_prog(line: str):
        if not line:
            return
        with _LOCK:
            _log_buffer.append(line)
            if len(_log_buffer) > 25:
                _log_buffer.pop(0)
            _CURRENT_JOB["log"] = "\n".join(_log_buffer)
            m = re.search(r"\((\d+)%\)", line)
            if m:
                p_val = int(m.group(1))
                _CURRENT_JOB["progress"] = min(95, max(5, p_val))
            elif "ffmpeg" in line.lower() or "mux" in line.lower():
                _CURRENT_JOB["progress"] = 96
            _CURRENT_JOB["updated_at"] = time.time()

    try:
        if engine == "athar_remotion":
            res = render_athar(audio_path=audio_path, composition=composition or "Athar")
        else:
            res = render_neon_stickman(
                audio_path=audio_path,
                titles=titles,
                scene_times=scene_times,
                on_progress=_on_prog,
            )

        with _LOCK:
            _CURRENT_JOB["running"] = False
            _CURRENT_JOB["updated_at"] = time.time()
            if res.get("ok"):
                _CURRENT_JOB["progress"] = 100
                _CURRENT_JOB["stage"] = "completed"
                _CURRENT_JOB["output_path"] = res.get("output")
                _CURRENT_JOB["log"] = "Render completed successfully! Video is ready."
            else:
                _CURRENT_JOB["progress"] = 0
                _CURRENT_JOB["stage"] = "failed"
                _CURRENT_JOB["error"] = res.get("error", "Render failed")
                _CURRENT_JOB["log"] = f"Render failed: {res.get('error')}"

    except Exception as e:
        with _LOCK:
            _CURRENT_JOB["running"] = False
            _CURRENT_JOB["progress"] = 0
            _CURRENT_JOB["stage"] = "failed"
            _CURRENT_JOB["error"] = str(e)
            _CURRENT_JOB["log"] = f"Exception during render: {e}"
            _CURRENT_JOB["updated_at"] = time.time()


def start_render_job(
    engine: str = "neon_stickman",
    audio_path: str = None,
    titles: list[str] = None,
    scene_times: list[float] = None,
    composition: str = "Athar",
) -> dict[str, Any]:
    """Start an asynchronous video rendering job."""
    global _CURRENT_JOB
    with _LOCK:
        if _CURRENT_JOB["running"]:
            return {"ok": False, "error": "A video rendering job is already in progress."}

    # Find audio if not provided
    if not audio_path or not os.path.isfile(audio_path):
        audios = list_audio_files()
        if audios:
            audio_path = audios[0]["path"]
        else:
            return {"ok": False, "error": "No audio file available. Please upload an audio file first."}

    t = threading.Thread(
        target=_run_render_worker,
        args=(engine, audio_path, titles or [], scene_times or [], composition),
        daemon=True,
    )
    t.start()
    return {"ok": True, "message": f"Render job started with engine {engine}."}


def get_job_status() -> dict[str, Any]:
    """Get the current job status."""
    with _LOCK:
        st = dict(_CURRENT_JOB)
    # Check if output exists
    if st.get("output_path") and os.path.isfile(st["output_path"]):
        sz = round(os.path.getsize(st["output_path"]) / (1024 * 1024), 2)
        st["output_size_mb"] = sz
    return st
