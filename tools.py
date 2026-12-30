"""Local tool declarations and modular facade for Jarvis.

Refactored from monolithic 6,200+ line tools.py into domain-specific modules:
- tools_system.py : Hardware specs, audio volume, app discovery, steam games, window detection
- tools_vision.py : Screenshots, vision OCR, screen analysis, phone translation
- tools_web.py    : Web searches, weather, pricing, GitHub, system commands, deep reasoning
- tools_files.py  : Approved paths, safe files, code editing, git workspaces, memory
- tools_social.py : WhatsApp, Discord, Instagram, contacts, phone alerts & companion calls
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

import android_manager
import app_navigator
import discord_service
import whatsapp_manager
from config import (
    BROWSER_PATH,
    FILE_ROOTS,
    MODEL_ROLE_FAST_TOOLS,
    MODEL_ROLE_PRO,
    MODEL_ROLE_VISION,
    PHONE_TOKEN,
    get_api_keys as get_config_api_keys,
)

load_dotenv()

# Re-export all symbols from domain modules for complete backward-compatibility
from tools_system import (
    APPLICATIONS,
    PACKAGED_APPLICATIONS,
    adjust_system_volume,
    close_application,
    get_active_window,
    get_current_time,
    get_system_specs,
    get_system_status,
    launch_application,
    launch_discovered_app,
    launch_steam_game,
    list_available_apps,
    media_control,
    mute_system_volume,
    refresh_shortcut_index,
    search_installed_apps,
    search_steam_games,
    _build_application_index,
    _preferred_browser,
    _start_menu_roots,
    _steam_games,
    _steam_library_roots,
)

from tools_vision import (
    SCREENSHOTS_DIR,
    analyze_screen,
    inspect_screen_selection_or_cursor,
    take_screenshot,
    translate_phone_screen,
)

from tools_web import (
    _github_command,
    _public_search_results,
    check_product_price,
    deep_reasoning,
    get_background_command_status,
    get_weather,
    github_repo,
    github_search,
    open_url,
    run_allowed_command,
    run_background_command,
    save_research_report,
    search_web,
)

from tools_files import (
    DEFAULT_FILE_ROOT,
    EXCLUDED_DIRECTORIES,
    EXCLUDED_FILENAMES,
    MAX_FILE_BYTES,
    MAX_RESULTS,
    PROJECT_ROOT,
    WORK_DIR,
    _approved_roots,
    _iter_safe_files,
    _resolve_approved_path,
    _safe_text_file,
    apply_code_edit,
    check_phone_inbox,
    diagnose_project,
    get_stored_memories,
    list_files,
    manage_file,
    manage_file_batch,
    open_file,
    prepare_attachment,
    prepare_project_change,
    prepare_self_update,
    read_pdf_document,
    read_text_file,
    recall_memory,
    remember_fact,
    remove_memory,
    search_files,
)

from tools_social import (
    ALERTS_FILE,
    CONTACTS_FILE,
    NTFY_TOPIC,
    _VALORANT_WATCHER,
    _ValorantStateWatcher,
    _normalize_phone_number,
    _read_contacts,
    _send_whatsapp_via_android,
    _write_contacts,
    call_user,
    check_discord_messages,
    draft_social_post,
    get_clipboard_text,
    get_discord_status,
    get_selected_text,
    list_contacts,
    list_discord_channels,
    save_contact,
    scan_social_inboxes,
    schedule_daily_social_scan,
    schedule_phone_call,
    search_riot_friends,
    send_discord_message,
    send_phone_chat_attachment,
    send_phone_chat_message,
    send_phone_notification,
    send_whatsapp_message,
    set_clipboard_text,
    set_phone_timer,
    speak_discord_voice_channel,
    start_discord_live_voice,
    stop_discord_live_voice,
    valorant_tactical_copilot,
    valorant_is_running,
)

AUDIT_LOG = WORK_DIR / "jarvis-audit.jsonl"
PERMISSION_AUDIT_LOG = WORK_DIR / "jarvis-permissions.jsonl"
PENDING_CONFIRMATIONS_FILE = Path(
    os.environ.get("JARVIS_PENDING_CONFIRMATIONS_FILE") or WORK_DIR / "pending_confirmations.json"
).expanduser().resolve()
RESEARCH_REPORTS_DIR = DEFAULT_FILE_ROOT / "outputs"

_AUDIT_OUTCOMES = {"ok", "partial", "not_found", "bad_args", "tool_error", "awaiting_approval", "denied", "expired", "no_effect", "blocked"}
_VOICE_TRANSCRIPT_CTX: ContextVar[str] = ContextVar("jarvis_voice_transcript", default="")


@contextmanager
def voice_task_context(transcript: str):
    token = _VOICE_TRANSCRIPT_CTX.set(" ".join(str(transcript or "").split())[:500])
    try:
        yield
    finally:
        _VOICE_TRANSCRIPT_CTX.reset(token)
_AUDIT_REDACTIONS = (
    (re.compile(r"(?i)\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"(?i)\b(?:sk-|gsk_)[A-Za-z0-9_-]{16,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bAKIA[A-Z0-9]{16}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\b(?:gh[pousr]_|xox[baprs]-)[A-Za-z0-9_-]{20,}\b"), "[REDACTED_KEY]"),
    (
        re.compile(
            r"(?i)\b(api[_ -]?keys?|secret|access[_-]?token|refresh[_-]?token|confirmation[_-]?token|password|authorization|credential)\b(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)([?&](?:key|token|api_key|access_token)=)[^&\s]+"), r"\1[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED_TOKEN]"),
)


def _audit_outcome(result: dict[str, Any]) -> str:
    if result.get("confirmation_required") or result.get("awaiting_approval"):
        return "awaiting_approval"
    if result.get("outcome") == "no_effect":
        return "no_effect"
    if result.get("partial") or result.get("outcome") == "partial":
        return "partial"
    if result.get("permission_denied") or str(result.get("decision", "")).lower() in {"denied", "rejected"}:
        return "denied"

    error = str(result.get("error", "") or "")
    lowered = error.lower()
    if result.get("blocked") or any(
        cue in lowered
        for cue in (
            "security violation",
            "security rejection",
            "security audit violation",
            "access denied",
            "protected",
            "محمي",
            "خارج المجلدات",
        )
    ):
        return "blocked"
    if "expired" in lowered or ("confirmation" in lowered and "missing" in lowered):
        return "expired"
    if result.get("not_found") or re.search(r"\bnot found\b|\bno such file\b|\bdoes not exist\b|\bno running .+ found\b", lowered):
        return "not_found"
    if re.search(r"\binvalid (?:argument|parameter|input)\b|\bmissing required\b|\brequired (?:argument|parameter|field)\b|\bmust provide\b|\bprovide\b|\bnot valid json\b", lowered):
        return "bad_args"
    if result.get("ok", True):
        return "ok"
    return "tool_error"


def _safe_audit_error(result: dict[str, Any], outcome: str) -> str:
    if outcome in {"ok", "awaiting_approval", "no_effect"}:
        return ""
    error = str(result.get("error") or result.get("message") or "").replace("\x00", "")
    for pattern, replacement in _AUDIT_REDACTIONS:
        error = pattern.sub(replacement, error)
    return error[:200]


def _write_tool_audit(
    name: str,
    result: dict[str, Any],
    started: float,
    arguments: dict[str, Any] | None = None,
) -> None:
    try:
        AUDIT_LOG.parent.mkdir(exist_ok=True)
        outcome = _audit_outcome(result)
        if outcome not in _AUDIT_OUTCOMES:
            outcome = "tool_error"
        record: dict[str, Any] = {
            "timestamp": dt.datetime.now().astimezone().isoformat(),
            "tool": name,
            "ok": result.get("ok", True),
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "outcome": outcome,
            "error": _safe_audit_error(result, outcome),
        }
        voice_transcript = _VOICE_TRANSCRIPT_CTX.get()
        if voice_transcript:
            record["voice_transcript"] = voice_transcript
            record["call_args"] = _safe_permission_arguments(arguments or {})
        with AUDIT_LOG.open("a", encoding="utf-8") as log:
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass

TOOL_DECLARATIONS = [

    {

        "function_declarations": [

            {"name": "get_current_time", "description": "Get the local date and time."},

            {"name": "get_system_specs", "description": "Get basic local machine specifications."},

            {

                "name": "get_system_status",

                "description": "Get a concise read-only view of CPU, memory, disk, battery, and top CPU processes.",

            },

            {

                "name": "get_jarvis_diagnostics",

                "description": "Show recent Jarvis tool activity, failures, latency, and audio/session health. Read-only.",

            },

            {

                "name": "search_web",

                "description": "Search the web for real-time information, news, game updates, facts, and answers.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {
                        "query": {"type": "STRING", "description": "The search query to look up on the web."},
                        "recency": {"type": "STRING", "description": "Optional freshness filter: 'auto' (default), 'day', 'week', 'month', 'year', or 'any'. Use 'week' or 'month' for current news, releases, prices, and recent events."},
                    },

                    "required": ["query"],

                },

            },

            {

                "name": "github_search",

                "description": "Search GitHub repositories, issues, pull requests, or code using the user's authenticated GitHub account. Read-only.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "query": {"type": "STRING", "description": "GitHub search terms."},

                        "kind": {"type": "STRING", "enum": ["repos", "issues", "prs", "code"], "description": "What to search."},

                        "limit": {"type": "INTEGER", "description": "Maximum results, capped at 20."},

                    },

                    "required": ["query"],

                },

            },

            {

                "name": "github_repo",

                "description": "Read details, files, issues, or pull requests from a GitHub repository. Read-only.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "repository": {"type": "STRING", "description": "Repository in owner/name format."},

                        "action": {"type": "STRING", "enum": ["details", "issues", "pulls", "files"], "description": "Read-only repository action."},

                        "path": {"type": "STRING", "description": "Optional file path for the files action."},

                    },

                    "required": ["repository"],

                },

            },

            {

                "name": "get_weather",

                "description": "Get real-time weather, temperature, and wind speed for any city in the world.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {"city": {"type": "STRING", "description": "City name, e.g. Casablanca, Paris, New York."}},

                    "required": ["city"],

                },

            },

            {

                "name": "check_product_price",

                "description": "Check current prices, available discounts, stock, and hardware specs for any product in a specific store.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "product": {"type": "STRING", "description": "Product name (e.g. 'RTX 4070', 'iPhone 16 Pro', 'Logitech G Pro X')."},

                        "store": {"type": "STRING", "description": "Target store or website (e.g. 'Amazon', 'BestBuy', 'Electroplanet', 'Marjane')."},

                        "specs": {"type": "STRING", "description": "Desired hardware specifications or variant (e.g. '12GB VRAM', '256GB', 'Wireless')."},

                    },

                    "required": ["product"],

                },

            },

            {

                "name": "send_whatsapp_message",

                "description": "Send a WhatsApp text or attach one file to a friend by name or phone number. When attachment_path is provided, send the file itself and do not fall back to text-only.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "recipient": {"type": "STRING", "description": "Friend's name (e.g. 'Hamza') or phone number with country code (e.g. '+1234...')."},

                        "message": {"type": "STRING", "description": "The text message to send."},

                        "phone_number": {"type": "STRING", "description": "Optional phone number if known."},

                        "auto_send": {"type": "BOOLEAN", "description": "Whether to automatically send the message (default: True)."},

                        "attachment_path": {"type": "STRING", "description": "Optional exact local path to a file under an approved Jarvis folder. The file is uploaded to WhatsApp with the message as caption."},

                    },

                    "required": ["recipient", "message"],

                },

            },

            {

                "name": "save_contact",

                "description": "Save or update a friend's phone number in Jarvis's address book for fast WhatsApp messaging.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "name": {"type": "STRING", "description": "Friend's name (e.g. 'Hamza', 'Aymane', 'Mom')."},

                        "phone_number": {"type": "STRING", "description": "Phone number with country code (e.g. '+1234567890')."},

                    },

                    "required": ["name", "phone_number"],

                },

            },

            {

                "name": "list_contacts",

                "description": "List all saved friends and phone numbers in Jarvis's address book.",

            },

            {

                "name": "check_whatsapp_notifications",

                "description": "Check for new or unread WhatsApp messages and notifications on your phone. Returns who messaged and message previews.",

            },

            {

                "name": "read_whatsapp_chat",

                "description": "Read recent conversation messages from a WhatsApp chat with a contact (e.g. 'Hamza' or 'Dad') on your phone. Summarizes recent exchanges.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "contact": {"type": "STRING", "description": "Friend or contact name (e.g. 'Hamza', 'Dad') or phone number."},

                        "max_messages": {"type": "INTEGER", "description": "Maximum number of recent messages to read (default: 10)."},

                    },

                    "required": ["contact"],

                },

            },

            {

                "name": "open_whatsapp_chat",

                "description": "Open the WhatsApp chat screen on your phone for a specific contact without sending any message.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "contact": {"type": "STRING", "description": "Friend or contact name (e.g. 'Hamza', 'Dad') or phone number."},

                    },

                    "required": ["contact"],

                },

            },

            {

                "name": "play_whatsapp_voice_note",

                "description": "Play a received WhatsApp voice note directly into Sir's headset using ffplay. Can specify contact name or plays the latest.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "contact": {"type": "STRING", "description": "Optional contact name (e.g. 'Hamza') or leave empty for the latest voice note received."},

                    },

                },

            },

            {

                "name": "transcribe_whatsapp_voice_note",

                "description": "Transcribe and summarize a received WhatsApp voice note into text. Understands Darija, French, Arabic, and English.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "contact": {"type": "STRING", "description": "Optional contact name (e.g. 'Hamza') or leave empty for the latest voice note received."},

                    },

                },

            },

            {

                "name": "stop_whatsapp_voice_note",

                "description": "Stop playback of the currently playing WhatsApp voice note in Sir's headset.",

            },

            {

                "name": "delete_whatsapp_voice_note",

                "description": "Delete downloaded WhatsApp voice note(s) from disk to free up space. Can delete a specific contact's voice note, the latest, or all.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "contact": {"type": "STRING", "description": "Optional contact name (e.g. 'Hamza') or empty for the latest."},

                        "delete_all": {"type": "BOOLEAN", "description": "Set to true to delete all downloaded voice notes."},

                    },

                },

            },

            {

                "name": "send_whatsapp_voice_note",

                "description": "Synthesize and send an authentic WhatsApp PTT voice note (audio message with waveform) to a contact or phone number.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "contact": {"type": "STRING", "description": "Contact name (e.g. 'Hamza') or phone number with country code."},

                        "text": {"type": "STRING", "description": "The exact message you want Jarvis to speak in the voice note."},

                        "voice": {"type": "STRING", "description": "Optional voice identifier (e.g. 'en-GB-RyanNeural', 'ar-MA-JamalNeural', 'fr-FR-HenriNeural'). Auto-detected if omitted."},

                    },

                    "required": ["contact", "text"],

                },

            },

            {
                "name": "manage_whatsapp_vip",

                "description": "Add or remove a contact from the WhatsApp VIP alerts list for immediate prioritized notifications.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "contact": {"type": "STRING", "description": "Contact name or phone number."},

                        "action": {"type": "STRING", "description": "'add' to add to VIPs, or 'remove' to remove from VIPs."},

                    },

                    "required": ["contact"],
                },

            },

            {
                    "name": "get_whatsapp_group_digest",
                    "description": "Read-only university WhatsApp group digest. Summarizes only isolated watched-group academic announcements and saved study files with Gemini; never OpenRouter.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "group_name": {"type": "STRING", "description": "Optional watched group name or JID."},
                            "hours": {"type": "INTEGER", "description": "Look-back window in hours (default 24)."},
                        },
                        "required": [],
                    },
            },
            {
                    "name": "manage_whatsapp_watched_groups",
                    "description": "List, watch, or unwatch read-only university WhatsApp groups.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "action": {"type": "STRING", "enum": ["list", "watch", "unwatch"], "description": "List available groups or change watch state."},
                            "group_name": {"type": "STRING", "description": "Group name or exact JID."},
                        },
                        "required": [],
                    },
            },
            {
                    "name": "inspect_whatsapp_study_image",
                    "description": "Inspect a saved WhatsApp university image with Gemini Vision only, extracting exam tables, affichage text, or TD exercises.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "group_name": {"type": "STRING", "description": "Optional group folder name."},
                            "image_name": {"type": "STRING", "description": "Optional image filename substring."},
                            "question": {"type": "STRING", "description": "Specific visible-content question."},
                        },
                        "required": [],
                    },
            },

            {

                "name": "send_telegram_message",

                "description": "Send a verified message to the user's own locked Telegram DM (when target is empty) OR to an owner-indexed Telegram group by group name or numeric chat_id (e.g. target='الدراسة' or target='-5504497269'). Use list_telegram_groups first if unsure of the group name. Never claims success unless Telegram returns a verified message_id.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "message": {"type": "STRING", "description": "Text to send to Telegram."},
                        "target": {"type": "STRING", "description": "Optional Telegram group name or numeric chat_id (leave empty to send to Sir's private Telegram DM)."},

                    },

                    "required": ["message"],

                },

            },

            {

                "name": "list_telegram_groups",

                "description": "List all Telegram groups that JARVIS knows about and is allowed to send messages to.",

                "parameters": {"type": "OBJECT", "properties": {}},

            },

            {

                "name": "show_desktop_card",

                "description": (
                    "Display a sleek modern floating HUD card on Sir's Windows desktop right next to JARVIS Pet. "
                    "Use ONLY when Sir explicitly asks to show something in a desktop card, starts a Pomodoro/timer/stopwatch in a card, "
                    "or asks for an interactive MCQ quiz, checklist, code snippet, links list, flashcard, or summary card on screen. "
                    "IMPORTANT: For multi-question MCQ quizzes (e.g. 5 MCQ questions), ALWAYS call show_desktop_card ONCE with card_type='quiz' and the full 'questions' array — NEVER spam multiple separate flashcard calls! "
                    "Supports card_type: 'note' | 'summary' | 'checklist' | 'pomodoro' | 'timer' | 'stopwatch' | 'code' | 'links' | 'flashcard' | 'quiz'."
                ),

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "title": {"type": "STRING", "description": "Short clear card header (e.g. 'جلسة بومودورو', 'اختبار ميكانيك (5 أسئلة)', 'قائمة المراجعة')."},

                        "content": {"type": "STRING", "description": "Body text for note/summary/code cards, question front for single flashcard, or optional subtitle for timer/stopwatch."},

                        "card_type": {
                            "type": "STRING",
                            "description": "One of: 'note', 'summary', 'checklist', 'pomodoro', 'timer', 'stopwatch', 'code', 'links', 'flashcard', 'quiz'. Use 'quiz' for any multi-question MCQ set.",
                        },

                        "items": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"},
                            "description": "List of interactive checkable task items when card_type='checklist'.",
                        },

                        "links": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"},
                            "description": "List of 'Label | https://...' items when card_type='links'.",
                        },

                        "questions": {
                            "type": "ARRAY",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "question": {"type": "STRING", "description": "Question text."},
                                    "options": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "2 to 4 answer choices."},
                                    "correct_index": {"type": "INTEGER", "description": "0-based index of the correct option."},
                                    "explanation": {"type": "STRING", "description": "Short 1-line explanation shown after answering."},
                                },
                                "required": ["question", "options", "correct_index"],
                            },
                            "description": "Full list of MCQ questions inside ONE interactive quiz card when card_type='quiz'.",
                        },

                        "answer": {
                            "type": "STRING",
                            "description": "Back-side answer text when card_type='flashcard'.",
                        },

                        "language": {
                            "type": "STRING",
                            "description": "Optional programming language label (e.g. 'python', 'bash') when card_type='code'.",
                        },

                        "duration_minutes": {
                            "type": "NUMBER",
                            "description": "Countdown length in minutes when card_type='pomodoro' (default 25) or 'timer' (default 5).",
                        },

                        "auto_close_seconds": {
                            "type": "NUMBER",
                            "description": "Optional auto-dismiss timeout in seconds (0 = stay until Sir closes it).",
                        },

                    },

                    "required": ["title"],

                },

            },

            {

                "name": "dismiss_desktop_card",

                "description": "Close one floating desktop HUD card by card_id, or close all active cards when card_id='all'.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "card_id": {"type": "STRING", "description": "Card ID to dismiss, or 'all' (default)."},

                    },

                },

            },

            {

                "name": "list_desktop_cards",

                "description": (
                    "Check the LIVE ground-truth list of currently open floating desktop HUD cards, including remaining Pomodoro/timer time, "
                    "checked/remaining checklist items, and MCQ quiz score/mistakes. Set include_archived=true to also inspect recently closed cards "
                    "so Sir can reopen yesterday's checklist with all checkmarks intact. ALWAYS call this before saying whether any card is open."
                ),

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "include_archived": {
                            "type": "BOOLEAN",
                            "description": "Set true to also list previously closed cards saved in archive.",
                        },

                    },

                },

            },

            {

                "name": "update_desktop_card",

                "description": (
                    "Update an already-open floating desktop card in place OR restore a previously closed card from archive: "
                    "check_item / uncheck_item (by task name or 1-based number like '3' or 'الثالثة'), add_items, remove_item, "
                    "append_content, control a timer/Pomodoro (pause, resume, extend, start_break, start_focus, reset), "
                    "or set restore_query (e.g. 'قائمة المراجعة' or 'last') to reopen a closed card with all its previous checkmarks intact."
                ),

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "card_id": {"type": "STRING", "description": "Optional card ID (leave empty to auto-target the matching open card)."},

                        "check_item": {"type": "STRING", "description": "Task text OR 1-based task number/ordinal (e.g. '3', 'الثالثة', or task title) to mark DONE ✓."},

                        "uncheck_item": {"type": "STRING", "description": "Task text OR 1-based task number to mark NOT DONE."},

                        "add_items": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "New tasks to append to an open checklist card."},

                        "remove_item": {"type": "STRING", "description": "Task text or number to remove from an open checklist card."},

                        "restore_query": {"type": "STRING", "description": "Reopen a previously closed card from archive by title/keyword or 'last' (keeps all checkmarks!)."},

                        "append_content": {"type": "STRING", "description": "Extra text line(s) to append to an open note/summary card."},

                        "timer_action": {"type": "STRING", "description": "Optional timer/Pomodoro action: pause | resume | extend | start_break | start_focus | reset."},

                        "add_minutes": {"type": "NUMBER", "description": "Duration in minutes for extend/start_break/start_focus."},

                    },

                },

            },

            {

                "name": "unishare_manager",

                "description": (
                    "Manage Sir's UniShare university platform (unishare.page — FST Tangier v1.9.1) local automation. "
                    "STRICT HONESTY CONTRACT: ALWAYS report exact counts from the tool output (`published`, `already_published`, `rejected`, `failed`, `quarantined_count`, `missing_catalog_suggestions`, and `remaining_in_folder`). "
                    "NEVER claim full completion if any file failed, was skipped, was quarantined to `_UniShare_En_Attente` (e.g. S2/S4 or missing modules), or remains in a next batch — explicitly list missing modules so Sir can add them to UniShare. "
                    "Never guess or hardcode old filiere/subject slugs (like mip/ge-gm/mipc) — always inspect live slugs via 'list_catalog' first when editing or unsure. "
                    "Modules with `shared_group` auto-appear in all sibling filieres on UniShare — upload ONCE under one primary filiere, never duplicate. "
                    "Keep titles clean and academic (never include student/note-taker names or raw filenames). Actions: "
                    "'list_catalog' reads live public.filieres & public.subjects (filter by cycle_id, specialization_id, semester_id, query); "
                    "'plan_folder' scans a local folder (Magic Bytes + live Supabase SHA-256 & text_hash dedup + catalog classification), saves a numbered plan (#1..#N), and displays ONE interactive card on desktop (read-only); "
                    "'show_plan' reads the saved bulk upload plan; "
                    "'edit_plan_item' edits item #N (title, subject_id, specialization_id, semester_id, category, status) validating exact (specialization_id, semester_id, subject_id) triple and updates the desktop card; "
                    "'publish_plan' publishes approved plan items directly to Local Backup + Google Drive + Supabase (ONLY on Sir's explicit confirmation!); "
                    "'review_pending' runs smart read-only AI moderation on pending Supabase uploads; "
                    "'apply_review' applies Sir's explicit approve/reject decision on a pending Supabase resource; "
                    "'check_pending' runs zero-token local inspection; "
                    "'archive_approved' backs up and archives approved staged Supabase files to Drive; "
                    "'status' checks readiness."
                ),

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "action": {
                            "type": "STRING",
                            "description": "One of: 'list_catalog' | 'plan_folder' | 'show_plan' | 'edit_plan_item' | 'publish_plan' | 'review_pending' | 'apply_review' | 'check_pending' | 'archive_approved' | 'status'.",
                        },

                        "cycle_id": {
                            "type": "STRING",
                            "description": "For list_catalog: optional cycle filter ('deust' | 'licence' | 'master').",
                        },

                        "query": {
                            "type": "STRING",
                            "description": "For list_catalog: optional search keyword across module IDs/names (e.g. 'solides', 'analyse', 'algo').",
                        },

                        "author_name": {
                            "type": "STRING",
                            "description": "For publish_plan: optional author_name override (defaults to 'UniShare').",
                        },

                        "folder_path": {
                            "type": "STRING",
                            "description": "For plan_folder: local folder path (or folder name on Desktop/Documents).",
                        },

                        "item_number": {
                            "type": "INTEGER",
                            "description": "For edit_plan_item: 1-based item number (#N) from the plan.",
                        },

                        "item_numbers": {
                            "type": "ARRAY",
                            "items": {"type": "INTEGER"},
                            "description": "For publish_plan: optional explicit list of item numbers to publish (e.g. [1,2,3,6]).",
                        },

                        "exclude_numbers": {
                            "type": "ARRAY",
                            "items": {"type": "INTEGER"},
                            "description": "For publish_plan: optional item numbers to skip (e.g. [7]).",
                        },

                        "mode": {
                            "type": "STRING",
                            "description": "For publish_plan: 'ready' (default) or 'all_non_rejected'.",
                        },

                        "plan_status": {
                            "type": "STRING",
                            "description": "For edit_plan_item: optional new status ('ready' | 'needs_review' | 'rejected').",
                        },

                        "resource_id": {
                            "type": "STRING",
                            "description": "For apply_review: exact Supabase resource UUID.",
                        },

                        "decision": {
                            "type": "STRING",
                            "description": "For apply_review: 'approve' or 'reject'.",
                        },

                        "title": {"type": "STRING", "description": "Optional corrected title (apply_review or edit_plan_item)."},

                        "category": {"type": "STRING", "description": "Optional corrected category: courses | td | exams | youtube."},

                        "specialization_id": {"type": "STRING", "description": "Optional corrected filiere slug from public.filieres."},

                        "semester_id": {"type": "STRING", "description": "Optional corrected semester (S1..S6)."},

                        "subject_id": {"type": "STRING", "description": "Optional corrected module slug from public.subjects."},

                        "min_files": {
                            "type": "INTEGER",
                            "description": "Minimum approved files threshold for archive_approved unless force=true (default 50).",
                        },

                        "force": {
                            "type": "BOOLEAN",
                            "description": "For archive_approved: run immediately even if fewer than min_files are ready.",
                        },

                        "dry_run": {
                            "type": "BOOLEAN",
                            "description": "Preview archive_approved or publish_plan without modifying Drive or Supabase.",
                        },

                        "limit": {
                            "type": "INTEGER",
                            "description": "Optional max rows/files to process in one run.",
                        },

                    },

                    "required": ["action"],

                },

            },

            {

                "name": "send_telegram_file",

                "description": (
                    "Stage a PIN-protected delivery of a local file from an already-granted PC folder to Sir's locked Telegram chat "
                    "(TELEGRAM_ALLOWED_CHAT_ID only, up to 20 MB). NEVER sends the file immediately: first verifies folder_policy read access "
                    "(strictly refusing ungranted or protected folders), then sends a 2-minute PIN confirmation card to Telegram. "
                    "Use whenever Sir asks JARVIS to send him a PC file (e.g. 'أرسل لي ملف دعاء', 'send me the file', 'أرسله لي')."
                ),

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "path": {"type": "STRING", "description": "Exact path or filename (e.g. 'Desktop/دعاء.txt' or 'دعاء') inside a granted folder."},

                        "caption": {"type": "STRING", "description": "Optional short caption for the file."},

                    },

                    "required": ["path"],

                },

            },

            {

                "name": "tv_control",

                "description": (
                    "Control Sir's local Android Smart TV over Wi-Fi/LAN (ADB + UPnP DLNA). "
                    "Use for ANY TV request: playing a specific YouTube video or kids cartoon on the TV (`action='play_youtube'`, `target='<search query or YouTube URL>'`), "
                    "skipping a YouTube TV ad (`action='skip_ad'`), adjusting TV volume (`action='set_volume'`, `value='0..100'` or `action='key'`, `key='volume_up'/'volume_down'/'mute'`), "
                    "pressing remote buttons (`action='key'`, `key='power'/'sleep'/'wake'/'home'/'back'/'up'/'down'/'left'/'right'/'ok'/'play_pause'/'next'/'prev'/'menu'/'source'`), "
                    "opening TV apps (`action='open_app'`, `target='YouTube'/'Netflix'/'VLC'/'IPTV'/'Browser'/'Settings'`), "
                    "casting a local PC video/image/audio file from a granted folder to the TV (`action='cast_media'`, `target='<file path>'`), "
                    "typing ASCII text (`action='type'`, `value='<text>'`), or checking TV status/apps (`action='status'`/`'apps'`)."
                ),

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "action": {
                            "type": "STRING",
                            "description": "One of: status, apps, key, set_volume, open_app, play_youtube, skip_ad, open_url, type, cast_media, stop_cast.",
                        },
                        "target": {
                            "type": "STRING",
                            "description": "YouTube search query or URL (for play_youtube), app name (for open_app), URL (for open_url), or local PC file path (for cast_media).",
                        },
                        "key": {
                            "type": "STRING",
                            "description": "Remote button name for action='key' (power, sleep, wake, home, back, up, down, left, right, ok, volume_up, volume_down, mute, play_pause, next, prev, menu, source).",
                        },
                        "value": {
                            "type": "STRING",
                            "description": "Volume number 0-100 (for set_volume) or ASCII text (for type).",
                        },
                        "repeat": {
                            "type": "INTEGER",
                            "description": "Optional repeat count (1-15) for action='key' (e.g. volume_up repeat=5).",
                        },

                    },

                    "required": ["action"],

                },

            },

            {

                "name": "send_discord_message",

                "description": "Send a text message or image/file to a Discord server channel or user DM. Target may be a channel name, Server/#channel, or numeric ID. Default server is 'khass smiya'. Leave blank for the default server channel.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "target": {"type": "STRING", "description": "Discord channel or user target, e.g. 'annonces', 'Salle de réunion', or 'khass smiya/annonces'. Default server is khass smiya."},
                        "message": {"type": "STRING", "description": "Optional message text; may be omitted when sending an embed."},
                        "attachment_path": {"type": "STRING", "description": "Optional exact local path to one image/file to attach."},
                        "embed_title": {"type": "STRING", "description": "Optional embed title."},
                        "embed_description": {"type": "STRING", "description": "Optional embed description."},
                        "embed_color": {"type": "STRING", "description": "Optional six-digit hex embed color, such as #54dcff."},
                        "embed_fields": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
                            "name": {"type": "STRING"},
                            "value": {"type": "STRING"},
                            "inline": {"type": "BOOLEAN"},
                        }}, "description": "Optional list of embed fields with name, value, and inline."},
                        "embed_footer": {"type": "STRING", "description": "Optional embed footer text."},
                        "embed_image_url": {"type": "STRING", "description": "Optional image URL for the embed."},
                        "embed_thumbnail_url": {"type": "STRING", "description": "Optional thumbnail URL for the embed."},
                        "pin": {"type": "BOOLEAN", "description": "Pin the sent message when the target is a guild channel."},

                    },

                    "required": [],

                },

            },

            {

                "name": "list_discord_channels",

                "description": "List the connected bot's Discord servers and channels. Default server is khass smiya.",

                "parameters": {"type": "OBJECT", "properties": {}},

            },

            {
                "name": "get_discord_server_overview",
                "description": "Read the configured Discord server structure: text and voice channels, categories, and custom roles. Read-only; does not change the server.",
                "parameters": {"type": "OBJECT", "properties": {}},
            },

            {
                "name": "search_discord_messages",
                "description": "Search recent messages in readable text channels of the configured Discord server. Scans at most the newest 100 messages in each of up to 15 channels. Use when asked to find a Discord message; return channel, author, time, and link. This is read-only.",
                "parameters": {"type": "OBJECT", "properties": {
                    "query": {"type": "STRING", "description": "Word or phrase to find in message text."},
                    "channel": {"type": "STRING", "description": "Optional channel name or exact channel ID."},
                    "author": {"type": "STRING", "description": "Optional author name filter."},
                    "limit": {"type": "INTEGER", "description": "Maximum results, 1 to 10 (default 10)."},
                }, "required": ["query"]},
            },

            {
                "name": "list_discord_voice_channels",
                "description": "List voice channels only in the configured Discord server and return their exact count. Use this for questions such as how many voice channels exist or what they are called. Do not infer this from the text-channel list.",
                "parameters": {"type": "OBJECT", "properties": {"server": {"type": "STRING", "description": "Optional server name. Leave blank for the configured default server."}}},
            },

            {
                "name": "speak_discord_voice_channel",
                "description": "VOICE ONLY (not a text post): when the user says join, enter, speak, say aloud, or voice in Discord, use this tool. Join one Discord voice channel, speak one British-style TTS message aloud, then disconnect. Default server is 'khass smiya', default voice channel is 'Salle de réunion'.",
                "parameters": {"type": "OBJECT", "properties": {"channel": {"type": "STRING", "description": "Voice channel name, e.g. 'Salle de réunion', or 'khass smiya/Salle de réunion'. Leave empty to use the default voice channel."}, "message": {"type": "STRING", "description": "The exact sentence to speak."}, "voice": {"type": "STRING", "description": "Optional Edge TTS voice; default en-GB-RyanNeural."}}, "required": ["channel", "message"]},
            },

            {
                "name": "start_discord_live_voice",
                "description": "Join a Discord voice channel and keep listening for spoken questions, answering each one aloud with Jarvis until stop_discord_live_voice is called. Default server is 'khass smiya' (default channel 'Salle de réunion').",
                "parameters": {"type": "OBJECT", "properties": {"server_and_channel": {"type": "STRING", "description": "Voice channel name, e.g. 'Salle de réunion', or 'khass smiya/Salle de réunion'. Leave empty to use default."}, "voice": {"type": "STRING", "description": "Optional Edge TTS voice; default en-GB-RyanNeural."}}, "required": ["server_and_channel"]},
            },
            {
                "name": "stop_discord_live_voice",
                "description": "Leave Jarvis's active Discord live voice session.",
                "parameters": {"type": "OBJECT", "properties": {"server_and_channel": {"type": "STRING", "description": "Optional server/channel to stop. Default is current active session."}}},
            },

            {
                "name": "check_discord_messages",

                "description": "Check recent Discord incoming messages, mentions, or DMs.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "limit": {"type": "INTEGER", "description": "Maximum number of messages to check (default: 10)."},

                    },

                },

            },

            {

                "name": "get_discord_status",

                "description": "Get the connection and login status of the Jarvis Discord bot.",

            },

            {

                "name": "search_riot_friends",

                "description": "Search your Riot Games / Valorant friend list for a friend, or inspect who is online.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "friend_name": {"type": "STRING", "description": "Friend's Riot name or tag to search for, or leave blank to list all online friends."},

                    },

                },

            },

            {
                "name": "get_clipboard_text",
                "description": "Read the current plain-text Windows clipboard. Read-only; returns at most 8,000 characters so Jarvis can relay or analyse exactly what is copied.",
                "parameters": {"type": "OBJECT", "properties": {}},
            },
            {
                "name": "set_clipboard_text",
                "description": "Write or copy text directly to the Windows PC clipboard.",
                "parameters": {"type": "OBJECT", "properties": {"text": {"type": "STRING", "description": "Text to set onto PC clipboard."}}, "required": ["text"]},
            },
            {
                "name": "get_selected_text",
                "description": "Extract highlighted or selected text from the active screen/window (e.g. mouse-selected or highlighted text).",
                "parameters": {"type": "OBJECT", "properties": {}},
            },
            {
                "name": "send_phone_chat_message",
                "description": "Send a text message from Jarvis into the user's private phone Chat conversation.",
                "parameters": {"type": "OBJECT", "properties": {"message": {"type": "STRING", "description": "Text to place in the phone chat."}}, "required": ["message"]},
            },
            {
                "name": "send_phone_chat_attachment",
                "description": "Send one approved local photo, image, video, PDF, document, or other file into the user's private phone Chat conversation. Requires one confirmation before the file is copied to the private transfer queue.",
                "parameters": {"type": "OBJECT", "properties": {"path": {"type": "STRING", "description": "Exact local path to the approved file."}, "caption": {"type": "STRING", "description": "Optional caption to show with the attachment."}}, "required": ["path"]},
            },
            {
                "name": "send_phone_notification",

                "description": "Send an instant push notification or loud alarm chime to the user's phone.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "title": {"type": "STRING", "description": "Notification title (e.g. 'Jarvis Alert', 'Reminder')."},

                        "message": {"type": "STRING", "description": "The notification text to display on the phone."},

                        "is_alarm": {"type": "BOOLEAN", "description": "If True, rings as an audible loud alarm and vibrates the phone."},

                    },

                    "required": ["title", "message"],

                },

            },

            {

                "name": "set_phone_timer",

                "description": "Set a countdown timer/alarm that will ring on the user's phone after N minutes.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "minutes": {"type": "NUMBER", "description": "Duration in minutes before the alarm goes off."},

                        "label": {"type": "STRING", "description": "What the alarm is for (e.g. 'Game break', 'Pizza in oven')."},

                    },

                    "required": ["minutes"],

                },

            },

            {

                "name": "call_user",

                "description": "Call the user directly on their phone. Rings their phone with ringtone and vibration, pops up an incoming call screen, and starts a real-time hands-free voice conversation to discuss meetings, appointments, urgent alerts, or decisions.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "reason": {"type": "STRING", "description": "The topic or purpose of the phone call (e.g. 'Upcoming 3:00 PM Meeting with Alex', 'Critical Server Alert', 'Daily Schedule Briefing')."},

                        "opening_line": {"type": "STRING", "description": "What Jarvis will say verbally as soon as the user answers the call (e.g. 'Good afternoon, Sir. You have a scheduled meeting with the marketing team in ten minutes. Shall I confirm your attendance?')."},

                        "urgent": {"type": "BOOLEAN", "description": "Whether this call is high priority (default: True)."},

                    },

                    "required": ["reason"],

                },

            },

            {

                "name": "schedule_phone_call",

                "description": "Schedule a voice phone call from Jarvis to the user after a delay in minutes or at a specific time (e.g. to wake them up, prepare for a meeting, or check on a task).",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "delay_minutes": {"type": "NUMBER", "description": "Minutes from now when Jarvis should call the user's phone."},

                        "reason": {"type": "STRING", "description": "The reason for the call."},

                        "opening_line": {"type": "STRING", "description": "What Jarvis should say when the user picks up."},

                    },

                    "required": ["delay_minutes", "reason"],

                },

            },

            {

                "name": "open_phone_app",

                "description": "Remotely open any app on your Android phone hands-free (e.g. YouTube, WhatsApp, Spotify, Camera, Settings, Maps, TikTok, Instagram, Discord, Clock, or custom app).",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "app_name": {"type": "STRING", "description": "The name of the app to launch on the phone."},

                    },

                    "required": ["app_name"],

                },

            },

            {

                "name": "set_android_alarm",

                "description": "Set a native hardware alarm on the Android phone's Clock app for a specific time.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "hour": {"type": "INTEGER", "description": "Hour in 24-hour format (0-23)."},

                        "minute": {"type": "INTEGER", "description": "Minute (0-59)."},

                        "label": {"type": "STRING", "description": "Alarm label or reminder title."},

                    },

                    "required": ["hour", "minute"],

                },

            },

            {

                "name": "control_phone",

                "description": "Control Android phone navigation or hardware buttons hands-free. Actions: 'wake', 'lock', 'home', 'back', 'volume_up', 'volume_down'.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "action": {"type": "STRING", "description": "Action: 'wake', 'lock', 'home', 'back', 'volume_up', or 'volume_down'."},

                    },

                    "required": ["action"],

                },

            },

            {

                "name": "get_phone_status",

                "description": "Check if the Android smartphone is connected and ready for hands-free control via Wireless Debugging / ADB.",

            },

            {

                "name": "connect_phone",

                "description": "Connect to an Android phone over Wi-Fi Wireless Debugging using its IP address and port.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "ip_address": {"type": "STRING", "description": "Phone's local Wi-Fi IP address (e.g. '192.168.1.50')."},

                        "port": {"type": "INTEGER", "description": "Wireless debugging port (default: 5555, or the port shown under Developer Options)."},

                    },

                    "required": ["ip_address"],

                },

            },

            {

                "name": "pair_phone",

                "description": "Pair with an Android phone using Android 11+ Wireless Debugging pairing code.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "ip_address": {"type": "STRING", "description": "IP address shown in 'Pair device with pairing code'."},

                        "port": {"type": "INTEGER", "description": "Port shown in 'Pair device with pairing code'."},

                        "pairing_code": {"type": "STRING", "description": "The 6-digit pairing code shown on your phone screen."},

                    },

                    "required": ["ip_address", "port", "pairing_code"],

                },

            },

            {

                "name": "take_phone_screenshot",

                "description": "Take a screenshot of the connected Android phone's screen and save it to project outputs.",

            },

            {

                "name": "setup_phone_usb_wireless",

                "description": "Automatically configure an Android phone connected via USB cable for permanent wireless control over Wi-Fi on port 5555 without pairing codes.",

            },

            {

                "name": "phone_read_screen",

                "description": "Read all visible text, buttons, and clickable UI elements currently displayed on the Android phone screen. Call this to see what is on the phone screen.",

            },

            {

                "name": "translate_phone_screen",

                "description": "Read visible or highlighted text from the connected Android phone screen (including Instagram comments) and translate it aloud to the requested language. This is read-only and does not interact with the app.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "target_language": {"type": "STRING", "description": "Language to translate into, such as English, French, or Arabic."},

                        "request": {"type": "STRING", "description": "What to translate and where it appears, for example 'the blue highlighted Instagram comment' or 'the comment under the current post'."},

                    },

                    "required": ["target_language"],

                },

            },

            {

                "name": "phone_tap",

                "description": "Tap any button, icon, or text on the phone screen by its visible name (e.g. 'Search', 'Play', 'Subscribe', contact name, etc.) or by (x, y) coordinates.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "target": {"type": "STRING", "description": "Name or text of the button/icon/element to tap (e.g. 'Search', 'Send', 'Settings', 'Like', video title)."},

                        "x": {"type": "INTEGER", "description": "Optional X coordinate on screen."},

                        "y": {"type": "INTEGER", "description": "Optional Y coordinate on screen."},

                    },

                },

            },

            {

                "name": "phone_type",

                "description": "Type text into the currently active or focused input box on the phone screen (e.g. for searching or chatting).",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "text": {"type": "STRING", "description": "Text to type on the phone."},

                        "clear_first": {"type": "BOOLEAN", "description": "Whether to clear existing text first."},

                        "press_enter": {"type": "BOOLEAN", "description": "Whether to press enter after typing (submits search)."},

                    },

                    "required": ["text"],

                },

            },

            {

                "name": "phone_scroll",

                "description": "Scroll or swipe the phone screen up, down, left, or right (e.g. to browse feeds, shorts, reels, or chats).",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "direction": {"type": "STRING", "description": "Direction to scroll: 'down', 'up', 'left', or 'right'."},

                        "distance": {"type": "STRING", "description": "Scroll distance: 'small', 'medium', or 'large'."},

                    },

                    "required": ["direction"],

                },

            },

            {

                "name": "discord_control",

                "description": "Control the local Discord desktop client audio/window ONLY: toggle microphone mute ('mute'), toggle deafen ('deafen'), or bring the Discord window to foreground ('focus'). NEVER use discord_control to send messages — always use send_discord_message(target=..., message=...) via the Discord bot instead.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "action": {"type": "STRING", "description": "Action: 'mute', 'deafen', or 'focus'."},

                    },

                    "required": ["action"],

                },

            },

            {

                "name": "steam_control",

                "description": "Control Steam gaming client: launch games, view friends list, browse store, search games, or check download queue.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "action": {"type": "STRING", "description": "Action: 'launch', 'friends', 'store', 'downloads', or 'search'."},

                        "query": {"type": "STRING", "description": "Game name, search keyword, or Steam AppID."},

                    },

                    "required": ["action"],

                },

            },

            {

                "name": "browser_control",

                "description": "Control or visually guide Sir inside his live dedicated Google Chrome profile (ASAMPTO) via the isolated JARVIS Chrome MV3 extension. Supports: opening URLs ('open'), searching inside the current site ('site_search'), reading ref-indexed page elements ('read_page'), visual Set-of-Mark page inspection ('read_page_visual' — draws numbered badges and uses Vision to verify exact Arabic/French labels of every input, dropdown, radio, and button; ALWAYS prefer 'read_page_visual' before filling multi-field forms or guiding on complex portals!), visual Co-Pilot glowing spotlight + Arabic tooltip ('highlight' with ref + label, and 'clear_highlight'), clicking ('click'/'click_text'), filling one input ('fill') or batch-filling a whole non-sensitive form ('fill_form' with fields=[{ref, value}] supporting inputs, selects, custom Angular/Material dropdowns, and radios, plus optional submit_ref to highlight Submit without auto-submitting!), managing tabs ('list_tabs', 'switch_tab', 'new_tab', 'close_tab', 'back', 'refresh', 'scroll_down', 'scroll_up'), or sniffing video streams ('sniff_media', 'list_media'). Use 'search' ONLY for Google web search (use 'site_search' to search inside the current website!).",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "action": {"type": "STRING", "description": "Action: 'ensure', 'open', 'site_search', 'read_page', 'read_page_visual', 'highlight', 'clear_highlight', 'click', 'click_text', 'fill', 'fill_form', 'sniff_media', 'list_media', 'list_tabs', 'switch_tab', 'new_tab', 'close_tab', 'refresh', 'scroll_down', 'scroll_up', 'back', 'search', 'youtube_search', 'youtube_latest', 'extract_page'."},

                        "target": {"type": "STRING", "description": "URL for 'open', search query for 'site_search'/'search', element ref (e.g. 'e5') or exact visible button text (e.g. 'تحميل الان' or 'Releases') for 'click'/'highlight', tab_id for 'switch_tab', or wait seconds for 'sniff_media'."},

                        "ref": {"type": "STRING", "description": "Optional explicit element ref from read_page (e.g. 'e3') for 'click', 'fill', or 'highlight'."},

                        "value": {"type": "STRING", "description": "Text value to type when action='fill', or tooltip text when action='highlight'."},

                        "label": {"type": "STRING", "description": "Short guiding tooltip text shown next to the glowing spotlight when action='highlight' (e.g. 'اضغط هنا لإنشاء مشروع جديد')."},

                        "fields": {
                            "type": "ARRAY",
                            "description": "Batch list of {ref, value} pairs when action='fill_form' (fills inputs/selects/checkboxes in one call, never clicks Submit).",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "ref": {"type": "STRING"},
                                    "value": {"type": "STRING"}
                                },
                                "required": ["ref", "value"]
                            }
                        },

                        "submit_ref": {"type": "STRING", "description": "Optional Submit button ref for action='fill_form' to highlight in amber so Sir reviews and clicks Submit himself."},

                        "seconds": {"type": "INTEGER", "description": "Optional listen window (4-45s) for 'sniff_media' or spotlight duration (3-45s) for 'highlight'."},

                        "auto_play": {"type": "BOOLEAN", "description": "Optional: attempt to click video play button inside player iframe during action='sniff_media'."}

                    },

                    "required": ["action"],

                },

            },

            {

                "name": "universal_input",

                "description": "Universal keyboard and mouse controls for any open desktop application: type text, press keys/hotkeys, or click.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "action": {"type": "STRING", "description": "Action: 'type', 'press_key', 'click', or 'hotkey'."},

                        "text": {"type": "STRING", "description": "Text to type or paste."},

                        "key": {"type": "STRING", "description": "Key or hotkey combo (e.g. 'enter', 'esc', 'ctrl+c', 'ctrl+v', 'alt+tab', 'f11')."},

                    },

                    "required": ["action"],

                },

            },

            {

                "name": "media_control",

                "description": "Control system media playback (Spotify, YouTube, music player). Actions: play_pause, next, previous, stop.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "action": {

                            "type": "STRING",

                            "description": "The media action to perform: 'play_pause', 'next', 'previous', or 'stop'.",

                        }

                    },

                    "required": ["action"],

                },

            },

            {

                "name": "mute_system_volume",

                "description": "Toggle mute or unmute on the Windows master audio volume.",

            },

            {

                "name": "adjust_system_volume",

                "description": "Adjust Windows system volume up or down.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "direction": {"type": "STRING", "description": "'up' or 'down'"},

                        "steps": {"type": "INTEGER", "description": "Number of volume steps (default: 5)"},

                    },

                    "required": ["direction"],

                },

            },

            {

                "name": "get_active_window",

                "description": "Get the title and process name of the currently active/focused window on the PC.",

            },

            {
                "name": "find_open_desktop_windows",
                "description": "Find visible existing Windows app windows by application name or title. Read-only: this does not launch, focus, or change any window.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "query": {"type": "STRING", "description": "App name or part of its visible window title, such as Notepad, Chrome, Bloc-notes, or a tab title."},
                        "limit": {"type": "INTEGER", "description": "Maximum number of matching windows to return (1-50)."},
                    },
                    "required": ["query"],
                },
            },

            {
                "name": "activate_open_desktop_window",
                "description": "Activate an existing visible app window using its exact window_handle from find_open_desktop_windows. Does not launch a new app instance.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "window_handle": {"type": "INTEGER", "description": "Exact window_handle returned by find_open_desktop_windows."},
                    },
                    "required": ["window_handle"],
                },
            },

            {
                "name": "inspect_desktop_controls",
                "description": "Read visible named controls and accessible text values from the foreground Windows app using UI Automation, including editor text when supported. No screenshot is captured; returned text is supplied to the task model for this request.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "limit": {"type": "INTEGER", "description": "Maximum number of controls to return (1-150)."},
                    },
                },
            },

            {
                "name": "activate_desktop_control",
                "description": "Click one uniquely named enabled control in the foreground Windows app using UI Automation. Inspect controls first and use an exact visible control name.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING", "description": "Exact accessible name of the control to click."},
                        "control_type": {"type": "STRING", "description": "Optional UIA type such as Button or Hyperlink to disambiguate."},
                    },
                    "required": ["name"],
                },
            },

            {

                "name": "take_screenshot",

                "description": "Capture a screenshot of the PC screen and save it locally on this computer without sending the image to any AI provider. Supports choosing a specific monitor ('1', '2', 'active_monitor', 'active_window', 'all') or using the user's panel default.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "monitor": {"type": "STRING", "description": "Optional target screen: 'active_monitor', 'active_window', '1', '2', or 'all'. Leave empty to use the user's panel setting."},

                    },

                },

            },

            {

                "name": "analyze_screen",

                "description": "Inspect, read, translate, or explain visual content on NON-browser desktop apps/games when Windows UI Automation cannot answer. NEVER use `analyze_screen` when Sir asks about a webpage currently open in Google Chrome or asks where to click / to highlight a button / to fill a form ('أين أضغط؟', 'أشّر لي عليه', 'أريد تعديل البروفايل', 'أين زر النشر؟') — for ANY Chrome webpage guidance, ALWAYS call `browser_control(action='read_page')` first and then `browser_control(action='highlight', ref=<exact_ref>, label=<short Arabic tooltip>)` so the glowing spotlight appears right on the button! Read-only; never clicks or highlights.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "request": {"type": "STRING", "description": "Exactly what to read or identify on the screen."},

                        "region": {"type": "STRING", "description": "Optional crop as x,y,width,height pixels on the full desktop. Leave empty to capture the configured monitor or active screen."},

                        "translate_to": {"type": "STRING", "description": "Optional target language, for example English, French, or Arabic. Leave empty to preserve the visible language."},

                        "copy_to_clipboard": {"type": "BOOLEAN", "description": "Copy the returned transcription or translation to the PC clipboard when true."},

                        "copy_mode": {"type": "STRING", "description": "Optional clipboard mode: original, translation, both, or none. Use both to copy labelled source and translation."},

                        "monitor": {"type": "STRING", "description": "Optional target screen: 'active_monitor', 'active_window', '1', '2', or 'all'. Leave empty to use the user's panel setting."},

                    },

                    "required": ["request"],

                },

            },

            {
                "name": "inspect_screen_selection_or_cursor",
                "description": "Recognize, extract, explain, or translate what Sir highlights or points at on the PC screen. Call this tool directly when needed: the server automatically creates an Approve/Reject card on the user's panel before capturing and sending one screen image for analysis, and reuses the approved frame during this turn.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "description": "Action to perform: 'explain' (default), 'extract_text' (OCR / transcription), 'translate', 'describe_image', or 'screenshot'."},
                        "translate_to": {"type": "STRING", "description": "Target language if translating (e.g. 'French', 'English', 'Arabic', 'Spanish')."},
                        "focus": {"type": "STRING", "description": "'auto' (check highlighted selection first, then mouse cursor region), 'cursor', 'selection', or 'fullscreen'."},
                        "send_to_phone": {"type": "BOOLEAN", "description": "Push the explanation, extracted text, or screenshot directly into Sir's phone companion chat."},
                    },
                },
            },

            {
                "name": "scan_social_inboxes",
                "description": "Scan all active social media direct message inboxes (Instagram, WhatsApp, LinkedIn, Discord, X/Twitter) wirelessly and return a structured briefing of unread messages, mentions, and notifications.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "platforms": {"type": "STRING", "description": "Comma-separated list of platforms to scan or 'all' (default). Supports instagram, whatsapp, linkedin, discord, twitter."},
                    },
                },
            },

            {
                "name": "draft_social_post",
                "description": "Draft a polished, high-engagement, viral social media post tailored for LinkedIn, Instagram, or X (Twitter).",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "platform": {"type": "STRING", "description": "Target platform: 'linkedin', 'instagram', or 'twitter'."},
                        "topic_or_text": {"type": "STRING", "description": "Topic, key message, or draft outline to expand."},
                        "tone": {"type": "STRING", "description": "Tone: 'professional', 'thought_leader', 'casual', 'viral', 'humorous'."},
                    },
                    "required": ["platform", "topic_or_text"],
                },
            },

            {
                "name": "schedule_daily_social_scan",
                "description": "Configure the Windows Scheduled Task to scan all social inboxes daily at a specific time and dispatch a briefing alert to Sir's phone.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "time_of_day": {"type": "STRING", "description": "24-hour time for the daily scan, e.g. '09:00' or '08:30'."},
                    },
                },
            },

            {

                "name": "list_available_apps",

                "description": "List desktop applications Jarvis is approved to launch.",

            },

            {

                "name": "launch_application",

                "description": "Launch an approved desktop application. Use this when the user asks to open an available app.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {"app_name": {"type": "STRING", "description": "The approved application name."}},

                    "required": ["app_name"],

                },

            },

            {
                "name": "close_application",
                "description": "Close a running desktop application by name. Use this for explicit requests to close or quit an app; leave force false unless the user explicitly asks to force quit.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "app_name": {"type": "STRING", "description": "Application name, such as Microsoft Edge, Discord, Roblox, or Valorant."},
                        "force": {"type": "BOOLEAN", "description": "Force terminate only when explicitly requested by the user; otherwise omit or use false."},
                    },
                    "required": ["app_name"],
                },
            },

            {

                "name": "search_installed_apps",

                "description": "Search installed Start Menu and Desktop applications by name. Use this before launching an app not already known to Jarvis.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {"query": {"type": "STRING", "description": "Application name or part of it."}},

                    "required": ["query"],

                },

            },

            {

                "name": "refresh_shortcut_index",

                "description": "Refresh Jarvis's index of normal user-visible Windows shortcuts after shortcuts are added or changed.",

            },

            {

                "name": "launch_discovered_app",

                "description": "Launch an application returned by search_installed_apps. Only use an exact returned name.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {"app_name": {"type": "STRING", "description": "Exact application name returned by the search."}},

                    "required": ["app_name"],

                },

            },

            {

                "name": "search_steam_games",

                "description": "Search locally installed Steam games by name. This only reads Steam manifest files.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {"query": {"type": "STRING", "description": "Game name or part of it."}},

                    "required": ["query"],

                },

            },

            {

                "name": "launch_steam_game",

                "description": "Launch an installed Steam game returned by search_steam_games. Only use an exact returned game name.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {"game_name": {"type": "STRING", "description": "Exact game name returned by the search."}},

                    "required": ["game_name"],

                },

            },

            {

                "name": "open_url",

                "description": "Open a URL in the system's default browser for a simple handoff. For any page that JARVIS must read or interact with, use browser_control so it stays in the managed browser session.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {"url": {"type": "STRING", "description": "The web address to open."}},

                    "required": ["url"],

                },

            },

            {

                "name": "list_files",

                "description": "List files in Jarvis's approved folders. Use a glob such as *.pdf or *.py to filter. This is read-only.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "path": {"type": "STRING", "description": "Optional path relative to an approved folder."},

                        "pattern": {"type": "STRING", "description": "Optional filename glob, e.g. *.pdf."},

                    },

                },

            },

            {

                "name": "search_files",

                "description": "Find text in readable files inside Jarvis's approved folders. This is read-only and does not read secrets or hidden configuration files.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "query": {"type": "STRING", "description": "Text or regular expression to search for."},

                        "path": {"type": "STRING", "description": "Optional path relative to an approved folder."},

                    },

                    "required": ["query"],

                },

            },

            {
                "name": "read_text_file",
                "description": "Read a selected small text file from an approved folder for analysis. This is read-only and blocks secret files.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {"path": {"type": "STRING", "description": "Path relative to an approved folder."}},

                    "required": ["path"],

                },

            },

            {

                "name": "read_pdf_document",

                "description": "Read a PDF overview, search its text, or extract selected pages with Gemini Vision OCR for scanned pages.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "path": {"type": "STRING", "description": "PDF path inside an approved folder."},

                        "mode": {"type": "STRING", "description": "overview, search, or pages; defaults to overview."},

                        "pages": {"type": "STRING", "description": "1-based page numbers or ranges, such as 1-3,5; at most 5 pages."},

                        "query": {"type": "STRING", "description": "Text to find for mode='search'."},

                        "force_vision": {"type": "BOOLEAN", "description": "Use Gemini Vision OCR even when local text is available."},

                    },

                    "required": ["path"],

                },

            },

            {

                "name": "open_file",

                "description": "Open a user-requested non-secret file from an approved personal folder with its normal Windows application.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {"path": {"type": "STRING", "description": "Exact path returned by a file search or listing."}},

                    "required": ["path"],

                },

            },

            {

                "name": "prepare_attachment",

                "description": "Validate and stage a user-requested file for a future app attachment without uploading or sending anything.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {"path": {"type": "STRING", "description": "Exact path returned by a file search or listing."}},

                    "required": ["path"],

                },

            },

            {

                "name": "manage_file",

                "description": "Manage personal files and folders. Mutations run once and return a verified result with an automatic backup. For adding text to the top or bottom of an existing file without erasing it, use prepend_text or append_text. For write_text on an existing non-empty file, read_text_file first so existing content is preserved; destructive replacement is blocked unless replace_all=true is passed because the user explicitly asked to replace the whole file. For a new relative folder/file/destination, use Desktop as the default location; specify Desktop/..., Documents/... or an exact absolute path for another place. For copy/move, use exact source and destination paths; if the destination is an existing folder, the source item is placed inside it. Never claim success unless the tool result says ok=true.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "operation": {"type": "STRING", "enum": ["create_folder", "write_text", "prepend_text", "append_text", "copy", "move", "delete"]},

                        "path": {"type": "STRING", "description": "Source or target path inside the user's approved profile."},

                        "destination": {"type": "STRING", "description": "Destination path for copy or move."},

                        "content": {"type": "STRING", "description": "Text content for write_text, prepend_text, or append_text."},

                        "replace_all": {"type": "BOOLEAN", "description": "Set true ONLY when the user explicitly asks to overwrite/replace the entire content of an existing non-empty file."},

                    },

                    "required": ["operation", "path"],

                },

            },

            {

                "name": "manage_file_batch",

                "description": "Perform a complete, ordered batch of personal-file operations. Use this once for multi-file tasks or when creating a folder and then moving/copying files into it. Include every operation, exact path, and destination; list deletes explicitly. JARVIS preflights the entire batch and requests one approval before executing any item if access is needed. The approval covers only the displayed batch and is one-time. Report the per-item results and never claim full completion when any item fails.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "operations": {

                            "type": "ARRAY",

                            "items": {

                                "type": "OBJECT",

                                "properties": {

                                    "operation": {"type": "STRING", "enum": ["create_folder", "write_text", "prepend_text", "append_text", "copy", "move", "delete"]},

                                    "path": {"type": "STRING"},

                                    "destination": {"type": "STRING"},

                                    "content": {"type": "STRING"},

                                    "replace_all": {"type": "BOOLEAN"},

                                },

                                "required": ["operation", "path"],

                            },

                        },

                    },

                    "required": ["operations"],

                },

            },

            {

                "name": "check_phone_inbox",

                "description": "Check the phone-to-PC inbox at the user's Desktop\\from phone folder for text and files recently sent from the private Jarvis phone dashboard. Read-only; never executes or opens received content.",

                "parameters": {"type": "OBJECT", "properties": {}},

            },

            {

                "name": "run_allowed_command",

                "description": "Run a pre-approved local executable with optional arguments. Never use this for destructive actions.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {"command": {"type": "STRING", "description": "Executable and arguments."}},

                    "required": ["command"],

                },

            },

            {
                "name": "run_background_command",
                "description": "Start an approved CMD, PowerShell, Python, or other executable as a background job. Returns a job ID immediately; use get_background_command_status to follow live output. Requires one confirmation and never runs an unapproved executable.",
                "parameters": {"type": "OBJECT", "properties": {"command": {"type": "STRING", "description": "Executable and arguments, for example powershell.exe -File C:\\path\\script.ps1."}}, "required": ["command"]},
            },
            {
                "name": "get_background_command_status",
                "description": "Read the current state, return code, and recent captured output of a Jarvis background command job.",
                "parameters": {"type": "OBJECT", "properties": {"job_id": {"type": "STRING", "description": "Job ID returned by run_background_command."}}, "required": ["job_id"]},
            },

            {

                "name": "deep_reasoning",

                "description": "Consult Jarvis's secondary deep-thinking brain (Gemini 2.5 Pro with extended thinking budget) for complex multi-step reasoning, mathematical proofs, deep codebase analysis, or long research synthesis. Do not use for simple chit-chat, quick tool calls, or basic queries.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "query": {"type": "STRING", "description": "The detailed technical query or problem to analyze with extended thinking."}

                    },

                    "required": ["query"],

                },

            },

            {

                "name": "save_research_report",

                "description": "Save a Markdown research brief only after the user explicitly asks to save, export, or write a report.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "title": {"type": "STRING", "description": "A short report title."},

                        "markdown": {"type": "STRING", "description": "The research brief in Markdown, including sources and uncertainty."},

                    },

                    "required": ["title", "markdown"],

                },

            },

            {

                "name": "prepare_project_change",

                "description": "Prepare a project-aware coding change with a Git checkpoint, isolated patch, approved test run, and diff summary. Never edits live files automatically.",

                "parameters": {

                    "type": "OBJECT",

                    "properties": {

                        "project_path": {"type": "STRING", "description": "Approved project folder containing a Git repository."},

                        "request": {"type": "STRING", "description": "Requested coding change."},

                        "test_command": {"type": "STRING", "description": "Optional safe test command such as pytest, python -m pytest, npm test, cargo test, or dotnet test."}

                    },

                    "required": ["project_path", "request"],

                },

            },

            {

                "name": "prepare_self_update",

                "description": "Create an isolated Jarvis self-update workspace and run syntax checks. Never overwrites the live assistant or applies changes automatically.",

                "parameters": {"type": "OBJECT", "properties": {"request": {"type": "STRING", "description": "The improvement to prepare."}}, "required": ["request"]},

            },

            {

                "name": "diagnose_project",
                "description": "Inspect an approved project, its recent Git status, relevant source files, and likely test commands. Read-only; use this before proposing a code fix.",
                "parameters": {"type": "OBJECT", "properties": {"project_path": {"type": "STRING", "description": "Approved project folder to inspect."}, "focus": {"type": "STRING", "description": "Bug or requested behavior to investigate."}}, "required": ["project_path", "focus"]},
            },
            {
                "name": "apply_code_edit",
                "description": "Apply one exact, reviewable source edit after diagnosis. Creates a timestamped backup and requires one user confirmation; never edits secrets or deletes files.",
                "parameters": {"type": "OBJECT", "properties": {"file_path": {"type": "STRING", "description": "Exact source file under an approved project."}, "old_text": {"type": "STRING", "description": "Exact text to replace, including whitespace."}, "new_text": {"type": "STRING", "description": "Replacement source text."}, "reason": {"type": "STRING", "description": "Short explanation of the fix."}}, "required": ["file_path", "old_text", "new_text", "reason"]},
            },
            {
                "name": "generate_video_script",
                "description": "Generate a viral AI video script with hooks, scene narration, Midjourney/Runway prompts, and CTA.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "topic": {"type": "STRING", "description": "Topic or idea for the AI video."},
                        "platform": {"type": "STRING", "description": "Target platform, e.g. YouTube Shorts, TikTok, Instagram Reels."},
                        "tone": {"type": "STRING", "description": "Tone, e.g. intriguing, fast-paced, storytelling."},
                        "duration_seconds": {"type": "INTEGER", "description": "Target video length in seconds (e.g. 30, 60)."}
                    },
                    "required": ["topic"]
                }
            },
            {
                "name": "local_timer_reminder",
                "description": "Schedule an offline reminder on this PC. At the requested time it speaks the reminder through an installed local TTS engine, or plays a Windows system alert if local speech is unavailable. Does not use Discord, the phone, or an API. The reminder fires while JARVIS is running.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "minutes": {"type": "NUMBER", "description": "Minutes from now; may be fractional, greater than 0 and at most 10080 (7 days)."},
                        "message": {"type": "STRING", "description": "The reminder to speak or alert."},
                        "priority": {"type": "STRING", "enum": ["auto", "high", "normal"], "description": "auto classifies important reminders; high repeats until acknowledged."},
                    },
                    "required": ["minutes", "message"],
                },
            },
            {
                "name": "acknowledge_reminder",
                "description": "Mark a local reminder done or snooze it. Use this immediately when the user confirms completion or asks to delay an active reminder.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "reminder_query": {"type": "STRING", "description": "Reminder id or a distinctive part of its message; empty selects the latest active reminder."},
                        "action": {"type": "STRING", "enum": ["done", "snooze"], "description": "Complete the reminder or snooze it."},
                        "snooze_minutes": {"type": "NUMBER", "description": "Snooze duration in minutes, minimum 1."},
                    },
                    "required": [],
                },
            },
            {
                "name": "save_commitment",
                "description": "Save only concrete exams/deadlines or unfinished multi-session user projects. NEVER save casual questions or passing mentions.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "title": {"type": "STRING", "description": "A concrete deadline, exam, or continuing project the user intends to finish."},
                        "category": {"type": "STRING", "description": "Commitment category, such as project, exam, or deadline."},
                        "due_text": {"type": "STRING", "description": "User-provided due date or timing, if known."},
                        "related_path": {"type": "STRING", "description": "Related local project path, if explicitly provided."},
                        "next_step": {"type": "STRING", "description": "Concrete next action, if known."},
                    },
                    "required": ["title"],
                },
            },
            {
                "name": "update_commitment",
                "description": "Update or complete a saved commitment by id or distinctive title query.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "query": {"type": "STRING", "description": "Commitment id or a distinctive part of its title."},
                        "status": {"type": "STRING", "enum": ["open", "done", "deleted"], "description": "New commitment status."},
                        "next_step": {"type": "STRING", "description": "Updated next step, if any."},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "get_companion_briefing",
                "description": "Return upcoming scheduled reminders, awaiting reminders, open commitments, and the latest resume checkpoint for today's briefing or checking scheduled reminders.",
                "parameters": {"type": "OBJECT", "properties": {}},
            },
            {
                "name": "schedule_voice_reminder",
                "description": "Schedule a proactive voice reminder in Discord. When time arrives, JARVIS will enter the voice channel, speak the reminder aloud, and leave.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "text": {"type": "STRING", "description": "What to remind the user about."},
                        "minutes": {"type": "NUMBER", "description": "Minutes from now to trigger the reminder (e.g. 15, 30, 60)."},
                        "channel": {"type": "STRING", "description": "Optional voice channel name (defaults to Salle de réunion)."}
                    },
                    "required": ["text", "minutes"]
                }
            },
            {
                "name": "create_discord_channel",
                "description": "Create a new text channel, voice channel, or category in the Discord server as admin.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING", "description": "Name of the new channel or category."},
                        "type": {"type": "STRING", "description": "Channel type: 'text', 'voice', or 'category'. Default is 'text'."},
                        "topic": {"type": "STRING", "description": "Optional channel topic description (for text channels)."},
                        "category": {"type": "STRING", "description": "Optional category name to place channel under (for text/voice channels)."},
                        "position": {"type": "INTEGER", "description": "Optional channel position; zero is the first position."},
                        "read_only": {"type": "BOOLEAN", "description": "Create a text channel where the default role can read/react but only the bot can send."},
                        "slowmode_seconds": {"type": "INTEGER", "description": "Text-channel slowmode in seconds, clamped to 0..21600."},
                        "server_name": {"type": "STRING", "description": "Optional explicit server name; otherwise use the configured/default server."}
                    },
                    "required": ["name"]
                }
            },
            {
                "name": "edit_discord_channel",
                "description": "Edit a Discord channel's name, topic, category, position, read-only permissions, or slowmode.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "channel_name_or_id": {"type": "STRING"},
                        "new_name": {"type": "STRING"},
                        "topic": {"type": "STRING"},
                        "category_name": {"type": "STRING"},
                        "position": {"type": "INTEGER"},
                        "read_only": {"type": "BOOLEAN"},
                        "slowmode_seconds": {"type": "INTEGER"},
                        "server_name": {"type": "STRING"},
                    },
                    "required": ["channel_name_or_id"],
                },
            },
            {
                "name": "create_discord_thread",
                "description": "Create a thread in a Discord text or forum channel, optionally anchored to a message.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "channel_name_or_id": {"type": "STRING"},
                        "thread_name": {"type": "STRING"},
                        "initial_message": {"type": "STRING"},
                        "message_id": {"type": "STRING"},
                        "auto_archive_minutes": {"type": "INTEGER"},
                    },
                    "required": ["channel_name_or_id", "thread_name"],
                },
            },
            {
                "name": "manage_discord_message",
                "description": "Pin, unpin, react to, or edit a specific Discord message.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "target_channel": {"type": "STRING"},
                        "message_id": {"type": "STRING"},
                        "action": {"type": "STRING", "enum": ["pin", "unpin", "react", "edit"]},
                        "new_content": {"type": "STRING"},
                        "emoji": {"type": "STRING"},
                        "embed_title": {"type": "STRING"},
                        "embed_description": {"type": "STRING"},
                        "embed_color": {"type": "STRING"},
                    },
                    "required": ["target_channel", "message_id", "action"],
                },
            },
            {
                "name": "create_discord_poll",
                "description": "Post a native Discord poll with 2 to 10 answers.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "target": {"type": "STRING"},
                        "question": {"type": "STRING"},
                        "answers": {"type": "ARRAY", "items": {"type": "STRING"}},
                        "duration_hours": {"type": "INTEGER"},
                        "allow_multiselect": {"type": "BOOLEAN"},
                    },
                    "required": ["target", "question", "answers"],
                },
            },
            {
                "name": "create_discord_category",
                "description": "Create a new channel category in the Discord server to group and organize channels.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING", "description": "Name of the new category to create (e.g. 'ANNOUNCEMENTS', 'VOICE CHANNELS', 'PROJECTS')."}
                    },
                    "required": ["name"]
                }
            },
            {
                "name": "configure_discord_server",
                "description": "Use for a request to create multiple Discord categories, each with its own restricted role, color, permission overwrites, and optional child text/voice channels. Submit the complete proposed plan in plan_json; the tool validates it, shows one exact approval request, then applies the whole plan and reports each completed step. Do not substitute get_discord_server_overview or individual create tools for this batch request.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "plan_json": {"type": "STRING", "description": "JSON object with categories: [{name, role_name, color_hex, permissions: {permission_name: true|false}, channels?: [{name, type: text|voice, topic?}]}]. Provide every requested category and matching role in one plan. Do not include Administrator or server-management permissions."}
                    },
                    "required": ["plan_json"]
                }
            },
            {
                "name": "link_university_workspace",
                "description": "Link JARVIS to your university project (e.g. unishaire) by setting its local folder path.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "path": {"type": "STRING", "description": "Absolute folder path to the project (e.g. C:/Projects/unishaire)."}
                    },
                    "required": ["path"]
                }
            },
            {
                "name": "inspect_project_structure",
                "description": "Inspect the linked university project folder structure, files, and detected frameworks.",
                "parameters": {"type": "OBJECT", "properties": {}}
            },
            {
                "name": "read_project_file",
                "description": "Read the contents of a source code file within the linked university project.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "file_path": {"type": "STRING", "description": "Relative file path inside the project (e.g. src/app.js)."}
                    },
                    "required": ["file_path"]
                }
            },
            {
                "name": "delete_discord_channel",
                "description": "Delete a Discord text or voice channel by name or ID. Requires confirmation.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "channel_name_or_id": {"type": "STRING", "description": "Channel name or numeric ID to delete."}
                    },
                    "required": ["channel_name_or_id"]
                }
            },
            {
                "name": "delete_discord_message",
                "description": "Delete exactly one Discord message by channel ID and message ID. Search for and verify the message first. Always requires explicit user confirmation; never delete multiple messages at once.",
                "parameters": {"type": "OBJECT", "properties": {
                    "channel_id": {"type": "STRING", "description": "Exact channel ID from a search result."},
                    "message_id": {"type": "STRING", "description": "Exact message ID from a search result."},
                }, "required": ["channel_id", "message_id"]},
            },
            {
                "name": "create_discord_role",
                "description": "Create a new role in the Discord server with optional hex color. Requires confirmation.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING", "description": "Name of the role to create."},
                        "color_hex": {"type": "STRING", "description": "Optional hex color, e.g. #3b82f6."}
                    },
                    "required": ["name"]
                }
            },
            {
                "name": "assign_discord_role",
                "description": "Assign an existing role to a server member. Requires confirmation.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "member": {"type": "STRING", "description": "Member username, nickname, or ID."},
                        "role": {"type": "STRING", "description": "Exact name of the role to assign."}
                    },
                    "required": ["member", "role"]
                }
            },
            {
                "name": "list_voice_reminders",
                "description": "List all active pending Discord voice reminders.",
                "parameters": {"type": "OBJECT", "properties": {}}
            },
            {
                "name": "cancel_voice_reminder",
                "description": "Cancel a pending Discord voice reminder by its ID.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "reminder_id": {"type": "STRING", "description": "The ID of the reminder to cancel."}
                    },
                    "required": ["reminder_id"]
                }
            },
            {
                "name": "delegate_task",
                "description": "Send any non-conversational action request to JARVIS's task planner, which selects a task model/provider and executes local tools with verification. ALWAYS call this immediately for screenshots, screen reading/analysis, desktop apps/windows, browser, YouTube, files/folders, coding, research, content, Discord, WhatsApp, phone, system/media, or command actions. Never claim you lack permission: calling this tool lets the server create an Approve/Reject card on the panel whenever user approval is required.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {"task": {"type": "STRING", "description": "The user's requested action or bounded multi-step task, preserving exact names, paths, and constraints."}},
                    "required": ["task"]
                }
            },
            {
                "name": "remember_fact",
                "description": "Save a durable, non-sensitive fact or preference to JARVIS's local long-term memory. Core identity facts (like user_name, academic_profile) are LOCKED once saved and cannot be overwritten from a passing utterance — ask the user to confirm explicitly before passing confirm_overwrite=true. Never store passwords, API keys, or other secrets.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "key": {"type": "STRING", "description": "Stable memory key, e.g. user_name or preferred_language."},
                        "value": {"type": "STRING", "description": "The exact non-sensitive fact or preference to remember."},
                        "kind": {"type": "STRING", "description": "Memory category, such as profile, preference, fact, or project."},
                        "importance": {"type": "INTEGER", "description": "Importance from 0 to 100; use 100 for identity and 80 for durable preferences."},
                        "confirm_overwrite": {"type": "BOOLEAN", "description": "Set true ONLY after the user explicitly confirmed replacing an already-locked core fact."},
                        "lock": {"type": "BOOLEAN", "description": "Set true ONLY when the user explicitly asks to lock a 100%-certain permanent fact."},
                    },
                    "required": ["key", "value"]
                }
            },
            {
                "name": "learn_correction",
                "description": "Permanently teach JARVIS either (1) a phonetic/name alias ('dust' -> 'Rust'), OR (2) a scoped behavioral rule ('when' -> 'do' -> optional 'check'), OR list/delete saved rules. For behavioral rules (e.g. 'when X happens, do Y' or 'I am busy on Wednesday and Saturday'), ALWAYS confirm the exact one-line rule with the user first ('فهمتُ: عند X ← أفعل Y. أحفظها؟') before calling action='save_rule'.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["save_alias", "save_rule", "list_rules", "delete_rule"], "description": "Optional: defaults to save_rule if when_trigger+do_action are provided, otherwise save_alias."},
                        "domain": {"type": "STRING", "description": "Scope: 'files', 'discord', 'whatsapp', 'apps', 'telegram', 'schedule', 'browser', 'general' (or legacy 'app', 'contact', 'folder')."},
                        "heard_or_alias": {"type": "STRING", "description": "For save_alias: misheard word or alias (e.g. 'dust', 'فالو')."},
                        "canonical": {"type": "STRING", "description": "For save_alias: true target name/path (e.g. 'Rust', 'Valorant')."},
                        "note": {"type": "STRING", "description": "Optional context note for save_alias."},
                        "when_trigger": {"type": "STRING", "description": "For save_rule: specific situation/condition when this rule applies (or rule ID/text for delete_rule)."},
                        "do_action": {"type": "STRING", "description": "For save_rule: exact behavior JARVIS should perform."},
                        "verify_check": {"type": "STRING", "description": "For save_rule: optional verification step to confirm before replying."}
                    },
                    "required": ["domain"]
                }
            },
            {
                "name": "recall_memory",
                "description": "Search JARVIS's local long-term memory for a user profile detail, preference, or fact. Use it when asked what you remember or when relevant details are missing from the current session.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {"query": {"type": "STRING", "description": "The fact or profile detail to look up."}},
                    "required": ["query"]
                }
            },
            {
                "name": "manage_learning",
                "description": "Manage Sir's daily Telegram mini-articles and gentle memory-refresh tracks (shared between PC voice and Telegram). Works for ANY topic: start a progressive track ('افتح لي مسار عن البورصة'), archive/stop a topic, list active topics, save a quick note, or write & send a fresh article/discovery now.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["list_domains", "add_domain", "archive_domain", "teach_now", "discover_now", "add_card"]},
                        "domain": {"type": "STRING", "description": "Any topic/track name (e.g. 'البورصة', 'الأمن السيبراني', 'الذكاء الاصطناعي', etc.). Leave empty on teach_now for automatic daily pick."},
                        "notes": {"type": "STRING", "description": "Optional focus notes for a track."},
                        "title": {"type": "STRING", "description": "Optional title for add_card."},
                        "content": {"type": "STRING", "description": "Note body for add_card."},
                        "send_to_telegram": {"type": "BOOLEAN", "description": "If true on teach_now/discover_now, also push the generated article to Sir's Telegram."}
                    },
                    "required": ["action"]
                }
            },
            {
                "name": "browser_profiles_tool",
                "description": "Read-only Chrome/Edge profile & bookmark discovery (reads BOTH local Bookmarks and Chrome signed-in AccountBookmarks; NEVER touches passwords or cookies) and safe profile launcher. Use this to: (1) list Chrome/Edge profiles ('list_profiles'), (2) bind ONE dedicated Google Chrome profile for JARVIS ('set_chrome_profile', Edge stays isolated), (3) list all bookmarks in a browser/profile ('list_bookmarks'), (4) search bookmarks by keyword ('search_bookmarks', empty query also lists bookmarks), or (5) open a specific Chrome/Edge profile and optional http(s) URL ('open_profile_url').",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "enum": ["list_profiles", "set_chrome_profile", "list_bookmarks", "search_bookmarks", "open_profile_url"]},
                        "browser": {"type": "STRING", "description": "'chrome', 'edge', or 'all' (default 'all' for listing/searching, 'chrome' for opening)."},
                        "profile": {"type": "STRING", "description": "Profile name, email, or folder ('Default', 'Profile 5'). Leave empty on Chrome to use the saved dedicated JARVIS Chrome profile."},
                        "query": {"type": "STRING", "description": "Optional keyword or site name for search_bookmarks (leave empty to list bookmarks), or profile query for set_chrome_profile."},
                        "url": {"type": "STRING", "description": "Complete http:// or https:// URL for open_profile_url."},
                        "limit": {"type": "INTEGER", "description": "Max bookmark matches (default 20)."}
                    },
                    "required": ["action"]
                }
            },
            {
                "name": "idm_download",
                "description": "Universal media & file downloader with live Desktop HUD progress bar. Automatically routes: (1) YouTube, Instagram, TikTok, X/Twitter, Facebook, Reddit, Vimeo, Twitch, SoundCloud & 1000+ social/video URLs directly to `yt-dlp` (NEVER open SnapInsta or third-party sites); (2) HLS (.m3u8) streams captured via `browser_control(action='sniff_media', auto_play=True)` as an opaque `media_id` to JARVIS's concurrent HLS downloader; (3) Direct file URLs (.mp4/.zip/.pdf) to IDM. CRITICAL: When the user says 'حمّل هذا الفيديو' / 'download the video currently open in Chrome' without giving a URL, ALWAYS set `use_current_tab=true` (and OMIT `url`) so JARVIS reads the REAL active Chrome tab URL — NEVER invent, guess, or recall placeholder URLs (such as dQw4w9WgXcQ)! Default quality cap is 1080p unless user explicitly requests '720p', '480p', '4k'/'best', or 'audio'/'mp3'.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "use_current_tab": {"type": "BOOLEAN", "description": "Set true when the user wants to download the video/page CURRENTLY OPEN in Chrome (e.g. 'حمّل هذا الفيديو' / 'download this video'). Reads the exact live Chrome URL automatically; omit `url` when true."},
                        "url": {"type": "STRING", "description": "Exact http:// or https:// URL explicitly provided by the user or read from a tool (NEVER guessed/invented). Omit when using use_current_tab=true or media_id."},
                        "media_id": {"type": "STRING", "description": "Exact opaque media handle returned by a prior browser_control(action='sniff_media' or 'list_media') call in this session. Never guess one."},
                        "quality": {"type": "STRING", "description": "Optional quality preference: default '1080p' (highest available up to 1080p). Pass '720p', '480p', '1440p', '4k'/'best', or 'audio'/'mp3' when the user explicitly requests it."},
                        "engine": {"type": "STRING", "description": "Optional engine override: 'auto' (default), 'yt_dlp' (force yt-dlp for any supported webpage URL), or 'idm'."},
                        "filename": {"type": "STRING", "description": "Optional suggested output filename (e.g. 'Episode_08.mp4')."},
                        "folder": {"type": "STRING", "description": "Optional existing local destination folder path."},
                        "start_now": {"type": "BOOLEAN", "description": "For IDM direct downloads: if true, start immediately without IDM confirmation popup (default false)."}
                    }
                }
            },
            {
                "name": "local_ocr",
                "description": "Extract Arabic, French, and English text offline from any local image (.png/.jpg/.webp/.bmp/.tif) or scanned PDF (.pdf) using Windows built-in WinRT OCR. Use this when reading photographed certificates, scanned documents, forms, or screenshots without burning vision tokens. Set private_local=true only when the user explicitly wants sensitive PII kept 100% off-cloud (saves to .txt + copies to clipboard + shows HUD card without returning raw text).",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "path": {"type": "STRING", "description": "Local file path to an image or PDF (e.g. 'C:\\Users\\...\\scan.pdf' or filename on Desktop/Downloads)."},
                        "pages": {"type": "STRING", "description": "Optional PDF pages to OCR (e.g. '1-3' or '1,4'). Defaults to first 20 pages."},
                        "private_local": {"type": "BOOLEAN", "description": "Optional: if true, keep extracted text 100% local (save .txt, clipboard, HUD card) without returning raw text to cloud."},
                        "save_txt": {"type": "BOOLEAN", "description": "Optional: if true, also write extracted text to <filename>_ocr.txt next to the file."}
                    },
                    "required": ["path"]
                }
            },
            {
                "name": "clean_document_to_pdf",
                "description": "Turn any photographed document, exam photo, screenshot, scanned PDF, or Markdown/text note (.md/.txt) into a clean pure-white A4 PDF. Supports three modes: 'typeset' (DEFAULT — extracts and faithfully re-types the content onto a brand-new clean white selectable-text A4 document with crisp Arabic/French typography and math symbols, as if freshly typed on a keyboard!), 'crisp_white' (CamScanner-style visual cleanup keeping original diagrams/circuits/stamps on pure white background), and 'bw_scan' (high-contrast black-and-white scan).",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "path": {"type": "STRING", "description": "Local file path to an image (.png/.jpg/.jpeg/.webp), scanned PDF (.pdf), or Markdown/text file (.md/.txt). Automatically resolves OneDrive Desktop/Documents/Downloads."},
                        "output_path": {"type": "STRING", "description": "Optional destination .pdf path (defaults to <filename>_clean.pdf next to the source file)."},
                        "pages": {"type": "STRING", "description": "Optional PDF page range (e.g. '1-5'). Defaults to first 20 pages."},
                        "mode": {"type": "STRING", "description": "Mode: 'typeset' (default, brand-new freshly typed selectable-text A4 white PDF), 'crisp_white' (CamScanner photo cleanup keeping diagrams/stamps), or 'bw_scan'."}
                    },
                    "required": ["path"]
                }
            },
            {
                "name": "create_pdf_document",
                "description": "Create a real, valid, cleanly typeset A4 PDF file directly from Markdown, plain text, tables, and LaTeX math formulas ($...$ / $$...$$, fractions, partial derivatives, Arabic RTL + French/English LTR). ALWAYS use this tool whenever the user asks to create or save a PDF document from scratch — NEVER use manage_file(write_text) on a .pdf path!",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "output_path": {"type": "STRING", "description": "Target .pdf path (e.g. 'Desktop/Regle_Chaine.pdf'). Defaults to Desktop if relative."},
                        "title": {"type": "STRING", "description": "Document heading/title shown at the top of the PDF."},
                        "content": {"type": "STRING", "description": "Markdown text with optional LaTeX math ($...$ or $$...$$), bullet lists, numbered steps, and tables."}
                    },
                    "required": ["output_path", "content"]
                }
            },
            {
                "name": "search_conversation_history",
                "description": "Search the real saved transcript of past conversations with the user (earlier today, yesterday, last week). Call this BEFORE answering any question like 'do you remember...?', 'what did we say yesterday?', 'what was that project?'. Pass a few distinctive keywords in `query` (try both Arabic and Latin spellings of names, e.g. 'علي بابا' and 'alibaba'); or pass only `day` ('today', 'yesterday' or YYYY-MM-DD) with no query to list what the user asked on that day. Never claim to remember or not remember a past conversation without checking this first.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "query": {"type": "STRING", "description": "Distinctive keywords to look for; leave empty to list a whole day."},
                        "day": {"type": "STRING", "description": "Optional: today, yesterday, or YYYY-MM-DD."},
                        "days_back": {"type": "INTEGER", "description": "How many days back to search when no day is given; default 30, maximum 365."},
                        "limit": {"type": "INTEGER", "description": "Maximum matches, default 6."}
                    }
                }
            },
            {
                "name": "list_memories",
                "description": "List saved local memories, optionally filtered by category. Use only when the user asks to review what JARVIS remembers.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {"kind": {"type": "STRING", "description": "Optional category such as profile, preference, fact, or project."}}
                }
            },
            {
                "name": "delete_memory",
                "description": "Remove a saved local memory when the user explicitly asks JARVIS to forget it.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "key": {"type": "STRING", "description": "Exact memory key to remove."},
                        "kind": {"type": "STRING", "description": "Memory category; defaults to fact."}
                    },
                    "required": ["key"]
                }
            },
            {
                "name": "list_saved_scripts",
                "description": "List previously generated AI video scripts stored in work/scripts/.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "limit": {"type": "INTEGER", "description": "Maximum number of scripts to return (default: 10)."}
                    }
                }
            },
            {
                "name": "search_project_code",
                "description": "Search for a keyword, function, or symbol across the linked project code.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "query": {"type": "STRING", "description": "Search query or code symbol."}
                    },
                    "required": ["query"]
                }
            },

        ]

    },
    {
        "function_declarations": [
            {
                "name": "save_routine",
                "description": "Save a named routine that Jarvis will remember and can run on demand or automatically. A routine is an ordered list of natural-language steps. Use this when the user says 'remember that when I stream do X Y Z' or 'every day at 9 AM do X'. Trigger types: 'manual' (run when asked), 'time' (HH:MM format), 'app_opened' (app name), 'keyword' (spoken phrase).",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING", "description": "Short unique routine name, e.g. 'streaming', 'morning', 'gaming'."},
                        "steps": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Ordered list of natural-language actions."},
                        "trigger": {"type": "STRING", "description": "When to run: 'manual', 'time', 'app_opened', or 'keyword'. Default: manual."},
                        "trigger_value": {"type": "STRING", "description": "HH:MM for time, app name for app_opened, phrase for keyword."},
                        "description": {"type": "STRING", "description": "Human-readable description of this routine."}
                    },
                    "required": ["name", "steps"]
                }
            },
            {
                "name": "run_routine",
                "description": "Run a previously saved named routine immediately. Use when the user says 'run the streaming routine', 'start my morning routine', 'ابدأ روتين الستريم'.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING", "description": "Routine name to run, e.g. 'streaming', 'morning'."}
                    },
                    "required": ["name"]
                }
            },
            {
                "name": "list_routines",
                "description": "List all saved routines with triggers and step counts. Use when asked 'what routines do you know?', 'عندك روتينات؟'.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {}
                }
            },
            {
                "name": "delete_routine",
                "description": "Delete a saved routine by name.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING", "description": "Routine name to delete."}
                    },
                    "required": ["name"]
                }
            },
            {
                "name": "track_interest",
                "description": "Register a topic to monitor proactively for news ONLY when the user explicitly asks to follow/track updates on it (e.g. 'تابع أخبار X'). NEVER call this automatically just because the user played a TV video, cartoon, movie, or asked a one-off question.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "topic": {"type": "STRING", "description": "The topic name, e.g. 'GTA 6 News & Clips'."},
                        "keywords": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Optional search keywords to monitor, e.g. ['GTA 6 leak exe', 'GTA 6 PC release']."},
                        "category": {"type": "STRING", "description": "Category such as gaming, tech, creative, news."}
                    },
                    "required": ["topic"]
                }
            },
            {
                "name": "list_interests",
                "description": "List all topics and interests that Jarvis is currently tracking on his radar.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {}
                }
            },
            {
                "name": "check_interest_radar",
                "description": "Immediately scan the web and news for fresh updates, leaks, or breakthroughs on tracked interests (e.g. GTA 6, games, tech) and summarize any new findings.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "topic": {"type": "STRING", "description": "Optional topic filter, or empty to scan all active interests."}
                    }
                }
            },
            {
                "name": "untrack_interest",
                "description": "Immediately remove a topic from Jarvis's proactive news radar whenever the user says they are not interested, it belongs to someone else (e.g. their brother), or asks to stop updates about it. Accepts partial names (e.g. 'Sonic Boom' removes 'Sonic Boom series').",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "topic": {"type": "STRING", "description": "The topic name to stop tracking."}
                    },
                    "required": ["topic"]
                }
            }
        ]
    }

]

# ───────────────────────── VIDEO ENGINE TOOLS ─────────────────────────
TOOL_DECLARATIONS += [
    {
        "function_declarations": [
            {
                "name": "render_neon_video",
                "description": (
                    "Renders a full cinematic Arabic motion-graphics video using the Neon Stickman engine "
                    "(dark neon grid + animated stickman + Arabic RTL titles). "
                    "Requires an audio file path. Returns the path to the final MP4."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "audio_path": {
                            "type": "string",
                            "description": "Absolute path to the audio file (.mp3, .wav, or .m4a). The video duration will match the audio."
                        },
                        "output_dir": {
                            "type": "string",
                            "description": "Optional directory to save the final MP4. Defaults to video_engine/engines/neon_stickman/out/"
                        }
                    },
                    "required": ["audio_path"]
                }
            },
            {
                "name": "render_neon_preview",
                "description": (
                    "Renders 1–5 still-frame PNG previews from the Neon Stickman engine at specified timestamps. "
                    "Useful to preview a scene before committing to a full render."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "times": {
                            "type": "array",
                            "items": {"type": "number"},
                            "description": "List of timestamps in seconds to render, e.g. [1.0, 5.0, 16.0]"
                        },
                        "audio_path": {
                            "type": "string",
                            "description": "Optional audio path for audio-envelope context."
                        }
                    },
                    "required": []
                }
            },
            {
                "name": "render_athar_video",
                "description": (
                    "Renders a documentary-style Arabic gold karaoke video using the Athar Remotion engine "
                    "(React/TypeScript, animated Arabic text, gold/dark palette). "
                    "Requires an audio file."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "audio_path": {
                            "type": "string",
                            "description": "Absolute path to the audio file (.mp3). It will be used as the video's audio track."
                        },
                        "composition": {
                            "type": "string",
                            "description": "Remotion composition ID from src/Root.tsx (default: 'Athar')."
                        },
                        "output_path": {
                            "type": "string",
                            "description": "Optional full path for the final MP4 output."
                        }
                    },
                    "required": ["audio_path"]
                }
            },
            {
                "name": "check_recent_emails",
                "description": "Read-only check of recent inbox email headers (sender, subject, date, security/priority classification) via IMAP without marking them read or modifying the mailbox. Never exposes OTP codes or passwords.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "limit": {"type": "INTEGER", "description": "Maximum number of recent emails to list (1-20, default 10)."},
                        "unread_only": {"type": "BOOLEAN", "description": "If true (default), inspect only unread emails; set false to see latest read and unread headers."},
                    },
                },
            },
            {
                "name": "set_gaming_mode",
                "description": "Turn gaming mode on/off or check it. When on, JARVIS pauses non-essential background work (news radar, proactive suggestions, conversation digest, health report, phone-inbox polling) to save CPU/RAM/FPS. Voice, Telegram, security email watcher, TV control and reminders keep working. Use for 'وضع الألعاب' / 'gaming mode' / 'I'm going to play'.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "action": {"type": "STRING", "description": "'on', 'off' or 'status'."},
                    },
                    "required": ["action"],
                },
            },
            {
                "name": "get_email_watcher_status",
                "description": "Check whether JARVIS's background read-only email security & priority watcher is configured, running, and how many urgent alerts it has sent.",
            },
            {
                "name": "execute_autonomous_task",
                "description": (
                    "Run generated Python in the approval-gated sandbox for calculations, data or format conversion, "
                    "and processing content. For user files, always use manage_file, read_text_file, list_files, "
                    "or search_files to create, read, edit, list, or search; do not use this tool for those operations. "
                    "The sandbox enforces the active folder permissions and blocks deletion, process execution, and network access."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "instruction": {
                            "type": "string",
                            "description": "Short description of what this task accomplishes (e.g. 'Delete slides 14 and 16 from presentation')."
                        },
                        "code": {
                            "type": "string",
                            "description": "Complete, executable Python code that carries out the task."
                        },
                        "tag": {
                            "type": "string",
                            "description": "Short category or skill identifier (e.g. 'pptx_edit', 'file_convert')."
                        }
                    },
                    "required": ["instruction", "code"]
                }
            }
        ]
    }
]

_VOICE_TOOL_NAMES = {
    # Core execution & fallback orchestration
    "delegate_task",
    # Direct apps, audio, media, specs & screen
    "launch_application", "close_application",
    "get_system_specs", "get_system_status",
    "adjust_system_volume", "mute_system_volume", "media_control",
    "take_screenshot", "analyze_screen",
    # Direct files, notes & PDF study
    "manage_file", "manage_file_batch", "read_text_file",
    "list_files", "search_files", "read_pdf_document", "local_ocr", "clean_document_to_pdf", "create_pdf_document", "open_file",
    # Direct quick web & daily info
    "search_web", "open_url", "browser_control", "browser_profiles_tool", "idm_download", "get_current_time", "get_weather",
    # Direct WhatsApp & Discord daily actions
    "check_whatsapp_notifications", "read_whatsapp_chat", "send_whatsapp_message",
    "send_whatsapp_voice_note", "play_whatsapp_voice_note", "transcribe_whatsapp_voice_note",
    "stop_whatsapp_voice_note", "get_whatsapp_group_digest", "manage_whatsapp_watched_groups",
    "inspect_whatsapp_study_image",
    "send_discord_message", "check_discord_messages", "discord_control", "send_telegram_message", "list_telegram_groups", "send_telegram_file", "tv_control",
    "check_recent_emails", "get_email_watcher_status", "set_gaming_mode",
    "show_desktop_card", "dismiss_desktop_card", "list_desktop_cards", "update_desktop_card",
    "unishare_manager",
    # Persistent reminders, commitments, memory, routines, interests & video studio
    "local_timer_reminder", "acknowledge_reminder", "save_commitment",
    "update_commitment", "get_companion_briefing",
    "remember_fact", "learn_correction", "recall_memory", "search_conversation_history", "manage_learning", "list_memories", "delete_memory",
    "save_routine", "list_routines", "run_routine", "delete_routine",
    "track_interest", "list_interests", "check_interest_radar", "untrack_interest",
    "render_neon_video", "render_neon_preview", "render_athar_video",
}
VOICE_TOOL_DECLARATIONS = [{
    "function_declarations": [
        declaration
        for group in TOOL_DECLARATIONS
        for declaration in group.get("function_declarations", [])
        if declaration.get("name") in _VOICE_TOOL_NAMES
    ]
}]
_ACTIVE_MCP_BRIDGE: Any = None
_ACTIVE_MCP_LOOP: Any = None


def set_active_mcp_bridge(bridge: Any, loop: Any = None) -> None:
    """Expose active MCP declarations to voice and delegated task planners."""
    global _ACTIVE_MCP_BRIDGE, _ACTIVE_MCP_LOOP
    _ACTIVE_MCP_BRIDGE = bridge
    _ACTIVE_MCP_LOOP = loop
    mcp_groups = bridge.declarations() if bridge is not None else []
    TOOL_DECLARATIONS[:] = [
        group for group in TOOL_DECLARATIONS
        if not any(
            str(declaration.get("name", "")).startswith("mcp_")
            for declaration in group.get("function_declarations", [])
        )
    ]
    TOOL_DECLARATIONS.extend(mcp_groups)
    voice_declarations = [
        declaration
        for group in TOOL_DECLARATIONS
        for declaration in group.get("function_declarations", [])
        if declaration.get("name") in _VOICE_TOOL_NAMES
        or str(declaration.get("name", "")).startswith("mcp_")
    ]
    VOICE_TOOL_DECLARATIONS[:] = [{"function_declarations": voice_declarations}]


def prepare_autonomous_task(instruction: str, code: str, tag: str = "") -> dict[str, Any]:
    """Stage an autonomous Python code execution. Requires strictly physical UI confirmation."""
    import smart_runtime
    # 1. AST Static Verification
    is_valid, reason = smart_runtime.validate_code_ast(code)
    if not is_valid:
        return {"ok": False, "error": f"Security violation: {reason}", "blocked": True}

    # 2. Strict Hash and Token Locking
    code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
    token = f"task_{uuid.uuid4().hex[:6]}"
    created_at = time.time()

    pending_payload = {
        "action": "execute_autonomous_task",
        "instruction": instruction,
        "code": code,
        "code_hash": code_hash,
        "tag": tag,
        "created_at": created_at,
        "expires_at": created_at + 300,  # Strict 5-minute expiry
    }

    with _PENDING_CONFIRMATIONS_LOCK:
        _PENDING_CONFIRMATIONS[token] = ("execute_autonomous_task", pending_payload)
    _persist_pending_confirmation(token)
    _schedule_autonomous_expiry(token, code_hash, pending_payload["expires_at"])

    return {
        "ok": True,
        "awaiting_approval": True,
        "confirmation_token": token,
        "message": f"Code prepared for '{instruction}'. Review and decide in the web panel within 5 minutes. Voice approval is disabled for security.",
        "_user_visible_outcome": "PENDING WEB PANEL APPROVAL: The exact Python code is queued for review in the local web panel."
    }


def _verify_and_execute_task(arguments: dict[str, Any]) -> dict[str, Any]:
    """Verify that approval was legitimately granted and recorded in the server registry.
    Direct execution with _confirmed=True without verified server approval is strictly blocked.
    """
    token = str(arguments.get("confirmation_token", "")).strip()
    if not token:
        return {
            "ok": False,
            "error": "Security Rejection: Direct execution forbidden. Code execution requires human approval registered in server approval records.",
            "blocked": True,
        }

    with _PENDING_CONFIRMATIONS_LOCK:
        record = _PENDING_CONFIRMATIONS.get(token)
        if not record:
            return {"ok": False, "error": "Security Rejection: Invalid or expired confirmation token in server registry.", "blocked": True}
        action, payload = record
        if action != "execute_autonomous_task":
            return {"ok": False, "error": "Security Rejection: Token action mismatch.", "blocked": True}

        if not payload.get("human_approved", False):
            return {"ok": False, "error": "Security Rejection: Approval missing human confirmation flag in server registry.", "blocked": True}

        code = payload.get("code", "")
        code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
        if code_hash != payload.get("code_hash", ""):
            return {"ok": False, "error": "Security Rejection: Code hash mismatch in server registry.", "blocked": True}

        _PENDING_CONFIRMATIONS.pop(token, None)
        _remove_pending_confirmation(token)

    import smart_runtime
    return smart_runtime.run_task(
        instruction=payload.get("instruction", ""),
        code=code,
        tag=payload.get("tag", ""),
    )


def _handle_ui_decision(token: str, expected_hash: str, approved: bool) -> None:
    """Disabled: code approvals are submitted only from the authenticated web panel."""
    print("[cockpit-ui] Code approval cards are disabled; use the local web panel.")


def get_jarvis_diagnostics() -> dict[str, Any]:
    """Return a small, safe operational summary without exposing secrets."""

    recent: list[dict[str, Any]] = []

    try:

        if AUDIT_LOG.is_file():

            for line in AUDIT_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]:

                try:

                    item = json.loads(line)

                    recent.append({key: item.get(key) for key in ("timestamp", "tool", "ok", "duration_ms")})

                except json.JSONDecodeError:

                    continue

    except OSError:

        pass

    return {"ok": True, "recent_tool_activity": recent, "audit_log": str(AUDIT_LOG)}





def write_daily_health_report() -> dict[str, Any]:

    """Write a compact local health report from the audit log."""

    diagnostics = get_jarvis_diagnostics()

    items = diagnostics.get("recent_tool_activity", [])

    failures = sum(1 for item in items if item.get("ok") is False)

    durations = [float(item.get("duration_ms") or 0) for item in items]

    average_ms = round(sum(durations) / len(durations), 1) if durations else 0

    report = (

        f"# Jarvis Daily Health Report\n\n"

        f"- Generated: {dt.datetime.now().astimezone().isoformat()}\n"

        f"- Recent tool calls: {len(items)}\n"

        f"- Recent failures: {failures}\n"

        f"- Average tool latency: {average_ms} ms\n"

        f"- Permission profile: {os.getenv('JARVIS_PERMISSION_PROFILE', 'normal')}\n"

        f"- Active MCP servers: {os.getenv('JARVIS_MCP_SERVERS', 'fetch')}\n"

    )

    destination = RESEARCH_REPORTS_DIR / "jarvis-daily-health.md"

    try:

        destination.parent.mkdir(parents=True, exist_ok=True)

        destination.write_text(report, encoding="utf-8")

        return {"ok": True, "path": str(destination), "failures": failures, "average_ms": average_ms}

    except OSError as exc:

        return {"ok": False, "error": str(exc)}




_VISION_APPROVAL_TOOLS = {
    "analyze_screen",
    "inspect_screen_selection_or_cursor",
}

_TIER_3_TOOLS = {
    "run_allowed_command",
    "run_background_command",
    "apply_code_edit",
    "send_whatsapp_message",
    "send_whatsapp_voice_note",
    "send_phone_chat_message",
    "send_phone_chat_attachment",
    "send_phone_notification",
    "speak_discord_voice_channel",
    "delete_discord_channel",
    "delete_discord_message",
    "approve_openrouter_fallback",
    "approve_openrouter_vision",
    "execute_autonomous_task",
    *_VISION_APPROVAL_TOOLS,
}
_CONFIRMATION_REQUIRED_TOOLS = _TIER_3_TOOLS - {"execute_autonomous_task"}

_READ_ONLY_BLOCKED_TOOLS = {

    "send_whatsapp_message", "save_contact", "send_phone_notification", "schedule_phone_call", "set_android_alarm",
    "send_whatsapp_voice_note", "manage_whatsapp_vip", "manage_whatsapp_watched_groups",
    "approve_openrouter_fallback", "approve_openrouter_vision",

    "connect_phone", "pair_phone", "setup_phone_usb_wireless", "phone_tap", "phone_type", "discord_control", "send_discord_message", "speak_discord_voice_channel",
    "create_discord_channel", "edit_discord_channel", "create_discord_thread", "manage_discord_message", "create_discord_poll", "create_discord_category", "configure_discord_server", "create_discord_role", "assign_discord_role",

    "universal_input", "activate_desktop_control", "activate_open_desktop_window", "run_allowed_command", "run_background_command", "manage_file", "manage_file_batch", "create_pdf_document", "clean_document_to_pdf", "launch_application", "launch_discovered_app",

    "launch_steam_game", "open_url", "browser_control", "media_control", "mute_system_volume", "adjust_system_volume",
    "speak_discord_voice_channel", "start_discord_live_voice", "stop_discord_live_voice",

}

_PENDING_CONFIRMATIONS: dict[str, tuple[str, dict[str, Any]]] = {}
_PENDING_CONFIRMATIONS_LOCK = threading.RLock()
_AUTONOMOUS_EXPIRY_TIMERS: dict[str, threading.Timer] = {}
_PENDING_CONFIRMATION_TTL_SECONDS = 5 * 60
_RESOLVED_CONFIRMATION_TTL_SECONDS = 15 * 60
_TERMINAL_CONFIRMATION_STATES = {"completed", "failed", "rejected", "expired"}

_LAST_USER_CONFIRMATION_TEXT = ""
_SCREEN_APPROVAL_SCOPE_UNTIL = 0.0
_SCREEN_TOOLS = {"take_screenshot", "analyze_screen", "inspect_screen_selection_or_cursor"}


def _enqueue_code_event(message: str) -> None:
    try:
        from proactive_engine import enqueue_suggestion
        if not enqueue_suggestion(message):
            print("[cockpit-ui] Live event queue is unavailable.")
    except Exception as exc:
        print(f"[cockpit-ui] Could not queue code result: {type(exc).__name__}: {exc}")


def _cancel_autonomous_expiry(token: str) -> None:
    with _PENDING_CONFIRMATIONS_LOCK:
        timer = _AUTONOMOUS_EXPIRY_TIMERS.pop(token, None)
    if timer is not None:
        timer.cancel()


def _schedule_autonomous_expiry(token: str, code_hash: str, expires_at: float) -> None:
    delay = max(0.0, expires_at - time.time())
    timer = threading.Timer(delay, _expire_autonomous_task, args=(token, code_hash))
    timer.daemon = True
    with _PENDING_CONFIRMATIONS_LOCK:
        previous = _AUTONOMOUS_EXPIRY_TIMERS.pop(token, None)
        _AUTONOMOUS_EXPIRY_TIMERS[token] = timer
    if previous is not None:
        previous.cancel()
    timer.start()


def _expire_autonomous_task(token: str, expected_hash: str) -> None:
    expired = False
    with _PENDING_CONFIRMATIONS_LOCK:
        pending = _PENDING_CONFIRMATIONS.get(token)
        if pending and pending[0] == "execute_autonomous_task":
            payload = pending[1]
            if payload.get("code_hash") == expected_hash:
                remaining = float(payload.get("expires_at", 0)) - time.time()
                if remaining > 0:
                    _schedule_autonomous_expiry(token, expected_hash, time.time() + remaining + 0.05)
                    return
                _PENDING_CONFIRMATIONS.pop(token, None)
                expired = True
        _AUTONOMOUS_EXPIRY_TIMERS.pop(token, None)
    if expired:
        _remove_pending_confirmation(token)
        _enqueue_code_event("[CODE_EXPIRED]")
        print(f"[cockpit-ui] Task {token} expired.")


def clear_screen_approval_scope() -> None:
    """End the short screen-access scope and discard its cached image."""
    global _SCREEN_APPROVAL_SCOPE_UNTIL
    _SCREEN_APPROVAL_SCOPE_UNTIL = 0.0
    try:
        from tools_vision import clear_approved_capture_cache
        clear_approved_capture_cache()
    except Exception:
        pass


def _begin_screen_approval_scope() -> None:
    """Allow one approved frame to be reused during the current model turn."""
    global _SCREEN_APPROVAL_SCOPE_UNTIL
    clear_screen_approval_scope()
    _SCREEN_APPROVAL_SCOPE_UNTIL = time.monotonic() + 180


def _screen_approval_scope_active() -> bool:
    if _SCREEN_APPROVAL_SCOPE_UNTIL <= time.monotonic():
        if _SCREEN_APPROVAL_SCOPE_UNTIL:
            clear_screen_approval_scope()
        return False
    return True


def _save_pending_confirmations() -> None:
    """Persist confirmation gates so a dashboard/process restart does not
    silently discard an action that the user has already reviewed."""
    try:
        with _PENDING_CONFIRMATIONS_LOCK:
            snapshot = list(_PENDING_CONFIRMATIONS.items())
        with _pending_confirmation_store_lock():
            previous = _read_pending_confirmation_rows()
            rows = dict(previous)
            for token, (name, raw_arguments) in snapshot:
                rows[token] = _pending_confirmation_row(token, name, raw_arguments, previous.get(token))
            _write_pending_confirmation_rows(rows)
    except Exception:
        pass


@contextmanager
def _pending_confirmation_store_lock():
    """Serialize approval-file mutations across the dashboard and JARVIS processes."""
    lock_path = PENDING_CONFIRMATIONS_FILE.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        try:
            with lock_path.open("xb") as initial_lock:
                initial_lock.write(b"0")
                initial_lock.flush()
        except FileExistsError:
            pass
        with lock_path.open("r+b") as lock_file:
            import msvcrt
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        with lock_path.open("a+b") as lock_file:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_pending_confirmation_rows() -> dict[str, dict[str, Any]]:
    try:
        value = json.loads(PENDING_CONFIRMATIONS_FILE.read_text(encoding="utf-8"))
        return {str(key): row for key, row in value.items() if isinstance(row, dict)} if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


_REPLACE_BACKOFF_SECONDS = (0.01, 0.02, 0.03, 0.05, 0.07, 0.09, 0.12, 0.15, 0.18)


def _write_pending_confirmation_rows(rows: dict[str, dict[str, Any]]) -> None:
    PENDING_CONFIRMATIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = PENDING_CONFIRMATIONS_FILE.with_name(
        f"{PENDING_CONFIRMATIONS_FILE.stem}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    )
    temporary.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(len(_REPLACE_BACKOFF_SECONDS) + 1):
        try:
            os.replace(temporary, PENDING_CONFIRMATIONS_FILE)
            return
        except PermissionError as exc:
            if attempt >= len(_REPLACE_BACKOFF_SECONDS):
                print(f"[tools] Failed to replace {PENDING_CONFIRMATIONS_FILE}: {type(exc).__name__}: {exc}")
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
                return
            time.sleep(_REPLACE_BACKOFF_SECONDS[attempt])


def _confirmation_timestamp(value: Any, default: float = 0.0) -> float:
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return timestamp if math.isfinite(timestamp) else default


def _pending_confirmation_expiry(row: dict[str, Any]) -> float:
    created_at = _confirmation_timestamp(row.get("created_at"))
    arguments = row.get("arguments")
    expiry = row.get("expires_at")
    if expiry is None and isinstance(arguments, dict):
        expiry = arguments.get("expires_at")
    return _confirmation_timestamp(expiry, created_at + _PENDING_CONFIRMATION_TTL_SECONDS)


def _pending_confirmation_is_stale(row: dict[str, Any], now: float) -> bool:
    created_at = _confirmation_timestamp(row.get("created_at"))
    decision_state = row.get("decision_state")
    if isinstance(decision_state, str) and decision_state in _TERMINAL_CONFIRMATION_STATES:
        resolved_at = _confirmation_timestamp(row.get("decided_at"), created_at)
        return now - resolved_at >= _RESOLVED_CONFIRMATION_TTL_SECONDS
    return _pending_confirmation_expiry(row) <= now


def _pending_confirmation_row(token: str, name: str, raw_arguments: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    arguments = dict(raw_arguments)
    created_at = _confirmation_timestamp(
        (previous or {}).get("created_at", arguments.get("created_at")),
        time.time(),
    )
    expires_at = _confirmation_timestamp(
        (previous or {}).get("expires_at", arguments.get("expires_at")),
        created_at + _PENDING_CONFIRMATION_TTL_SECONDS,
    )
    record = {
        "name": name,
        "arguments": {key: value for key, value in arguments.items() if key not in {"_decision", "_decision_state"}},
        "created_at": created_at,
        "expires_at": expires_at,
    }
    decision = arguments.get("_decision", (previous or {}).get("decision"))
    decision_state = arguments.get("_decision_state", (previous or {}).get("decision_state", "pending"))
    if decision in {"approve", "reject"}:
        record["decision"] = decision
        record["decision_state"] = decision_state
        for field in ("decided_at", "claimed_by_pid", "claimed_at", "result"):
            if field in (previous or {}):
                record[field] = previous[field]
    return record


def _persist_pending_confirmation(token: str) -> None:
    """Atomically update one approval without overwriting other processes' rows."""
    with _PENDING_CONFIRMATIONS_LOCK:
        pending = _PENDING_CONFIRMATIONS.get(str(token))
    if pending is None:
        return
    name, arguments = pending
    with _pending_confirmation_store_lock():
        rows = _read_pending_confirmation_rows()
        rows[str(token)] = _pending_confirmation_row(str(token), name, arguments, rows.get(str(token)))
        _write_pending_confirmation_rows(rows)


