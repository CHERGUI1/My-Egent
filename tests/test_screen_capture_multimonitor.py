from PIL import Image

from modules.desktop import screen_capture as sc
import tools_vision


class _FakeShot:
    def __init__(self, width: int, height: int):
        self.size = (width, height)
        self.rgb = b"\x20\x40\x60" * (width * height)


class _FakeMSS:
    def __init__(self, monitors, grabbed_regions):
        self.monitors = monitors
        self._grabbed = grabbed_regions

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def grab(self, region):
        self._grabbed.append(dict(region))
        return _FakeShot(int(region["width"]), int(region["height"]))


def test_capture_screen_selects_explicit_and_active_monitor_without_merging(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    fake_monitors = [
        {"left": 0, "top": 0, "width": 3840, "height": 1080},
        {"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
        {"left": 1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False},
    ]
    grabbed = []
    monkeypatch.setattr(sc, "_mss_context", lambda: _FakeMSS(fake_monitors, grabbed))

    # Explicit monitor 2 captures ONLY Monitor 2 (1920x1080 at left=1920), never 3840x1080
    cap2 = sc.capture_screen(monitor="2")
    assert cap2.monitor_index == 2
    assert cap2.image.size == (1920, 1080)
    assert grabbed[-1] == {"left": 1920, "top": 0, "width": 1920, "height": 1080}

    # Active monitor follows foreground window center on Monitor 2
    monkeypatch.setattr(sc, "_foreground_window_rect", lambda: (2000, 100, 3500, 900))
    cap_active = sc.capture_screen(monitor="active_monitor")
    assert cap_active.monitor_index == 2
    assert grabbed[-1]["left"] == 1920

    # Active monitor follows foreground window center on Monitor 1
    monkeypatch.setattr(sc, "_foreground_window_rect", lambda: (100, 50, 1200, 800))
    cap_active_1 = sc.capture_screen(monitor="active_monitor")
    assert cap_active_1.monitor_index == 1
    assert grabbed[-1]["left"] == 0

    # "all" explicitly captures the full combined virtual desktop
    cap_all = sc.capture_screen(monitor="all")
    assert cap_all.monitor_index == 0
    assert cap_all.image.size == (3840, 1080)


def test_capture_screen_active_window_clamps_negative_windows_shadow_borders(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_WORK_DIR", str(tmp_path))
    fake_monitors = [
        {"left": 0, "top": 0, "width": 1920, "height": 1080},
        {"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
    ]
    grabbed = []
    monkeypatch.setattr(sc, "_mss_context", lambda: _FakeMSS(fake_monitors, grabbed))
    # Maximized Win11 window reports (-8, -8, 1928, 1088)
    monkeypatch.setattr(sc, "_foreground_window_rect", lambda: (-8, -8, 1928, 1088))

    cap = sc.capture_screen(monitor="active_window")
    assert grabbed[-1] == {"left": 0, "top": 0, "width": 1920, "height": 1080}
    assert cap.image.size == (1920, 1080)


def test_analyze_screen_keeps_valid_ocr_on_minor_punctuation_difference(monkeypatch, tmp_path):
    monkeypatch.setattr(tools_vision, "SCREENSHOTS_DIR", tmp_path / "shots")
    monkeypatch.setattr(tools_vision, "_SCREENSHOT_HISTORY_FILE", tmp_path / "shots" / "history.sqlite3")
    monkeypatch.setattr(tools_vision, "get_config_api_keys", lambda: ["AIza_test_key"])
    monkeypatch.setattr(tools_vision, "get_openrouter_api_keys", lambda: [])
    img = Image.new("RGB", (640, 360), color=(30, 30, 30))
    monkeypatch.setattr(tools_vision, "capture_screen", lambda **_kw: sc.ScreenCapture(img, "MSS · Monitor 2", 2, "Monitor 2"))

    outputs = iter([
        "CNIE Pre-demand Form: Full Name, City, Residence Country.",
        "CNIE Pre-demand Form: Full Name, City, Residence Country",  # Minor trailing dot diff
    ])

    class _FakeClient:
        class models:
            @staticmethod
            def generate_content(**_kwargs):
                class _R:
                    text = next(outputs)
                return _R()

    monkeypatch.setattr(tools_vision.genai, "Client", lambda **_kw: _FakeClient())
    res = tools_vision.analyze_screen("اقرأ النص في الشاشة", monitor="2")
    assert res["ok"] is True
    assert res["verified"] is True
    assert "CNIE Pre-demand Form" in res["analysis"]
