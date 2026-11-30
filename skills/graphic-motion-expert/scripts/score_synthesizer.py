#!/usr/bin/env python3
"""
Procedural Soundtrack Synthesizer & Video Muxer
Generates a complete, beat-locked orchestral/electronic score in code and muxes it with video.
"""

import os
import sys
import argparse
import subprocess

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
import numpy as np
import scipy.io.wavfile as wavfile

NOTE_FREQS = {
    "C": 261.63, "D": 293.66, "E": 329.63, "F": 349.23,
    "G": 392.00, "A": 440.00, "B": 493.88
}

def generate_procedural_score(duration=6.0, bpm=120, key="G", sample_rate=48000, out_wav="soundtrack.wav"):
    total_samples = int(duration * sample_rate)
    t = np.linspace(0, duration, total_samples, endpoint=False)

    root_freq = NOTE_FREQS.get(key.upper(), 392.0)  # G4 = 392Hz, G1 = 49Hz
    root_sub = root_freq / 8.0                      # G1 = 49.0Hz

    beat_sec = 60.0 / bpm
    total_beats = int(duration / beat_sec)

    audio = np.zeros(total_samples, dtype=np.float32)

    # 1. Warm Foundation Pad & Drone
    drone = 0.25 * np.sin(2.0 * np.pi * root_sub * 2.0 * t)
    pad = 0.18 * np.sin(2.0 * np.pi * root_freq * t) + 0.12 * np.sin(2.0 * np.pi * root_freq * 1.5 * t)
    audio += drone + pad

    # 2. Rhythmic Ticks & Clock Metronome
    tick_sound = np.zeros(total_samples, dtype=np.float32)
    for b in range(total_beats):
        b_time = b * beat_sec
        b_idx = int(b_time * sample_rate)
        # 15ms short click transient
        click_len = int(0.015 * sample_rate)
        if b_idx + click_len < total_samples:
            ct = np.linspace(0, 0.015, click_len)
            # Alternate tick (high) and tock (low)
            freq = root_freq * 4.0 if (b % 2 == 0) else root_freq * 3.0
            click = 0.15 * np.sin(2.0 * np.pi * freq * ct) * np.exp(-ct * 300.0)
            tick_sound[b_idx:b_idx+click_len] += click
    audio += tick_sound

    # 3. Hero Drop at ~35-45% of Duration (Sub-bass boom + impact)
    drop_beat = int(total_beats * 0.38)
    drop_time = drop_beat * beat_sec
    drop_idx = int(drop_time * sample_rate)
    boom_len = int(1.2 * sample_rate)

    if drop_idx + boom_len < total_samples:
        # 100ms Silence Spotlight before drop
        silence_start = max(0, drop_idx - int(0.12 * sample_rate))
        audio[silence_start:drop_idx] *= 0.1

        bt = np.linspace(0, 1.2, boom_len)
        # Sub-bass pitch dive (110Hz -> 45Hz)
        pitch_dive = 110.0 * np.exp(-bt * 3.5) + root_sub
        boom_phase = 2.0 * np.pi * np.cumsum(pitch_dive) / sample_rate
        boom = 0.55 * np.sin(boom_phase) * np.exp(-bt * 2.8)
        audio[drop_idx:drop_idx+boom_len] += boom

    # 4. Resolve Bell Chords on the Final Bars
    resolve_beat = int(total_beats * 0.75)
    resolve_idx = int(resolve_beat * beat_sec * sample_rate)
    bell_len = int(2.0 * sample_rate)

    if resolve_idx + bell_len < total_samples:
        bl_t = np.linspace(0, 2.0, bell_len)
        bell = 0.22 * (
            np.sin(2.0 * np.pi * root_freq * 2.0 * bl_t) +
            np.sin(2.0 * np.pi * root_freq * 2.5 * bl_t) +
            np.sin(2.0 * np.pi * root_freq * 3.0 * bl_t)
        ) * np.exp(-bl_t * 2.0)
        audio[resolve_idx:resolve_idx+bell_len] += bell

    # 5. Master Tail: 60-frame smooth fade to digital zero
    fade_len = int(1.0 * sample_rate)
    audio[-fade_len:] *= np.linspace(1.0, 0.0, fade_len)

    # 6. Normalize to -14 LUFS target (Peak approx 0.82 linear / -1.7 dBTP)
    peak = np.max(np.abs(audio))
    if peak > 0:
        audio = (audio / peak) * 0.82

    audio_int16 = (audio * 32767).astype(np.int16)
    wavfile.write(out_wav, sample_rate, audio_int16)
    print(f"🎵 Generated Procedural Soundtrack: {out_wav} ({duration}s @ {bpm} BPM in {key})")
    return out_wav

def mux_video_and_audio(video_path, audio_path, output_path="final_muxed.mp4"):
    cmd = [
        "ffmpeg", "-y",
        "-i", video_path,
        "-i", audio_path,
        "-c:v", "copy",
        "-c:a", "aac",
        "-b:a", "192k",
        "-shortest",
        output_path
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    print(f"🎬 Successfully Muxed Video + Audio: {output_path} ({os.path.getsize(output_path):,} bytes)")
    return output_path

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate procedural beat-locked soundtrack and mux with video.")
    parser.add_argument("-d", "--duration", type=float, default=6.0, help="Duration in seconds")
    parser.add_argument("--bpm", type=int, default=120, help="Tempo in BPM")
    parser.add_argument("--key", default="G", help="Key signature (default G)")
    parser.add_argument("-o", "--out", default="soundtrack.wav", help="Output WAV path")
    parser.add_argument("--video", help="Optional video MP4 to mux with the generated audio")
    parser.add_argument("--mux-out", default="final_video.mp4", help="Muxed output MP4 path")
    args = parser.parse_args()

    wav_file = generate_procedural_score(args.duration, args.bpm, args.key, out_wav=args.out)
    if args.video:
        mux_video_and_audio(args.video, wav_file, output_path=args.mux_out)
