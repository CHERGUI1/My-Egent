"""Tests for yt-dlp universal downloader, dedicated download HUD card, quality rules, and security boundaries."""

from __future__ import annotations

from pathlib import Path

from modules.desktop import hud_cards
from modules.desktop import ytdlp_downloader as yd
from modules.desktop.hls_downloader import parse_quality_preference


def test_ytdlp_url_detection_and_security_blocks():
    assert yd.is_ytdlp_candidate_url("https://www.instagram.com/reel/ABC123/") is True
    assert yd.is_ytdlp_candidate_url("https://youtu.be/dQw4w9WgXcQ") is True
    assert yd.is_ytdlp_candidate_url("https://www.tiktok.com/@user/video/123456") is True
    assert yd.is_ytdlp_candidate_url("https://x.com/user/status/99999") is True
    assert yd.is_ytdlp_candidate_url("https://soundcloud.com/artist/track") is True

    # Must block internal/private/non-http URLs and ignore arbitrary streaming sites
    assert yd.is_ytdlp_candidate_url("http://127.0.0.1:8765/panel") is False
    assert yd.is_ytdlp_candidate_url("http://localhost:8770/ws") is False
    assert yd.is_ytdlp_candidate_url("http://192.168.1.1/admin") is False
    assert yd.is_ytdlp_candidate_url("file:///C:/Windows/win.ini") is False
    assert yd.is_ytdlp_candidate_url("https://topcineema.info/watch/123") is False


def test_quality_format_selector_rules():
    assert "height<=1080" in yd.build_ytdlp_format_selector(parse_quality_preference(""))
    assert "height<=720" in yd.build_ytdlp_format_selector(parse_quality_preference("720p"))
    assert "height<=" not in yd.build_ytdlp_format_selector(parse_quality_preference("4k"))
    assert yd.build_ytdlp_format_selector(parse_quality_preference("صوت فقط")) == "bestaudio/best"


def test_ytdlp_download_hud_card_security_cancel_and_dedup(tmp_path):
    work_dir = tmp_path / "work"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    captured_opts: list[dict] = []

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts
            captured_opts.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            out_file = dl_dir / "Cool_Reel.mp4"
            out_file.write_bytes(b"0" * (2 * 1024 * 1024))
            for hook in self.opts.get("progress_hooks", []):
                hook({
                    "status": "downloading",
                    "filename": str(out_file),
                    "downloaded_bytes": 1024 * 1024,
                    "total_bytes": 2 * 1024 * 1024,
                    "speed": 2 * 1024 * 1024,
                })
                hook({"status": "finished", "filename": str(out_file)})
            return {
                "title": "Cool Reel",
                "height": 720,
                "requested_downloads": [{"filepath": str(out_file)}],
            }

    res = yd.start_ytdlp_download(
        "https://www.instagram.com/reel/XYZ987/",
        folder=str(dl_dir),
        quality="720p",
        work_dir=work_dir,
        blocking=True,
        ydl_cls=_FakeYDL,
    )
    assert res["ok"] is True
    assert res["downloader"] == "yt_dlp"
    assert res["quality"] == "720p"
    assert Path(res["destination_path"]).is_file()

    # Security: NEVER pass cookiesfrombrowser (Edge/Chrome cookies remain 100% untouched)
    assert "cookiesfrombrowser" not in captured_opts[-1]
    assert "height<=720" in captured_opts[-1]["format"]

    # Dedicated download HUD card is stored and voice-readable
    cards = hud_cards.list_cards(work_dir=work_dir)
    assert len(cards) == 1
    assert cards[0]["type"] == "download"
    assert cards[0]["download_meta"]["status"] == "completed"
    assert cards[0]["download_meta"]["progress"] == 100.0
    summary = hud_cards.summarize_active_cards(work_dir=work_dir)
    assert "اكتمل التحميل 100%" in summary["message"]

    # Duplicate download guard prevents launching a second active download for same card
    hud_cards.push_card(
        "Active_Clip.mp4",
        card_type="download",
        card_id="dl_yt_dupcheck",
        download_meta={"status": "downloading", "progress": 35.0, "destination_path": str(dl_dir / "Active_Clip.mp4")},
        work_dir=work_dir,
    )
    found = hud_cards.find_active_download_card(card_id="dl_yt_dupcheck", work_dir=work_dir)
    assert found is not None and found["download_meta"]["progress"] == 35.0

    # Cancel button sets cross-process flag and updates card status
    cancel_res = hud_cards.request_download_cancel("dl_yt_dupcheck", work_dir=work_dir)
    assert cancel_res["ok"] is True
    assert hud_cards.is_download_cancelled("dl_yt_dupcheck", work_dir=work_dir) is True
    assert hud_cards.find_active_download_card(card_id="dl_yt_dupcheck", work_dir=work_dir) is None


def test_real_yt_dlp_package_importable():
    import yt_dlp
    assert hasattr(yt_dlp, "YoutubeDL")


def test_anti_rickroll_and_use_current_tab_and_dismiss_cancel(monkeypatch, tmp_path):
    from modules.desktop import browser_profiles as bp
    from modules.desktop import chrome_bridge as cb

    captured: list[str] = []
    # Stub chrome_bridge.chrome_action directly so _fetch_live_chrome_tab_url's real import path is tested!
    monkeypatch.setattr(
        cb,
        "chrome_action",
        lambda action, *a, **kw: {"ok": True, "url": "https://www.youtube.com/watch?v=REAL_LOFI_ID", "title": "Lofi Girl - beats to study to"} if action == "ensure" else {"ok": False},
    )
    monkeypatch.setattr(
        yd,
        "start_ytdlp_download",
        lambda url, **kw: captured.append(url) or {"ok": True, "downloader": "yt_dlp", "url": url},
    )

    # 1. Hallucinated Rickroll placeholder gets replaced with real active Chrome tab URL
    r1 = bp.download_with_idm("https://www.youtube.com/watch?v=dQw4w9WgXcQ", engine="yt_dlp")
    assert r1["ok"] is True
    assert captured[-1] == "https://www.youtube.com/watch?v=REAL_LOFI_ID"

    # 2. use_current_tab=True reads real active Chrome tab URL automatically
    r2 = bp.download_with_idm(use_current_tab=True)
    assert r2["ok"] is True
    assert captured[-1] == "https://www.youtube.com/watch?v=REAL_LOFI_ID"

    # 3. Dismissing an active download card also triggers its cancel flag
    work_dir = tmp_path / "work"
    hud_cards.push_card(
        "Test.mp4",
        card_type="download",
        card_id="dl_yt_closeme",
        download_meta={"status": "downloading", "progress": 20.0},
        work_dir=work_dir,
    )
    dres = hud_cards.dismiss_card("dl_yt_closeme", work_dir=work_dir)
    assert dres["ok"] is True
    assert hud_cards.is_download_cancelled("dl_yt_closeme", work_dir=work_dir) is True


def test_ytdlp_rejects_ongoing_live_streams(tmp_path):
    class _FakeLiveYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            mf = self.opts.get("match_filter")
            assert callable(mf)
            reason = mf({"is_live": True, "title": "Lofi Girl 24/7 Live"})
            assert reason and "live_stream_rejected" in reason
            return None

    res = yd.start_ytdlp_download(
        "https://www.youtube.com/watch?v=jfKfPfyJRdk",
        folder=str(tmp_path),
        work_dir=tmp_path / "work",
        blocking=True,
        ydl_cls=_FakeLiveYDL,
    )
    assert res["ok"] is False
    assert "بث مباشر" in res["error"]
