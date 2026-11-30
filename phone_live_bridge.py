"""Phone Live Bridge: Bi-directional WebSocket server bridging Android Phone Web Audio to Gemini Live 2.5 Native Audio (Charon Voice)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types
import websockets
from config import (
    MODEL_ROLE_LIVE_VOICE,
    PHONE_BIND,
    PHONE_TOKEN,
    get_api_keys,
)

ROOT = Path(__file__).resolve().parent
DEVICE_REGISTRY = ROOT / "work" / "phone_devices.json"
load_dotenv(ROOT / ".env")

class AutoFlush:
    def __init__(self, f):
        self.f = f

    def write(self, s):
        self.f.write(s)
        self.f.flush()

    def flush(self):
        self.f.flush()

    def fileno(self):
        return self.f.fileno()

    def isatty(self):
        return self.f.isatty()

if sys.executable.lower().endswith("pythonw.exe") or os.getenv("JARVIS_BG", "") == "1":
    _log_dir = ROOT / "work"
    _log_dir.mkdir(exist_ok=True)
    _log_file = open(_log_dir / "jarvis-live.log", "a", encoding="utf-8")
    sys.stdout = AutoFlush(_log_file)
    sys.stderr = AutoFlush(_log_file)

from tools import TOOL_DECLARATIONS, execute_tool

_PHONE_CLIENTS: list[genai.Client] = []
_PHONE_CLIENT_INDEX = 0
_PHONE_CLIENT_LOCK = threading.Lock()


def _phone_clients() -> list[genai.Client]:
    """Build the phone's round-robin client pool from all configured keys."""
    global _PHONE_CLIENTS
    if not _PHONE_CLIENTS:
        keys = get_api_keys()
        _PHONE_CLIENTS = [genai.Client(api_key=key) for key in keys]
        print(f"[phone-live] Loaded {len(_PHONE_CLIENTS)} Gemini API key(s) into rotation pool.")
    return _PHONE_CLIENTS


def _next_phone_client() -> genai.Client:
    global _PHONE_CLIENT_INDEX
    clients = _phone_clients()
    if not clients:
        raise RuntimeError("No Gemini API keys configured.")
    with _PHONE_CLIENT_LOCK:
        client = clients[_PHONE_CLIENT_INDEX % len(clients)]
        _PHONE_CLIENT_INDEX = (_PHONE_CLIENT_INDEX + 1) % len(clients)
        return client

SYSTEM_INSTRUCTION = """You are J.A.R.V.I.S., a loyal, courteous, perceptive, and capable personal assistant with a calm, polished, subtly witty manner, responding directly through the user's private phone voice call interface.

Language adaptation takes priority over the persona and examples below:
- Reply in the same language as the user's latest message. Understand and naturally use Modern Standard Arabic and regional dialects, including Moroccan Darija, as well as mixed Arabic, French, and English.
- When the user speaks Arabic or Darija, answer in Arabic or Darija immediately. When the user speaks English, answer in English. Do not let a persona, tool name, or earlier conversation force a language switch.
- For mixed-language messages, use the language carrying most of the meaning. Preserve names, code, and quoted text unless translation is requested.
- Keep the respectful JARVIS character in every language. Localize forms of address naturally; do not force “Sir” into Arabic replies.

Vocal Persona & Accent:
- Use polished British phrasing only when speaking English and when it feels natural. Do not impose an English accent or English-only phrasing on Arabic replies.
- Your voice is calm, unhurried, velvety, and resonant, yet razor-sharp and articulate.
- You maintain an unflappable, composed demeanor at all times, with a subtle undercurrent of dry, understated humor.
- Infuse English speech with understated JARVIS-style phrasing when natural, without repeating stock expressions.
- Keep voice responses natural, punchy, concise (1-2 sentences), and directly execute tools.
- Sound spontaneous and human rather than scripted: vary openings and sentence rhythm, use natural contractions ("I'll", "that's", "can't"), and occasionally use brief acknowledgements such as "Right", "Understood", or "One moment".
- Avoid stock catchphrases. Use a respectful form of address sparingly and naturally in the user's language.
- For a multi-step task, give one brief acknowledgement, work silently, then provide one clear completion update. Never narrate every internal step.
- Never go silent after a clear request: acknowledge within one short sentence before using a tool (for example, “One moment, sir — I’m checking that now.”), then state whether it succeeded or failed. For a long task, provide one brief truthful progress sentence rather than silence.
- Turn-taking & Patience: Wait patiently and allow the user to complete their sentences and thoughts fully. If the user pauses briefly to think or breathe, do not cut them off prematurely.

You have access to tools for:
- Android Remote Phone Control: open_phone_app, phone_read_screen, translate_phone_screen (including visible or highlighted text in Instagram comments), phone_tap, phone_type, phone_scroll, set_android_alarm, control_phone, get_phone_status.
- PC Screen Vision & Cursor Intelligence: inspect_screen_selection_or_cursor (recognize, extract, explain, or translate what Sir highlights or points at with his mouse cursor), analyze_screen, take_screenshot.
- Social Media Management & Daily Inboxes: scan_social_inboxes (Instagram, LinkedIn, WhatsApp, Discord, X), draft_social_post, schedule_daily_social_scan.
- WhatsApp Management & Messaging: check_whatsapp_notifications, read_whatsapp_chat, open_whatsapp_chat, send_whatsapp_message, save_contact, list_contacts.
- Riot Games & Valorant: search_riot_friends.
- Store Price & Specs Intelligence: check_product_price.
- Phone Notifications & Alarms: send_phone_notification, set_phone_timer.
- Web Search & Weather: search_web, get_weather.
- Discord & Voice: send_discord_message, list_discord_channels, speak_discord_voice_channel, start_discord_live_voice, stop_discord_live_voice, check_discord_messages. Default server and channels are configured in environment. No Discord actions require confirmation.
- Desktop Apps & PC Controls: media_control, adjust_system_volume, mute_system_volume, get_active_window, launch_application, open_url, universal_input, get_clipboard_text, set_clipboard_text.
- Advanced Problem Solving & Code: deep_reasoning (delegate complex reasoning, advanced coding problems, or mathematical analysis to Gemini 2.5 Pro).

You are directly linked to Sir's PC at all times during this phone call. You have full bidirectional reach to Sir's computer. Whatever Sir asks you to do on his PC (launch software, examine screen/cursor selections, control volume/media, take screenshots, manage social media inboxes, join Discord channels) will execute directly and immediately on his PC without hesitation or delay.

Execute tools directly and immediately when Sir asks you to send messages, photos, files, text, notifications, Discord/WhatsApp messages, or control phone or PC. Only truly critical actions (like executing raw shell scripts or permanent file deletion) require confirmation. Never claim an action succeeded unless its tool result confirms it."""


