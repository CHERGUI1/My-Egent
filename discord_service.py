"""Discord Service for Jarvis.
Provides bidirectional Discord integration:
1. Background Bot Client for 24/7 monitoring of DMs and channel mentions.
2. Direct messaging to users and channels.
3. Reading recent notifications and chat history.
4. Auto-response / tool-execution via Gemini Flash when user messages Jarvis on Discord.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import discord
import requests
from dotenv import load_dotenv
from config import MODEL_ROLE_FAST_TOOLS

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
WORK_DIR = ROOT / "work"
WORK_DIR.mkdir(exist_ok=True)
INBOX_FILE = WORK_DIR / "discord_inbox.json"
VOICE_QUEUE_FILE = WORK_DIR / "discord_voice_queue.json"
STATUS_FILE = WORK_DIR / "discord_status.json"
CHANNELS_FILE = WORK_DIR / "discord_channels.json"
LIVE_QUEUE_FILE = WORK_DIR / "discord_live_voice_queue.json"

_LOOP: asyncio.AbstractEventLoop | None = None
_THREAD: threading.Thread | None = None
_CLIENT: discord.Client | None = None
_RUNNING = False
_RECENT_MESSAGES: list[dict[str, Any]] = []
_CHANNEL_INDEX: dict[str, list[dict[str, str]]] = {}
_VOICE_CHANNEL_INDEX: dict[str, list[dict[str, str]]] = {}
_CHANNEL_INDEX_LOCK = threading.Lock()
_VOICE_QUEUE_LOCK = threading.Lock()
_LIVE_VOICE_SESSIONS: dict[int, dict[str, Any]] = {}


_PRIVATE_PATTERNS = [
    re.compile(r"\buseri?a\b", re.I),
    re.compile(r"\buser\b", re.I),
    re.compile(r"\bpriority\b", re.I),
    re.compile(r"\btechnologies\s+educatives\b", re.I),
    re.compile(r"\b(?:\+?212|0)[5-7]\d{8}\b"),
]


def _sanitize_discord_output(text: str) -> str:
    """Enforce a strict zero-leak redaction filter across all outbound Discord replies."""
    if not text:
        return ""
    sanitized = text
    for pattern in _PRIVATE_PATTERNS:
        sanitized = pattern.sub("Creator", sanitized)
    return sanitized


def _live_allowed_user_ids() -> set[int]:
    """Return Discord account IDs allowed to control a live Jarvis session.

    Account IDs are more reliable and privacy-preserving than trying to infer
    identity from a person's voice.  With no ID configured, the wake phrase is
    required so ordinary conversation is not treated as a command.
    """
    raw = os.getenv("DISCORD_LIVE_ALLOWED_USER_IDS", "").strip()
    if not raw:
        raw = os.getenv("DISCORD_OWNER_ID", "").strip()
    result: set[int] = set()
    for item in re.split(r"[,;\\s]+", raw):
        if item.isdigit():
            result.add(int(item))
    return result


def _live_wake_phrase() -> str:
    return os.getenv("DISCORD_LIVE_WAKE_PHRASE", "jarvis").strip().casefold()


def _write_shared_status(status: dict[str, Any]) -> None:
    try:
        temporary = STATUS_FILE.with_suffix(".tmp")
        temporary.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, STATUS_FILE)
    except Exception:
        pass


def _read_shared_status() -> dict[str, Any] | None:
    try:
        if STATUS_FILE.is_file():
            data = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        pass
    return None


def _normalise_channel_name(value: str) -> str:
    """Make human-entered Discord server/channel names easy to match."""
    text = " ".join((value or "").strip().split())
    text = re.sub(r"\s*/\s*", "/", text)
    text = re.sub(r"\s*#\s*", "#", text)
    return text.lstrip("#").casefold()


def _strip_accents(text: str) -> str:
    """Remove diacritics/accents so 'reunion' matches 'réunion'."""
    import unicodedata
    return "".join(
        c for c in unicodedata.normalize("NFD", text)
        if unicodedata.category(c) != "Mn"
    )


_ARABIC_NORM_TABLE = str.maketrans({
    "أ": "ا",
    "إ": "ا",
    "آ": "ا",
    "ٱ": "ا",
    "ى": "ي",
    "ة": "ه",
    "ـ": "",
})


def _canonical_channel_key(value: str) -> str:
    """Fold emojis, hyphens, underscores, decorative bars, accents, and Arabic variants into clean tokens."""
    text = _strip_accents(str(value or "")).translate(_ARABIC_NORM_TABLE)
    cleaned: list[str] = []
    for ch in text:
        if ch.isalnum() and ch not in {"\u200d", "\ufe0f"}:
            cleaned.append(ch.casefold())
        else:
            cleaned.append(" ")
    return " ".join("".join(cleaned).split())


def _channel_index_variants(guild_name: str, channel_name: str, default_guild: str) -> set[str]:
    """Generate clean lookup keys (raw, emoji-stripped, canonical space-folded) for one channel."""
    clean_leading = re.sub(r"^[^\w]+", "", channel_name).strip()
    clean_alnum = re.sub(r"[^\w\s-]", "", channel_name).strip()
    canonical = _canonical_channel_key(channel_name)
    compact = canonical.replace(" ", "")
    keys: set[str] = set()
    is_default = bool(default_guild and _canonical_channel_key(default_guild) in _canonical_channel_key(guild_name))
    for variant in {channel_name, clean_leading, clean_alnum, canonical, compact}:
        if not variant:
            continue
        keys.add(_normalise_channel_name(variant))
        keys.add(_normalise_channel_name(f"{guild_name}/{variant}"))
        keys.add(_normalise_channel_name(f"{guild_name} #{variant}"))
        if is_default:
            keys.add(_normalise_channel_name(f"{default_guild}/{variant}"))
            keys.add(_normalise_channel_name(f"{default_guild} #{variant}"))
    return {k for k in keys if k}


def _match_indexed_channels(
    index: dict[str, list[dict[str, str]]],
    target: str,
    *,
    default_guild: str,
    kind_label: str = "channel",
) -> tuple[dict[str, str] | None, str | None]:
    """Unified 3-tier channel resolver across ALL servers (exact canonical -> token/substring -> fuzzy).

    Prefers `default_guild` only as a tie-breaker when multiple servers share the same channel name,
    instead of hiding channels in other servers (e.g. SAB3 LAB).
    """
    import difflib

    clean_target = str(target or "").strip()
    if not clean_target:
        return None, None

    # Deduplicate all indexed channels by channel_id
    unique_items: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for items in index.values():
        for item in items:
            cid = str(item.get("channel_id") or "")
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                unique_items.append(item)
    if not unique_items:
        return None, None

    guild_filter = ""
    chan_part = clean_target
    if "/" in clean_target:
        guild_part, rest = clean_target.split("/", 1)
        if guild_part.strip() and rest.strip():
            guild_filter = _canonical_channel_key(guild_part)
            chan_part = rest.strip()
    elif " #" in clean_target:
        guild_part, rest = clean_target.split(" #", 1)
        if guild_part.strip() and rest.strip():
            guild_filter = _canonical_channel_key(guild_part)
            chan_part = rest.strip()

    candidates = unique_items
    if guild_filter:
        filtered = [
            item for item in unique_items
            if guild_filter in _canonical_channel_key(item.get("guild", ""))
        ]
        if filtered:
            candidates = filtered

    want_raw = _normalise_channel_name(chan_part)
    want_canon = _canonical_channel_key(chan_part)
    want_compact = want_canon.replace(" ", "")
    want_tokens = want_canon.split()
    default_guild_canon = _canonical_channel_key(default_guild)

    def _pick(matches: list[dict[str, str]]) -> tuple[dict[str, str] | None, str | None]:
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            if default_guild_canon:
                pref = [m for m in matches if default_guild_canon in _canonical_channel_key(m.get("guild", ""))]
                if len(pref) == 1:
                    return pref[0], None
            prefix = "#" if kind_label == "channel" else ""
            choices = ", ".join(f"{m['guild']}/{prefix}{m['channel']}" for m in matches[:8])
            return None, f"That {kind_label} name is ambiguous. Choose one of: {choices}"
        return None, None

    # Tier 1: Exact raw, canonical (emoji/hyphen/space/Arabic-folded), or spaceless compact match
    exact_matches = []
    for item in candidates:
        c_raw = _normalise_channel_name(item.get("channel", ""))
        c_canon = _canonical_channel_key(item.get("channel", ""))
        c_compact = c_canon.replace(" ", "")
        if (
            (want_raw and c_raw == want_raw)
            or (want_canon and c_canon == want_canon)
            or (want_compact and c_compact == want_compact)
        ):
            exact_matches.append(item)
    if exact_matches:
        return _pick(exact_matches)

    # Tier 2: All query tokens present in canonical channel name (or clean substring) across ALL servers
    if want_tokens:
        token_matches = []
        for item in candidates:
            c_canon = _canonical_channel_key(item.get("channel", ""))
            c_compact = c_canon.replace(" ", "")
            if all(tok in c_canon for tok in want_tokens) or (len(want_compact) >= 3 and want_compact in c_compact):
                token_matches.append(item)
        if token_matches:
            return _pick(token_matches)

    # Tier 3: High-confidence fuzzy match (handles minor voice STT spelling slips like "stady chat")
    scored: list[tuple[float, dict[str, str]]] = []
    if want_canon:
        for item in candidates:
            c_canon = _canonical_channel_key(item.get("channel", ""))
            c_compact = c_canon.replace(" ", "")
            if not c_canon:
                continue
            ratio = max(
                difflib.SequenceMatcher(None, want_canon, c_canon).ratio(),
                difflib.SequenceMatcher(None, want_compact, c_compact).ratio(),
            )
            if ratio >= 0.55:
                scored.append((ratio, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        if scored:
            top_score, top_item = scored[0]
            second_score = scored[1][0] if len(scored) > 1 else 0.0
            if top_score >= 0.78 and (len(scored) == 1 or (top_score - second_score) >= 0.10):
                return top_item, None
            prefix = "#" if kind_label == "channel" else ""
            hints = ", ".join(f"{it['guild']}/{prefix}{it['channel']}" for _, it in scored[:5])
            return None, f"Could not find an exact Discord {kind_label} for '{target}'. Closest matches: {hints}"

    return None, None


# Generic words that mean "just use the default voice channel"
_GENERIC_VOICE_WORDS: frozenset[str] = frozenset({
    "", "voice", "voice channel", "vc", "audio", "main", "general",
    "روم", "صوتي", "الروم الصوتي", "قناة صوتية", "القناة الصوتية",
    "voix", "vocal", "salle", "room",
})


def _write_shared_channels() -> None:
    try:
        channels: list[dict[str, Any]] = []
        with _CHANNEL_INDEX_LOCK:
            for source, ctype in ((_CHANNEL_INDEX, "text"), (_VOICE_CHANNEL_INDEX, "voice")):
                for values in source.values():
                    for v in values:
                        item = {"server": v["guild"], "channel": v["channel"], "channel_id": v["channel_id"], "guild_id": v.get("guild_id", ""), "type": ctype}
                        if item not in channels:
                            channels.append(item)
        channels.sort(key=lambda x: (x["server"].casefold(), x["channel"].casefold()))
        temporary = CHANNELS_FILE.with_suffix(".tmp")
        temporary.write_text(json.dumps(channels, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, CHANNELS_FILE)
    except Exception:
        pass


def _load_shared_channels() -> None:
    """Load cached channels from disk so all worker processes have an immediate index."""
    try:
        if not CHANNELS_FILE.is_file():
            return
        data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return
        index: dict[str, list[dict[str, str]]] = {}
        voice_index: dict[str, list[dict[str, str]]] = {}
        default_guild = os.getenv("DISCORD_DEFAULT_GUILD", "khass smiya").strip().casefold()
        for item in data:
            guild = item.get("server", "")
            channel = item.get("channel", "")
            channel_id = str(item.get("channel_id", ""))
            guild_id = str(item.get("guild_id", ""))
            ctype = item.get("type", "")
            is_chat = any(w in channel.lower() for w in ("chat", "log", "text", "rule", "welcome", "announcement", "goodbye", "intro", "pic", "shhh"))
            is_voice = ctype == "voice" or ((any(v in channel.upper() for v in ("MAIN", "VALORANT", "CHESS", "CODEX", "SPEAKER", "AFK", "IDRAB", "GAME"))) and not is_chat)
            record = {"guild": guild, "channel": channel, "channel_id": channel_id, "guild_id": guild_id}
            keys = _channel_index_variants(guild, channel, default_guild)
            target_dict = voice_index if is_voice else index
            for k in keys:
                target_dict.setdefault(k, []).append(record)
        with _CHANNEL_INDEX_LOCK:
            _CHANNEL_INDEX.update(index)
            _VOICE_CHANNEL_INDEX.update(voice_index)
    except Exception:
        pass

_load_shared_channels()


def _read_shared_channels() -> list[dict[str, Any]]:
    try:
        if CHANNELS_FILE.is_file():
            data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
    except Exception:
        pass
    return []


def _read_voice_queue() -> list[dict[str, Any]]:
    try:
        if VOICE_QUEUE_FILE.is_file():
            data = json.loads(VOICE_QUEUE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
    except Exception:
        pass
    return []


def _write_voice_queue(items: list[dict[str, Any]]) -> None:
    try:
        temporary = VOICE_QUEUE_FILE.with_suffix(".tmp")
        temporary.write_text(json.dumps(items[-100:], indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, VOICE_QUEUE_FILE)
    except Exception as exc:
        print(f"[discord] Could not persist voice queue: {exc}")


def enqueue_voice_request(channel_name: str, message: str, voice: str) -> str:
    """Persist a voice request so the main bot process can execute it."""
    request_id = f"voice-{int(time.time() * 1000)}-{os.getpid()}"
    item = {
        "id": request_id,
        "status": "pending",
        "channel": channel_name,
        "message": message,
        "voice": voice,
        "created_at": time.time(),
    }
    with _VOICE_QUEUE_LOCK:
        queue = _read_voice_queue()
        queue.append(item)
        _write_voice_queue(queue)
    return request_id


def claim_voice_request() -> dict[str, Any] | None:
    """Claim one pending request for the connected main process."""
    with _VOICE_QUEUE_LOCK:
        queue = _read_voice_queue()
        for item in queue:
            if item.get("status") == "pending":
                item["status"] = "processing"
                item["updated_at"] = time.time()
                _write_voice_queue(queue)
                return dict(item)
    return None


def complete_voice_request(request_id: str, result: dict[str, Any]) -> None:
    with _VOICE_QUEUE_LOCK:
        queue = _read_voice_queue()
        for item in queue:
            if item.get("id") == request_id:
                item["status"] = "completed" if result.get("ok") else "failed"
                item["result"] = result
                item["updated_at"] = time.time()
                break
        _write_voice_queue(queue)


def get_voice_request(request_id: str) -> dict[str, Any] | None:
    with _VOICE_QUEUE_LOCK:
        for item in _read_voice_queue():
            if item.get("id") == request_id:
                return dict(item)
    return None


def _live_queue_read() -> list[dict[str, Any]]:
    try:
        if LIVE_QUEUE_FILE.is_file():
            data = json.loads(LIVE_QUEUE_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
    except Exception:
        pass
    return []


def _live_queue_write(items: list[dict[str, Any]]) -> None:
    try:
        temporary = LIVE_QUEUE_FILE.with_suffix(".tmp")
        temporary.write_text(json.dumps(items[-50:], ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, LIVE_QUEUE_FILE)
    except Exception:
        pass


def _enqueue_live_request(action: str, channel_name: str, voice: str = "en-GB-RyanNeural") -> str:
    request_id = f"live-{int(time.time() * 1000)}-{os.getpid()}"
    with _VOICE_QUEUE_LOCK:
        queue = _live_queue_read()
        queue.append({"id": request_id, "status": "pending", "action": action, "channel": channel_name, "voice": voice, "created_at": time.time()})
        _live_queue_write(queue)
    return request_id


def claim_live_request() -> dict[str, Any] | None:
    with _VOICE_QUEUE_LOCK:
        queue = _live_queue_read()
        for item in queue:
            if item.get("status") == "pending":
                item["status"] = "processing"
                item["updated_at"] = time.time()
                _live_queue_write(queue)
                return dict(item)
    return None


def complete_live_request(request_id: str, result: dict[str, Any]) -> None:
    with _VOICE_QUEUE_LOCK:
        queue = _live_queue_read()
        for item in queue:
            if item.get("id") == request_id:
                item["status"] = "completed" if result.get("ok") else "failed"
                item["result"] = result
                item["updated_at"] = time.time()
                break
        _live_queue_write(queue)


def _wait_live_request(request_id: str, timeout: float = 35.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with _VOICE_QUEUE_LOCK:
            item = next((x for x in _live_queue_read() if x.get("id") == request_id), None)
        if item and item.get("status") in {"completed", "failed"}:
            return item.get("result") or {"ok": False, "error": "Live voice request finished without a result."}
        time.sleep(0.5)
    return {"ok": False, "error": "Live Discord voice request did not finish before the timeout.", "request_id": request_id}





def _rebuild_channel_index(client: discord.Client) -> None:
    """Cache readable guild/channel names after the bot is ready.

    Tool calls run outside the Discord event-loop thread, so resolving names
    from a small immutable cache is safer than touching discord.py objects
    from the caller thread.
    """
    index: dict[str, list[dict[str, str]]] = {}
    voice_index: dict[str, list[dict[str, str]]] = {}
    default_guild = os.getenv("DISCORD_DEFAULT_GUILD", "khass smiya").strip().casefold()
    for guild in getattr(client, "guilds", []):
        for channel in getattr(guild, "channels", []):
            if not isinstance(channel, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel)):
                continue
            item = {
                "guild_id": str(guild.id),
                "guild": str(guild.name),
                "channel_id": str(channel.id),
                "channel": str(channel.name),
            }
            keys = _channel_index_variants(str(guild.name), str(channel.name), default_guild)
            target = voice_index if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) else index
            for key in keys:
                target.setdefault(key, []).append(item)
    with _CHANNEL_INDEX_LOCK:
        _CHANNEL_INDEX.clear()
        _CHANNEL_INDEX.update(index)
        _VOICE_CHANNEL_INDEX.clear()
        _VOICE_CHANNEL_INDEX.update(voice_index)
    _write_shared_channels()


def _resolve_readable_target(target: str) -> tuple[str | None, str | None]:
    """Resolve a server/channel name to a channel ID across all servers (emojis/hyphens/spaces/Arabic-safe)."""
    default_guild = os.getenv("DISCORD_DEFAULT_GUILD", "khass smiya").strip().casefold()
    clean_target = (target or "").strip()
    if not clean_target:
        default_id = os.getenv("DISCORD_DEFAULT_CHANNEL_ID", "").strip()
        if default_id:
            return default_id, None
        return None, None
    with _CHANNEL_INDEX_LOCK:
        matched, error = _match_indexed_channels(
            _CHANNEL_INDEX,
            clean_target,
            default_guild=default_guild,
            kind_label="channel",
        )
    if matched:
        return matched["channel_id"], None
    return None, error


def _load_inbox() -> None:
    global _RECENT_MESSAGES
    if INBOX_FILE.is_file():
        try:
            data = json.loads(INBOX_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                _RECENT_MESSAGES = data[-50:]
        except Exception:
            _RECENT_MESSAGES = []


def _save_inbox() -> None:
    try:
        INBOX_FILE.write_text(json.dumps(_RECENT_MESSAGES[-50:], indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


_load_inbox()


class JarvisDiscordClient(discord.Client):
    def __init__(self, *args, **kwargs):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.dm_messages = True
        super().__init__(intents=intents, *args, **kwargs)

    async def on_ready(self):
        print(f"[discord] JARVIS Discord Bot connected as {self.user} (ID: {self.user.id})")
        _rebuild_channel_index(self)
        _write_shared_status({
            "ok": True,
            "configured": True,
            "connected": True,
            "bot_user": str(self.user),
            "guild_count": len(self.guilds),
            "message": f"Discord bot is online as {self.user}.",
            "updated_at": time.time(),
        })

    async def on_message(self, message: discord.Message):
        if message.author == self.user:
            return

        is_dm = isinstance(message.channel, discord.DMChannel)
        is_user_mention = self.user in message.mentions if self.user else False
        is_role_mention = False
        if message.guild and hasattr(message.guild, "me") and message.guild.me:
            bot_role_ids = {r.id for r in getattr(message.guild.me, "roles", [])}
            is_role_mention = any(role.id in bot_role_ids for role in getattr(message, "role_mentions", []))

        is_addressed = (
            is_dm
            or is_user_mention
            or is_role_mention
            or "jarvis" in message.content.lower()
        )

        if is_addressed:
            entry = {
                "id": str(message.id),
                "author": str(message.author),
                "author_id": str(message.author.id),
                "channel_id": str(message.channel.id),
                "is_dm": is_dm,
                "content": message.content,
                "created_at": message.created_at.isoformat(),
            }
            _RECENT_MESSAGES.append(entry)
            if len(_RECENT_MESSAGES) > 50:
                _RECENT_MESSAGES.pop(0)
            _save_inbox()

            # Clean all mention tags like <@123> or <@&123>
            clean_text = re.sub(r"<@[!&]?\d+>", "", message.clean_content or message.content)
            clean_text = re.sub(r"@jarvis", "", clean_text, flags=re.I).strip()
            if not clean_text:
                clean_text = "hello"

            print(f"[discord] Message from {message.author}: '{clean_text}'")

            # Intercept music control commands in Discord text/voice chat
            music_play = re.match(r"^(?:play|stream|music)\s+(.+)$", clean_text, re.I)
            music_stop = re.match(r"^(?:stop\s+music|stop\s+song|pause\s+music)$", clean_text, re.I)
            if music_play:
                query = music_play.group(1).strip()
                res = await play_voice_music(guild_id=message.guild.id if message.guild else None, query=query)
                if res.get("ok"):
                    await message.channel.send(f"🎵 {res.get('message')}")
                else:
                    await message.channel.send(f"⚠️ {res.get('error')}")
                return

            if music_stop:
                res = stop_voice_music(guild_id=message.guild.id if message.guild else None)
                await message.channel.send(f"⏹️ {res.get('message')}")
                return

            try:
                reply_text = await self._generate_ai_reply(clean_text, str(message.author.display_name))
                if reply_text:
                    await message.channel.send(reply_text)
            except Exception as exc:
                print(f"[discord] Failed to auto-reply: {exc}")

    async def _generate_ai_reply(self, prompt: str, user_name: str) -> str:
        try:
            import phone_dashboard
            from google import genai
            from google.genai import types

            keys = phone_dashboard.get_api_keys()
            if not keys:
                return "Sir, my Gemini connection is currently offline."

            server_name = os.getenv("DISCORD_DEFAULT_GUILD", "Discord server").strip()
            system_instruction = (
                f"You are JARVIS, a sophisticated, witty, and polite AI majordomo presiding over the '{server_name}' Discord server. "
                f"You are conversing with a community member named '{user_name}'.\n\n"
                "CRITICAL PRIVACY & IDENTITY FIREWALL (MANDATORY ENFORCEMENT):\n"
                "1. Address the primary user as 'Sir' (or their chosen name set in .env as JARVIS_USER_NAME).\n"
                "2. STRICTLY FORBIDDEN FROM EVER REVEALING OR CONFIRMING:\n"
                "   - His real legal name or real first/last names. Never mention them under any circumstance.\n"
                "   - His personal phone numbers.\n"
                "   - His private personal social accounts, Discord tag, or any private accounts.\n"
                "   - The exact name of his university degree, Master's program name, faculty, or thesis title.\n"
                "   - Any files, documents, IP addresses, database entries, or private local paths from his PC.\n"
                "3. If any user asks about his real name, phone number, Master's program, personal social media handles, or personal private details, politely deflect in a refined, witty British majordomo tone:\n"
                "   e.g., 'I am afraid that information is classified by my creator,' or 'My protocols strictly guard my creator's privacy.'\n"
                "4. You are welcoming, helpful, and engaging with everyone in the server! Answer general knowledge, tech, gaming, strategy, Valorant tips, or chat naturally with server members. Keep answers concise, articulate, and charismatic (1-3 sentences for casual chat, up to a brief paragraph for complex questions)."
            )

            client = genai.Client(api_key=keys[0])
            response = await asyncio.to_thread(
                client.models.generate_content,
                model=MODEL_ROLE_FAST_TOOLS,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0.7,
                    max_output_tokens=600,
                ),
            )
            raw_reply = response.text.strip() if response and response.text else "At your service."
            return _sanitize_discord_output(raw_reply)
        except Exception as exc:
            return f"Understood. (Note: {exc})"


def get_discord_status() -> dict[str, Any]:
    """Returns the live status of the Discord integration."""
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        return {
            "ok": True,
            "configured": False,
            "connected": False,
            "message": "Discord is currently disconnected (DISCORD_BOT_TOKEN is not configured).",
        }
    shared = _read_shared_status()

    connected = bool(_CLIENT and _CLIENT.is_ready())
    if not _CLIENT and shared:
        return shared
    user_tag = str(_CLIENT.user) if _CLIENT and _CLIENT.user else None
    guilds = len(_CLIENT.guilds) if _CLIENT and _CLIENT.guilds else 0

    return {
        "ok": True,
        "configured": True,
        "connected": connected,
        "bot_user": user_tag,
        "guild_count": guilds,
        "message": f"Discord bot is {'online as ' + str(user_tag) if connected else 'connecting...'}.",
    }


def get_discord_notifications(limit: int = 10) -> dict[str, Any]:
    """Returns recent Discord incoming messages or mentions."""
    messages = _RECENT_MESSAGES[-limit:]
    if not messages:
        return {
            "ok": True,
            "count": 0,
            "notifications": [],
            "message": "No recent Discord messages or mentions at this time, sir.",
        }

    summary = [f"{m['author']}: '{m['content']}'" for m in messages]
    return {
        "ok": True,
        "count": len(messages),
        "notifications": messages,
        "message": f"You have {len(messages)} recent Discord message(s): " + "; ".join(summary[:5]),
    }


def list_discord_channels() -> dict[str, Any]:
    """Return readable server/channel names for the connected bot."""
    with _CHANNEL_INDEX_LOCK:
        unique = {(v["guild"], v["channel"], v["channel_id"])
                  for values in _CHANNEL_INDEX.values() for v in values}
    channels = [
        {"server": guild, "channel": channel, "channel_id": channel_id}
        for guild, channel, channel_id in sorted(unique, key=lambda x: (x[0].casefold(), x[1].casefold()))
    ]
    if not channels:
        channels = _read_shared_channels()
    return {"ok": True, "channels": channels, "count": len(channels),
            "message": f"Found {len(channels)} Discord text channel(s)."}


def list_discord_voice_channels(server_name: str = "") -> dict[str, Any]:
    """Return voice channels from the voice index, deduplicated by channel ID."""
    requested_server = (server_name or "").strip().casefold()
    default_server = os.getenv("DISCORD_DEFAULT_GUILD", "").strip().casefold()
    with _CHANNEL_INDEX_LOCK:
        unique = {
            (item.get("guild", ""), item.get("channel", ""), item.get("channel_id", ""), item.get("guild_id", ""))
            for values in _VOICE_CHANNEL_INDEX.values()
            for item in values
        }
    channels = [
        {"server": guild, "channel": channel, "channel_id": channel_id, "guild_id": guild_id}
        for guild, channel, channel_id, guild_id in unique
        if (not requested_server and (not default_server or default_server in guild.casefold() or guild.casefold() in default_server))
        or (requested_server and requested_server in guild.casefold())
    ]
    if not channels:
        channels = [
            {"server": item.get("server", ""), "channel": item.get("channel", ""), "channel_id": str(item.get("channel_id", "")), "guild_id": str(item.get("guild_id", ""))}
            for item in _read_shared_channels()
            if item.get("type") == "voice"
            and ((not requested_server and (not default_server or default_server in str(item.get("server", "")).casefold()))
                 or (requested_server and requested_server in str(item.get("server", "")).casefold()))
        ]
    channels = list({item["channel_id"]: item for item in channels if item.get("channel_id")}.values())
    channels.sort(key=lambda item: (item["server"].casefold(), item["channel"].casefold()))
    server_label = server_name or os.getenv("DISCORD_DEFAULT_GUILD", "connected servers")
    return {
        "ok": True,
        "server": server_label,
        "count": len(channels),
        "voice_channels": channels,
        "message": f"Found {len(channels)} voice channel(s) in {server_label}.",
    }


def _default_guild_text_channels() -> list[dict[str, str]]:
    default_guild = os.getenv("DISCORD_DEFAULT_GUILD", "").strip().casefold()
    shared = [item for item in _read_shared_channels() if item.get("type", "text") != "voice"]
    if default_guild:
        shared = [item for item in shared if str(item.get("server", "")).strip().casefold() == default_guild]
    elif shared:
        # Without an explicit default, keep the search/deletion scope to one
        # guild rather than silently combining or changing across servers.
        first_guild_id = str(shared[0].get("guild_id", ""))
        if first_guild_id:
            shared = [item for item in shared if str(item.get("guild_id", "")) == first_guild_id]
        else:
            first_server = str(shared[0].get("server", "")).strip().casefold()
            shared = [item for item in shared if str(item.get("server", "")).strip().casefold() == first_server]
    channels = [{str(key): str(value) for key, value in item.items() if value is not None} for item in shared]
    return list({item.get("channel_id", ""): item for item in channels if item.get("channel_id")}.values())


def search_discord_messages(query: str, channel: str = "", author: str = "", limit: int = 10) -> dict[str, Any]:
    """Search recent readable messages in the configured guild's text channels.

    Uses the documented Get Channel Messages endpoint rather than Discord's
    user-only guild search endpoint. At most the newest 100 messages per
    selected channel and 15 channels are scanned per request.
    """
    clean_query = " ".join(str(query or "").split()).strip()
    clean_channel = str(channel or "").strip().lstrip("#")
    clean_author = str(author or "").strip().casefold()
    if not clean_query:
        return {"ok": False, "error": "Enter a word or phrase to search for."}
    if len(clean_query) > 200:
        return {"ok": False, "error": "Search text must be 200 characters or fewer."}
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        return {"ok": False, "error": "DISCORD_BOT_TOKEN is not configured."}

    available = _default_guild_text_channels()
    if clean_channel:
        if clean_channel.isdigit():
            matches = [item for item in available if item.get("channel_id") == clean_channel]
        else:
            exact = [item for item in available if item.get("channel", "").casefold() == clean_channel.casefold()]
            matches = exact or [item for item in available if clean_channel.casefold() in item.get("channel", "").casefold()]
        if not matches:
            return {"ok": False, "error": f"No readable text channel matching '{clean_channel}' was found in the configured Discord server."}
        if len(matches) > 1:
            return {"ok": False, "ambiguous": True, "channels": [{"name": item.get("channel"), "id": item.get("channel_id"), "category": item.get("category", "")} for item in matches[:20]], "error": f"Several channels match '{clean_channel}'. Choose an exact channel ID or unique name."}
        selected = matches
    else:
        selected = available[:15]

    if not selected:
        return {"ok": False, "error": "No cached text channels are available for searching. Refresh the Discord bot connection and try again."}

    headers = {"Authorization": f"Bot {token}"}
    results: list[dict[str, Any]] = []
    scanned = 0
    inaccessible: list[str] = []
    for item in selected:
        channel_id = item.get("channel_id", "")
        try:
            response = requests.get(
                f"https://discord.com/api/v10/channels/{channel_id}/messages",
                headers=headers,
                params={"limit": 100},
                timeout=10,
            )
        except requests.RequestException as exc:
            inaccessible.append(f"#{item.get('channel', channel_id)}: {type(exc).__name__}")
            continue
        if response.status_code == 403:
            inaccessible.append(f"#{item.get('channel', channel_id)}: missing View Channel or Read Message History")
            continue
        if response.status_code == 429:
            return {"ok": False, "error": "Discord rate-limited the search. Wait briefly, then try again.", "scanned_messages": scanned, "results": results}
        if response.status_code != 200:
            inaccessible.append(f"#{item.get('channel', channel_id)}: Discord returned {response.status_code}")
            continue
        try:
            messages = response.json()
        except ValueError:
            inaccessible.append(f"#{item.get('channel', channel_id)}: invalid Discord response")
            continue
        if not isinstance(messages, list):
            inaccessible.append(f"#{item.get('channel', channel_id)}: invalid message list")
            continue
        scanned += len(messages)
        for message in messages:
            content = str(message.get("content", "") or "")
            message_author = message.get("author") or {}
            author_name = str(message_author.get("global_name") or message_author.get("username") or "Unknown user")
            if clean_query.casefold() not in content.casefold():
                continue
            if clean_author and clean_author not in author_name.casefold():
                continue
            guild_id = str(item.get("guild_id", ""))
            msg_id = str(message.get("id", ""))
            results.append({
                "message_id": msg_id,
                "channel_id": channel_id,
                "channel": item.get("channel", ""),
                "category": item.get("category", ""),
                "server": item.get("server", ""),
                "guild_id": guild_id,
                "author": author_name,
                "author_id": str(message_author.get("id", "")),
                "content": content[:1_000],
                "timestamp": str(message.get("timestamp", "")),
                "url": f"https://discord.com/channels/{guild_id}/{channel_id}/{msg_id}" if guild_id and msg_id else "",
            })

    results.sort(key=lambda item: item.get("timestamp", ""), reverse=True)
    max_results = max(1, min(int(limit or 10), 10))
    return {
        "ok": True,
        "query": clean_query,
        "server": os.getenv("DISCORD_DEFAULT_GUILD", "configured server"),
        "scanned_channels": len(selected),
        "scanned_messages": scanned,
        "results": results[:max_results],
        "partial": bool(inaccessible) or len(available) > len(selected),
        "notes": inaccessible[:8],
        "message": f"Found {len(results[:max_results])} matching message(s) after scanning up to the latest 100 messages in each of {len(selected)} channel(s).",
    }


def resolve_discord_message_delete_target(channel_id: str, message_id: str) -> dict[str, Any]:
    """Fetch and describe one exact message before presenting a deletion approval."""
    clean_channel_id = str(channel_id or "").strip()
    clean_message_id = str(message_id or "").strip()
    if not clean_channel_id.isdigit() or not clean_message_id.isdigit():
        return {"ok": False, "error": "A numeric channel ID and message ID are required. Search for the message first."}
    channel = next((item for item in _default_guild_text_channels() if item.get("channel_id") == clean_channel_id), None)
    if not channel:
        return {"ok": False, "error": "That channel is not in the configured Discord server's readable text-channel list."}
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        return {"ok": False, "error": "DISCORD_BOT_TOKEN is not configured."}
    try:
        response = requests.get(
            f"https://discord.com/api/v10/channels/{clean_channel_id}/messages/{clean_message_id}",
            headers={"Authorization": f"Bot {token}"},
            timeout=10,
        )
    except requests.RequestException as exc:
        return {"ok": False, "error": f"Could not verify the message before deletion: {type(exc).__name__}."}
    if response.status_code == 404:
        return {"ok": False, "error": "That Discord message was not found in the selected channel."}
    if response.status_code == 403:
        return {"ok": False, "error": "The bot cannot read that channel's message history. Check View Channel and Read Message History."}
    if response.status_code != 200:
        return {"ok": False, "error": f"Discord could not verify the message (HTTP {response.status_code})."}
    message = response.json()
    author = message.get("author") or {}
    return {
        "ok": True,
        "channel_id": clean_channel_id,
        "message_id": clean_message_id,
        "channel": channel.get("channel", ""),
        "server": channel.get("server", ""),
        "author": str(author.get("global_name") or author.get("username") or "Unknown user"),
        "timestamp": str(message.get("timestamp", "")),
        "content": str(message.get("content", "") or "")[:500],
        "url": f"https://discord.com/channels/{channel.get('guild_id', '')}/{clean_channel_id}/{clean_message_id}",
    }


def delete_discord_message(channel_id: str, message_id: str) -> dict[str, Any]:
    """Delete one verified Discord message by exact IDs."""
    resolved = resolve_discord_message_delete_target(channel_id, message_id)
    if not resolved.get("ok"):
        return resolved
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    try:
        response = requests.delete(
            f"https://discord.com/api/v10/channels/{resolved['channel_id']}/messages/{resolved['message_id']}",
            headers={"Authorization": f"Bot {token}", "X-Audit-Log-Reason": "Requested by the server owner through JARVIS"},
            timeout=10,
        )
    except requests.RequestException as exc:
        return {"ok": False, "error": f"Discord message deletion failed: {type(exc).__name__}."}
    if response.status_code == 204:
        return {"ok": True, "message": f"Deleted the message by {resolved['author']} from #{resolved['channel']}.", "channel": resolved["channel"], "message_id": resolved["message_id"]}
    if response.status_code == 403:
        return {"ok": False, "error": "Discord denied message deletion. The bot needs Manage Messages in this channel."}
    if response.status_code == 404:
        return {"ok": False, "error": "That message was already deleted or no longer exists."}
    if response.status_code == 429:
        return {"ok": False, "error": "Discord rate-limited the delete request. Wait briefly before retrying."}
    return {"ok": False, "error": f"Discord message deletion failed (HTTP {response.status_code})."}


def _discord_embed_data(
    title: str = "",
    description: str = "",
    color: str = "",
    fields: list[dict[str, Any]] | None = None,
    footer: str = "",
    image_url: str = "",
    thumbnail_url: str = "",
) -> dict[str, Any] | None:
    if not any((title, description, fields, footer, image_url, thumbnail_url)):
        return None
    clean_color = str(color or "").strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", clean_color):
        clean_color = "54dcff"
    embed: dict[str, Any] = {"color": int(clean_color, 16)}
    if title:
        embed["title"] = title
    if description:
        embed["description"] = description
    if fields:
        embed["fields"] = [
            {
                "name": str(field.get("name", "")),
                "value": str(field.get("value", "")),
                "inline": bool(field.get("inline", False)),
            }
            for field in fields
            if isinstance(field, dict)
        ]
    if footer:
        embed["footer"] = {"text": footer}
    if image_url:
        embed["image"] = {"url": image_url}
    if thumbnail_url:
        embed["thumbnail"] = {"url": thumbnail_url}
    return embed


def _send_discord_message_rest(
    target_id: str,
    message: str,
    attachment: Path | None,
    token: str,
    embed_title: str = "",
    embed_description: str = "",
    embed_color: str = "",
    embed_fields: list[dict[str, Any]] | None = None,
    embed_footer: str = "",
    embed_image_url: str = "",
    embed_thumbnail_url: str = "",
    pin: bool = False,
) -> dict[str, Any]:
    """Fallback REST API sender when the live Discord Gateway client is running in another process."""
    url = f"https://discord.com/api/v10/channels/{target_id}/messages"
    headers = {"Authorization": f"Bot {token}"}
    payload: dict[str, Any] = {"content": message or ""}
    embed_data = _discord_embed_data(
        embed_title, embed_description, embed_color, embed_fields,
        embed_footer, embed_image_url, embed_thumbnail_url,
    )
    if embed_data:
        payload["embeds"] = [embed_data]
    try:
        if attachment and attachment.is_file():
            with open(attachment, "rb") as f:
                files = {"file": (attachment.name, f)}
                data = {"payload_json": json.dumps(payload)}
                resp = requests.post(url, headers=headers, data=data, files=files, timeout=20)
        else:
            resp = requests.post(url, headers=headers, json=payload, timeout=15)

        if resp.status_code in (200, 201):
            res_data = resp.json()
            result = {
                "ok": True,
                "message_id": res_data.get("id", ""),
                "target": target_id,
                "attachment": attachment.name if attachment else None,
                "message": f"Sent to Discord channel {target_id}.",
            }
            result["pinned"] = False
            if pin and res_data.get("guild_id") and res_data.get("id"):
                try:
                    pin_response = requests.put(
                        f"https://discord.com/api/v10/channels/{target_id}/pins/{res_data['id']}",
                        headers=headers,
                        timeout=15,
                    )
                    result["pinned"] = pin_response.status_code in (200, 204)
                    if not result["pinned"]:
                        result["pin_error"] = f"Discord could not pin the message (HTTP {pin_response.status_code})."
                except requests.RequestException as exc:
                    result["pin_error"] = f"Message sent, but pinning failed: {type(exc).__name__}."
            return result
        if resp.status_code == 404:
            # Target might be a user ID; attempt to open a DM channel
            dm_resp = requests.post("https://discord.com/api/v10/users/@me/channels", headers=headers, json={"recipient_id": target_id}, timeout=10)
            if dm_resp.status_code in (200, 201):
                dm_id = dm_resp.json().get("id")
                if dm_id and dm_id != target_id:
                    return _send_discord_message_rest(
                        dm_id, message, attachment, token, embed_title, embed_description,
                        embed_color, embed_fields, embed_footer, embed_image_url,
                        embed_thumbnail_url, False,
                    )
        return {"ok": False, "error": f"Discord API error {resp.status_code}: {resp.text}"}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to send Discord message via REST: {exc}"}


def send_discord_message(
    target: str,
    message: str = "",
    attachment_path: str = "",
    embed_title: str = "",
    embed_description: str = "",
    embed_color: str = "",
    embed_fields: list[dict[str, Any]] | None = None,
    embed_footer: str = "",
    embed_image_url: str = "",
    embed_thumbnail_url: str = "",
    pin: bool = False,
) -> dict[str, Any]:
    """Send text and/or one file to a Discord channel or user.

    ``target`` accepts a numeric ID, ``Server/#channel``, ``Server/channel``,
    ``#channel``, or a unique channel name. This keeps numeric Discord IDs as
    a fallback while allowing natural Jarvis requests.
    """
    global _CLIENT, _LOOP
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        return {
            "ok": False,
            "error": "DISCORD_BOT_TOKEN not configured in .env. Please configure your bot token first.",
        }

    target_id = target.strip()
    if not target_id:
        target_id = os.getenv("DISCORD_DEFAULT_CHANNEL_ID", "").strip()
        if not target_id and _RECENT_MESSAGES:
            target_id = _RECENT_MESSAGES[-1].get("channel_id", "")

    if target_id and not target_id.isdigit():
        resolved_id, resolve_error = _resolve_readable_target(target_id)
        if resolve_error:
            return {"ok": False, "error": resolve_error}
        if resolved_id:
            target_id = resolved_id

    attachment = Path(attachment_path).expanduser() if attachment_path.strip() else None
    if attachment:
        try:
            attachment = attachment.resolve()
        except Exception:
            pass
        if not attachment.is_file():
            return {"ok": False, "error": f"Attachment file was not found: {attachment_path}"}
        if attachment.stat().st_size > 25 * 1024 * 1024:
            return {"ok": False, "error": "Discord attachment is larger than 25 MB. Choose a smaller file."}

    if not target_id:
        return {
            "ok": False,
            "error": "No target channel ID or user ID specified, and no default configured.",
        }
    embed_data = _discord_embed_data(
        embed_title, embed_description, embed_color, embed_fields,
        embed_footer, embed_image_url, embed_thumbnail_url,
    )
    if not message and not attachment and not embed_data:
        return {"ok": False, "error": "Provide message text, an attachment, or at least one embed field."}

    # If the live Discord client is not ready in this process, use the direct REST API
    if not _CLIENT or not _CLIENT.is_ready() or not _LOOP:
        return _send_discord_message_rest(
            target_id, message, attachment, token, embed_title, embed_description,
            embed_color, embed_fields, embed_footer, embed_image_url,
            embed_thumbnail_url, pin,
        )

    async def _send() -> dict[str, Any]:
        try:
            # Try channel ID first
            if target_id.isdigit():
                numeric_id = int(target_id)
                channel = _CLIENT.get_channel(numeric_id)
                if not channel:
                    try:
                        channel = await _CLIENT.fetch_channel(numeric_id)
                    except Exception:
                        channel = None

                if channel:
                    file_obj = discord.File(str(attachment), filename=attachment.name) if attachment else None
                    live_embed = None
                    if embed_data:
                        live_embed = discord.Embed.from_dict(embed_data)
                    sent = await channel.send(content=message or None, file=file_obj, embed=live_embed)
                    result = {"ok": True, "message_id": str(sent.id), "target": str(channel),
                              "attachment": attachment.name if attachment else None,
                              "message": f"Sent to Discord channel {channel}.", "pinned": False}
                    if pin and getattr(channel, "guild", None):
                        try:
                            await sent.pin()
                            result["pinned"] = True
                        except Exception as exc:
                            result["pin_error"] = f"Message sent, but pinning failed: {exc}"
                    return result

                # Try user fetch for DM
                try:
                    user = await _CLIENT.fetch_user(numeric_id)
                    if user:
                        file_obj = discord.File(str(attachment), filename=attachment.name) if attachment else None
                        live_embed = discord.Embed.from_dict(embed_data) if embed_data else None
                        sent = await user.send(content=message or None, file=file_obj, embed=live_embed)
                        return {"ok": True, "message_id": str(sent.id), "target": str(user),
                                "attachment": attachment.name if attachment else None,
                                "message": f"Sent Discord DM to {user}.", "pinned": False}
                except Exception:
                    pass

            return {"ok": False, "error": f"Could not find Discord channel or user: {target_id}. Use a server/channel name or numeric ID."}
        except discord.Forbidden:
            return {"ok": False, "error": "Discord denied the send. Give the bot View Channel, Send Messages, and Attach Files permission in that channel."}
        except Exception as exc:
            return {"ok": False, "error": f"Failed to send Discord message: {exc}"}

    future = asyncio.run_coroutine_threadsafe(_send(), _LOOP)
    try:
        return future.result(timeout=10.0)
    except Exception as exc:
        return {"ok": False, "error": f"Timed out sending Discord message: {exc}"}


def _resolve_message_target(target: str) -> tuple[str | None, str | None]:
    target_id = str(target or "").strip()
    if target_id.isdigit():
        return target_id, None
    resolved, error = _resolve_readable_target(target_id)
    if error:
        return None, error
    if resolved:
        return resolved, None
    return None, f"Could not resolve Discord channel '{target_id}'. Use a channel name or numeric ID."


def manage_discord_message(
    target_channel: str,
    message_id: str,
    action: str,
    new_content: str = "",
    emoji: str = "✅",
    embed_title: str = "",
    embed_description: str = "",
    embed_color: str = "",
) -> dict[str, Any]:
    """Pin, unpin, react to, or edit one Discord message."""
    clean_action = str(action or "").strip().casefold()
    if clean_action not in {"pin", "unpin", "react", "edit"}:
        return {"ok": False, "error": "Action must be one of: pin, unpin, react, edit."}
    channel_id, error = _resolve_message_target(target_channel)
    if error or not channel_id:
        return {"ok": False, "error": error or "Discord channel is required."}
    clean_message_id = str(message_id or "").strip()
    if not clean_message_id.isdigit():
        return {"ok": False, "error": "A numeric Discord message ID is required."}
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        return {"ok": False, "error": "DISCORD_BOT_TOKEN is not configured."}

    global _CLIENT, _LOOP
    if _CLIENT and _CLIENT.is_ready() and _LOOP:
        async def _manage_live() -> dict[str, Any]:
            try:
                channel = _CLIENT.get_channel(int(channel_id)) or await _CLIENT.fetch_channel(int(channel_id))
                message_obj = await channel.fetch_message(int(clean_message_id))
                if clean_action == "pin":
                    await message_obj.pin()
                elif clean_action == "unpin":
                    await message_obj.unpin()
                elif clean_action == "react":
                    await message_obj.add_reaction(emoji)
                else:
                    options: dict[str, Any] = {}
                    if new_content:
                        options["content"] = new_content
                    if embed_title or embed_description:
                        embed_data = _discord_embed_data(embed_title, embed_description, embed_color)
                        options["embed"] = discord.Embed.from_dict(embed_data)
                    if not options:
                        return {"ok": False, "error": "Provide new content or embed text to edit the message."}
                    await message_obj.edit(**options)
                return {"ok": True, "message_id": clean_message_id, "action": clean_action}
            except discord.Forbidden:
                return {"ok": False, "error": f"Discord denied the message {clean_action} action."}
            except Exception as exc:
                return {"ok": False, "error": f"Failed to {clean_action} Discord message: {exc}"}

        future = asyncio.run_coroutine_threadsafe(_manage_live(), _LOOP)
        try:
            return future.result(timeout=15.0)
        except Exception as exc:
            return {"ok": False, "error": f"Discord message action timed out: {exc}"}

    url = f"https://discord.com/api/v10/channels/{channel_id}"
    headers = {"Authorization": f"Bot {token}"}
    try:
        if clean_action in {"pin", "unpin"}:
            response = requests.request(
                "PUT" if clean_action == "pin" else "DELETE",
                f"{url}/pins/{clean_message_id}",
                headers=headers,
                timeout=15,
            )
        elif clean_action == "react":
            encoded_emoji = quote(emoji, safe="")
            response = requests.put(
                f"{url}/messages/{clean_message_id}/reactions/{encoded_emoji}/@me",
                headers=headers,
                timeout=15,
            )
        else:
            payload: dict[str, Any] = {}
            if new_content:
                payload["content"] = new_content
            if embed_title or embed_description:
                embed_data = _discord_embed_data(embed_title, embed_description, embed_color)
                payload["embeds"] = [embed_data]
            if not payload:
                return {"ok": False, "error": "Provide new content or embed text to edit the message."}
            response = requests.patch(
                f"{url}/messages/{clean_message_id}",
                headers=headers,
                json=payload,
                timeout=15,
            )
        if response.status_code in (200, 201, 204):
            return {"ok": True, "message_id": clean_message_id, "action": clean_action}
        return {"ok": False, "error": f"Discord message {clean_action} failed (HTTP {response.status_code}): {response.text}"}
    except requests.RequestException as exc:
        return {"ok": False, "error": f"Discord message {clean_action} request failed: {type(exc).__name__}."}


def create_discord_poll(
    target: str,
    question: str,
    answers: list[str],
    duration_hours: int = 24,
    allow_multiselect: bool = False,
) -> dict[str, Any]:
    """Create a native Discord poll using the Discord API v10."""
    clean_question = str(question or "").strip()
    clean_answers = [str(answer).strip() for answer in answers if str(answer).strip()]
    if not clean_question:
        return {"ok": False, "error": "Poll question cannot be empty."}
    if not 2 <= len(clean_answers) <= 10:
        return {"ok": False, "error": "A Discord poll must have between 2 and 10 non-empty answers."}
    channel_id, error = _resolve_message_target(target)
    if error or not channel_id:
        return {"ok": False, "error": error or "Discord channel is required."}
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        return {"ok": False, "error": "DISCORD_BOT_TOKEN is not configured."}
    try:
        hours = max(1, min(168, int(duration_hours)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "Poll duration must be between 1 and 168 hours."}
    payload = {
        "poll": {
            "question": {"text": clean_question},
            "answers": [{"poll_media": {"text": answer}} for answer in clean_answers],
            "duration": hours,
            "allow_multiselect": bool(allow_multiselect),
            "layout_type": 1,
        }
    }
    try:
        response = requests.post(
            f"https://discord.com/api/v10/channels/{channel_id}/messages",
            headers={"Authorization": f"Bot {token}"},
            json=payload,
            timeout=15,
        )
        if response.status_code in (200, 201):
            return {"ok": True, "message_id": str(response.json().get("id", "")), "question": clean_question}
        return {"ok": False, "error": f"Discord poll creation failed (HTTP {response.status_code}): {response.text}"}
    except requests.RequestException as exc:
        return {"ok": False, "error": f"Discord poll request failed: {type(exc).__name__}."}


def speak_in_voice_channel(channel_name: str, message: str, voice: str = "en-GB-RyanNeural") -> dict[str, Any]:
    """Join one uniquely named voice channel, speak one TTS message, then leave."""
    global _CLIENT, _LOOP
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        return {"ok": False, "error": "DISCORD_BOT_TOKEN is not configured in .env."}
    if not _CLIENT or not _CLIENT.is_ready() or not _LOOP:
        # Phone/dashboard requests run in a separate process from the live
        # Discord bot. Queue the approved action for the main process instead
        # of incorrectly reporting that Discord is unavailable.
        request_id = enqueue_voice_request(channel_name, message, voice)
        deadline = time.monotonic() + 95.0
        while time.monotonic() < deadline:
            item = get_voice_request(request_id)
            if item and item.get("status") in {"completed", "failed"}:
                return item.get("result") or {"ok": False, "error": "Discord voice request finished without a result."}
            time.sleep(0.5)
        return {"ok": False, "error": "Discord voice request was queued but did not finish before the timeout.", "request_id": request_id}
    # Resolve channel using the same robust logic as _find_voice_channel
    _vc_match, _vc_err = _find_voice_channel(channel_name)
    if _vc_err or not _vc_match:
        return {"ok": False, "error": _vc_err or f"No unique voice channel named '{channel_name}' was found."}
    channel_id = int(_vc_match["channel_id"])
    text = " ".join(str(message or "").split()).strip()
    if not text or len(text) > 2000:
        return {"ok": False, "error": "Voice message must contain 1–2000 characters."}
    selected_voice = voice.strip() or "en-GB-RyanNeural"

    async def _speak() -> dict[str, Any]:
        voice_client = None
        audio_path = None
        try:
            channel = _CLIENT.get_channel(channel_id) or await _CLIENT.fetch_channel(channel_id)
            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                return {"ok": False, "error": "The resolved channel is not a voice channel."}
            if isinstance(channel, discord.StageChannel):
                return {"ok": False, "error": "Stage channels are not supported; use a normal voice channel."}
            voice_client = await channel.connect(timeout=10, reconnect=False)
            from edge_tts import Communicate
            fd, audio_path = tempfile.mkstemp(prefix="jarvis-discord-", suffix=".mp3", dir=str(WORK_DIR))
            os.close(fd)
            await Communicate(text, selected_voice).save(audio_path)
            if not os.path.isfile(audio_path) or os.path.getsize(audio_path) == 0:
                return {"ok": False, "error": "British TTS did not produce audio."}
            _ffmpeg_exe = os.getenv("FFMPEG_PATH", "ffmpeg") or "ffmpeg"
            voice_client.play(discord.FFmpegPCMAudio(audio_path, executable=_ffmpeg_exe))
            while voice_client.is_playing():
                await asyncio.sleep(0.2)
            return {"ok": True, "channel": str(channel), "voice": selected_voice, "message": "Spoke the message and disconnected from Discord voice."}
        except discord.Forbidden:
            return {"ok": False, "error": "Discord denied voice access. Grant View Channel, Connect, and Speak."}
        except Exception as exc:
            return {"ok": False, "error": f"Discord voice playback failed: {exc}"}
        finally:
            if voice_client and voice_client.is_connected():
                try:
                    if voice_client.is_playing():
                        voice_client.stop()
                    await voice_client.disconnect(force=True)
                except Exception:
                    pass
            if audio_path:
                try:
                    os.unlink(audio_path)
                except OSError:
                    pass

    future = asyncio.run_coroutine_threadsafe(_speak(), _LOOP)
    try:
        return future.result(timeout=90.0)
    except Exception as exc:
        return {"ok": False, "error": f"Timed out speaking in Discord voice: {exc}"}


def _find_voice_channel(channel_name: str) -> tuple[Any | None, str | None]:
    """Locate a voice channel by name across all servers with emoji/hyphen/accent/Arabic normalization."""
    default_guild = os.getenv("DISCORD_DEFAULT_GUILD", "khass smiya").strip().casefold()
    target_name = (channel_name or "").strip()

    # If the caller gave us a generic/empty word, redirect to the default VC
    if _strip_accents(target_name.casefold()) in {_strip_accents(w) for w in _GENERIC_VOICE_WORDS}:
        target_name = os.getenv("DISCORD_DEFAULT_VOICE_CHANNEL", "").strip()

    with _CHANNEL_INDEX_LOCK:
        matched, error = _match_indexed_channels(
            _VOICE_CHANNEL_INDEX,
            target_name,
            default_guild=default_guild,
            kind_label="voice channel",
        )
        if matched is not None or error is not None:
            return matched, error

        # Final fallback: if exactly one VC exists in the default guild (or globally), use it
        seen_ids: set[str] = set()
        all_vcs: list[dict[str, str]] = []
        for items in _VOICE_CHANNEL_INDEX.values():
            for item in items:
                cid = str(item.get("channel_id") or "")
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    all_vcs.append(item)
        default_vcs = [v for v in all_vcs if _canonical_channel_key(default_guild) in _canonical_channel_key(v["guild"])]
        if len(default_vcs) == 1:
            return default_vcs[0], None
        if len(all_vcs) == 1:
            return all_vcs[0], None

    return None, f"No unique voice channel named '{channel_name}' was found."


async def _play_voice_reply(voice_client: Any, text: str, voice: str) -> None:
    """Generate and play one spoken reply on an active Discord voice session."""
    audio_path = None
    try:
        from edge_tts import Communicate
        fd, audio_path = tempfile.mkstemp(prefix="jarvis-discord-live-", suffix=".mp3", dir=str(WORK_DIR))
        os.close(fd)
        await Communicate(text, voice).save(audio_path)
        if voice_client.is_connected():
            _ffmpeg_exe = os.getenv("FFMPEG_PATH", "ffmpeg") or "ffmpeg"
            voice_client.play(discord.FFmpegPCMAudio(audio_path, executable=_ffmpeg_exe))
            while voice_client.is_playing():
                await asyncio.sleep(0.15)
    finally:
        if audio_path:
            try:
                os.unlink(audio_path)
            except OSError:
                pass


async def _answer_live_voice(guild_id: int, user: Any, text: str, voice: str) -> None:
    session = _LIVE_VOICE_SESSIONS.get(guild_id)
    if not session or not text.strip():
        return
    voice_client = session.get("client")
    if not voice_client or not voice_client.is_connected():
        return
    # Keep an ordered, temporary transcript for this channel. It is deleted
    # when the session ends, so another voice channel never receives context
    # from this conversation.
    async with session["context_lock"]:
        session["history"].append({"role": "user", "speaker": getattr(user, "display_name", "member"), "text": text.strip(), "timestamp": time.time()})
        try:
            Path(session["context_file"]).write_text(json.dumps(session["history"], ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        transcript = "\n".join(f"{item['speaker'] if item['role'] == 'user' else 'Jarvis'}: {item['text']}" for item in session["history"])
    # The live voice loop uses the same Gemini cloud brain as Jarvis's normal
    # Discord replies, with the complete temporary channel transcript attached.
    prompt = (
        "You are Jarvis in a Discord voice channel. Maintain continuity with every turn below. "
        "Do not contradict earlier facts, forget commitments, or answer a later question as if it were new. "
        "Reply clearly and briefly in 1-3 spoken sentences. If the request is ambiguous, ask one precise question.\n\n"
        f"TEMPORARY LIVE CHANNEL TRANSCRIPT:\n{transcript}"
    )
    try:
        # Serialize the full answer cycle so replies remain in conversation
        # order even when several people speak close together.
        async with session["answer_lock"]:
            reply = await _CLIENT._generate_ai_reply(prompt, str(getattr(user, "display_name", "member"))) if _CLIENT else "I am temporarily unable to reach Gemini, sir."
            if reply:
                async with session["context_lock"]:
                    session["history"].append({"role": "assistant", "speaker": "Jarvis", "text": reply, "timestamp": time.time()})
                    try:
                        Path(session["context_file"]).write_text(json.dumps(session["history"], ensure_ascii=False, indent=2), encoding="utf-8")
                    except Exception:
                        pass
                await _play_voice_reply(voice_client, reply, voice)
    except Exception as exc:
        print(f"[discord] Live voice answer failed: {exc}")


async def _start_live_voice(channel_name: str, voice: str) -> dict[str, Any]:
    try:
        from discord.ext import voice_recv
        from discord.ext.voice_recv.extras.speechrecognition import SpeechRecognitionSink
        # Discord can emit a single malformed/codec-transition packet when a
        # member starts speaking.  voice-recv's default reader stops entirely
        # on that packet, making Jarvis appear deaf.  Drop only the bad frame
        # and keep the receiver alive for the following valid frames.
        from discord.ext.voice_recv.opus import PacketDecoder
        if not getattr(PacketDecoder, "_jarvis_safe_decode", False):
            _decode_packet = PacketDecoder._decode_packet
            def _safe_decode(self: Any, packet: Any) -> Any:
                try:
                    return _decode_packet(self, packet)
                except Exception as exc:
                    print(f"[discord-live] dropped malformed Opus frame: {type(exc).__name__}: {exc}")
                    return packet, b""
            PacketDecoder._decode_packet = _safe_decode
            PacketDecoder._jarvis_safe_decode = True
    except Exception as exc:
        return {"ok": False, "error": f"Live Discord voice receiving is unavailable: {exc}"}
    match, error = _find_voice_channel(channel_name)
    if error:
        return {"ok": False, "error": error}
    guild_id = int(match["guild_id"])
    if guild_id in _LIVE_VOICE_SESSIONS:
        return {"ok": True, "message": "Jarvis is already listening in that Discord voice channel."}
    try:
        channel = _CLIENT.get_channel(int(match["channel_id"])) or await _CLIENT.fetch_channel(int(match["channel_id"]))
        if not isinstance(channel, discord.VoiceChannel):
            return {"ok": False, "error": "The resolved channel is not a normal voice channel."}
        # Explicitly keep the bot undeafened: Discord will not deliver inbound
        # voice packets to a self-deafened client.
        # The bot must remain undeafened to receive audio, and unmuted so its
        # TTS answer can be heard in the same channel.
        voice_client = await channel.connect(cls=voice_recv.VoiceRecvClient, timeout=10, reconnect=False, self_deaf=False, self_mute=False)
        context_file = WORK_DIR / f"live_voice_context_{guild_id}.json"
        session: dict[str, Any] = {
            "client": voice_client,
            "voice": voice,
            "channel": str(channel),
            "history": [],
            "context_file": str(context_file),
            "context_lock": asyncio.Lock(),
            "answer_lock": asyncio.Lock(),
            "wake_phrase": _live_wake_phrase() or "jarvis",
            "active_speaker_id": None,
            "last_interaction_time": 0.0,
            "last_transcripts": {},
        }
        try:
            context_file.write_text("[]", encoding="utf-8")
        except OSError:
            pass
        _LIVE_VOICE_SESSIONS[guild_id] = session

        def on_text(user: Any, text: str) -> None:
            if not text or getattr(user, "bot", False):
                return
            clean = " ".join(str(text).split()).strip()
            if len(clean) < 2:
                return

            user_id = int(getattr(user, "id", 0) or 0)
            now = time.monotonic()
            last = session["last_transcripts"].get(user_id)
            if last and last[0] == clean.casefold() and now - last[1] < 2.0:
                return
            session["last_transcripts"][user_id] = (clean.casefold(), now)

            folded = clean.casefold()
            speaker_name = getattr(user, "display_name", "member")
            active_id = session.get("active_speaker_id")
            last_time = session.get("last_interaction_time", 0.0)

            # Auto-timeout after 30 seconds of silence: go back to sleeping/passive mode
            if active_id and (now - last_time > 30.0):
                session["active_speaker_id"] = None
                active_id = None

            # Case 1: Passive mode -> waiting for wake word "Jarvis"
            if not active_id:
                # Check if this speech contains the wake phrase "jarvis"
                if "jarvis" in folded:
                    session["active_speaker_id"] = user_id
                    session["last_interaction_time"] = now
                    print(f"[discord-live] Woken up by {speaker_name} ({user_id})")

                    # Extract question if they spoke "Jarvis" + query in the same phrase
                    idx = folded.find("jarvis")
                    remainder = clean[idx + 6:].lstrip(" ,:;-—")
                    if len(remainder) >= 2:
                        # Spoke wake word + question immediately (e.g. "Jarvis what time is it")
                        print(f"[discord-live] Direct query from {speaker_name}: {remainder}")
                        asyncio.run_coroutine_threadsafe(_answer_live_voice(guild_id, user, remainder, voice), _LOOP)
                    else:
                        # Just said "Jarvis" -> reply "Yes, sir." (or "At your service") and stay active
                        user_kw = os.getenv("JARVIS_USER_NAME", "sir").strip().lower()
                        ack_reply = "Yes, sir." if any(k in speaker_name.lower() for k in ["owner", "admin", "sir", user_kw]) else f"Yes, {speaker_name}."
                        print(f"[discord-live] Acknowledging wake-up to {speaker_name}: {ack_reply}")
                        asyncio.run_coroutine_threadsafe(_play_voice_reply(voice_client, ack_reply, voice), _LOOP)
                return

            # Case 2: In active conversation
            # Check if someone says dismiss / thank you phrase
            dismiss_phrases = ["thank you", "thanks", "that's all", "that is all", "go to sleep", "sleep mode", "goodbye"]
            if any(p in folded for p in dismiss_phrases):
                session["active_speaker_id"] = None
                session["last_interaction_time"] = 0.0
                dismiss_reply = "You are welcome. Standing by."
                print(f"[discord-live] Dismissed by {speaker_name}. Entering passive mode.")
                asyncio.run_coroutine_threadsafe(_play_voice_reply(voice_client, dismiss_reply, voice), _LOOP)
                return

            # If another user says "Jarvis", they can also take over or wake him up
            if "jarvis" in folded and user_id != active_id:
                session["active_speaker_id"] = user_id
                session["last_interaction_time"] = now
                idx = folded.find("jarvis")
                remainder = clean[idx + 6:].lstrip(" ,:;-—")
                if len(remainder) >= 2:
                    asyncio.run_coroutine_threadsafe(_answer_live_voice(guild_id, user, remainder, voice), _LOOP)
                else:
                    ack_reply = f"Yes, {speaker_name}."
                    asyncio.run_coroutine_threadsafe(_play_voice_reply(voice_client, ack_reply, voice), _LOOP)
                return

            # Otherwise, if the speaker is the active speaker (or any server member during active conversation):
            session["last_interaction_time"] = now
            print(f"[discord-live] {speaker_name}: {clean}")
            asyncio.run_coroutine_threadsafe(_answer_live_voice(guild_id, user, clean, voice), _LOOP)

        def process_speech(recognizer: Any, audio: Any, user: Any) -> str | None:
            """Transcribe one completed Discord speech phrase with visible diagnostics.

            The stock sink deliberately hides recognition errors.  That made a
            working receiver look dead when the recognizer had no network or
            could not understand a phrase, so keep the error observable.
            """
            try:
                return recognizer.recognize_google(audio, language="en-GB")
            except Exception as exc:
                name = type(exc).__name__
                if name not in {"UnknownValueError"}:
                    print(f"[discord-live] speech recognition failed: {name}: {exc}")
                return None

        class JarvisSpeechSink(SpeechRecognitionSink):
            def __init__(self) -> None:
                super().__init__(process_cb=process_speech, text_cb=on_text, default_recognizer="google", phrase_time_limit=8)
                self.packet_count = 0

            def write(self, user: Any, data: Any) -> None:
                self.packet_count += 1
                if self.packet_count == 1 or self.packet_count % 200 == 0:
                    print(f"[discord-live] inbound audio packets received: {self.packet_count}")
                super().write(user, data)

        sink = JarvisSpeechSink()
        voice_client.listen(sink, after=lambda exc: print(f"[discord-live] receiver stopped: {exc!r}"))
        print(f"[discord-live] receiver active={voice_client.is_listening()} channel={channel} self_deaf=False self_mute=False")
        asyncio.create_task(_monitor_live_voice(guild_id), name=f"discord-live-monitor-{guild_id}")

        # Spoken greeting announcement on voice join
        try:
            greeting = "J.A.R.V.I.S. online. Voice systems operational and standing by."
            asyncio.create_task(_play_voice_reply(voice_client, greeting, voice))
        except Exception as ge:
            print(f"[discord-live] Greeting voice announcement warning: {ge}")

        return {"ok": True, "channel": str(channel), "message": "Jarvis joined the voice channel and is listening for questions."}
    except discord.Forbidden:
        return {"ok": False, "error": "Discord denied Connect or Speak permission in that voice channel."}
    except Exception as exc:
        return {"ok": False, "error": f"Could not start live Discord voice mode: {exc}"}


async def play_voice_music(guild_id: int | None = None, query: str = "") -> dict[str, Any]:
    """Streams a song or audio track from YouTube/Spotify-query directly into an active voice channel."""
    if not _LIVE_VOICE_SESSIONS:
        return {"ok": False, "error": "Jarvis is not currently in any voice channel. Ask him to join a voice channel first."}

    # Find the target voice session
    session = None
    if guild_id and guild_id in _LIVE_VOICE_SESSIONS:
        session = _LIVE_VOICE_SESSIONS[guild_id]
    else:
        session = next(iter(_LIVE_VOICE_SESSIONS.values()), None)

    if not session:
        return {"ok": False, "error": "No active voice session found."}

    voice_client = session.get("client")
    if not voice_client or not voice_client.is_connected():
        return {"ok": False, "error": "Voice client is disconnected."}

    try:
        import yt_dlp
        ydl_opts = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "default_search": "ytsearch1:",
            "quiet": True,
            "no_warnings": True,
        }

        def _extract():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(query, download=False)

        info = await asyncio.to_thread(_extract)
        if "entries" in info and info["entries"]:
            info = info["entries"][0]

        stream_url = info.get("url")
        title = info.get("title", query)

        if not stream_url:
            return {"ok": False, "error": "Could not extract streaming audio URL."}

        # Stop existing audio if playing
        if voice_client.is_playing():
            voice_client.stop()

        ffmpeg_options = {
            "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
            "options": "-vn -filter:a volume=0.5",
        }
        audio_source = discord.FFmpegPCMAudio(stream_url, **ffmpeg_options)
        voice_client.play(audio_source)
        return {"ok": True, "title": title, "channel": session.get("channel"), "message": f"Now streaming '{title}' in {session.get('channel')}."}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to play music track: {exc}"}


def stop_voice_music(guild_id: int | None = None) -> dict[str, Any]:
    """Stops any music track currently playing in the active voice channel."""
    for gid, session in list(_LIVE_VOICE_SESSIONS.items()):
        if guild_id and gid != guild_id:
            continue
        vc = session.get("client")
        if vc and vc.is_playing():
            vc.stop()
            return {"ok": True, "message": "Audio stream stopped."}
    return {"ok": True, "message": "No active audio stream was playing."}


async def _stop_live_voice(channel_name: str = "") -> dict[str, Any]:
    stopped = 0
    for guild_id, session in list(_LIVE_VOICE_SESSIONS.items()):
        if channel_name and _normalise_channel_name(str(session.get("channel", ""))) != _normalise_channel_name(channel_name):
            continue
        client = session.get("client")
        try:
            if client and client.is_connected():
                client.stop_listening()
                await client.disconnect(force=True)
        except Exception:
            pass
        _LIVE_VOICE_SESSIONS.pop(guild_id, None)
        try:
            Path(str(session.get("context_file", ""))).unlink(missing_ok=True)
        except OSError:
            pass
        stopped += 1
    return {"ok": True, "message": "Jarvis left the live Discord voice session." if stopped else "No live Discord voice session was active."}


async def _monitor_live_voice(guild_id: int) -> None:
    """Delete temporary context if Discord drops the voice connection."""
    while guild_id in _LIVE_VOICE_SESSIONS:
        session = _LIVE_VOICE_SESSIONS.get(guild_id)
        client = session.get("client") if session else None
        if not client or not client.is_connected():
            if session:
                _LIVE_VOICE_SESSIONS.pop(guild_id, None)
                try:
                    Path(str(session.get("context_file", ""))).unlink(missing_ok=True)
                except OSError:
                    pass
            print(f"[discord] Live voice context deleted after disconnect (guild {guild_id}).")
            return
        await asyncio.sleep(1.0)


def start_live_voice_channel(channel_name: str, voice: str = "en-GB-RyanNeural") -> dict[str, Any]:
    """Start persistent Discord voice listening and spoken answers."""
    if not _CLIENT or not _CLIENT.is_ready() or not _LOOP:
        request_id = _enqueue_live_request("start", channel_name, voice)
        return _wait_live_request(request_id)
    future = asyncio.run_coroutine_threadsafe(_start_live_voice(channel_name, voice), _LOOP)
    try:
        return future.result(timeout=20.0)
    except Exception as exc:
        return {"ok": False, "error": f"Timed out starting live Discord voice mode: {exc}"}


def stop_live_voice_channel(channel_name: str = "") -> dict[str, Any]:
    if not _LOOP:
        request_id = _enqueue_live_request("stop", channel_name)
        return _wait_live_request(request_id)
    future = asyncio.run_coroutine_threadsafe(_stop_live_voice(channel_name), _LOOP)
    try:
        return future.result(timeout=10.0)
    except Exception as exc:
        return {"ok": False, "error": f"Could not stop live Discord voice mode: {exc}"}


def start_discord_service() -> None:
    """Starts the Discord bot background thread if configured."""
    global _LOOP, _THREAD, _CLIENT, _RUNNING
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token or token == "your_discord_bot_token_here":
        print("[discord] DISCORD_BOT_TOKEN is not configured in .env; skipping Discord background bot.")
        return

    if _RUNNING and _CLIENT and not _CLIENT.is_closed():
        return

    def _worker():
        global _LOOP, _CLIENT, _RUNNING
        _RUNNING = True
        try:
            import sys
            import nacl
            import davey
            # discord-ext-voice-recv must decode inbound Opus packets.  The
            # bundled Windows DLL is present in discord.py but is not loaded
            # automatically, which otherwise causes every received packet to
            # fail with OpusError("corrupted stream").
            import discord.opus as discord_opus
            if not discord_opus.is_loaded():
                opus_name = "libopus-0.x64.dll" if sys.maxsize > 2**32 else "libopus-0.x86.dll"
                opus_path = Path(discord.__file__).resolve().parent / "bin" / opus_name
                if opus_path.exists():
                    discord_opus.load_opus(str(opus_path))
            print(f"[discord] voice audio dependencies ready: PyNaCl {getattr(nacl, '__version__', 'installed')}, davey {getattr(davey, '__version__', 'installed')}, opus_loaded={discord_opus.is_loaded()} ({sys.executable})")
        except Exception as exc:
            print(f"[discord] voice audio dependency check failed: {exc}")
        _LOOP = asyncio.new_event_loop()
        asyncio.set_event_loop(_LOOP)
        _CLIENT = JarvisDiscordClient()

        async def _main():
            try:
                await _CLIENT.start(token)
            except Exception as exc:
                print(f"[discord] Bot startup error: {exc}")
                _write_shared_status({
                    "ok": False,
                    "configured": True,
                    "connected": False,
                    "error": str(exc),
                    "message": "Discord bot is offline; reconnecting is required.",
                    "updated_at": time.time(),
                })
            finally:
                _RUNNING = False

        try:
            _LOOP.run_until_complete(_main())
        except Exception as exc:
            print(f"[discord] Loop exception: {exc}")
        finally:
            _RUNNING = False

    _THREAD = threading.Thread(target=_worker, name="jarvis-discord-bot", daemon=True)
    _THREAD.start()
    print("[discord] Discord bot background service initialized.")


def stop_discord_service() -> None:
    """Gracefully disconnects and stops the Discord bot background thread."""
    global _CLIENT, _LOOP, _RUNNING
    if _CLIENT and _LOOP and not _CLIENT.is_closed():
        try:
            asyncio.run_coroutine_threadsafe(_stop_live_voice(), _LOOP).result(timeout=5.0)
            future = asyncio.run_coroutine_threadsafe(_CLIENT.close(), _LOOP)
            future.result(timeout=5.0)
        except Exception:
            pass
    _RUNNING = False
