"""Publish the model currently handling a foreground JARVIS task."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORK_DIR = Path(os.environ.get("JARVIS_WORK_DIR") or ROOT / "work").expanduser().resolve()
STATE_FILE = WORK_DIR / "active-model.json"


def set_active_model(provider: str, model: str, task: str = "", state: str = "working") -> None:
    """Atomically publish provider/model metadata; never store prompts or secrets."""
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {"provider": provider, "model": model, "task": task[:80], "state": state, "updated_at": time.time()}
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def get_active_model() -> dict[str, str]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if time.time() - float(data.get("updated_at", 0)) > 300:
            return {}
        return {key: str(data.get(key, "")) for key in ("provider", "model", "task", "state")}
    except (OSError, ValueError, TypeError):
        return {}
