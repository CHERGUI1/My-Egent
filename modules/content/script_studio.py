"""AI Content Creation Studio for JARVIS.

Designed for AI video creators:
- Generates viral-optimized scripts (Hooks, Narration, Midjourney/Runway scene prompts, CTAs).
- Saves and organizes scripts in `work/scripts/`.
- Enables rapid iteration on existing concepts.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from modules.core.model_router import TaskCategory, generate_text

SCRIPTS_DIR = Path("work") / "scripts"
SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)


def generate_video_script(
    topic: str,
    platform: str = "YouTube Shorts",
    tone: str = "intriguing, fast-paced",
    duration_seconds: int = 60,
    target_audience: str = "Tech & AI enthusiasts",
) -> dict[str, Any]:
    """Generate a complete AI video production script with visuals, prompts, and hooks."""
    clean_topic = topic.strip()
    if not clean_topic:
        return {"ok": False, "error": "Topic cannot be empty."}

    prompt = f"""
You are an elite AI Video Producer and Viral Scriptwriter.
Create a complete, production-ready script optimized for:
- Platform: {platform}
- Target Duration: ~{duration_seconds} seconds
- Topic: "{clean_topic}"
- Tone: {tone}
- Target Audience: {target_audience}

FORMAT YOUR OUTPUT AS VALID JSON ONLY WITH THIS EXACT SCHEMA:
{{
  "title": "Engaging Video Title",
  "estimated_duration_sec": {duration_seconds},
  "hooks": [
    "Hook Option 1 (Curiosity gap)",
    "Hook Option 2 (Contrarian fact)",
    "Hook Option 3 (Direct question)"
  ],
  "scenes": [
    {{
      "scene_number": 1,
      "timecode": "0:00 - 0:03",
      "narration": "Exact spoken words for voiceover",
      "visual_description": "What is seen on screen",
      "ai_image_prompt": "Detailed Midjourney/Runway prompt including style, lighting, camera angle, and aspect ratio (9:16 for Shorts/TikTok, 16:9 for YouTube)"
    }}
  ],
  "call_to_action": "High-conversion closing sentence",
  "soundtrack_suggestion": "Background music style / BPM / mood",
  "hashtags": ["#AI", "#Tech", "..."]
}}
"""

    system_instruction = (
        "You are an expert viral content creator. Generate only valid, parseable JSON without markdown code fences or conversational text."
    )

    raw: str = ""
    try:
        raw = generate_text(prompt, task=TaskCategory.CREATIVE, system_instruction=system_instruction)
        cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.MULTILINE)
        cleaned = re.sub(r"\s*```$", "", cleaned.strip(), flags=re.MULTILINE)

        script_data = json.loads(cleaned)
    except Exception as exc:
        if not raw:
            return {"ok": False, "error": f"Failed to generate video script from AI model: {exc}"}
        return {
            "ok": True,
            "raw_script": raw,
            "topic": clean_topic,
            "saved_to_disk": False,
            "note": f"Output could not be parsed as structured JSON ({exc}), returned as raw text.",
        }

    # Save to disk
    safe_title = re.sub(r"[^\w\s-]", "", script_data.get("title", clean_topic))[:40].strip().replace(" ", "_")
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    file_id = f"{timestamp}_{safe_title}"
    json_path = SCRIPTS_DIR / f"{file_id}.json"
    md_path = SCRIPTS_DIR / f"{file_id}.md"

    save_ok = True
    save_error = ""
    try:
        SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(script_data, ensure_ascii=False, indent=2), encoding="utf-8")

        md_content = f"# 🎬 {script_data.get('title', clean_topic)}\n\n"
        md_content += f"**Platform:** {platform} | **Duration:** ~{duration_seconds}s | **Topic:** {clean_topic}\n\n"
        md_content += "## 🪝 Hooks (Choose one):\n"
        for idx, h in enumerate(script_data.get("hooks", []), 1):
            md_content += f"{idx}. {h}\n"
        md_content += "\n## 🎥 Scenes & Visual Prompts:\n\n"
        for scene in script_data.get("scenes", []):
            md_content += f"### Scene {scene.get('scene_number')} ({scene.get('timecode')})\n"
            md_content += f"- **🗣️ Voiceover:** {scene.get('narration')}\n"
            md_content += f"- **👁️ Visual:** {scene.get('visual_description')}\n"
            md_content += f"- **🎨 AI Image/Video Prompt:** `{scene.get('ai_image_prompt')}`\n\n"
        md_content += f"## 📢 Call To Action\n{script_data.get('call_to_action')}\n\n"
        md_content += f"**🎵 Music:** {script_data.get('soundtrack_suggestion')}\n"
        md_content += f"**🏷️ Tags:** {' '.join(script_data.get('hashtags', []))}\n"

        md_path.write_text(md_content, encoding="utf-8")
    except Exception as save_err:
        save_ok = False
        save_error = str(save_err)

    return {
        "ok": True,
        "script": script_data,
        "saved_to_disk": save_ok,
        "saved_path": str(md_path) if save_ok else None,
        "save_error": save_error or None,
        "message": f"Script generated successfully{' and saved to ' + md_path.name if save_ok else ' (failed to write to disk: ' + save_error + ')'}.",
    }


def list_saved_scripts(limit: int = 10) -> dict[str, Any]:
    """List previously generated video scripts."""
    if not SCRIPTS_DIR.exists():
        return {"ok": True, "scripts": []}

    files = sorted(SCRIPTS_DIR.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)[:limit]
    results = []
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            results.append({
                "id": f.stem,
                "title": data.get("title", f.stem),
                "scenes_count": len(data.get("scenes", [])),
                "created_at": time.ctime(f.stat().st_mtime),
            })
        except Exception:
            continue
    return {"ok": True, "scripts": results}