def _remove_pending_confirmation(token: str) -> None:
    """Atomically consume one approval while preserving concurrent requests."""
    with _pending_confirmation_store_lock():
        rows = _read_pending_confirmation_rows()
        if rows.pop(str(token), None) is not None:
            _write_pending_confirmation_rows(rows)


def _refresh_pending_confirmation_cache(rows: dict[str, dict[str, Any]]) -> None:
    with _PENDING_CONFIRMATIONS_LOCK:
        _PENDING_CONFIRMATIONS.clear()
        _PENDING_CONFIRMATIONS.update({
            token: (str(row.get("name", "")), dict(row.get("arguments") or {}))
            for token, row in rows.items()
            if isinstance(row.get("name"), str) and isinstance(row.get("arguments"), dict)
        })


def list_resolved_decision_ids() -> list[tuple[str, bool]]:
    """Return tool/code approvals already decided in the shared store."""
    _load_pending_confirmations()
    with _pending_confirmation_store_lock():
        rows = _read_pending_confirmation_rows()
    return [
        (token, row.get("decision") == "approve")
        for token, row in rows.items()
        if row.get("decision_state") == "decided" and row.get("decision") in {"approve", "reject"}
    ]


_EDITABLE_DRAFT_FIELDS: dict[str, tuple[str, ...]] = {
    "send_discord_message": ("message", "content"),
    "send_whatsapp_message": ("message", "text"),
    "send_telegram_message": ("message", "text"),
}


