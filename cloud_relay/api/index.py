"""JARVIS 24/7 Cloud Relay Server.
Runs anywhere with zero cost (Render / Railway / HuggingFace Spaces / Koyeb / Local Docker).

Capabilities while PC is OFF:
1. Bidirectional Voice & Chat with Gemini 3.5 Flash (talk on phone from anywhere).
2. Direct Discord actions: send messages, links, images, voice notes.
3. Cloud Command Queue: store tasks for PC.
4. PC Sync API: when PC turns on, it downloads and executes all pending tasks.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
import requests

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path("/tmp/data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
QUEUE_FILE = DATA_DIR / "pc_task_queue.json"
HISTORY_FILE = DATA_DIR / "chat_history.json"

app = FastAPI(title="JARVIS Cloud Relay", version="2.0.0", docs_url=None, redoc_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

RELAY_SECRET = os.getenv("JARVIS_RELAY_SECRET", "bermessy-secret-relay-key")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "")
DISCORD_DEFAULT_CHANNEL = os.getenv("DISCORD_DEFAULT_CHANNEL_ID", "1523445604477567077")


def _read_queue() -> list[dict[str, Any]]:
    if not QUEUE_FILE.is_file():
        return []
    try:
        return json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def _write_queue(queue: list[dict[str, Any]]) -> None:
    QUEUE_FILE.write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_history() -> list[dict[str, Any]]:
    if not HISTORY_FILE.is_file():
        return []
    try:
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def _write_history(history: list[dict[str, Any]]) -> None:
    HISTORY_FILE.write_text(json.dumps(history[-60:], ensure_ascii=False, indent=2), encoding="utf-8")


class ChatRequest(BaseModel):
    message: str
    speaker: str = "Bermessy"


class DiscordPostRequest(BaseModel):
    content: str
    channel_id: str | None = None


class EnqueueTaskRequest(BaseModel):
    command: str
    details: str = ""


@app.get("/", response_class=HTMLResponse)
async def home_ui():
    """Lightweight mobile web app for phone calls & chatting with JARVIS when PC is off."""
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>JARVIS Cloud Relay</title>
<style>
  :root {
    --bg: #07090e;
    --card: rgba(18, 24, 38, 0.7);
    --cyan: #00f0ff;
    --border: rgba(0, 240, 255, 0.2);
    --text: #e2e8f0;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  body { background: var(--bg); color: var(--text); min-height: 100vh; display: flex; flex-direction: column; overflow-x: hidden; }
  header { padding: 16px 20px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; background: rgba(7, 9, 14, 0.9); backdrop-filter: blur(10px); position: sticky; top: 0; z-index: 10; }
  .badge { background: rgba(0, 240, 255, 0.1); border: 1px solid var(--cyan); color: var(--cyan); padding: 4px 10px; border-radius: 12px; font-size: 11px; font-weight: bold; letter-spacing: 0.5px; }
  #messages { flex: 1; padding: 20px; overflow-y: auto; display: flex; flex-direction: column; gap: 14px; }
  .msg { max-width: 85%; padding: 12px 16px; border-radius: 16px; font-size: 14px; line-height: 1.45; animation: fadeIn 0.25s cubic-bezier(0.2, 0.8, 0.2, 1); word-break: break-word; }
  .user { align-self: flex-end; background: linear-gradient(135deg, #0284c7, #0369a1); color: #fff; border-bottom-right-radius: 4px; }
  .jarvis { align-self: flex-start; background: var(--card); border: 1px solid var(--border); border-bottom-left-radius: 4px; box-shadow: 0 4px 20px rgba(0,0,0,0.3); }
  .footer { padding: 14px 16px; border-top: 1px solid var(--border); background: rgba(7,9,14,0.95); display: flex; gap: 8px; align-items: center; }
  input[type="text"] { flex: 1; background: rgba(255,255,255,0.05); border: 1px solid var(--border); border-radius: 24px; padding: 12px 18px; color: #fff; font-size: 14px; outline: none; transition: border-color 0.25s; }
  input[type="text"]:focus { border-color: var(--cyan); }
  button { background: var(--cyan); border: none; color: #07090e; font-weight: bold; padding: 12px 20px; border-radius: 24px; cursor: pointer; transition: transform 0.25s; font-size: 14px; }
  button:active { transform: scale(0.96); }
  .mic-btn { width: 44px; height: 44px; border-radius: 50%; padding: 0; display: flex; align-items: center; justify-content: center; background: rgba(0,240,255,0.15); border: 1px solid var(--cyan); color: var(--cyan); }
  .listening { background: #ef4444 !important; color: #fff !important; animation: pulse 1s infinite; }
  @keyframes fadeIn { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: translateY(0); } }
  @keyframes pulse { 0% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.7); } 70% { box-shadow: 0 0 0 10px rgba(239, 68, 68, 0); } 100% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0); } }
</style>
</head>
<body>
<header>
  <div>
    <h2 style="font-size: 16px; font-weight: 700; color: #fff;">JARVIS Cloud Relay</h2>
    <span style="font-size: 11px; color: #94a3b8;">Active (PC Offline Mode)</span>
  </div>
  <div class="badge">Lord Bermessy</div>
</header>
<div id="messages">
  <div class="msg jarvis">Greetings, Lord Bermessy. The Cloud Relay is active. You can speak to me, issue Discord commands, or queue tasks for your PC while you are away.</div>
</div>
<div class="footer">
  <button id="micBtn" class="mic-btn">🎙️</button>
  <input type="text" id="userInput" placeholder="Ask Jarvis, or say 'Post in Discord: ...'">
  <button id="sendBtn">Send</button>
</div>
<script>
  const messagesDiv = document.getElementById('messages');
  const userInput = document.getElementById('userInput');
  const sendBtn = document.getElementById('sendBtn');
  const micBtn = document.getElementById('micBtn');

  function appendMsg(text, sender) {
    const d = document.createElement('div');
    d.className = 'msg ' + sender;
    d.textContent = text;
    messagesDiv.appendChild(d);
    messagesDiv.scrollTop = messagesDiv.scrollHeight;
  }

  function speak(text) {
    if ('speechSynthesis' in window) {
      window.speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text);
      u.rate = 1.0;
      u.pitch = 1.0;
      window.speechSynthesis.speak(u);
    }
  }

  async function sendMessage() {
    const text = userInput.value.trim();
    if (!text) return;
    appendMsg(text, 'user');
    userInput.value = '';

    try {
      const res = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message: text, speaker: 'Bermessy' })
      });
      const data = await res.json();
      appendMsg(data.reply, 'jarvis');
      speak(data.reply);
    } catch (err) {
      appendMsg('Error reaching cloud relay: ' + err, 'jarvis');
    }
  }

  sendBtn.addEventListener('click', sendMessage);
  userInput.addEventListener('keydown', e => { if (e.key === 'Enter') sendMessage(); });

  // Voice recognition
  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (SpeechRecognition) {
    const rec = new SpeechRecognition();
    rec.continuous = false;
    rec.interimResults = false;
    rec.lang = 'en-US';

    rec.onstart = () => micBtn.classList.add('listening');
    rec.onend = () => micBtn.classList.remove('listening');
    rec.onerror = () => micBtn.classList.remove('listening');
    rec.onresult = (e) => {
      userInput.value = e.results[0][0].transcript;
      sendMessage();
    };

    micBtn.addEventListener('click', () => {
      try { rec.start(); } catch(e) { rec.stop(); }
    });
  } else {
    micBtn.style.display = 'none';
  }
</script>
</body>
</html>"""