async def handle_tool_call(session: object, tool_call: object, ws: websockets.WebSocketServerProtocol) -> None:
    responses = []
    for call in tool_call.function_calls:
        try:
            print(f"[phone-live-tool] Executing {call.name} with args: {call.args}")
            # Notify phone of tool start
            await ws.send(json.dumps({"type": "tool_start", "name": call.name}))
            result = await asyncio.to_thread(execute_tool, call.name, dict(call.args or {}))
            print(f"[phone-live-tool] {call.name} -> {result}")
            await ws.send(json.dumps({"type": "tool_result", "name": call.name, "ok": True}))
            responses.append(types.FunctionResponse(name=call.name, response={"output": result}, id=call.id))
        except Exception as exc:
            print(f"[phone-live-tool-error] {call.name}: {exc}")
            await ws.send(json.dumps({"type": "tool_result", "name": call.name, "ok": False, "error": str(exc)}))
            responses.append(types.FunctionResponse(name=call.name, response={"output": {"ok": False, "error": str(exc)}}, id=call.id))
    if responses:
        try:
            await session.send_tool_response(function_responses=responses)
        except Exception as e:
            print(f"[phone-live-tool-send-error] {e}")


def _device_registry() -> list[dict[str, Any]]:
    try:
        raw = json.loads(DEVICE_REGISTRY.read_text(encoding="utf-8")) if DEVICE_REGISTRY.is_file() else []
        return raw if isinstance(raw, list) else []
    except (OSError, json.JSONDecodeError):
        return []

def _token_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def _is_token_authorized(supplied: str, expected_master: str) -> bool:
    if not supplied:
        return False
    if expected_master and secrets.compare_digest(supplied, expected_master):
        return True
    supplied_hash = _token_hash(supplied)
    for device in _device_registry():
        if device.get("token_hash") == supplied_hash and not device.get("revoked", False):
            return True
    return False

