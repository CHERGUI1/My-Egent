"""
JARVIS Document & Audio to Video Ingestion Engine
Parses PDF, Word (.docx), Plain Text, Markdown, and Audio files (speech-to-text)
into structured scenes and beats for HyperFrames/OneTake programmatic video generation.
"""

import os
import sys
import json
import subprocess
from pathlib import Path

def extract_text_from_pdf(pdf_path: str) -> str:
    """Extract full clean text from a PDF file using PyMuPDF (fitz) or pypdf2."""
    try:
        import fitz
        doc = fitz.open(pdf_path)
        text_blocks = []
        for page in doc:
            text_blocks.append(page.get_text())
        return "\n\n".join(text_blocks)
    except Exception:
        import PyPDF2
        with open(pdf_path, 'rb') as f:
            reader = PyPDF2.PdfReader(f)
            text_blocks = [page.extract_text() for page in reader.pages if page.extract_text()]
            return "\n\n".join(text_blocks)

def extract_text_from_docx(docx_path: str) -> str:
    """Extract clean text from a Microsoft Word .docx file."""
    import docx
    doc = docx.Document(docx_path)
    paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    return "\n\n".join(paragraphs)

def extract_text_from_audio(audio_path: str) -> str:
    """Transcribe spoken audio (wav, mp3, m4a, ogg) to text using Whisper or speech_recognition."""
    try:
        import whisper
        model = whisper.load_model("base")
        result = model.transcribe(audio_path)
        return result["text"]
    except Exception as e:
        # Fallback to speech_recognition or raise descriptive error
        try:
            import speech_recognition as sr
            r = sr.Recognizer()
            with sr.AudioFile(audio_path) as source:
                audio = r.record(source)
                return r.recognize_google(audio)
        except Exception as e2:
            raise RuntimeError(f"Audio transcription failed: {e} / {e2}")

def parse_input_source(source_path_or_text: str) -> str:
    """Detects whether input is a file (PDF, DOCX, TXT, Audio) or raw text and extracts contents."""
    p = Path(source_path_or_text)
    if p.exists() and p.is_file():
        ext = p.suffix.lower()
        if ext == '.pdf':
            return extract_text_from_pdf(str(p))
        elif ext in ['.docx', '.doc']:
            return extract_text_from_docx(str(p))
        elif ext in ['.txt', '.md', '.markdown', '.rst']:
            return p.read_text(encoding='utf-8', errors='ignore')
        elif ext in ['.mp3', '.wav', '.m4a', '.ogg', '.flac']:
            return extract_text_from_audio(str(p))
        else:
            return p.read_text(encoding='utf-8', errors='ignore')
    return source_path_or_text

def get_audio_duration_ffprobe(audio_path: str) -> float:
    """Get accurate audio duration in seconds using ffprobe/ffmpeg."""
    try:
        cmd = f'ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 "{audio_path}"'
        res = subprocess.check_output(cmd, shell=True, text=True).strip()
        return float(res)
    except Exception:
        return 0.0

if __name__ == "__main__":
    if len(sys.argv) > 1:
        extracted = parse_input_source(sys.argv[1])
        print(f"Extracted {len(extracted)} characters.")
        print(extracted[:500] + "...")
    else:
        print("Usage: python doc_parser.py <file_path_or_text>")