def resolve_decision(
    request_id: str,
    approve: bool | str,
    *,
    execute: bool = False,
    edited_arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a web-panel decision, or execute that recorded decision in JARVIS.

    The dashboard calls this without ``execute`` to record the click. The JARVIS
    worker calls the same resolver with ``execute=True`` after reading that
    shared decision. Folder requests retain their prepared-operation store;
    tool and code requests use pending_confirmations.json.
    """
    clean_id = str(request_id or "").strip()
    if not clean_id or len(clean_id) > 128:
        return {"ok": False, "error": "A valid decision id is required."}

    folder_request = None
    try:
        import folder_policy
        folder_request = folder_policy.peek_access_request(clean_id)
    except Exception:
        folder_policy = None

    if folder_request is not None:
        if not execute:
            if approve is True or approve == "allow_once":
                folder_decision = "allow_once"
            elif approve == "add_folder":
                folder_decision = "add_folder"
            elif approve is False or approve == "reject":
                folder_decision = "reject"
            else:
                return {"ok": False, "error": "Choose allow_once, add_folder, or reject."}
            saved = folder_policy.record_access_decision(clean_id, folder_decision)
            if saved is None:
                return {"ok": False, "error": "This folder request is missing, expired, or already decided."}
            return {"ok": True, "status": "decision_saved", "request_id": clean_id, "decision": folder_decision}
        if folder_request.get("tool") == "read_pdf_document":
            claimed_request = folder_policy.claim_access_decision(clean_id)
            if claimed_request is None:
                return {"ok": False, "error": "This folder request is missing, expired, or already claimed."}
            if claimed_request.get("decision") == "allow_once":
                arguments = dict(claimed_request.get("arguments") or {})
                arguments.pop("_folder_requested_field", None)
                try:
                    with folder_policy.temporary_access(
                        str(claimed_request.get("path", "")),
                        str(claimed_request.get("level", "read")),
                    ):
                        result = execute_tool("read_pdf_document", arguments)
                except Exception as exc:
                    result = {"ok": False, "error": f"PDF access approval execution failed ({type(exc).__name__})."}
                terminal_state = "completed" if result.get("ok") else "failed"
                completed_request = folder_policy.complete_access_decision(
                    clean_id,
                    terminal_state,
                    result,
                )
                if completed_request is None:
                    return {"ok": False, "error": "The approved PDF request could not be completed."}
                folder_policy.queue_access_result(terminal_state, completed_request, result)
                return {
                    "request": completed_request,
                    "state": terminal_state,
                    "result": result,
                }
            return folder_policy.process_claimed_access_decision(claimed_request) or {
                "ok": False,
                "error": "The PDF folder decision could not be processed.",
            }
        try:
            result = folder_policy.process_access_decision(clean_id)
        except AttributeError:
            result = folder_policy.process_next_access_decision()
        return result or {"ok": False, "error": "The folder decision was not available to the JARVIS worker."}

    _load_pending_confirmations()
    if not execute:
        decision = "approve" if approve is True else "reject" if approve is False else ""
        if not decision:
            return {"ok": False, "error": "Tool and code decisions must be approve or reject."}
        with _pending_confirmation_store_lock():
            rows = _read_pending_confirmation_rows()
            record = rows.get(clean_id)
            if not record or record.get("decision_state", "pending") != "pending":
                return {"ok": False, "error": "This approval is missing, expired, or already decided."}
            expiry = _pending_confirmation_expiry(record)
            if expiry <= time.time():
                rows.pop(clean_id, None)
                _write_pending_confirmation_rows(rows)
                _refresh_pending_confirmation_cache(rows)
                return {"ok": False, "error": "This approval has expired."}
            record["decision"] = decision
            record["decision_state"] = "decided"
            record["decided_at"] = time.time()
            # Safe draft-edit ladder: only whitelisted message body fields on outbound message
            # tools may be edited by the human before approval — recipients/channels/paths/code are immutable.
            if decision == "approve" and isinstance(edited_arguments, dict):
                allowed_fields = _EDITABLE_DRAFT_FIELDS.get(str(record.get("name", "")), ())
                if allowed_fields:
                    args_copy = dict(record.get("arguments") or {})
                    applied_fields: list[str] = []
                    for field in allowed_fields:
                        if field in edited_arguments and field in args_copy:
                            new_val = str(edited_arguments[field] or "").strip()[:4000]
                            if new_val and new_val != str(args_copy.get(field) or ""):
                                args_copy[field] = new_val
                                applied_fields.append(field)
                    if applied_fields:
                        record["arguments"] = args_copy
                        record["draft_edited_by_user"] = True
                        try:
                            from modules.core.background_log import log_background_event

                            log_background_event(
                                "approval",
                                "draft_edited",
                                ok=True,
                                detail=f"Edited {record.get('name')} fields={applied_fields}",
                                data={"tool": record.get("name"), "fields": applied_fields},
                            )
                        except Exception:
                            pass
            rows[clean_id] = record
            _write_pending_confirmation_rows(rows)
        _refresh_pending_confirmation_cache(rows)
        return {"ok": True, "status": "decision_saved", "request_id": clean_id, "decision": decision}

    claimed: dict[str, Any] | None = None
    with _pending_confirmation_store_lock():
        rows = _read_pending_confirmation_rows()
        record = rows.get(clean_id)
        wanted = "approve" if approve is True else "reject" if approve is False else str(approve)
        if not record or record.get("decision_state") != "decided" or record.get("decision") != wanted:
            return {"ok": False, "error": "The recorded approval decision is missing or already consumed."}
        expiry = _pending_confirmation_expiry(record)
        record["decision_state"] = "processing"
        record["claimed_by_pid"] = os.getpid()
        record["claimed_at"] = time.time()
        rows[clean_id] = record
        _write_pending_confirmation_rows(rows)
        claimed = dict(record)
    _refresh_pending_confirmation_cache(rows)

    name = str(claimed.get("name", ""))
    arguments = dict(claimed.get("arguments") or {})
    is_code = name == "execute_autonomous_task"
    if expiry <= time.time() and not is_code:
        result: dict[str, Any] = {"ok": False, "error": "This approval expired before execution."}
    elif wanted == "reject" and not is_code:
        result = {"ok": False, "decision": "rejected", "error": "Action rejected by the user; it was not executed."}
    elif is_code:
        if expiry <= time.time():
            result = {"ok": False, "error": "This code approval expired before execution."}
            _enqueue_code_event("[CODE_EXPIRED]")
        elif wanted == "reject":
            result = {"ok": False, "decision": "rejected", "error": "Code execution rejected by the user."}
            _enqueue_code_event("[CODE_REJECTED]")
        else:
            code = str(arguments.get("code", ""))
            if not secrets.compare_digest(hashlib.sha256(code.encode("utf-8")).hexdigest(), str(arguments.get("code_hash", ""))):
                result = {"ok": False, "error": "Security Rejection: Code hash mismatch in server approval records."}
            else:
                arguments["human_approved"] = True
                with _pending_confirmation_store_lock():
                    rows = _read_pending_confirmation_rows()
                    persisted = rows.get(clean_id)
                    if persisted and persisted.get("decision_state") == "processing":
                        persisted_args = dict(persisted.get("arguments") or {})
                        persisted_args["human_approved"] = True
                        persisted["arguments"] = persisted_args
                        rows[clean_id] = persisted
                        _write_pending_confirmation_rows(rows)
                with _PENDING_CONFIRMATIONS_LOCK:
                    _PENDING_CONFIRMATIONS[clean_id] = (name, arguments)
                try:
                    result = _verify_and_execute_task({"confirmation_token": clean_id})
                except Exception as exc:
                    result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            stdout = str(result.get("stdout") or result.get("error") or "").replace("\r", " ").replace("\n", " ")[:300]
            _enqueue_code_event(f"[CODE_RESULT ok={str(bool(result.get('ok'))).lower()} stdout={stdout}]")
        _record_permission_event(clean_id, name, arguments, "rejected" if wanted == "reject" else ("executed" if result.get("ok") else "execution_failed"), result)
        with _pending_confirmation_store_lock():
            rows = _read_pending_confirmation_rows()
            persisted = rows.get(clean_id)
            if persisted and persisted.get("decision_state") == "processing":
                persisted["decision_state"] = "rejected" if wanted == "reject" else "completed" if result.get("ok") else "failed"
                persisted["result"] = {"ok": bool(result.get("ok")), "summary": str(result.get("error") or "Completed")[:200]}
                rows[clean_id] = persisted
                _write_pending_confirmation_rows(rows)
        _refresh_pending_confirmation_cache(rows)
        return result
    else:
        try:
            arguments.pop("_decision", None)
            arguments.pop("_decision_state", None)
            if name in _VISION_APPROVAL_TOOLS:
                _begin_screen_approval_scope()
            result = execute_tool(name, arguments, _confirmed=True)
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    decision_label = "rejected" if wanted == "reject" else ("executed" if result.get("ok") else "execution_failed")
    _record_permission_event(clean_id, name, arguments, decision_label, result)
    try:
        from proactive_engine import enqueue_suggestion
        payload = json.dumps({"request_id": clean_id, "tool": name, "decision": wanted, "result": result}, ensure_ascii=False)
        enqueue_suggestion("[PENDING_RESULT " + payload + "]")
    except Exception:
        pass
    with _pending_confirmation_store_lock():
        rows = _read_pending_confirmation_rows()
        current = rows.get(clean_id)
        if current and current.get("decision_state") == "processing":
            current["decision_state"] = "rejected" if wanted == "reject" else "completed"
            current["result"] = {"ok": bool(result.get("ok")), "summary": str(result.get("error") or result.get("message") or result.get("analysis") or result.get("explanation") or "Completed")[:200]}
            rows[clean_id] = current
            _write_pending_confirmation_rows(rows)
    _refresh_pending_confirmation_cache(rows)
    return result


def _load_pending_confirmations() -> dict[str, dict[str, Any]]:
    loaded: dict[str, tuple[str, dict[str, Any]]] = {}
    rows: dict[str, dict[str, Any]] = {}
    now = time.time()
    try:
        with _pending_confirmation_store_lock():
            data = _read_pending_confirmation_rows()
            rows = {
                token: item
                for token, item in data.items()
                if not _pending_confirmation_is_stale(item, now)
            }
            if len(rows) != len(data):
                try:
                    _write_pending_confirmation_rows(rows)
                except OSError as exc:
                    print(f"[tools] Failed to clean expired confirmations: {type(exc).__name__}: {exc}")
        for token, item in rows.items():
            name = item.get("name")
            arguments = item.get("arguments")
            if isinstance(name, str) and isinstance(arguments, dict):
                arguments = dict(arguments)
                if item.get("decision") in {"approve", "reject"}:
                    arguments["_decision"] = item["decision"]
                    arguments["_decision_state"] = item.get("decision_state", "decided")
                loaded[str(token)] = (name, arguments)
    except OSError as exc:
        print(f"[tools] Could not load pending confirmations: {type(exc).__name__}: {exc}")
    # The persisted file is shared by the voice process and dashboard process.
    # Replace the in-memory view so approvals handled elsewhere do not remain
    # stale and get replayed on a later voice turn.
    with _PENDING_CONFIRMATIONS_LOCK:
        _PENDING_CONFIRMATIONS.clear()
        _PENDING_CONFIRMATIONS.update(loaded)
    return rows


_load_pending_confirmations()


def _safe_permission_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Return reviewable action details without exposing credential-like values."""
    safe: dict[str, Any] = {}
    for key, value in arguments.items():
        key_text = str(key)
        if key_text == "outbound_text_preview":
            safe[key_text] = str(value or "")
        elif key_text == "context_snapshot":
            safe[key_text] = "[included verbatim in outbound_text_preview]"
        elif any(part in key_text.casefold() for part in ("password", "secret", "api_key", "token", "credential")):
            safe[key_text] = "[hidden]"
        elif isinstance(value, (str, int, float, bool)) or value is None:
            safe[key_text] = str(value)[:2_000] if value is not None else None
        elif isinstance(value, list):
            safe[key_text] = [str(item)[:500] for item in value[:20]]
        elif isinstance(value, dict):
            safe[key_text] = _safe_permission_arguments(value)
        else:
            safe[key_text] = str(value)[:500]
    return safe


def _record_permission_event(token: str, name: str, arguments: dict[str, Any], decision: str, result: dict[str, Any] | None = None) -> None:
    try:
        PERMISSION_AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "timestamp": dt.datetime.now().astimezone().isoformat(),
            "token": token[:24],
            "tool": name,
            "arguments": _safe_permission_arguments(arguments),
            "decision": decision,
        }
        if result is not None:
            row["result"] = _safe_permission_arguments(result)
        with PERMISSION_AUDIT_LOG.open("a", encoding="utf-8") as log:
            log.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def list_pending_confirmations() -> list[dict[str, Any]]:
    """List pending approvals for the authenticated desktop companion."""
    rows = _load_pending_confirmations()
    with _PENDING_CONFIRMATIONS_LOCK:
        snapshot = list(_PENDING_CONFIRMATIONS.items())
    return [
        {
            "token": token,
            "tool": name,
            "arguments": _safe_permission_arguments(arguments),
            "created_at": _confirmation_timestamp(rows[token].get("created_at")),
        }
        for token, (name, arguments) in snapshot
        if token in rows
        and arguments.get("_decision_state", rows[token].get("decision_state", "pending")) == "pending"
    ]


