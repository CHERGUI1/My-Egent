"""End-to-end tests for native concurrent HLS downloader (retries, variant selection, local FFmpeg remux, DRM/403 guards)."""

from __future__ import annotations

import http.server
import shutil
import socketserver
import subprocess
import threading
from pathlib import Path

import pytest

from modules.desktop import hls_downloader as hd


def _generate_real_ts_segments(out_dir: Path) -> list[bytes]:
    """Use local ffmpeg to generate 3 real tiny MPEG-TS segments with H.264 video + AAC audio."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed on PATH")
    m3u8_path = out_dir / "src.m3u8"
    res = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=160x90:d=3",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=3",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "25",
            "-keyint_min",
            "25",
            "-sc_threshold",
            "0",
            "-c:a",
            "aac",
            "-f",
            "hls",
            "-hls_time",
            "1",
            "-hls_list_size",
            "0",
            str(m3u8_path),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res.returncode == 0, res.stderr
    segs = sorted(out_dir.glob("src*.ts"))
    assert len(segs) >= 2
    return [p.read_bytes() for p in segs]


def test_concurrent_hls_download_recovers_from_segment_reset_and_remuxes_mp4(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    seg_blobs = _generate_real_ts_segments(src_dir)
    attempts: dict[str, int] = {}

    class _FlakyHLSHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            ref = self.headers.get("Referer", "")
            # Reject requests missing Referer (simulates real streaming CDN)
            if not ref.startswith("https://embed.example.test/"):
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if self.path == "/master.m3u8":
                body = (
                    "#EXTM3U\n"
                    "#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=640x360\n"
                    "/low/index.m3u8\n"
                    "#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1920x1080\n"
                    "/high/index.m3u8\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/high/index.m3u8":
                lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2"]
                for i in range(len(seg_blobs)):
                    lines.append("#EXTINF:1.000,")
                    # Disguised .jpg extension!
                    lines.append(f"/high/seg_{i}.jpg")
                lines.append("#EXT-X-ENDLIST")
                body = ("\n".join(lines) + "\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path.startswith("/high/seg_") and self.path.endswith(".jpg"):
                idx = int(self.path.split("_")[-1].split(".")[0])
                attempts[self.path] = attempts.get(self.path, 0) + 1
                # Simulate a truncated/reset response on segment 1's first real download attempt (after preflight)
                if idx == 1 and attempts[self.path] == 2:
                    self.send_response(502)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                blob = seg_blobs[idx]
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
                return

            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _FlakyHLSHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        dl_dir = tmp_path / "downloads"
        work_dir = tmp_path / "work"
        res = hd.start_hls_download(
            f"http://127.0.0.1:{port}/master.m3u8",
            referer="https://embed.example.test/",
            origin="https://embed.example.test",
            filename="Dark Matter S02E08",
            folder=str(dl_dir),
            work_dir=work_dir,
            blocking=True,
            max_workers=3,
        )
    finally:
        srv.shutdown()

    assert res["ok"] is True, res
    assert res["downloader"] == "jarvis_hls"
    out_mp4 = Path(res["destination_path"])
    assert out_mp4.is_file() and out_mp4.stat().st_size > 2000
    assert attempts.get("/high/seg_1.jpg", 0) >= 3  # preflight + failed 502 + successful retry!


def test_hls_parser_rejects_drm_and_selects_highest_variant():
    drm_pl = hd._parse_media_playlist(
        "https://cdn.example/index.m3u8",
        '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://key"\n#EXTINF:4.0,\nseg0.ts\n',
    )
    assert drm_pl.drm_error

    best_v, best_a, lbl = hd._select_best_variant(
        "https://cdn.example/hls/master.m3u8",
        (
            "#EXTM3U\n"
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="ar",DEFAULT=YES,URI="audio/index.m3u8"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,AUDIO="aud"\n'
            "360p/index.m3u8\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,AUDIO="aud"\n'
            "720p/index.m3u8\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080,AUDIO="aud"\n'
            "1080p/index.m3u8\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=12000000,RESOLUTION=3840x2160,AUDIO="aud"\n'
            "2160p/index.m3u8\n"
        ),
        max_height=1080,
    )
    # Default <=1080p cap picks 1080p even when 4K/2160p exists
    assert best_v == "https://cdn.example/hls/1080p/index.m3u8"
    assert best_a == "https://cdn.example/hls/audio/index.m3u8"
    assert lbl == "1080p"

    # Explicit 720p picks 720p even when 1080p exists
    v720, _, lbl720 = hd._select_best_variant(
        "https://cdn.example/hls/master.m3u8",
        (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720\n720p/index.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080\n1080p/index.m3u8\n"
        ),
        max_height=hd.parse_quality_preference("720p").max_height,
    )
    assert v720 == "https://cdn.example/hls/720p/index.m3u8"
    assert lbl720 == "720p"

    # Explicit 4K / best picks 2160p
    v4k, _, lbl4k = hd._select_best_variant(
        "https://cdn.example/hls/master.m3u8",
        (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080\n1080p/index.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=12000000,RESOLUTION=3840x2160\n2160p/index.m3u8\n"
        ),
        max_height=hd.parse_quality_preference("4k").max_height,
    )
    assert v4k == "https://cdn.example/hls/2160p/index.m3u8"
    assert lbl4k == "2160p"

    # When only 720p/480p exist, default <=1080p picks 720p
    v_sub, _, lbl_sub = hd._select_best_variant(
        "https://cdn.example/hls/master.m3u8",
        (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=854x480\n480p/index.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720\n720p/index.m3u8\n"
        ),
        max_height=hd.parse_quality_preference("").max_height,
    )
    assert v_sub == "https://cdn.example/hls/720p/index.m3u8"
    assert lbl_sub == "720p"
