#!/usr/bin/env python3
"""
Motion Physics & Beat Grid Calculator
Calculates exact frame counts, easing velocity ramps, duration scaling, and critical damping ratios.
"""

import math
import argparse

def duration_for(px, camera=False, fps=60):
    s = 0.35 + 0.00135 * px
    if camera:
        s = min(2.4, max(0.6, s))
    frames = round(s * fps)
    return s, frames

def spring_damping_ratio(damping, stiffness, mass):
    zeta = damping / (2.0 * math.sqrt(stiffness * mass))
    if zeta >= 1.0:
        character = "Critically damped / Overdamped (Zero bounce - Bespoke)"
    elif zeta >= 0.8:
        character = "Near critical damping (Subtle snap < 1% overshoot)"
    elif zeta >= 0.5:
        character = "Underdamped (6-15% overshoot - Physical landing only)"
    else:
        character = "Bouncy cartoon (Violates hard anti-AI bans!)"
    return zeta, character

def beat_grid(bpm=120, fps=60):
    beat_frames = (60.0 / bpm) * fps
    is_integer = beat_frames.is_integer()
    bar_frames = beat_frames * 4.0
    eighth_frames = beat_frames / 2.0
    sixteenth_frames = beat_frames / 4.0
    return {
        "bpm": bpm,
        "fps": fps,
        "beat_frames": beat_frames,
        "is_integer": is_integer,
        "bar_frames": bar_frames,
        "eighth_frames": eighth_frames,
        "sixteenth_frames": sixteenth_frames
    }

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Motion Physics & Beat Grid Calculator")
    subparsers = parser.add_subparsers(dest="cmd")
    
    # Duration
    dur_p = subparsers.add_parser("dur", help="Calculate move duration from distance")
    dur_p.add_argument("px", type=float, help="Travel distance in pixels")
    dur_p.add_argument("--camera", action="store_true", help="Clamps to camera range (0.6s - 2.4s)")
    dur_p.add_argument("--fps", type=int, default=60, help="Framerate (default 60)")
    
    # Spring
    spr_p = subparsers.add_parser("spring", help="Calculate damping ratio zeta")
    spr_p.add_argument("--damping", type=float, required=True)
    spr_p.add_argument("--stiffness", type=float, required=True)
    spr_p.add_argument("--mass", type=float, default=1.0)
    
    # Grid
    grid_p = subparsers.add_parser("grid", help="Calculate beat grid frames")
    grid_p.add_argument("--bpm", type=float, default=120)
    grid_p.add_argument("--fps", type=int, default=60)
    
    args = parser.parse_args()
    
    if args.cmd == "dur":
        s, f = duration_for(args.px, args.camera, args.fps)
        print(f"Distance: {args.px:.1f}px -> {s:.3f}s ({f} frames @ {args.fps}fps)")
    elif args.cmd == "spring":
        zeta, char = spring_damping_ratio(args.damping, args.stiffness, args.mass)
        print(f"Damping ratio zeta = {zeta:.3f} -> {char}")
    elif args.cmd == "grid":
        g = beat_grid(args.bpm, args.fps)
        print(f"Grid for {g['bpm']} BPM @ {g['fps']} FPS:")
        print(f"  Beat: {g['beat_frames']:.1f} frames (Integer: {g['is_integer']})")
        print(f"  Bar:  {g['bar_frames']:.1f} frames ({g['bar_frames']/g['fps']:.2f}s)")
        print(f"  8th:  {g['eighth_frames']:.2f} frames")
        print(f"  16th: {g['sixteenth_frames']:.2f} frames")
    else:
        parser.print_help()