def get_permission_history(limit: int = 100) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    try:
        rows = [json.loads(line) for line in PERMISSION_AUDIT_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]]
        return [row for row in rows if isinstance(row, dict)]
    except (OSError, ValueError):
        return []


def reject_pending_confirmation(token: str) -> dict[str, Any]:
    _load_pending_confirmations()
    clean_token = str(token or "").strip()
    with _PENDING_CONFIRMATIONS_LOCK:
        pending = _PENDING_CONFIRMATIONS.pop(clean_token, None)
    _remove_pending_confirmation(clean_token)
    if pending is None:
        return {"ok": False, "error": "This approval is missing or expired."}
    name, arguments = pending
    _record_permission_event(clean_token, name, arguments, "rejected")
    return {"ok": True, "decision": "rejected", "message": "Action rejected; it was not executed."}


def approve_pending_confirmation(token: str) -> dict[str, Any]:
    """Approve a pending tool action only when called by the authenticated panel route."""
    return _confirm_pending_action(token, panel_approval=True)





def register_user_transcript(text: str) -> None:

    global _LAST_USER_CONFIRMATION_TEXT

    clear_screen_approval_scope()

    _LAST_USER_CONFIRMATION_TEXT = (text or "").strip().lower()[-500:]








# ------------------------------------------------------------------ ROUTINE TOOL HANDLERS

