"""
Jarvis Video Studio — unified interface for both video engines.

Engines:
  1. neon_stickman  — Python/OpenCV dark neon grid + Arabic stickman animation
  2. athar_remotion — React/Remotion gold documentary karaoke style

Usage from tools.py:
    from video_engine.studio import render_neon_stickman, render_athar
"""

import subprocess
import sys
import os
import shutil
from pathlib import Path

# Base paths
_BASE = Path(__file__).parent.parent  # jarvis root
_VENV_PY = _BASE / ".venv" / "Scripts" / "python.exe"
_NEON_DIR = Path(__file__).parent / "engines" / "neon_stickman"
_ATHAR_DIR = Path(__file__).parent / "engines" / "athar_remotion"


def _resolve_python() -> str:
    """Return path to venv Python, falling back to sys.executable."""
    if _VENV_PY.exists():
        return str(_VENV_PY)
    return sys.executable


def render_neon_stickman(
    audio_path: str,
    output_dir: str = None,
    titles: list = None,
    scene_times: list = None,
    on_progress: callable = None,
) -> dict:
    """
    Render a full Neon Stickman video.

    Args:
        audio_path: Absolute path to the audio file (.mp3/.wav/.m4a).
        output_dir: Where to save the final MP4 (default: neon_stickman/out/).
        titles: Optional list of Arabic scene titles (overrides defaults in render.py).
        scene_times: Optional list of scene start times in seconds.

    Returns:
        dict with keys: ok (bool), output (str path), error (str if failed).
    """
    audio_path = str(Path(audio_path).resolve())
    if not os.path.isfile(audio_path):
        return {"ok": False, "error": f"Audio file not found: {audio_path}"}

    render_script = _NEON_DIR / "render.py"
    if not render_script.exists():
        return {"ok": False, "error": f"render.py not found at {render_script}"}

    py = _resolve_python()
    out_dir = output_dir or str(_NEON_DIR / "out")
    os.makedirs(out_dir, exist_ok=True)
    final_dest = Path(out_dir) / "neon_stickman_final.mp4"

    cmd = [py, "-u", str(render_script), "video", audio_path, "--output", str(final_dest)]

    cfg_file = None
    if titles or scene_times:
        import tempfile, json
        cfg_data = {}
        if titles: cfg_data["titles"] = titles
        if scene_times: cfg_data["times"] = scene_times
        tf = tempfile.NamedTemporaryFile("w", delete=False, suffix=".json", encoding="utf-8")
        json.dump(cfg_data, tf, ensure_ascii=False)
        tf.close()
        cfg_file = tf.name
        cmd.extend(["--config", cfg_file])

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=str(_NEON_DIR),
            bufsize=1,
            universal_newlines=True,
        )
        logs = []
        for line in proc.stdout:
            logs.append(line)
            if on_progress:
                on_progress(line.strip())
        proc.wait(timeout=600)

        if proc.returncode != 0:
            return {"ok": False, "error": "".join(logs[-15:])}

        if final_dest.exists() and final_dest.stat().st_size > 1000:
            return {"ok": True, "output": str(final_dest), "log": "".join(logs[-20:])}

        default_out = _NEON_DIR / "out" / "neon_stickman_final.mp4"
        if default_out.exists():
            return {"ok": True, "output": str(default_out), "log": "".join(logs[-20:])}

        return {"ok": False, "error": "Render finished but output file not found."}

    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Render timed out after 10 minutes"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if cfg_file and os.path.isfile(cfg_file):
            try: os.unlink(cfg_file)
            except Exception: pass


def render_neon_still(
    times: list = None,
    audio_path: str = None,
    titles: list = None,
) -> dict:
    """
    Render still preview frames from the Neon Stickman engine.

    Args:
        times: List of timestamps in seconds (default: [1, 5, 16, 26, 32]).
        audio_path: Optional audio path for duration context.
        titles: Optional list of Arabic titles for each scene.

    Returns:
        dict with ok, outputs (list of paths), error.
    """
    times = times or [1.0, 5.0, 16.0, 26.0, 32.0]
    render_script = _NEON_DIR / "render.py"
    py = _resolve_python()

    cmd = [py, "-u", str(render_script), "still"]
    if audio_path and os.path.isfile(audio_path):
        cmd.append(audio_path)

    cfg_file = None
    if titles:
        import tempfile, json
        tf = tempfile.NamedTemporaryFile("w", delete=False, suffix=".json", encoding="utf-8")
        json.dump({"titles": titles, "times": times}, tf, ensure_ascii=False)
        tf.close()
        cfg_file = tf.name
        cmd.extend(["--config", cfg_file])

    cmd += [str(t) for t in times]

    stills_dir = _NEON_DIR / "out" / "stills"
    os.makedirs(str(stills_dir), exist_ok=True)

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=str(_NEON_DIR))
        if result.returncode != 0:
            return {"ok": False, "error": result.stderr or result.stdout}

        outputs = [str(stills_dir / f"f_{t:05.2f}.png") for t in times]
        existing = [p for p in outputs if os.path.isfile(p)]
        return {"ok": True, "outputs": existing, "log": result.stdout}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if cfg_file and os.path.isfile(cfg_file):
            try: os.unlink(cfg_file)
            except Exception: pass


def render_athar(
    audio_path: str = None,
    composition: str = "Athar",
    output_path: str = None,
) -> dict:
    """
    Render an Athar Remotion video.

    Args:
        audio_path: Path to audio. If provided, copies to athar_remotion/public/athar.mp3.
        composition: Remotion composition ID (check src/Root.tsx for the id= prop).
        output_path: Final MP4 path (default: athar_remotion/out/athar_final.mp4).

    Returns:
        dict with ok, output, error.
    """
    if not _ATHAR_DIR.exists():
        return {"ok": False, "error": f"Athar Remotion engine not found at {_ATHAR_DIR}"}

    # If a custom audio is supplied, copy it to the public folder
    if audio_path and os.path.isfile(audio_path):
        dest_audio = _ATHAR_DIR / "public" / "athar.mp3"
        shutil.copy2(audio_path, str(dest_audio))

    out_dir = _ATHAR_DIR / "out"
    os.makedirs(str(out_dir), exist_ok=True)
    output_path = output_path or str(out_dir / "athar_final.mp4")

    # Find npx
    npx = shutil.which("npx") or "npx"

    cmd = [npx, "remotion", "render", "src/index.ts", composition, output_path]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=600,
            cwd=str(_ATHAR_DIR),
        )
        if result.returncode != 0:
            return {"ok": False, "error": result.stderr or result.stdout}
        return {"ok": True, "output": output_path, "log": result.stdout[-2000:]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Athar render timed out after 10 minutes"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


if __name__ == "__main__":
    # Quick test: render still frames only
    res = render_neon_still([1.0, 5.0])
    print("Still result:", res)
