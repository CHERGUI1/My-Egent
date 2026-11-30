"""TTS (Text-to-Speech) utilities for the phone dashboard."""
from __future__ import annotations

import asyncio
import base64
import re
import threading
import io

import edge_tts

from config import ARABIC_TTS_VOICE, ENGLISH_TTS_VOICE

_tts_loop: asyncio.AbstractEventLoop | None = None
_tts_lock = threading.Lock()

def _get_tts_loop() -> asyncio.AbstractEventLoop:

    """Return a persistent asyncio event loop running in a background thread for edge-tts calls."""

    global _tts_loop

    if _tts_loop is None or _tts_loop.is_closed():

        with _tts_lock:

            if _tts_loop is None or _tts_loop.is_closed():

                _tts_loop = asyncio.new_event_loop()

                t = threading.Thread(target=_tts_loop.run_forever, daemon=True)

                t.start()

    return _tts_loop





def generate_neural_tts(text: str) -> str:

    """Generate Arabic or English speech and return base64-encoded MP3."""

    import io

    import re as _re



    # Strip markdown formatting, URLs, asterisks

    clean = _re.sub(r"\*\*(.*?)\*\*", r"\1", text)

    clean = _re.sub(r"\*(.*?)\*", r"\1", clean)

    clean = _re.sub(r"[*_#`~\[\]]", "", clean)

    clean = _re.sub(r"https?://\S+", "", clean)

    clean = clean.strip()

    if not clean:

        return ""

    voice = ARABIC_TTS_VOICE if _re.search(r"[\u0600-\u06FF]", clean) else ENGLISH_TTS_VOICE



    async def _synth() -> bytes:

        comm = edge_tts.Communicate(

            clean,

            voice=voice,

            pitch="-4Hz",

            rate="-4%",

        )

        buf = io.BytesIO()

        async for chunk in comm.stream():

            if chunk["type"] == "audio":

                buf.write(chunk["data"])

        return buf.getvalue()



    loop = _get_tts_loop()

    future = asyncio.run_coroutine_threadsafe(_synth(), loop)

    audio_bytes = future.result(timeout=15)

    return base64.b64encode(audio_bytes).decode("ascii")