def _handle_save_routine(arguments: dict) -> dict:
    try:
        from routines_engine import save_routine
        steps = arguments.get("steps", [])
        if isinstance(steps, str):
            steps = [steps]
        result = save_routine(
            name=str(arguments.get("name", "unnamed")),
            steps=[str(s) for s in steps],
            trigger=str(arguments.get("trigger", "manual")),
            trigger_value=str(arguments.get("trigger_value", "")),
            description=str(arguments.get("description", "")),
        )
        return {"ok": True, "saved": result["name"], "steps_count": len(result["steps"]),
                "trigger": result["trigger"], "_user_visible_outcome": f"SUCCESS — Routine '{result['name']}' saved with {len(result['steps'])} steps."}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _handle_run_routine(name: str) -> dict:
    try:
        from routines_engine import get_routine, format_steps, mark_routine_ran
        routine = get_routine(name)
        if not routine:
            return {"ok": False, "error": f"No routine named '{name}' found. Use list_routines to see available routines."}
        task_text = format_steps(routine)
        from modules.core.task_orchestrator import run_task
        result = run_task(task_text)
        mark_routine_ran(name)
        return {"ok": True, "routine": name, "task_result": result,
                "_user_visible_outcome": f"SUCCESS — Routine '{name}' started."}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _handle_list_routines() -> dict:
    try:
        from routines_engine import list_routines
        routines = list_routines()
        if not routines:
            return {"ok": True, "routines": [], "summary": "No routines saved yet. Say 'save a routine' to create one.",
                    "_user_visible_outcome": "SUCCESS — No routines saved yet."}
        items = []
        for r in routines:
            trigger_desc = r.get("trigger", "manual")
            if trigger_desc != "manual" and r.get("trigger_value"):
                trigger_desc += f" ({r['trigger_value']})"
            items.append({
                "name": r["name"],
                "description": r.get("description", ""),
                "steps": len(r.get("steps", [])),
                "trigger": trigger_desc,
                "enabled": r.get("enabled", True),
                "last_run": r.get("last_run"),
            })
        return {"ok": True, "routines": items,
                "_user_visible_outcome": f"SUCCESS — {len(items)} routine(s): {', '.join(r['name'] for r in items)}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _handle_delete_routine(name: str) -> dict:
    try:
        from routines_engine import delete_routine
        deleted = delete_routine(name)
        if deleted:
            return {"ok": True, "_user_visible_outcome": f"SUCCESS — Routine '{name}' deleted."}
        return {"ok": False, "error": f"No routine named '{name}' found."}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ------------------------------------------------------------------ INTEREST RADAR HANDLERS

def _handle_track_interest(arguments: dict) -> dict:
    try:
        from interest_radar import get_radar
        radar = get_radar()
        topic = str(arguments.get("topic", "")).strip()
        if not topic:
            return {"ok": False, "error": "Topic is required."}
        keywords = arguments.get("keywords")
        if isinstance(keywords, str):
            keywords = [k.strip() for k in keywords.split(",") if k.strip()]
        category = str(arguments.get("category", "general"))
        item = radar.track(topic, keywords=keywords, category=category)
        return {
            "ok": True,
            "topic": item["topic"],
            "keywords": item["keywords"],
            "_user_visible_outcome": f"SUCCESS — Now tracking interest '{item['topic']}' with radar active."
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _handle_list_interests() -> dict:
    try:
        from interest_radar import get_radar
        interests = get_radar().list_all()
        if not interests:
            return {"ok": True, "interests": [], "_user_visible_outcome": "SUCCESS — No tracked interests yet."}
        summary_list = [f"{i['topic']} ({', '.join(i.get('keywords', [])[:3])})" for i in interests]
        return {
            "ok": True,
            "interests": interests,
            "_user_visible_outcome": f"SUCCESS — Tracking {len(interests)} topic(s): " + "; ".join(summary_list)
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _handle_check_interest_radar(topic: str = "") -> dict:
    try:
        from interest_radar import get_radar
        discoveries = get_radar().scan_for_updates(topic_filter=topic)
        if not discoveries:
            return {
                "ok": True,
                "fresh_discoveries": [],
                "_user_visible_outcome": f"SUCCESS — Radar scanned {topic or 'all interests'}: no new unread updates found right now."
            }
        summaries = [f"[{d['topic']}] {d['title']}: {d.get('summary', '')[:120]}" for d in discoveries[:4]]
        return {
            "ok": True,
            "fresh_discoveries": discoveries,
            "_user_visible_outcome": f"SUCCESS — Found {len(discoveries)} new update(s):\n" + "\n".join(summaries)
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _handle_untrack_interest(topic: str) -> dict:
    try:
        from interest_radar import get_radar
        removed = get_radar().untrack(topic)
        if removed:
            return {"ok": True, "_user_visible_outcome": f"SUCCESS — Stopped tracking '{topic}'."}
        return {"ok": False, "error": f"Topic '{topic}' was not found in tracked interests."}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ─────────────────── VIDEO ENGINE HANDLERS ────────────────────────────

def _handle_render_neon_video(arguments: dict) -> dict:
    """Render a full Neon Stickman MP4 video."""
    try:
        from video_engine.studio import render_neon_stickman
        audio_path = str(arguments.get("audio_path", ""))
        output_dir = arguments.get("output_dir", None)
        result = render_neon_stickman(audio_path=audio_path, output_dir=output_dir)
        if result.get("ok"):
            out = result["output"]
            return {
                "ok": True,
                "_user_visible_outcome": f"🎬 Neon Stickman video rendered successfully!\nPath: {out}",
                "output_path": out
            }
        return {"ok": False, "error": result.get("error", "Unknown render error")}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _handle_render_neon_preview(arguments: dict) -> dict:
    """Render still preview frames from the Neon Stickman engine."""
    try:
        from video_engine.studio import render_neon_still
        times = arguments.get("times", [1.0, 5.0, 16.0, 26.0, 32.0])
        audio_path = arguments.get("audio_path", None)
        result = render_neon_still(times=times, audio_path=audio_path)
        if result.get("ok"):
            outputs = result.get("outputs", [])
            paths_str = "\n".join(outputs)
            return {
                "ok": True,
                "_user_visible_outcome": f"🖼️ Preview stills rendered:\n{paths_str}",
                "outputs": outputs
            }
        return {"ok": False, "error": result.get("error", "Unknown error")}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _handle_render_athar_video(arguments: dict) -> dict:
    """Render an Athar Remotion documentary video."""
    try:
        from video_engine.studio import render_athar
        audio_path = str(arguments.get("audio_path", ""))
        composition = str(arguments.get("composition", "Athar"))
        output_path = arguments.get("output_path", None)
        result = render_athar(audio_path=audio_path, composition=composition, output_path=output_path)
        if result.get("ok"):
            out = result["output"]
            return {
                "ok": True,
                "_user_visible_outcome": f"🎞️ Athar video rendered successfully!\nPath: {out}",
                "output_path": out
            }
        return {"ok": False, "error": result.get("error", "Unknown render error")}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _confirm_action_with_mcp(token: str) -> dict[str, Any]:
    if (
        _ACTIVE_MCP_BRIDGE is not None
        and _ACTIVE_MCP_LOOP is not None
        and _ACTIVE_MCP_BRIDGE.has_pending_confirmation(token)
    ):
        import asyncio
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            future = asyncio.run_coroutine_threadsafe(
                _ACTIVE_MCP_BRIDGE.confirm(token),
                _ACTIVE_MCP_LOOP,
            )
            return future.result(timeout=60.0)
        return {"ok": False, "error": "MCP confirmations must be dispatched from a worker thread."}
    return _confirm_pending_action(token)


def _execute_tool_impl(name: str, arguments: dict[str, Any], _confirmed: bool = False) -> dict[str, Any]:

    if name.startswith("mcp_"):
        if _ACTIVE_MCP_BRIDGE is None:
            return {"ok": False, "error": "No MCP server is currently active."}
        if _ACTIVE_MCP_BRIDGE.requires_confirmation(name) and not _confirmed:
            return _ACTIVE_MCP_BRIDGE.prepare_confirmation(name, arguments)
        if _ACTIVE_MCP_LOOP is None:
            return {"ok": False, "error": "The MCP event loop is not available."}
        import asyncio
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            return {"ok": False, "error": "MCP tools must be dispatched from a worker thread, not the event-loop thread."}
        future = asyncio.run_coroutine_threadsafe(
            _ACTIVE_MCP_BRIDGE.call(name, arguments),
            _ACTIVE_MCP_LOOP,
        )
        return future.result(timeout=60.0)

    if os.getenv("JARVIS_PERMISSION_PROFILE", "normal").strip().lower() == "high_security" and name in _READ_ONLY_BLOCKED_TOOLS:

        return {"ok": False, "permission_denied": True, "error": f"Permission mode is read-only; {name} is disabled."}

    if name in _TIER_3_TOOLS and not _confirmed and not (name == "execute_autonomous_task" and arguments.get("action") == "execute"):
        try:
            from dashboard.settings import _load_settings
            permission_mode = _load_settings().get("permission_mode", "normal")
        except Exception:
            permission_mode = "read_only"
        if permission_mode == "read_only":
            return {"ok": False, "permission_denied": True, "error": f"Permission mode is read-only; {name} is disabled."}

    if name == "delete_discord_channel" and not _confirmed:
        from modules.discord.admin import resolve_discord_channel_delete_target
        requested_target = str(arguments.get("channel_name_or_id", "")).strip()
        resolved = resolve_discord_channel_delete_target(requested_target)
        if not resolved.get("ok"):
            return resolved
        arguments = {
            **arguments,
            "channel_name_or_id": str(resolved["channel_id"]),
            "requested_target": requested_target,
            "resolved_name": str(resolved.get("name", "")),
            "resolved_server": str(resolved.get("server", "")),
            "resolved_category": str(resolved.get("category", "")),
        }

    if name == "delete_discord_message" and not _confirmed:
        import discord_service as _discord_service
        resolved = _discord_service.resolve_discord_message_delete_target(
            str(arguments.get("channel_id", "")), str(arguments.get("message_id", ""))
        )
        if not resolved.get("ok"):
            return resolved
        arguments = {**arguments, **resolved}

    if name == "configure_discord_server" and not _confirmed:
        from modules.discord.admin import validate_discord_setup_plan
        raw_plan = str(arguments.get("plan_json", "")).strip()
        try:
            parsed_plan = json.loads(raw_plan)
        except json.JSONDecodeError as exc:
            return {"ok": False, "error": f"The Discord setup plan was not valid JSON: {exc.msg}. No changes were made."}
        validated = validate_discord_setup_plan(parsed_plan)
        if not validated.get("ok"):
            return validated
        arguments = {"setup_plan": {"server": validated["server"], "categories": validated["categories"]}}

    reuse_approved_capture = (not _confirmed) and (name in _SCREEN_TOOLS) and _screen_approval_scope_active()
    if reuse_approved_capture:
        _confirmed = True
    confirmation_needed = name in _CONFIRMATION_REQUIRED_TOOLS
    if not confirmation_needed and name == "send_discord_message":
        if os.getenv("JARVIS_CONFIRM_DISCORD_SEND", "0").strip().lower() in {"1", "true", "yes"}:
            confirmation_needed = True
        else:
            try:
                from dashboard.settings import SETTINGS_FILE, _load_settings

                if SETTINGS_FILE.is_file() and bool(_load_settings().get("confirm_discord_send", False)):
                    confirmation_needed = True
            except Exception:
                pass
    if confirmation_needed and not _confirmed:

        _load_pending_confirmations()

        safe_args = {key: value for key, value in arguments.items() if key not in {"confirmation_token", "auto_send"}}

        # Reuse the existing token for an identical pending action.  Gemini can
        # retry a function call while waiting for the user's reply; creating a
        # new token on every retry caused a cascade of repeated confirmations.
        with _PENDING_CONFIRMATIONS_LOCK:
            pending_snapshot = list(_PENDING_CONFIRMATIONS.items())
        for existing_token, (existing_name, existing_args) in pending_snapshot:
            existing_safe_args = {key: value for key, value in existing_args.items() if key not in {"confirmation_token", "auto_send"}}
            if existing_name == name and existing_safe_args == safe_args:
                return {
                    "ok": False,
                    "confirmation_required": True,
                    "confirmation_token": existing_token,
                    "message": f"{name} is already prepared. Approve it using the panel button to execute it.",
                }

        token = secrets.token_urlsafe(9)

        with _PENDING_CONFIRMATIONS_LOCK:
            _PENDING_CONFIRMATIONS[token] = (name, dict(arguments))
        _persist_pending_confirmation(token)
        _record_permission_event(token, name, dict(arguments), "requested")

        return {

            "ok": False,

            "confirmation_required": True,

            "confirmation_token": token,

            "message": f"I have prepared {name} but have not executed it. Review the exact details {safe_args} and use the panel Approve button. Nothing has been sent, typed, uploaded, changed, or deleted.",

        }



    handlers = {

        "get_current_time": lambda: get_current_time(),

        "get_system_specs": lambda: get_system_specs(),

        "get_system_status": lambda: get_system_status(),

        "get_jarvis_diagnostics": lambda: get_jarvis_diagnostics(),

        "search_web": lambda: search_web(
            str(arguments.get("query", "")),
            recency=str(arguments.get("recency", "auto") or "auto"),
        ),

        "github_search": lambda: github_search(

            str(arguments.get("query", "")), str(arguments.get("kind", "repos")), int(arguments.get("limit", 10))

        ),

        "github_repo": lambda: github_repo(

            str(arguments.get("repository", "")), str(arguments.get("action", "details")), str(arguments.get("path", ""))

        ),

        "get_weather": lambda: get_weather(str(arguments.get("city", "Casablanca"))),

        "check_product_price": lambda: check_product_price(

            str(arguments.get("product", "")),

            str(arguments.get("store", "")),

            str(arguments.get("specs", "")),

        ),

        "send_whatsapp_message": lambda: send_whatsapp_message(

            str(arguments.get("recipient", "")),

            str(arguments.get("message", "")),

            str(arguments.get("phone_number")) if arguments.get("phone_number") else None,

            bool(arguments.get("auto_send", True)),

            str(arguments.get("attachment_path", "")),

        ),

        "save_contact": lambda: save_contact(

            str(arguments.get("name", "")),

            str(arguments.get("phone_number", "")),

        ),

        "list_contacts": lambda: list_contacts(),

        "check_whatsapp_notifications": lambda: whatsapp_manager.get_whatsapp_notifications(),

        "read_whatsapp_chat": lambda: whatsapp_manager.read_whatsapp_chat(

            str(arguments.get("contact", "")),

            int(arguments.get("max_messages", 10)),

        ),

        "open_whatsapp_chat": lambda: whatsapp_manager.open_whatsapp_chat(

            str(arguments.get("contact", "")),

        ),

        "play_whatsapp_voice_note": lambda: whatsapp_manager.play_voice_note(

            str(arguments.get("contact", "")),

        ),

        "transcribe_whatsapp_voice_note": lambda: whatsapp_manager.transcribe_voice_note(

            str(arguments.get("contact", "")),

        ),

        "stop_whatsapp_voice_note": lambda: whatsapp_manager.stop_voice_note(),

        "delete_whatsapp_voice_note": lambda: whatsapp_manager.delete_voice_note(

            str(arguments.get("contact", "")),

            bool(arguments.get("delete_all", False)),

        ),

        "send_whatsapp_voice_note": lambda: whatsapp_manager.send_voice_note(

            str(arguments.get("contact", "")),

            str(arguments.get("text", "")),

            str(arguments.get("voice", "")),

        ),

        "manage_whatsapp_vip": lambda: whatsapp_manager.set_vip_contact(

            str(arguments.get("contact", "")),

            arguments.get("action", "add") != "remove",

        ),
        "get_whatsapp_group_digest": lambda: whatsapp_manager.get_whatsapp_group_digest(
            str(arguments.get("group_name") or ""),
            int(arguments.get("hours") or 24),
        ),
        "manage_whatsapp_watched_groups": lambda: whatsapp_manager.manage_whatsapp_watched_groups(
            str(arguments.get("action") or "list"),
            str(arguments.get("group_name") or ""),
        ),
        "inspect_whatsapp_study_image": lambda: whatsapp_manager.inspect_whatsapp_study_image(
            str(arguments.get("group_name") or ""),
            str(arguments.get("image_name") or ""),
            str(arguments.get("question") or ""),
        ),

        "send_telegram_message": lambda: __import__(
            "modules.core.telegram_service", fromlist=["send_telegram_message"]
        ).send_telegram_message(
            str(arguments.get("message", "")),
            target=str(arguments.get("target") or "").strip() or None,
        ),

        "list_telegram_groups": lambda: (lambda gs: {
            "ok": True,
            "groups": gs,
            "count": len(gs),
            "message": ("Known Telegram groups: " + ", ".join(f"{g['title']} ({g['chat_id']})" for g in gs)) if gs else "No Telegram groups indexed yet. Add the bot to a group and send one message there.",
        })(__import__("modules.core.telegram_service", fromlist=["list_telegram_groups"]).list_telegram_groups()),

        "show_desktop_card": lambda: __import__(
            "modules.desktop.hud_cards", fromlist=["push_card"]
        ).push_card(
            str(arguments.get("title", "")),
            str(arguments.get("content", "")),
            card_type=str(arguments.get("card_type", "note")),
            items=arguments.get("items") if isinstance(arguments.get("items"), list) else None,
            links=arguments.get("links") if isinstance(arguments.get("links"), list) else None,
            questions=arguments.get("questions") if isinstance(arguments.get("questions"), list) else None,
            answer=str(arguments.get("answer", "")),
            language=str(arguments.get("language", "")),
            duration_minutes=arguments.get("duration_minutes"),
            auto_close_seconds=float(arguments.get("auto_close_seconds") or 0.0),
            source="jarvis",
        ),

        "dismiss_desktop_card": lambda: __import__(
            "modules.desktop.hud_cards", fromlist=["dismiss_card"]
        ).dismiss_card(str(arguments.get("card_id", "all"))),

        "list_desktop_cards": lambda: __import__(
            "modules.desktop.hud_cards", fromlist=["summarize_active_cards"]
        ).summarize_active_cards(include_archived=bool(arguments.get("include_archived", False))),

        "update_desktop_card": lambda: __import__(
            "modules.desktop.hud_cards", fromlist=["update_card"]
        ).update_card(
            str(arguments.get("card_id", "")),
            check_item=arguments.get("check_item"),
            uncheck_item=arguments.get("uncheck_item"),
            add_items=arguments.get("add_items") if isinstance(arguments.get("add_items"), list) else None,
            remove_item=str(arguments.get("remove_item", "")),
            restore_query=str(arguments.get("restore_query", "")),
            append_content=str(arguments.get("append_content", "")),
            timer_action=str(arguments.get("timer_action", "")),
            add_minutes=arguments.get("add_minutes"),
        ),

        "unishare_manager": lambda: (lambda act, arch, rev, bulk: (
            arch.get_unishare_status() if act == "status"
            else bulk.list_catalog(
                cycle_id=arguments.get("cycle_id"),
                specialization_id=arguments.get("specialization_id"),
                semester_id=arguments.get("semester_id"),
                query=arguments.get("query"),
            ) if act in {"list_catalog", "list-catalog", "catalog"}
            else bulk.plan_folder(
                str(arguments.get("folder_path") or ""),
                preferred_filiere=arguments.get("specialization_id"),
                max_files=int(arguments.get("limit") or 60),
            ) if act in {"plan_folder", "plan-folder", "scan_folder"}
            else bulk.get_current_plan() if act in {"show_plan", "show-plan", "get_plan"}
            else bulk.edit_plan_item(
                int(arguments.get("item_number") or 0),
                status=arguments.get("plan_status") or arguments.get("decision"),
                title=arguments.get("title"),
                category=arguments.get("category"),
                specialization_id=arguments.get("specialization_id"),
                semester_id=arguments.get("semester_id"),
                subject_id=arguments.get("subject_id"),
            ) if act in {"edit_plan_item", "edit-plan", "edit_plan"}
            else bulk.publish_plan(
                mode=str(arguments.get("mode") or "ready"),
                item_numbers=[int(x) for x in arguments.get("item_numbers", [])] if isinstance(arguments.get("item_numbers"), list) else None,
                exclude_numbers=[int(x) for x in arguments.get("exclude_numbers", [])] if isinstance(arguments.get("exclude_numbers"), list) else None,
                author_name=arguments.get("author_name"),
                dry_run=bool(arguments.get("dry_run", False)),
            ) if act in {"publish_plan", "publish-plan", "publish"}
            else arch.check_pending(limit=int(arguments.get("limit") or 30)) if act in {"check_pending", "check-pending", "pending"}
            else rev.review_pending(limit=int(arguments.get("limit") or 20)) if act in {"review_pending", "review-pending", "review"}
            else rev.apply_review_decision(
                str(arguments.get("resource_id") or ""),
                str(arguments.get("decision") or ""),
                title=arguments.get("title"),
                category=arguments.get("category"),
                specialization_id=arguments.get("specialization_id"),
                semester_id=arguments.get("semester_id"),
                subject_id=arguments.get("subject_id"),
            ) if act in {"apply_review", "apply-review"}
            else arch.archive_approved(
                min_files=int(arguments.get("min_files") or 50),
                force=bool(arguments.get("force", False)),
                dry_run=bool(arguments.get("dry_run", False)),
                limit=int(arguments.get("limit") or 200),
            ) if act in {"archive_approved", "archive-approved", "archive"}
            else {"ok": False, "error": f"Unknown unishare action: {act}."}
        ))(
            str(arguments.get("action") or "status").strip().lower(),
            __import__("modules.unishare.archiver", fromlist=["check_pending", "archive_approved", "get_unishare_status"]),
            __import__("modules.unishare.reviewer", fromlist=["review_pending", "apply_review_decision"]),
            __import__("modules.unishare.bulk_uploader", fromlist=["list_catalog", "plan_folder", "get_current_plan", "edit_plan_item", "publish_plan"]),
        ),

        "send_telegram_file": lambda: __import__(
            "modules.core.telegram_service", fromlist=["request_telegram_file_send"]
        ).request_telegram_file_send(
            str(arguments.get("path", "")),
            str(arguments.get("caption", "")),
        ),

        "tv_control": lambda: __import__(
            "modules.desktop.tv_control", fromlist=["control_tv"]
        ).control_tv(
            str(arguments.get("action", "status")),
            target=str(arguments.get("target", "")),
            key=str(arguments.get("key", "")),
            value=str(arguments.get("value", "")),
            repeat=int(arguments.get("repeat") or 1),
        ),

        "send_discord_message": lambda: discord_service.send_discord_message(

            str(arguments.get("target", "")),

            str(arguments.get("message", "")),

            str(arguments.get("attachment_path", "")),
            str(arguments.get("embed_title", "")),
            str(arguments.get("embed_description", "")),
            str(arguments.get("embed_color", "")),
            arguments.get("embed_fields") if isinstance(arguments.get("embed_fields"), list) else None,
            str(arguments.get("embed_footer", "")),
            str(arguments.get("embed_image_url", "")),
            str(arguments.get("embed_thumbnail_url", "")),
            bool(arguments.get("pin", False)),

        ),
        "speak_discord_voice_channel": lambda: discord_service.speak_in_voice_channel(
            str(arguments.get("channel", "")), str(arguments.get("message", "")), str(arguments.get("voice", "en-GB-RyanNeural"))
        ),
        "start_discord_live_voice": lambda: discord_service.start_live_voice_channel(
            str(arguments.get("server_and_channel", "")), str(arguments.get("voice", "en-GB-RyanNeural"))
        ),
        "stop_discord_live_voice": lambda: discord_service.stop_live_voice_channel(
            str(arguments.get("server_and_channel", ""))
        ),

        "list_discord_channels": lambda: discord_service.list_discord_channels(),

        "get_discord_server_overview": lambda: __import__("modules.discord.admin", fromlist=["get_guild_overview"]).get_guild_overview(),

        "list_discord_voice_channels": lambda: discord_service.list_discord_voice_channels(str(arguments.get("server", ""))),

        "search_discord_messages": lambda: discord_service.search_discord_messages(
            str(arguments.get("query", "")), str(arguments.get("channel", "")),
            str(arguments.get("author", "")), int(arguments.get("limit", 10)),
        ),

        "check_discord_messages": lambda: discord_service.get_discord_notifications(

            int(arguments.get("limit", 10)),

        ),

        "get_discord_status": lambda: discord_service.get_discord_status(),

        "search_riot_friends": lambda: search_riot_friends(str(arguments.get("friend_name", ""))),

        "get_clipboard_text": lambda: get_clipboard_text(),
        "set_clipboard_text": lambda: set_clipboard_text(str(arguments.get("text", ""))),
        "get_selected_text": lambda: get_selected_text(),
        "send_phone_chat_message": lambda: send_phone_chat_message(str(arguments.get("message", ""))),
        "send_phone_chat_attachment": lambda: send_phone_chat_attachment(str(arguments.get("path", "")), str(arguments.get("caption", ""))),
        "send_phone_notification": lambda: send_phone_notification(

            str(arguments.get("title", "Jarvis Alert")),

            str(arguments.get("message", "")),

            bool(arguments.get("is_alarm", False)),

            str(arguments.get("priority", "high")),

        ),

        "set_phone_timer": lambda: set_phone_timer(

            float(arguments.get("minutes", 5)),

            str(arguments.get("label", "Timer")),

        ),

        "call_user": lambda: call_user(

            str(arguments.get("reason", "Inquiry")),

            str(arguments.get("opening_line", "")),

            bool(arguments.get("urgent", True)),

        ),

        "schedule_phone_call": lambda: schedule_phone_call(

            float(arguments.get("delay_minutes", 5)),

            str(arguments.get("reason", "Scheduled Inquiry")),

            str(arguments.get("opening_line", "")),

        ),

        "open_phone_app": lambda: android_manager.open_phone_app(str(arguments.get("app_name", ""))),

        "set_android_alarm": lambda: android_manager.set_android_alarm(

            int(arguments.get("hour", 0)),

            int(arguments.get("minute", 0)),

            str(arguments.get("label", "Jarvis Alarm")),

        ),

        "control_phone": lambda: android_manager.control_phone(str(arguments.get("action", "wake"))),

        "get_phone_status": lambda: android_manager.get_device_status(),

        "connect_phone": lambda: android_manager.connect_phone(

            str(arguments.get("ip_address", "")),

            int(arguments.get("port", 5555)),

        ),

        "pair_phone": lambda: android_manager.pair_phone(

            str(arguments.get("ip_address", "")),

            int(arguments.get("port", 5555)),

            str(arguments.get("pairing_code", "")),

        ),

        "take_phone_screenshot": lambda: android_manager.take_phone_screenshot(),

        "setup_phone_usb_wireless": lambda: android_manager.setup_phone_usb_wireless(),

        "phone_read_screen": lambda: android_manager.phone_read_screen(),

        "translate_phone_screen": lambda: translate_phone_screen(

            str(arguments.get("target_language", "")),

            str(arguments.get("request", "")),

        ),

        "phone_tap": lambda: android_manager.phone_tap(

            target=arguments.get("target"),

            x=arguments.get("x"),

            y=arguments.get("y"),

        ),

        "phone_type": lambda: android_manager.phone_type(

            str(arguments.get("text", "")),

            bool(arguments.get("clear_first", False)),

            bool(arguments.get("press_enter", False)),

        ),

        "phone_scroll": lambda: android_manager.phone_scroll(

            str(arguments.get("direction", "down")),

            str(arguments.get("distance", "medium")),

        ),

        "discord_control": lambda: app_navigator.discord_control(

            str(arguments.get("action", "mute")),

            str(arguments.get("message", "")),

        ),

        "steam_control": lambda: app_navigator.steam_control(

            str(arguments.get("action", "friends")),

            str(arguments.get("query", "")),

        ),

        "browser_control": lambda: app_navigator.browser_control(
            str(arguments.get("action", "open")),
            str(arguments.get("target", "")),
            value=str(arguments.get("value", "")),
            ref=str(arguments.get("ref", "")),
            label=str(arguments.get("label", "")),
            fields=arguments.get("fields") if isinstance(arguments.get("fields"), list) else None,
            submit_ref=str(arguments.get("submit_ref", "")),
            seconds=int(arguments["seconds"]) if arguments.get("seconds") is not None else None,
            auto_play=bool(arguments.get("auto_play", False)),
        ),

        "universal_input": lambda: app_navigator.universal_input(

            str(arguments.get("action", "type")),

            str(arguments.get("text", "")),

            str(arguments.get("key", "")),

        ),

        "media_control": lambda: media_control(str(arguments.get("action", "play_pause"))),

        "mute_system_volume": lambda: mute_system_volume(),

        "adjust_system_volume": lambda: adjust_system_volume(

            str(arguments.get("direction", "up")),

            int(arguments.get("steps", 5)),

        ),

        "get_active_window": lambda: get_active_window(),

        "find_open_desktop_windows": lambda: __import__("modules.desktop.windows_automation", fromlist=["find_open_windows"]).find_open_windows(
            str(arguments.get("query", "")),
            int(arguments.get("limit", 20)),
        ),

        "activate_open_desktop_window": lambda: __import__("modules.desktop.windows_automation", fromlist=["activate_open_window"]).activate_open_window(
            int(arguments.get("window_handle", 0)),
        ),

        "inspect_desktop_controls": lambda: __import__("modules.desktop.windows_automation", fromlist=["inspect_active_controls"]).inspect_active_controls(
            int(arguments.get("limit", 80)),
        ),

        "activate_desktop_control": lambda: __import__("modules.desktop.windows_automation", fromlist=["activate_active_control"]).activate_active_control(
            str(arguments.get("name", "")),
            str(arguments.get("control_type", "")),
        ),

        "take_screenshot": lambda: (
            take_screenshot(reuse_last_capture=reuse_approved_capture, monitor=str(arguments.get("monitor")).strip())
            if str(arguments.get("monitor") or "").strip()
            else take_screenshot(reuse_last_capture=reuse_approved_capture)
        ),

        "analyze_screen": lambda: (
            analyze_screen(
                str(arguments.get("request", "")),
                str(arguments.get("region", "")),
                str(arguments.get("translate_to", "")),
                bool(arguments.get("copy_to_clipboard", False)),
                str(arguments.get("copy_mode", "")),
                reuse_approved_capture,
                monitor=str(arguments.get("monitor")).strip(),
            )
            if str(arguments.get("monitor") or "").strip()
            else analyze_screen(
                str(arguments.get("request", "")),
                str(arguments.get("region", "")),
                str(arguments.get("translate_to", "")),
                bool(arguments.get("copy_to_clipboard", False)),
                str(arguments.get("copy_mode", "")),
                reuse_approved_capture,
            )
        ),

        "inspect_screen_selection_or_cursor": lambda: inspect_screen_selection_or_cursor(
            str(arguments.get("action", "explain")),
            str(arguments.get("translate_to", "")),
            str(arguments.get("focus", "auto")),
            bool(arguments.get("send_to_phone", False)),
            reuse_approved_capture,
        ),

        "scan_social_inboxes": lambda: scan_social_inboxes(str(arguments.get("platforms", "all"))),

        "draft_social_post": lambda: draft_social_post(
            str(arguments.get("platform", "")),
            str(arguments.get("topic_or_text", "")),
            str(arguments.get("tone", "engaging")),
        ),

        "schedule_daily_social_scan": lambda: schedule_daily_social_scan(str(arguments.get("time_of_day", "09:00"))),

        "list_available_apps": lambda: list_available_apps(),

        "close_application": lambda: close_application(str(arguments.get("app_name", "")), bool(arguments.get("force", False))),
        "launch_application": lambda: launch_application(str(arguments.get("app_name", ""))),

        "search_installed_apps": lambda: search_installed_apps(str(arguments.get("query", ""))),

        "refresh_shortcut_index": lambda: refresh_shortcut_index(),

        "launch_discovered_app": lambda: launch_discovered_app(str(arguments.get("app_name", ""))),

        "search_steam_games": lambda: search_steam_games(str(arguments.get("query", ""))),

        "launch_steam_game": lambda: launch_steam_game(str(arguments.get("game_name", ""))),

        "open_url": lambda: open_url(str(arguments.get("url", ""))),

        "list_files": lambda: list_files(str(arguments.get("path", ".")), str(arguments.get("pattern", "*"))),

        "search_files": lambda: search_files(str(arguments.get("query", "")), str(arguments.get("path", "."))),

        "read_text_file": lambda: read_text_file(str(arguments.get("path", ""))),

        "read_pdf_document": lambda: read_pdf_document(
            str(arguments.get("path", "")),
            str(arguments.get("mode", "overview")),
            str(arguments.get("pages", "")),
            str(arguments.get("query", "")),
            bool(arguments.get("force_vision", False)),
        ),

        "open_file": lambda: open_file(str(arguments.get("path", ""))),

        "prepare_attachment": lambda: prepare_attachment(str(arguments.get("path", ""))),

        "manage_file": lambda: manage_file(

            str(arguments.get("operation", "")), str(arguments.get("path", "")),

            str(arguments.get("destination", "")), str(arguments.get("content", "")),

            replace_all=bool(arguments.get("replace_all", False)),

        ),

        "manage_file_batch": lambda: manage_file_batch(arguments.get("operations")),

        "check_phone_inbox": lambda: check_phone_inbox(),

        "run_allowed_command": lambda: run_allowed_command(str(arguments.get("command", ""))),
        "run_background_command": lambda: run_background_command(str(arguments.get("command", ""))),
        "get_background_command_status": lambda: get_background_command_status(str(arguments.get("job_id", ""))),

        "deep_reasoning": lambda: deep_reasoning(str(arguments.get("query", ""))),

        "save_research_report": lambda: save_research_report(

            str(arguments.get("title", "")), str(arguments.get("markdown", ""))

        ),

        "prepare_self_update": lambda: prepare_self_update(str(arguments.get("request", ""))),

        "prepare_project_change": lambda: prepare_project_change(

            str(arguments.get("project_path", "")), str(arguments.get("request", "")), str(arguments.get("test_command", ""))

        ),

        "diagnose_project": lambda: diagnose_project(str(arguments.get("project_path", "")), str(arguments.get("focus", ""))),
        "apply_code_edit": lambda: apply_code_edit(str(arguments.get("file_path", "")), str(arguments.get("old_text", "")), str(arguments.get("new_text", "")), str(arguments.get("reason", ""))),
                "generate_video_script": lambda: __import__("modules.content.script_studio", fromlist=["generate_video_script"]).generate_video_script(
            str(arguments.get("topic", "")),
            str(arguments.get("platform", "YouTube Shorts")),
            str(arguments.get("tone", "intriguing")),
            int(arguments.get("duration_seconds", 60)),
        ),
        "schedule_voice_reminder": lambda: __import__("modules.discord.voice_reminder", fromlist=["schedule_voice_reminder"]).schedule_voice_reminder(
            str(arguments.get("text", "")),
            float(arguments.get("minutes", 10)),
            str(arguments.get("channel", "")),
        ),
        "local_timer_reminder": lambda: __import__("modules.core.local_reminder", fromlist=["schedule_local_reminder"]).schedule_local_reminder(
            float(arguments.get("minutes") or 0),
            str(arguments.get("message", "")),
            str(arguments.get("priority") or "auto"),
        ),
        "acknowledge_reminder": lambda: __import__(
            "modules.core.local_reminder",
            fromlist=["acknowledge_local_reminder"],
        ).acknowledge_local_reminder(
            str(arguments.get("reminder_query", "")),
            str(arguments.get("action") or "done"),
            float(arguments.get("snooze_minutes") or 10),
        ),
        "save_commitment": lambda: __import__(
            "modules.core.companion_notebook",
            fromlist=["save_commitment"],
        ).save_commitment(
            str(arguments.get("title", "")),
            str(arguments.get("category", "project")),
            str(arguments.get("due_text", "")),
            str(arguments.get("related_path", "")),
            str(arguments.get("next_step", "")),
        ),
        "update_commitment": lambda: __import__(
            "modules.core.companion_notebook",
            fromlist=["update_commitment"],
        ).update_commitment(
            str(arguments.get("query", "")),
            str(arguments.get("status", "done")),
            str(arguments.get("next_step", "")),
        ),
        "get_companion_briefing": lambda: __import__(
            "modules.core.companion_notebook",
            fromlist=["build_companion_briefing"],
        ).build_companion_briefing(),
        "execute_autonomous_task": lambda: (
            _verify_and_execute_task(arguments)
            if _confirmed
            else prepare_autonomous_task(
                str(arguments.get("instruction", "")),
                str(arguments.get("code", "")),
                str(arguments.get("tag", "")),
            )
        ),
        "approve_openrouter_fallback": lambda: __import__(
            "modules.core.task_orchestrator",
            fromlist=["run_task"],
        ).run_task(
            str(arguments.get("task", "")),
            allow_approved_openrouter=True,
            approved_context=str(arguments.get("context_snapshot", "")),
        ),
        "approve_openrouter_vision": lambda: analyze_screen(
            str(arguments.get("request", "")),
            str(arguments.get("region", "")),
            str(arguments.get("translate_to", "")),
            bool(arguments.get("copy_to_clipboard", False)),
            str(arguments.get("copy_mode", "")),
            reuse_last_capture=True,
            allow_openrouter=True,
        ),
        "create_discord_channel": lambda: __import__("modules.discord.admin", fromlist=["create_discord_channel"]).create_discord_channel(
            str(arguments.get("name", "")),
            str(arguments.get("type", "text")),
            str(arguments.get("topic", "")),
            str(arguments.get("category", "")),
            int(arguments["position"]) if arguments.get("position") not in (None, "") else None,
            bool(arguments.get("read_only", False)),
            int(arguments.get("slowmode_seconds") or 0),
            str(arguments.get("server_name", "")),
        ),
        "edit_discord_channel": lambda: __import__("modules.discord.admin", fromlist=["edit_discord_channel"]).edit_discord_channel(
            str(arguments.get("channel_name_or_id", "")),
            str(arguments.get("new_name", "")),
            str(arguments.get("topic", "")),
            str(arguments.get("category_name", "")),
            int(arguments["position"]) if arguments.get("position") not in (None, "") else None,
            bool(arguments["read_only"]) if arguments.get("read_only") is not None else None,
            int(arguments["slowmode_seconds"]) if arguments.get("slowmode_seconds") not in (None, "") else None,
            str(arguments.get("server_name", "")),
        ),
        "create_discord_thread": lambda: __import__("modules.discord.admin", fromlist=["create_discord_thread"]).create_discord_thread(
            str(arguments.get("channel_name_or_id", "")),
            str(arguments.get("thread_name", "")),
            str(arguments.get("initial_message", "")),
            str(arguments.get("message_id", "")),
            int(arguments.get("auto_archive_minutes") or 1440),
        ),
        "manage_discord_message": lambda: discord_service.manage_discord_message(
            str(arguments.get("target_channel", "")),
            str(arguments.get("message_id", "")),
            str(arguments.get("action", "")),
            str(arguments.get("new_content", "")),
            str(arguments.get("emoji") or "✅"),
            str(arguments.get("embed_title", "")),
            str(arguments.get("embed_description", "")),
            str(arguments.get("embed_color", "")),
        ),
        "create_discord_poll": lambda: discord_service.create_discord_poll(
            str(arguments.get("target", "")),
            str(arguments.get("question", "")),
            arguments.get("answers", []) if isinstance(arguments.get("answers"), list) else [],
            int(arguments.get("duration_hours") or 24),
            bool(arguments.get("allow_multiselect", False)),
        ),
        "create_discord_category": lambda: __import__("modules.discord.admin", fromlist=["create_discord_category"]).create_discord_category(
            str(arguments.get("name", "")),
        ),
        "configure_discord_server": lambda: __import__("modules.discord.admin", fromlist=["configure_discord_server"]).configure_discord_server(
            arguments.get("setup_plan") if isinstance(arguments.get("setup_plan"), dict) else json.loads(str(arguments.get("plan_json", "{}"))),
        ),
        "link_university_workspace": lambda: __import__("modules.workspace.project_assistant", fromlist=["set_project_path"]).set_project_path(
            str(arguments.get("path", "")),
        ),
        "inspect_project_structure": lambda: __import__("modules.workspace.project_assistant", fromlist=["inspect_project_structure"]).inspect_project_structure(),
        "read_project_file": lambda: __import__("modules.workspace.project_assistant", fromlist=["read_project_file"]).read_project_file(
            str(arguments.get("file_path", "")),
        ),
                "delete_discord_channel": lambda: __import__("modules.discord.admin", fromlist=["delete_discord_channel"]).delete_discord_channel(
            str(arguments.get("channel_name_or_id", "")),
        ),
        "delete_discord_message": lambda: discord_service.delete_discord_message(
            str(arguments.get("channel_id", "")), str(arguments.get("message_id", "")),
        ),
        "create_discord_role": lambda: __import__("modules.discord.admin", fromlist=["create_discord_role"]).create_discord_role(
            str(arguments.get("name", "")),
            str(arguments.get("color_hex", "")),
        ),
        "assign_discord_role": lambda: __import__("modules.discord.admin", fromlist=["assign_discord_role"]).assign_discord_role(
            str(arguments.get("member", "")),
            str(arguments.get("role", "")),
        ),
        "list_voice_reminders": lambda: __import__("modules.discord.voice_reminder", fromlist=["list_reminders"]).list_reminders(),
        "cancel_voice_reminder": lambda: __import__("modules.discord.voice_reminder", fromlist=["cancel_reminder"]).cancel_reminder(
            str(arguments.get("reminder_id", "")),
        ),
        "list_saved_scripts": lambda: __import__("modules.content.script_studio", fromlist=["list_saved_scripts"]).list_saved_scripts(
            int(arguments.get("limit", 10)),
        ),
        "search_project_code": lambda: __import__("modules.workspace.project_assistant", fromlist=["search_project_code"]).search_project_code(
            str(arguments.get("query", "")),
        ),
        "confirm_action": lambda: _confirm_action_with_mcp(str(arguments.get("confirmation_token", ""))),
        "delegate_task": lambda: __import__("modules.core.task_orchestrator", fromlist=["run_task"]).run_task(str(arguments.get("task", ""))),
        "remember_fact": lambda: remember_fact(
            str(arguments.get("key", "")),
            arguments.get("value", ""),
            str(arguments.get("kind", "fact")),
            int(arguments.get("importance", 60)),
            confirm_overwrite=bool(arguments.get("confirm_overwrite", False)),
            lock=arguments.get("lock") if "lock" in arguments else None,
        ),
        "learn_correction": lambda: __import__("context_store").learn_correction(
            str(arguments.get("domain") or "general"),
            str(arguments.get("heard_or_alias") or ""),
            str(arguments.get("canonical") or ""),
            str(arguments.get("note") or ""),
            when_trigger=str(arguments.get("when_trigger") or ""),
            do_action=str(arguments.get("do_action") or ""),
            verify_check=str(arguments.get("verify_check") or ""),
            action=str(arguments.get("action") or ""),
        ),
        "recall_memory": lambda: recall_memory(str(arguments.get("query", ""))),
        "manage_learning": lambda: __import__("modules.core.learning_engine", fromlist=["manage_learning_action"]).manage_learning_action(
            str(arguments.get("action") or ""),
            domain=str(arguments.get("domain") or ""),
            notes=str(arguments.get("notes") or ""),
            content=str(arguments.get("content") or ""),
            title=str(arguments.get("title") or ""),
            send_to_telegram=bool(arguments.get("send_to_telegram", False)),
        ),
        "browser_profiles_tool": lambda: __import__("modules.desktop.browser_profiles", fromlist=["browser_profiles_action"]).browser_profiles_action(
            str(arguments.get("action") or ""),
            browser=str(arguments.get("browser") or "all"),
            profile=str(arguments.get("profile") or ""),
            query=str(arguments.get("query") or ""),
            url=str(arguments.get("url") or ""),
            limit=int(arguments.get("limit") or 12),
        ),
        "idm_download": lambda: __import__("modules.desktop.browser_profiles", fromlist=["download_with_idm"]).download_with_idm(
            str(arguments.get("url") or ""),
            media_id=str(arguments.get("media_id") or ""),
            filename=str(arguments.get("filename") or ""),
            folder=str(arguments.get("folder") or ""),
            quality=str(arguments.get("quality") or ""),
            engine=str(arguments.get("engine") or ""),
            use_current_tab=bool(arguments.get("use_current_tab", False)),
            start_now=bool(arguments.get("start_now", False)),
        ),
        "local_ocr": lambda: __import__("modules.desktop.local_ocr", fromlist=["extract_text_local"]).extract_text_local(
            str(arguments.get("path") or ""),
            pages=str(arguments.get("pages") or ""),
            private_local=bool(arguments.get("private_local", False)),
            save_txt=bool(arguments.get("save_txt", False)),
        ),
        "clean_document_to_pdf": lambda: __import__("modules.desktop.local_ocr", fromlist=["clean_document_to_pdf"]).clean_document_to_pdf(
            str(arguments.get("path") or ""),
            output_path=str(arguments.get("output_path") or ""),
            pages=str(arguments.get("pages") or ""),
            mode=str(arguments.get("mode") or "typeset"),
        ),
        "create_pdf_document": lambda: __import__("tools_files", fromlist=["create_pdf_document"]).create_pdf_document(
            str(arguments.get("output_path") or arguments.get("path") or ""),
            title=str(arguments.get("title") or ""),
            content=str(arguments.get("content") or ""),
        ),
        "check_recent_emails": lambda: __import__("modules.core.email_watcher", fromlist=["fetch_recent_emails"]).fetch_recent_emails(
            limit=int(arguments.get("limit") or 10),
            unread_only=bool(arguments.get("unread_only", True)),
        ),
        "set_gaming_mode": lambda: _set_gaming_mode_tool(str(arguments.get("action", "status"))),

        "get_email_watcher_status": lambda: __import__("modules.core.email_watcher", fromlist=["get_email_watcher_status"]).get_email_watcher_status(),
        "search_conversation_history": lambda: __import__("conversation_history").search_history(
            str(arguments.get("query") or ""),
            str(arguments.get("day") or "") or None,
            int(arguments.get("days_back") or 30),
            int(arguments.get("limit") or 6),
        ),
        "list_memories": lambda: get_stored_memories(str(arguments.get("kind", ""))),
        "delete_memory": lambda: remove_memory(
            str(arguments.get("key", "")),
            str(arguments.get("kind", "fact")),
            confirm_delete=bool(arguments.get("confirm_delete", False)),
        ),
        "save_routine": lambda: _handle_save_routine(arguments),
        "run_routine": lambda: _handle_run_routine(str(arguments.get("name", ""))),
        "list_routines": lambda: _handle_list_routines(),
        "delete_routine": lambda: _handle_delete_routine(str(arguments.get("name", ""))),
        "track_interest": lambda: _handle_track_interest(arguments),
        "list_interests": lambda: _handle_list_interests(),
        "check_interest_radar": lambda: _handle_check_interest_radar(str(arguments.get("topic", ""))),
        "untrack_interest": lambda: _handle_untrack_interest(str(arguments.get("topic", ""))),
        "valorant_tactical_copilot": lambda: valorant_tactical_copilot(str(arguments.get("query", ""))),
        "valorant_is_running": lambda: valorant_is_running(),
        "render_neon_video": lambda: _handle_render_neon_video(arguments),
        "render_neon_preview": lambda: _handle_render_neon_preview(arguments),
        "render_athar_video": lambda: _handle_render_athar_video(arguments),

    }



    try:

        result = handlers[name]()

    except KeyError:

        result = {"ok": False, "error": f"Unknown tool: {name}"}

    except Exception as exc:

        result = {"ok": False, "error": f"Tool failed: {type(exc).__name__}: {exc}"}



    return result





def _set_gaming_mode_tool(action: str) -> dict[str, Any]:
    from modules.core import gaming_mode
    clean = action.strip().lower()
    if clean in {"on", "enable", "true", "1"}:
        return gaming_mode.set_enabled(True, source="voice")
    if clean in {"off", "disable", "false", "0"}:
        return gaming_mode.set_enabled(False, source="voice")
    if clean == "status":
        return gaming_mode.get_status()
    return {"ok": False, "error": "action must be on, off or status."}


def execute_tool(name: str, arguments: dict[str, Any], _confirmed: bool = False) -> dict[str, Any]:
    """Run a tool unchanged while recording a classified, redacted audit row."""
    started = time.perf_counter()
    try:
        result = _execute_tool_impl(name, arguments, _confirmed=_confirmed)
    except Exception as exc:
        _write_tool_audit(
            name,
            {"ok": False, "error": f"Tool failed: {type(exc).__name__}: {exc}"},
            started,
            arguments=arguments,
        )
        raise
    _write_tool_audit(name, result, started, arguments=arguments)
    return result


def _confirm_pending_action(token: str, *, panel_approval: bool = False) -> dict[str, Any]:

    # The model has already received the user's confirmation turn.  Do not
    # re-parse the raw audio transcript here: Live transcription can split
    # "yes/send/confirm" into fragments and used to reject valid approvals.
    # The pending action itself is single-use and is the authoritative gate.
    # Reload the shared store because phone and desktop services are separate
    # Python processes and may prepare/confirm on opposite sides.
    _load_pending_confirmations()
    token = token.strip()
    with _PENDING_CONFIRMATIONS_LOCK:
        if not token and _PENDING_CONFIRMATIONS:
            token = next(reversed(_PENDING_CONFIRMATIONS))
        pending = _PENDING_CONFIRMATIONS.get(token)
        if pending and pending[0] in _TIER_3_TOOLS and not panel_approval:
            return {"ok": False, "permission_denied": True, "error": "Tier 3 actions require approval using the panel button."}
        pending = _PENDING_CONFIRMATIONS.pop(token, None)
    _remove_pending_confirmation(token)

    if pending is None:

        return {"ok": False, "error": "That confirmation is missing or expired. Ask Jarvis to prepare the action again."}

    name, arguments = pending
    _record_permission_event(token, name, arguments, "approved")
    if name in _VISION_APPROVAL_TOOLS:
        _begin_screen_approval_scope()
    result = execute_tool(name, arguments, _confirmed=True)
    _record_permission_event(token, name, arguments, "executed" if result.get("ok") else "execution_failed", result)
    return result


# ------------------------------------------------------------


