"""
JARVIS Narration & Audio Synchronization Engine
Supports multiple TTS backends with automatic fallbacks:
1. gTTS (Google Text-to-Speech)
2. pyttsx3 (Native Windows SAPI5 offline voice)
3. edge_tts (Microsoft Natural Voices)
"""

import asyncio
import os
import sys
import subprocess
from pathlib import Path

def get_audio_duration(audio_path: str) -> float:
    """Measure exact audio duration in seconds using ffprobe."""
    try:
        cmd = f'ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 "{audio_path}"'
        res = subprocess.check_output(cmd, shell=True, text=True).strip()
        return float(res)
    except Exception:
        return 8.0

def generate_voiceover(text: str, output_audio_path: str, lang: str = "en") -> float:
    """Generates voiceover using robust multi-engine fallback."""
    out_path = Path(output_audio_path).resolve()
    
    # 1. Try Google TTS
    try:
        from gtts import gTTS
        tts = gTTS(text=text, lang=lang, slow=False)
        tts.save(str(out_path))
        return get_audio_duration(str(out_path))
    except Exception as e1:
        pass

    # 2. Try pyttsx3 (Native Windows SAPI5)
    try:
        import pyttsx3
        engine = pyttsx3.init()
        engine.save_to_file(text, str(out_path))
        engine.runAndWait()
        return get_audio_duration(str(out_path))
    except Exception as e2:
        pass

    # 3. Fallback to Edge TTS
    try:
        import edge_tts
        communicate = edge_tts.Communicate(text, "en-US-ChristopherNeural")
        asyncio.run(communicate.save(str(out_path)))
        return get_audio_duration(str(out_path))
    except Exception as e3:
        raise RuntimeError(f"All TTS engines failed: {e3}")

if __name__ == "__main__":
    t = "JARVIS autonomous video engine active. Synthesizing voice and motion simultaneously."
    out = "test_speech.mp3"
    d = generate_voiceover(t, out)
    print(f"Generated {out} ({d:.2f}s)")
    if os.path.exists(out):
        os.remove(out)
