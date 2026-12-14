from types import SimpleNamespace

import tools
import tools_system


def test_get_system_specs_includes_gpu_and_disks(monkeypatch):
    monkeypatch.setattr(tools_system, "_SPECS_HW_CACHE", {})
    monkeypatch.setattr(tools_system, "_SPECS_HW_CACHED_AT", 0.0)
    monkeypatch.setattr(tools_system, "_detect_cpu_name", lambda: "Intel(R) Core(TM) i7-9750H CPU @ 2.60GHz")
    monkeypatch.setattr(
        tools_system.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="NVIDIA GeForce GTX 1650, 4096\n", stderr=""),
    )
    specs = tools_system.get_system_specs()
    assert specs["ok"] is True
    assert "i7-9750H" in specs["cpu"]
    assert specs["gpus"] == [{"name": "NVIDIA GeForce GTX 1650", "vram_gib": 4.0}]
    assert isinstance(specs["disks"], list) and len(specs["disks"]) >= 1
    assert "free_gib" in specs["disks"][0]


def test_voice_tools_include_specs_and_exclude_raw_code_sandbox():
    assert "get_system_specs" in tools._VOICE_TOOL_NAMES
    assert "get_system_status" in tools._VOICE_TOOL_NAMES
    assert "execute_autonomous_task" not in tools._VOICE_TOOL_NAMES
