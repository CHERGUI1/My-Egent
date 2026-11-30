#!/usr/bin/env python3
"""
Motion Graphics & Animation Code Linter
Enforces the Hard Anti-AI Slop Bans, typography rules, color boundaries, and physics constraints.
"""

import os
import re
import sys
import argparse

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

BANNED_PATTERNS = [
    # Copy & Words
    (r"(?i)\bintroducing\b", "HB2: 'Introducing...' is banned. Open inside the problem with statement copy."),
    (r"(?i)\blorem\s+ipsum\b", "HB3: Lorem ipsum filler text detected. Every word on screen must be real."),
    (r"(?i)\bnew\s+feature\b", "HB1: Eyebrow kicker label ('NEW FEATURE') detected. Use type scale for hierarchy."),
    (r"(?i)\bsupercharge\b", "B2: Buzzword 'supercharge' detected. Describe the specific mechanism instead."),
    (r"(?i)\bseamless(?:ly)?\b", "B2: Buzzword 'seamless' detected. State the concrete human outcome."),

    # Determinism
    (r"\bMath\.random\s*\(", "HB: Math.random() makes renders non-reproducible. Use deterministic seeded PRNG."),

    # Surfaces & Shaders
    (r"backdrop-filter\s*:\s*blur", "HB8: Frosted glassmorphism (backdrop-filter: blur) detected. Use opaque surfaces with soft ambient drop-shadow."),
    (r"(?i)box-shadow\s*:[^;]*\b(?:0\s+0|0px\s+0px)\b[^;]*(?:rgba|#)[^;]*", "HB6: Outer neon glow detected. Use calibrated directional shadows (0 28px 90px rgba(0,0,0,0.16))."),

    # Typography
    (r"(?i)font-style\s*:\s*italic", "HB4: Italic/oblique type is banned. Emphasis must come from size or weight."),
    (r"(?i)font-family\s*:[^;]*\b(?<!sans-)serif\b", "HB4: Serif typeface detected. Use a clean modern sans-serif."),

    # Colors
    (r"(?i)background(?:-color)?\s*:\s*#000000\b", "D8: Pure crushed #000000 detected. Use deep tinted ink (OKLCH L=0.15-0.18 tinted toward accent).")
]

def lint_file(file_path):
    issues = []
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
    except Exception as e:
        return [f"Could not read {file_path}: {e}"]

    for line_idx, line in enumerate(lines, 1):
        if "// cinetic:brand-supplied" in line or "/* cinetic:brand-supplied */" in line:
            continue  # Brand-supplied override accepted

        for pattern, msg in BANNED_PATTERNS:
            if re.search(pattern, line):
                issues.append({
                    "line": line_idx,
                    "snippet": line.strip()[:80],
                    "message": msg
                })

    return issues

def scan_path(target_path):
    all_results = {}
    if os.path.isfile(target_path):
        issues = lint_file(target_path)
        if issues:
            all_results[target_path] = issues
    elif os.path.isdir(target_path):
        for root, dirs, files in os.walk(target_path):
            for file in files:
                if file.endswith((".html", ".js", ".ts", ".tsx", ".jsx", ".css", ".py", ".md")):
                    p = os.path.join(root, file)
                    issues = lint_file(p)
                    if issues:
                        all_results[p] = issues
    return all_results

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Audit animation source code against anti-AI quality standards.")
    parser.add_argument("target", help="File or directory to scan")
    args = parser.parse_args()

    results = scan_path(args.target)
    total_issues = sum(len(v) for v in results.values())

    if total_issues == 0:
        print(f"✨ Linter Passed: Zero anti-AI slop violations found in {args.target}!")
        sys.exit(0)
    else:
        print(f"🚨 Found {total_issues} violation(s):\n")
        for f, issues in results.items():
            print(f"📂 {f}:")
            for it in issues:
                print(f"   Line {it['line']}: {it['message']}")
                print(f"      Code: {it['snippet']}")
            print()
        sys.exit(1)
