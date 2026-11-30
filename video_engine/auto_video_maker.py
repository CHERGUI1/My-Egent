"""
JARVIS Document/Text/Voice to OneTake Video CLI Engine
Usage:
    python auto_video_maker.py --input "document.pdf" --output "explainer.mp4" --narrate
    python auto_video_maker.py --text "My full thesis speech..." --voice en_male
"""

import os
import sys
import argparse
import subprocess
from pathlib import Path

from doc_parser import parse_input_source
from narrator import generate_voiceover

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=1920, height=1080">
  <title>{title}</title>
  <script src="https://cdnjs.cloudflare.com/ajax/libs/gsap/3.12.5/gsap.min.js"></script>
  <style>
    @import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;600;700;800&family=JetBrains+Mono:wght@400;600&display=swap');
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: #090a0f;
      color: #f8fafc;
      font-family: 'Plus Jakarta Sans', sans-serif;
      width: 1920px;
      height: 1080px;
      overflow: hidden;
      display: flex;
      justify-content: center;
      align-items: center;
      perspective: 1200px;
    }}
    .glow {{
      position: absolute;
      width: 1100px;
      height: 1100px;
      background: radial-gradient(circle, rgba(99,102,241,0.18) 0%, rgba(168,85,247,0.09) 45%, transparent 70%);
      filter: blur(90px);
      border-radius: 50%;
    }}
    .grid {{
      position: absolute;
      inset: 0;
      background-image: 
        linear-gradient(rgba(255,255,255,0.03) 1px, transparent 1px),
        linear-gradient(90deg, rgba(255,255,255,0.03) 1px, transparent 1px);
      background-size: 80px 80px;
      mask-image: radial-gradient(ellipse at center, rgba(0,0,0,0.8) 0%, transparent 80%);
    }}
    #world {{
      position: relative;
      width: 1920px;
      height: 1080px;
      transform-style: preserve-3d;
    }}
    .hud {{
      position: absolute;
      top: 50px;
      left: 80px;
      right: 80px;
      display: flex;
      justify-content: space-between;
      border-bottom: 1px solid rgba(255,255,255,0.08);
      padding-bottom: 20px;
      font-family: 'JetBrains Mono', monospace;
      font-size: 13px;
      color: #94a3b8;
    }}
    .badge {{
      background: rgba(99,102,241,0.15);
      border: 1px solid rgba(99,102,241,0.3);
      padding: 6px 14px;
      border-radius: 999px;
      color: #818cf8;
      font-weight: 700;
    }}
    .scene {{
      position: absolute;
      inset: 0;
      display: flex;
      flex-direction: column;
      justify-content: center;
      align-items: center;
      padding: 0 160px;
      text-align: center;
    }}
    .title {{
      font-size: 64px;
      font-weight: 800;
      letter-spacing: -0.03em;
      background: linear-gradient(180deg, #ffffff 40%, #94a3b8 100%);
      -webkit-background-clip: text;
      -webkit-text-fill-color: transparent;
      margin-bottom: 24px;
      max-width: 1300px;
    }}
    .body-text {{
      font-size: 24px;
      color: #cbd5e1;
      max-width: 1100px;
      line-height: 1.6;
    }}
    .highlight-card {{
      margin-top: 40px;
      background: rgba(15, 23, 42, 0.75);
      border: 1px solid rgba(255,255,255,0.12);
      border-radius: 20px;
      padding: 24px 44px;
      backdrop-filter: blur(20px);
      font-family: 'JetBrains Mono', monospace;
      color: #38bdf8;
      font-size: 18px;
    }}
  </style>
</head>
<body>
  <div class="glow"></div>
  <div class="grid"></div>
  <div class="hud">
    <div class="badge">AUTONOMOUS SYNTHESIS</div>
    <div>JARVIS ONETAKE ENGINE</div>
  </div>

  <div id="world">
    {scenes_html}
  </div>

  <script>
    const tl = gsap.timeline({{ paused: true }});
    window.__timelines = {{ "main": tl }};

    {gsap_script}
  </script>
</body>
</html>
"""

def generate_video_from_source(source_input: str, output_mp4: str = "output.mp4", narrate: bool = True, voice: str = "en_male"):
    """End-to-end pipeline: parse document/audio -> synthesize beats -> generate voiceover -> render MP4."""
    workdir = Path(output_mp4).parent.resolve()
    temp_dir = workdir / "__video_build"
    temp_dir.mkdir(parents=True, exist_ok=True)

    print(f"[*] Step 1: Parsing input content from: {source_input[:60]}...")
    full_text = parse_input_source(source_input)
    if not full_text.strip():
        raise ValueError("Source contained no readable text!")

    print(f"[*] Extracted {len(full_text)} characters.")

    # Split text into logical sections/beats (paragraphs or chunks)
    raw_paras = [p.strip() for p in full_text.split("\n\n") if len(p.strip()) > 30]
    if not raw_paras:
        raw_paras = [full_text[:300]]

    # Select top 3-4 key scenes
    scenes_data = []
    selected = raw_paras[:4]
    for i, s in enumerate(selected):
        scenes_data.append({
            "id": f"scene-{i+1}",
            "title": f"Key Finding 0{i+1}" if i > 0 else "Executive Overview",
            "text": s[:220] + "..." if len(s) > 220 else s
        })

    # Voiceover generation
    audio_path = None
    total_duration = 12.0
    if narrate:
        narration_script = " ".join([f"{s['title']}. {s['text']}" for s in scenes_data])
        audio_file = temp_dir / "narration.mp3"
        print("[*] Step 2: Generating neural voiceover via edge_tts...")
        dur = generate_voiceover(narration_script, str(audio_file), voice=voice)
        total_duration = max(dur + 1.5, 12.0)
        audio_path = str(audio_file)
        print(f"[*] Narration generated ({dur:.1f}s), setting video duration to {total_duration:.1f}s")
    else:
        print(f"[*] Video duration set to default {total_duration:.1f}s (silent/music track)")

    # Build HTML & GSAP scenes
    scenes_html = []
    gsap_chunks = []
    beat_dur = total_duration / len(scenes_data)

    for i, sc in enumerate(scenes_data):
        y_offset = i * 400
        z_offset = -i * 150
        scenes_html.append(f"""
        <div class="scene" id="{sc['id']}" style="transform: translate3d(0, {y_offset}px, {z_offset}px); opacity: {'1' if i==0 else '0'};">
          <h1 class="title">{sc['title']}</h1>
          <p class="body-text">{sc['text']}</p>
          <div class="highlight-card">SECTION 0{i+1} : VERIFIED COHERENCE</div>
        </div>
        """)

        t_start = i * beat_dur
        if i > 0:
            prev_id = scenes_data[i-1]['id']
            # Camera transition down 3D world
            gsap_chunks.append(f"""
            tl.to("#{prev_id}", {{ opacity: 0, y: "-=100", filter: "blur(10px)", duration: 1.0, ease: "power2.inOut" }}, {t_start - 0.4});
            tl.to("#world", {{ y: -{y_offset}, z: {-z_offset}, duration: 1.2, ease: "power3.inOut" }}, {t_start - 0.5});
            tl.to("#{sc['id']}", {{ opacity: 1, duration: 0.8, ease: "power2.out" }}, {t_start});
            """)

    rendered_html = HTML_TEMPLATE.format(
        title="Document to Video Synthesis",
        scenes_html="\n".join(scenes_html),
        gsap_script="\n".join(gsap_chunks)
    )

    html_file = temp_dir / "index.html"
    html_file.write_text(rendered_html, encoding='utf-8')

    print("[*] Step 3: Executing headless browser render and FFmpeg mux...")
    composer_js = Path(__file__).parent / "composer.js"
    cmd = [
        "node",
        str(composer_js),
        str(html_file),
        str(Path(output_mp4).resolve()),
        str(total_duration),
        audio_path if audio_path else "null",
        "30",
        "1920",
        "1080"
    ]
    subprocess.run(cmd, check=True)
    print(f"\n[SUCCESS] Final OneTake video created: {output_mp4}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Auto Document to OneTake Video Engine")
    parser.add_argument("--input", help="Path to PDF, Word .docx, audio, or text file")
    parser.add_argument("--text", help="Raw input text")
    parser.add_argument("--output", default="final_video.mp4", help="Output MP4 filename")
    parser.add_argument("--voice", default="en_male", help="Voice model (en_male, en_female, en_uk, fr_female, etc.)")
    parser.add_argument("--no-narrate", action="store_true", help="Disable audio voiceover")
    args = parser.parse_args()

    src = args.input if args.input else args.text
    if not src:
        print("Please provide --input <file> or --text '<text>'")
        sys.exit(1)

    generate_video_from_source(src, args.output, narrate=not args.no_narrate, voice=args.voice)
