from __future__ import annotations

from pathlib import Path

import pytest

from modules.core import gaming_mode


def test_gaming_mode_toggles_and_syncs_process_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    monkeypatch.setattr(gaming_mode, "_APPLIED_LOW_PRIORITY", None)

    recorded_nices: list[int] = []

    class FakeProc:
        def nice(self, val: int) -> None:
            recorded_nices.append(val)

    import psutil
    monkeypatch.setattr(psutil, "Process", lambda: FakeProc())

    res_on = gaming_mode.set_enabled(True, source="test")
    assert res_on["ok"] is True and res_on["gaming_mode"] is True
    assert len(recorded_nices) == 1

    # Idempotent: calling sync again while already ON does not re-call nice()
    gaming_mode.sync_process_priority(True)
    assert len(recorded_nices) == 1

    res_off = gaming_mode.set_enabled(False, source="test")
    assert res_off["ok"] is True and res_off["gaming_mode"] is False
    assert len(recorded_nices) == 2
    assert recorded_nices[0] != recorded_nices[1]


def test_overview_route_does_not_call_process_iter_get_system_status() -> None:
    routes_src = (Path(__file__).resolve().parents[1] / "dashboard" / "routes.py").read_text(encoding="utf-8")
    overview_start = routes_src.index('if clean_path == "/api/overview"')
    overview_end = routes_src.index('if clean_path == "/api/api-usage"', overview_start)
    overview_block = routes_src[overview_start:overview_end]
    assert "get_system_status()" not in overview_block
    assert "psutil.cpu_percent(interval=None)" in overview_block


def test_panel_gaming_mode_pauses_gpu_orb_blur_and_polling() -> None:
    html = (Path(__file__).resolve().parents[1] / "desktop_pc_next.html").read_text(encoding="utf-8")
    assert "body.gaming-low-gpu" in html
    assert "function syncOrbLoop()" in html
    assert "function reschedulePolls()" in html
    assert "!gamingModeActive&&!document.hidden" in html