@app.get("/api/status")
async def get_status():
    queue = _read_queue()
    pending = [t for t in queue if t.get("status") == "pending"]
    return {
        "ok": True,
        "mode": "cloud_relay_active",
        "pending_pc_tasks": len(pending),
        "timestamp": dt.datetime.now().astimezone().isoformat(),
    }


@app.post("/api/chat")
async def chat_with_jarvis(req: ChatRequest):
    """Processes user voice or text input using Gemini 3.5 Flash."""
    user_text = req.message.strip()
    if not user_text:
        return {"ok": False, "reply": "I am listening, Lord Bermessy."}

    # Intercept Discord commands directly
    discord_match = re.match(r"^(?:post\s+(?:in|to)\s+discord|send\s+to\s+discord|discord\s*:\s*)(.+)$", user_text, re.I)
    if discord_match:
        content = discord_match.group(1).strip()
        discord_result = await send_discord_post(DiscordPostRequest(content=content))
        if discord_result.get("ok"):
            reply = f"I have dispatched your message to the Discord channel, Lord Bermessy: \"{content}\""
        else:
            reply = f"I encountered an issue posting to Discord: {discord_result.get('error')}"
        return {"ok": True, "reply": reply}

    # Intercept PC Task queuing commands
    pc_queue_match = re.match(r"^(?:queue\s+for\s+pc|on\s+my\s+pc|pc\s+order\s*:\s*)(.+)$", user_text, re.I)
    if pc_queue_match:
        order = pc_queue_match.group(1).strip()
        task = enqueue_pc_task(order, f"Ordered by Bermessy via Cloud Relay at {dt.datetime.now().strftime('%H:%M')}")
        reply = f"Understood, Lord Bermessy. I have queued that task for your PC (Task ID #{task['id'][:6]}). It will execute automatically as soon as your PC boots up."
        return {"ok": True, "reply": reply}

    # General conversational intelligence using Gemini 3.5 Flash
    if not GEMINI_API_KEY:
        return {"ok": True, "reply": "Cloud Gemini API key is not configured. Please supply GEMINI_API_KEY in the cloud environment."}

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=GEMINI_API_KEY)
        history = _read_history()

        system_instruction = (
            "You are JARVIS, Lord Bermessy's loyal, refined, and intelligent AI majordomo. "
            "You are currently operating in 24/7 Cloud Relay mode while his PC is away or turned off. "
            "His ONLY public and private identity is 'Lord Bermessy' or 'Bermessy'. "
            "Never reveal personal private info (real name, phone numbers, Master's program name). "
            "Provide articulate, concise, and helpful responses (1-3 sentences) suitable for both voice and chat."
        )

        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=user_text,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=0.7,
                max_output_tokens=300,
            ),
        )

        reply = response.text.strip() if response and response.text else "At your command, Lord Bermessy."

        history.append({"user": user_text, "jarvis": reply, "time": time.time()})
        _write_history(history)

        return {"ok": True, "reply": reply}
    except Exception as exc:
        return {"ok": True, "reply": f"Sir, my cloud cognition encountered a transient issue: {exc}"}


