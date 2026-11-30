#!/usr/bin/env python3
"""
Parametric Curve Audio Sonification Engine
Maps mathematical geometric properties (polar radius, curvature, velocity) to synthesized audio frequencies.
"""

import argparse
import numpy as np
import scipy.io.wavfile as wavfile

def sonify_polar(equation_type, duration=10.0, sample_rate=48000, f_base=220.0, k=110.0, output="sonified.wav"):
    t = np.linspace(0, duration, int(sample_rate * duration))
    theta = np.linspace(0, 2 * np.pi, len(t))
    
    if equation_type == "rose_7":
        theta = np.linspace(0, np.pi, len(t))
        r = np.abs(4.0 * np.sin(7.0 * theta))
    elif equation_type == "limacon":
        r = np.abs(2.5 + 1.5 * np.sin(theta))
    elif equation_type == "cardioid":
        r = np.abs(2.0 * (1.0 - np.cos(theta)))
    elif equation_type == "archimedean":
        theta = np.linspace(0, 6 * np.pi, len(t))
        r = 0.5 * theta
    else:
        # Default sine wave oscillation
        r = np.abs(1.0 + np.sin(theta))
        
    freqs = f_base + k * r
    phase = 2.0 * np.pi * np.cumsum(freqs) / sample_rate
    
    # Dual-harmonic oscillator
    signal = 0.85 * np.sin(phase) + 0.15 * np.sin(2.0 * phase)
    
    # 50ms smooth envelope attack & release
    ramp_samples = int(0.05 * sample_rate)
    env = np.ones_like(signal)
    env[:ramp_samples] = np.linspace(0, 1, ramp_samples)
    env[-ramp_samples:] = np.linspace(1, 0, ramp_samples)
    signal *= env
    
    # Peak normalization to -1.5 dBTP (~0.84 linear)
    signal = signal / np.max(np.abs(signal)) * 0.84
    signal_int16 = (signal * 32767).astype(np.int16)
    
    wavfile.write(output, sample_rate, signal_int16)
    print(f"Synthesized {duration:.1f}s sonification for '{equation_type}' -> {output}")
    return output

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sonify polar mathematical functions into WAV audio.")
    parser.add_argument("--type", choices=["rose_7", "limacon", "cardioid", "archimedean"], default="rose_7", help="Curve equation")
    parser.add_argument("--duration", type=float, default=10.0, help="Duration in seconds")
    parser.add_argument("--fbase", type=float, default=220.0, help="Base carrier frequency in Hz")
    parser.add_argument("--k", type=float, default=110.0, help="Frequency scaling factor")
    parser.add_argument("--out", default="sonified_curve.wav", help="Output WAV path")
    args = parser.parse_args()
    
    sonify_polar(args.type, args.duration, f_base=args.fbase, k=args.k, output=args.out)
