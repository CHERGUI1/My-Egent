#!/usr/bin/env python3
"""
Headless Playwright & FFmpeg Motion Graphics Renderer
Directly pipes deterministic HTML canvas/DOM frames into FFmpeg with subframe motion blur blending.
"""

import os
import sys
import argparse
import subprocess

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
import numpy as np
from PIL import Image
from playwright.sync_api import sync_playwright

def render_html_to_mp4(
    html_path,
    output_mp4="output.mp4",
    fps=60,
    duration_sec=6.0,
    width=1920,
    height=1080,
    subframes=1,
    crf=18,
    preset="fast"
):
    abs_html_path = os.path.abspath(html_path)
    file_url = f"file:///{abs_html_path.replace(os.sep, '/')}"

    total_frames = int(round(duration_sec * fps))
    print(f"🎬 Starting Render: {abs_html_path}")
    print(f"📊 Specs: {width}x{height} @ {fps}fps | Duration: {duration_sec}s ({total_frames} frames)")
    if subframes > 1:
        print(f"✨ Motion Blur: {subframes}x subframe blending enabled")

    ffmpeg_cmd = [
        "ffmpeg",
        "-y",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-s", f"{width}x{height}",
        "-pix_fmt", "rgb24",
        "-r", str(fps),
        "-i", "-",
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-crf", str(crf),
        "-preset", preset,
        output_mp4
    ]

    pipe = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1.0)
        page.goto(file_url)
        page.wait_for_load_state("networkidle")

        # Hide any preview GUI controls before recording
        page.evaluate("""() => {
            const controls = document.getElementById('controls');
            if (controls) controls.style.display = 'none';
        }""")

        sub_dt = (1.0 / fps) / subframes

        for f_idx in range(total_frames):
            t_base = f_idx / float(fps)

            if subframes <= 1:
                # Direct single frame evaluate
                page.evaluate(f"window.seek ? window.seek({t_base}) : (window.seekFrame && window.seekFrame({f_idx}))")
                screenshot_bytes = page.locator("#viewport" if page.locator("#viewport").count() > 0 else "body").screenshot(type="png")
                img = Image.open(io.BytesIO(screenshot_bytes)).convert("RGB")
                if img.size != (width, height):
                    img = img.resize((width, height), Image.LANCZOS)
                raw_bytes = img.tobytes()
            else:
                # Multi-subframe accumulation for optical shutter blur
                accum = np.zeros((height, width, 3), dtype=np.float32)
                for s in range(subframes):
                    sub_t = t_base + s * sub_dt
                    sub_frame_idx = f_idx + s / float(subframes)
                    page.evaluate(f"window.seek ? window.seek({sub_t}) : (window.seekFrame && window.seekFrame({sub_frame_idx}))")
                    screenshot_bytes = page.locator("#viewport" if page.locator("#viewport").count() > 0 else "body").screenshot(type="png")
                    img = Image.open(io.BytesIO(screenshot_bytes)).convert("RGB")
                    if img.size != (width, height):
                        img = img.resize((width, height), Image.LANCZOS)
                    accum += np.asarray(img, dtype=np.float32)

                blended = np.clip(accum / subframes, 0, 255).astype(np.uint8)
                raw_bytes = blended.tobytes()

            pipe.stdin.write(raw_bytes)

            if (f_idx + 1) % 30 == 0 or (f_idx + 1) == total_frames:
                pct = ((f_idx + 1) / total_frames) * 100
                sys.stdout.write(f"\r⚡ Progress: {f_idx + 1}/{total_frames} frames ({pct:.1f}%)")
                sys.stdout.flush()

        browser.close()

    pipe.stdin.close()
    pipe.wait()
    print(f"\n✅ Video successfully encoded: {output_mp4} ({os.path.getsize(output_mp4):,} bytes)")
    return output_mp4

if __name__ == "__main__":
    import io
    parser = argparse.ArgumentParser(description="Render deterministic HTML animation to high-quality MP4.")
    parser.add_argument("html", help="Path to input HTML file")
    parser.add_argument("-o", "--output", default="output.mp4", help="Output MP4 path")
    parser.add_argument("--fps", type=int, default=60, help="Frame rate (default 60)")
    parser.add_argument("-d", "--duration", type=float, default=6.0, help="Duration in seconds (default 6.0)")
    parser.add_argument("--subframes", type=int, default=1, help="Subframe motion blur blending (1=off, 2=subtle, 4=clean)")
    parser.add_argument("-w", "--width", type=int, default=1920, help="Width in pixels")
    parser.add_argument("-H", "--height", type=int, default=1080, help="Height in pixels")
    args = parser.parse_args()

    render_html_to_mp4(
        args.html,
        output_mp4=args.output,
        fps=args.fps,
        duration_sec=args.duration,
        width=args.width,
        height=args.height,
        subframes=args.subframes
    )