@app.post("/api/discord/post")
async def send_discord_post(req: DiscordPostRequest):
    """Posts a message, image URL, or link directly into Discord channel via REST API."""
    token = DISCORD_BOT_TOKEN
    if not token:
        return {"ok": False, "error": "DISCORD_BOT_TOKEN not configured in cloud relay."}

    channel_id = req.channel_id or DISCORD_DEFAULT_CHANNEL
    url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}

    try:
        res = requests.post(url, headers=headers, json={"content": req.content}, timeout=8)
        if res.status_code in (200, 201):
            return {"ok": True, "message_id": res.json().get("id")}
        return {"ok": False, "error": f"Discord returned status {res.status_code}: {res.text}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def enqueue_pc_task(command: str, details: str = "") -> dict[str, Any]:
    queue = _read_queue()
    task = {
        "id": str(uuid.uuid4()),
        "command": command,
        "details": details,
        "status": "pending",
        "created_at": dt.datetime.now().astimezone().isoformat(),
    }
    queue.append(task)
    _write_queue(queue)
    return task


@app.get("/api/pc/sync")
async def sync_pc_tasks(auth_token: str | None = Header(None)):
    """Called by PC on boot to download all queued tasks."""
    queue = _read_queue()
    pending = [t for t in queue if t.get("status") == "pending"]
    return {"ok": True, "pending_count": len(pending), "tasks": pending}


@app.post("/api/pc/complete")
async def mark_task_complete(task_id: str, result: str = "success"):
    """Called by PC after completing a task."""
    queue = _read_queue()
    for t in queue:
        if t.get("id") == task_id:
            t["status"] = "completed"
            t["result"] = result
            t["completed_at"] = dt.datetime.now().astimezone().isoformat()
            break
    _write_queue(queue)
    return {"ok": True}
