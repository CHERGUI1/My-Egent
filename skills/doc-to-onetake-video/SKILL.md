---
name: doc-to-onetake-video
description: Autonomous end-to-end engine for converting Word (.docx), PDF files, research papers, raw text scripts, or spoken audio recordings directly into cinematic OneTake motion videos with synchronized neural narration.
---

# JARVIS Autonomous Document, Audio & Text to OneTake Video Engine

Equips JARVIS with the full automated pipeline to ingest files or speech and produce synchronized OneTake videos.

### Modules:
- `video_engine/doc_parser.py`: Ingestion for PDF, DOCX, TXT, and audio files.
- `video_engine/narrator.py`: Multi-engine TTS voice synthesis.
- `video_engine/composer.js`: Headless Chrome + FFmpeg audio-video renderer.
- `video_engine/auto_video_maker.py`: CLI orchestrator.

### Quick Command:
```bash
python video_engine/auto_video_maker.py --input "document.pdf" --output "output.mp4"
```