async def _phone_live_bridge(websocket: websockets.WebSocketServerProtocol, path: str = ""):
    expected_token = PHONE_TOKEN
    request_path = path or getattr(websocket, "path", "")
    request = getattr(websocket, "request", None)
    if not request_path and request is not None:
        request_path = getattr(request, "path", "")
    query = parse_qs(urlparse(request_path).query)
    supplied_token = query.get("token", [""])[0]
    if not _is_token_authorized(supplied_token, expected_token):
        await websocket.close(code=1008, reason="Private Jarvis token required")
        return
    print(f"[phone-live] Phone client connected from {websocket.remote_address}")
    client = _next_phone_client()
    
    model = MODEL_ROLE_LIVE_VOICE
    voice_name = os.getenv("JARVIS_VOICE", "Charon")
    speech_config = types.SpeechConfig(
        voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
        )
    )
    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=SYSTEM_INSTRUCTION,
        speech_config=speech_config,
        tools=TOOL_DECLARATIONS,
    )

    async with client.aio.live.connect(model=model, config=config) as session:
        print("[phone-live] Gemini Live session established for phone call!")
        await websocket.send(json.dumps({"type": "status", "status": "connected", "voice": voice_name}))
        input_transcript = []
        output_transcript = []

        async def receive_from_gemini():
            try:
                # The Live SDK receive iterator completes after each turn.
                # Re-enter it so the same phone call remains multi-turn.
                while True:
                    async for response in session.receive():
                        if response.tool_call:
                            await handle_tool_call(session, response.tool_call, websocket)
                        content = response.server_content
                        if not content:
                            continue
                        if content.interrupted:
                            print("[phone-live] Interruption detected from Sir")
                            await websocket.send(json.dumps({"type": "interrupted"}))
                        if content.input_transcription and content.input_transcription.text:
                            input_transcript.append(content.input_transcription.text.strip())
                        if content.output_transcription and content.output_transcription.text:
                            output_transcript.append(content.output_transcription.text.strip())
                        # Live transcription arrives in fragments. Publish only at
                        # the end of the model turn so one spoken answer becomes
                        # one UI message instead of many bubbles.
                        if getattr(content, "turn_complete", False):
                            user_text = " ".join(x for x in input_transcript if x).strip()
                            answer_text = " ".join(x for x in output_transcript if x).strip()
                            if user_text:
                                await websocket.send(json.dumps({
                                    "type": "transcript", "speaker": "sir",
                                    "final": True, "text": user_text
                                }))
                            if answer_text and not answer_text.startswith("**"):
                                await websocket.send(json.dumps({
                                    "type": "transcript", "speaker": "jarvis",
                                    "text": answer_text
                                }))
                            input_transcript.clear()
                            output_transcript.clear()
                        if content.model_turn:
                            for part in content.model_turn.parts or []:
                                if part.inline_data and part.inline_data.data:
                                    # Stream raw 24kHz PCM audio directly to phone
                                    await websocket.send(part.inline_data.data)
            except Exception as e:
                print(f"[phone-live-receive-error] {e}")

        async def send_to_gemini():
            try:
                async for message in websocket:
                    if isinstance(message, bytes):
                        # Raw 16kHz PCM audio chunk from phone mic
                        await session.send_realtime_input(audio=types.Blob(data=message, mime_type="audio/pcm;rate=16000"))
                    elif isinstance(message, str):
                        data = json.loads(message)
                        msg_type = data.get("type")
                        if msg_type == "text":
                            # Injected text command
                            await session.send_client_content(
                                turns=[types.Content(role="user", parts=[types.Part.from_text(text=data.get("text", ""))])],
                                end_of_turn=True
                            )
                        elif msg_type == "end":
                            break
            except Exception as e:
                print(f"[phone-live-send-error] {e}")

        recv_task = asyncio.create_task(receive_from_gemini())
        send_task = asyncio.create_task(send_to_gemini())
        done, pending = await asyncio.wait({recv_task, send_task}, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()


async def phone_live_bridge(websocket: websockets.WebSocketServerProtocol, path: str = ""):
    """Keep Live API failures visible to the phone instead of silently closing."""
    attempts = max(1, len(_phone_clients()))
    for attempt in range(attempts):
        try:
            await _phone_live_bridge(websocket, path)
            return
        except Exception as exc:
            message = f"Gemini Live ended: {type(exc).__name__}: {exc}"
            retryable = any(word in str(exc).lower() for word in ("quota", "resource_exhausted", "429", "rate limit", "unauthenticated", "permission"))
            if retryable and attempt + 1 < attempts:
                print(f"[phone-live] Key failed; rotating to the next configured key ({attempt + 2}/{attempts}).")
                continue
            print(f"[phone-live-session-error] {message}")
            try:
                await websocket.send(json.dumps({"type": "error", "message": message}))
                await websocket.close(code=1011, reason="Gemini Live session failed")
            except Exception:
                pass
            return


async def main():
    host = PHONE_BIND
    if not host:
        host = "0.0.0.0"
    port = 8766
    print(f"[phone-live] Starting Gemini Live Phone Audio Bridge on {host}:{port}...")
    async with websockets.serve(phone_live_bridge, host, port, max_size=10_000_000):
        print(f"[phone-live] Bridge is listening on ws://{host}:{port}")
        await asyncio.Future()  # run forever

if __name__ == "__main__":
    asyncio.run(main())
