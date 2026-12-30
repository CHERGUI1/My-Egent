"""Unified deterministic tool router (Domain Guards + SQLite FTS5 Trigram Index).

Single source of truth for selecting the minimal, task-relevant tool subset across
Telegram, `delegate_task`, and Panel Chat — replacing sprawling hand-patched keyword
blocks with a two-layer router:

  1. Domain & Safety Layer: enforces strict invariants (0 tools for general chat,
     read-only vs mutating file separation, Discord vs WhatsApp isolation instead of
     42-tool dumps, existing-window launch suppression, disabled phone-companion filter).
  2. Automatic SQLite FTS5 Trigram Index: indexes every declared tool's name,
     description, parameter names, and compact bilingual cues in memory. Any newly
     added tool or MCP server is discoverable automatically with zero router edits.

Zero LLM tokens. Sub-millisecond cached lookup.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
from dataclasses import dataclass
from typing import Any, Iterable

import context_store

DESKTOP_LAUNCH_TOOLS: frozenset[str] = frozenset({
    "launch_application",
    "launch_discovered_app",
    "launch_steam_game",
})

PHONE_COMPANION_TOOLS: frozenset[str] = frozenset({
    "send_phone_chat_message",
    "send_phone_chat_attachment",
    "send_phone_notification",
    "set_phone_timer",
    "call_user",
    "schedule_phone_call",
    "check_phone_inbox",
    "control_phone",
    "get_phone_status",
    "set_android_alarm",
})

ORCHESTRATOR_EXCLUDED_TOOLS: frozenset[str] = frozenset({
    "delegate_task",
    "confirm_action",
    "remember_fact",
    "recall_memory",
    "list_memories",
    "delete_memory",
})

DISCORD_TOOLS: frozenset[str] = frozenset({
    "send_discord_message", "check_discord_messages", "get_discord_status",
    "list_discord_channels", "get_discord_server_overview", "list_discord_voice_channels",
    "search_discord_messages", "delete_discord_message", "create_discord_channel",
    "edit_discord_channel", "create_discord_thread", "manage_discord_message",
    "create_discord_poll", "create_discord_category", "configure_discord_server",
    "delete_discord_channel", "create_discord_role", "assign_discord_role",
    "speak_discord_voice_channel", "start_discord_live_voice", "stop_discord_live_voice",
})

WHATSAPP_TOOLS: frozenset[str] = frozenset({
    "check_whatsapp_notifications", "read_whatsapp_chat", "send_whatsapp_message",
    "open_whatsapp_chat", "play_whatsapp_voice_note", "transcribe_whatsapp_voice_note",
    "stop_whatsapp_voice_note", "delete_whatsapp_voice_note", "send_whatsapp_voice_note",
    "manage_whatsapp_vip", "get_whatsapp_group_digest", "manage_whatsapp_watched_groups",
    "inspect_whatsapp_study_image", "save_contact", "list_contacts",
})

PRIVATE_CHAT_COMPANION_TOOLS: frozenset[str] = frozenset({
    "acknowledge_reminder", "save_commitment", "update_commitment",
    "get_companion_briefing", "learn_correction",
})

# Compact bilingual search tags so Arabic/Darija phrasings hit the right tools in FTS5
# automatically even when tool descriptions are written in English.
_TOOL_BILINGUAL_TAGS: dict[str, str] = {
    "get_current_time": "الوقت الساعة كم الساعة تاريخ اليوم time clock date",
    "get_weather": "الطقس الحرارة الجو مطر شمس weather temperature forecast",
    "get_system_specs": "مواصفات الجهاز كارت الشاشة الرام المعالج المعالج hardware cpu gpu ram specs",
    "get_system_status": "حالة النظام التطبيقات الشغالة المفتوحة البرامج النوافذ running apps status",
    "launch_application": "افتح شغل تطبيق برنامج لعبة open launch start app game",
    "close_application": "اغلق اقفل سكر سد طفي تطبيق برنامج لعبة close quit exit kill app",
    "adjust_system_volume": "ارفع اخفض خفض علي وطي الصوت volume sound louder quieter",
    "mute_system_volume": "اكتم كتم الصامت الصوت mute unmute silence",
    "media_control": "موسيقى اغنية وقف شغل التالي السابق pause play next previous media",
    "set_gaming_mode": "وضع الالعاب العاب جيمينج فريمات gaming mode fps valorant",
    "show_desktop_card": "بطاقة بطاقه بومودورو برومودورو كرونو ساعة ايقاف تايمر قائمة مهام ملخص كود روابط بطاقة مراجعة اختبار اسئلة mcq في البطاقة card pomodoro timer stopwatch checklist code links flashcard quiz mcq hud",
    "dismiss_desktop_card": "اغلق البطاقة اخفي البطاقة امسح البطاقة close hide dismiss card hud",
    "list_desktop_cards": "هل هناك بطاقة مفتوحة البطاقات المفتوحة حالة البطاقة كم بقي في البومودورو شنو بقى في القائمة list open cards status",
    "update_desktop_card": "اضف مهمة للبطاقة ضع علامة صح شطب المهمة الثالثة استرجع القائمة البارحة عدل البطاقة مدد البومودورو استراحة 5 دقائق اوقف البومودورو update card check uncheck restore add task break extend pomodoro",
    "unishare_manager": "يونيشير يوني شير unishare ارفع مجلد خطة رفع راجع الملفات افحص الملفات المعلقة ارشفة وافق ارفض صحح العنوان الموديول جوجل درايف باك اب plan folder publish review check pending apply archive approved drive supabase",
    "tv_control": "تلفاز تلفزيون تلفزة تيفي يوتيوب اعلان كاست tv smarttv youtube skip ad cast",
    "take_screenshot": "لقطة شاشة صورة الشاشة صور الشاشة screenshot capture screen",
    "analyze_screen": "اقرا الشاشة شوف الشاشة ترجم الشاشة حلل الشاشة read see analyze screen",
    "read_pdf_document": "ملف بي دي اف محاضرة درس امتحان تمرين pdf lecture course exam",
    "local_ocr": "اقرا صورة استخرج نص وثيقة شهادة بطاقة سكان pdf ocr extract text scan image document certificate",
    "clean_document_to_pdf": "تنظيف تبييض صفحة بيضاء تحويل صورة بي دي اف clean whiten white pdf scan photo document",
    "create_pdf_document": "إنشاء انشاء ملف بي دي اف كتابة قاعدة ملخص معادلات رياضيات create generate make pdf document math latex summary",
    "send_telegram_file": "ارسل ملف ابعث صيفط تيليجرام send file telegram attachment",
    "send_telegram_message": "ارسل رسالة تيليجرام telegram message",
    "check_recent_emails": "ايميل بريد رسائل البريد جيميل email inbox gmail outlook",
    "get_email_watcher_status": "مراقب البريد حالة الايميل email watcher shield",
    "manage_learning": "تعلم مراجعة اختبار بطاقة مجال مستوى learning quiz domain level",
    "local_timer_reminder": "ذكرني تذكير مؤقت منبه تايمر timer reminder alarm",
    "save_commitment": "التزام موعد ديدلاين commitment deadline",
    "get_companion_briefing": "ملخص اليوم مواعيدي تذكيراتي briefing schedule commitments",
    "learn_correction": "تعلم قاعدة تصحيح المرة القادمة افعل learn correction rule",
    "search_web": "ابحث بحث ويب انترنت اخبار اسعار search web news online",
    "open_url": "افتح موقع رابط صفحة url website link",
    "browser_control": "متصفح يوتيوب فيديو تخطي الاعلان browser youtube video skip ad",
    "browser_profiles_tool": "كروم ايدج بروفايل حساب مفضلة chrome edge profile account bookmarks",
    "idm_download": "تحميل تنزيل حمل نزل رابط فيديو كليب ريلز انستغرام انستقرام يوتيوب تيك توك جودة mp3 idm ytdlp yt-dlp download video clip reel instagram youtube tiktok twitter reddit audio 720p 1080p 4k",
}

_ACTION_INTENT_CUES: tuple[str, ...] = (
    "open", "launch", "start", "close", "quit", "kill", "stop", "play", "pause", "mute", "unmute",
    "set", "turn", "enable", "disable", "switch", "check", "list", "show", "find", "search",
    "read", "write", "create", "edit", "delete", "remove", "move", "copy", "send", "remind",
    "capture", "screenshot", "cast", "skip", "volume", "specs", "status", "gaming", "timer",
    "افتح", "تفتح", "شغل", "تشغل", "اغلق", "تغلق", "اقفل", "سكر", "سد", "طفي", "اوقف",
    "ارفع", "اخفض", "خفض", "اكتم", "فعل", "عطل", "تحقق", "اعرض", "ابحث", "اقرا", "اكتب",
    "انشئ", "عدل", "احذف", "امسح", "انقل", "انسخ", "ارسل", "ابعث", "صيفط", "ذكرني", "صور",
    "تخطي", "مواصفات", "حالة", "وضع الالعاب", "لقطة", "تلفاز", "تلفزة", "بريد", "ايميل",
)

_INDEX_LOCK = threading.Lock()
_INDEX_CONN: sqlite3.Connection | None = None
_INDEX_SIG: str = ""
_TRI_MIN = 3


@dataclass(frozen=True)
class ToolRouteResult:
    declarations: list[dict[str, Any]]
    allowed: set[str]
    method: str
    domains: tuple[str, ...] = ()
    fts_hits: tuple[str, ...] = ()


def phone_companion_enabled() -> bool:
    return os.getenv("JARVIS_PHONE_COMPANION_ENABLED", "0").strip().lower() in {"1", "true", "yes"}


def _requests_existing_app_window(value: str) -> bool:
    app_terms = (
        "notepad", "notebook", "notes app", "text editor", "word", "excel", "vscode", "vs code",
        "المفكرة", "مفكرة", "دفتر الملاحظات", "نوت باد", "نوتباد", "محرر النصوص",
    )
    if not any(term in value for term in app_terms):
        return False
    existing_markers = (
        "already open", "currently open", "open notepad", "open window", "opened notepad",
        "المفتوحة", "المفتوح", "الشغالة", "الشغال", "اللي فاتح", "الذي فتحته",
        "التي فتحتها", "مفتوحة بالفعل", "مفتوح بالفعل", "مفتوحة أصلاً", "مفتوحة اصلا",
        "تلك المفكرة", "هذه المفكرة",
    )
    write_markers = (
        "write", "type", "put", "add", "insert", "enter text",
        "اكتب", "أكتب", "تكتب", "كتابة", "أضف", "اضف", "سجل", "دوّن", "دون",
    )
    return any(m in value for m in existing_markers) or (
        any(m in value for m in write_markers)
        and not any(m in value for m in ("open a new", "new notepad", "افتح مفكرة جديدة", "افتح نوتباد جديد"))
    )


def _is_discord_batch_setup_request(task: str) -> bool:
    value = " ".join(str(task or "").casefold().split())
    categories = any(term in value for term in ("categories", "category", "كاتيجوري", "كاتيجوريات", "فئات", "تصنيفات"))
    roles = any(term in value for term in ("roles", "role", "رتب", "رتبة", "رول", "رولات"))
    access = any(term in value for term in ("permission", "permissions", "صلاحية", "صلاحيات", "اذن", "إذن", "وصول", "access"))
    return categories and roles and access


def _catalog_signature(declarations: list[dict[str, Any]]) -> str:
    return "|".join(sorted(str(d.get("name") or "") for d in declarations))


def _tool_doc(decl: dict[str, Any]) -> str:
    name = str(decl.get("name") or "")
    desc = str(decl.get("description") or "")
    params = decl.get("parameters") or {}
    props = params.get("properties") if isinstance(params, dict) else {}
    prop_names = " ".join(str(k) for k in props.keys()) if isinstance(props, dict) else ""
    extra = _TOOL_BILINGUAL_TAGS.get(name, "")
    raw = f"{name} {name.replace('_', ' ')} {desc} {prop_names} {extra}"
    return context_store._normalize_rule_text(raw)


def _ensure_fts_index(declarations: list[dict[str, Any]]) -> sqlite3.Connection | None:
    """Maintain a cached in-memory SQLite FTS5 trigram index over all active tool declarations."""
    global _INDEX_CONN, _INDEX_SIG
    sig = _catalog_signature(declarations)
    with _INDEX_LOCK:
        if _INDEX_CONN is not None and _INDEX_SIG == sig:
            return _INDEX_CONN
        try:
            conn = sqlite3.connect(":memory:", check_same_thread=False)
            conn.execute("CREATE VIRTUAL TABLE tools_fts USING fts5(name UNINDEXED, doc, tokenize='trigram')")
            rows = [(str(d.get("name") or ""), _tool_doc(d)) for d in declarations if d.get("name")]
            conn.executemany("INSERT INTO tools_fts(name, doc) VALUES(?, ?)", rows)
            if _INDEX_CONN is not None:
                try:
                    _INDEX_CONN.close()
                except Exception:
                    pass
            _INDEX_CONN = conn
            _INDEX_SIG = sig
            return conn
        except Exception:
            return None


def _fts_query_expr(query: str) -> str:
    toks = [t for t in context_store._distinctive_tokens(query) if len(t) >= _TRI_MIN][:24]
    variants: list[str] = []
    for t in toks:
        clean = t.replace('"', "")
        bases = [clean]
        if len(clean) >= 5 and clean[0] in "وفبلك":
            bases.append(clean[1:])
        for base in bases:
            for v in (base, base[:-2] if len(base) >= 7 else ""):
                if len(v) >= _TRI_MIN and v not in variants:
                    variants.append(v)
    return " OR ".join(f'"{v}"' for v in variants)


def search_tool_index(
    query: str,
    declarations: list[dict[str, Any]],
    *,
    limit: int = 6,
    exclude: set[str] | None = None,
) -> list[str]:
    """Query the in-memory FTS5 trigram tool index. Returns top matching tool names."""
    expr = _fts_query_expr(query)
    if not expr:
        return []
    conn = _ensure_fts_index(declarations)
    if conn is None:
        return []
    skip = exclude or set()
    try:
        with _INDEX_LOCK:
            rows = conn.execute(
                "SELECT name, bm25(tools_fts) AS s FROM tools_fts WHERE tools_fts MATCH ? ORDER BY s LIMIT ?",
                (expr, max(limit * 3, 18)),
            ).fetchall()
    except Exception:
        return []
    out: list[str] = []
    for name, _score in rows:
        tname = str(name)
        if tname in skip or tname in out:
            continue
        out.append(tname)
        if len(out) >= limit:
            break
    return out


def _has_action_intent(norm_query: str) -> bool:
    return any(cue in norm_query for cue in _ACTION_INTENT_CUES)


def route_tools(
    task: str,
    all_declarations: list[dict[str, Any]],
    mcp_declarations: list[dict[str, Any]] | None = None,
    *,
    extra_excluded: set[str] | None = None,
    enable_fts_fallback: bool = True,
) -> ToolRouteResult:
    """Select the minimal, exact tool declarations for `task` using domain rules + FTS5 index."""
    mcp_list = list(mcp_declarations or [])
    excluded = set(extra_excluded or ())
    if not phone_companion_enabled():
        excluded.update(PHONE_COMPANION_TOOLS)

    catalog = [d for d in all_declarations if d.get("name") and str(d["name"]) not in excluded]
    catalog_names = {str(d["name"]) for d in catalog}
    mcp_catalog = [d for d in mcp_list if d.get("name") and str(d["name"]) not in excluded]

    value = str(task or "").casefold()
    norm_val = context_store._normalize_rule_text(value)
    existing_app_window = _requests_existing_app_window(value)

    app_action_verbs = (
        "open", "launch", "start", "close", "quit", "exit", "terminate", "kill",
        "افتح", "تفتح", "فتح", "شغل", "شغّل", "تشغل", "تشغّل",
        "اغلق", "أغلق", "تغلق", "غلق", "اقفل", "أقفل", "تقفل", "قفل",
        "سكر", "تسكر", "سد", "تسد", "طفي", "تطفي",
    )
    desktop_app_names = (
        "edge", "microsoft edge", "discord", "roblox", "valorant", "notepad", "calculator",
        "chrome", "brave", "firefox", "spotify", "steam", "whatsapp", "capcut", "obs", "vscode",
        "ديسكورد", "واتساب", "كروم", "بريف", "ايدج", "إيدج", "سبوتيفاي", "ستيم", "فالورانت",
        "روبلوكس", "نوتباد", "المفكرة", "الحاسبة", "تطبيق", "برنامج", "لعبة", "app", "program", "game",
    )
    desktop_app_action = any(term in value for term in app_action_verbs) and any(
        term in value for term in desktop_app_names
    )

    groups: list[set[str]] = []
    domains: list[str] = []

    if any(t in value for t in ("unishare", "unishaire", "يونيشير", "يوني شير", "check-pending", "archive-approved")):
        groups.append({"unishare_manager", "show_desktop_card"})
        domains.append("unishare")
    if any(t in value for t in ("time", "what time", "clock", "الوقت", "الساعة", "كم الساعة")):
        groups.append({"get_current_time"})
        domains.append("time")
    if any(t in value for t in ("weather", "temperature", "forecast", "الطقس", "الحرارة")):
        groups.append({"get_weather"})
        domains.append("weather")
    if any(t in value for t in ("remind", "reminder", "timer", "alarm", "تذكير", "مؤقت", "منبه", "ذكرني")):
        groups.append({"local_timer_reminder", "schedule_voice_reminder", "list_voice_reminders", "cancel_voice_reminder", "show_desktop_card"})
        domains.append("reminders")
    if any(t in value for t in (
        "card", "desktop card", "hud", "pomodoro", "stopwatch", "checklist", "flashcard",
        "بطاقة", "بطاقه", "البطاقة", "البطاقه", "بومودورو", "برومودورو", "كرونو", "ساعة إيقاف", "ساعة ايقاف",
        "قائمة مهام", "قائمه مهام",
    )):
        groups.append({"show_desktop_card", "dismiss_desktop_card", "list_desktop_cards", "update_desktop_card"})
        domains.append("hud_card")
    if any(t in value for t in (
        "system status", "system health", "running apps", "open apps", "open windows", "running programs",
        "حالة النظام", "حالة الجهاز", "التطبيقات الشغالة", "التطبيقات المفتوحة", "البرامج الشغالة",
        "البرامج المفتوحة", "شغال في الحاسوب", "مفتوح في الحاسوب", "النوافذ المفتوحة",
    )):
        groups.append({"get_system_status", "find_open_desktop_windows", "get_active_window"})
        domains.append("system_status")
    if any(t in value for t in ("specs", "hardware", "gpu", "ram", "cpu", "مواصفات", "كارت الشاشة", "الرام", "المعالج", "يشغل لعبة", "قادر على تشغيل")):
        groups.append({"get_system_specs", "get_system_status"})
        domains.append("specs")
    if any(t in value for t in ("gaming mode", "وضع الالعاب", "وضع الألعاب", "جيمينج")):
        groups.append({"set_gaming_mode"})
        domains.append("gaming_mode")

    if any(word in value for word in (
        "youtube", "video", "film", "skip ad", "advert", "browser", "chrome", "edge", "msedge", "firefox",
        "profile", "bookmark", "bookmarks", "idm", "download", "yt-dlp", "ytdlp", "highlight", "form", "guide",
        "instagram", "tiktok", "twitter", "reddit", "vimeo", "twitch", "soundcloud", "reel", "reels", "mp3", "720p", "1080p", "4k",
        "web", "website", "webpage", "site", "article", "news", "leak", "leaks", "url", "link", "http", "online", "clip", "clips",
        "ويب", "متصفح", "كروم", "ايدج", "إيدج", "بروفايل", "مفضلة", "المفضلة", "تحميل", "تنزيل", "حمل", "نزل", "يوتيوب",
        "انستغرام", "انستقرام", "تيك توك", "تيكتوك", "ريلز", "كليب", "كليبات", "جودة", "فيديو", "فيلم", "اعلان", "إعلان", "تخطي الإعلان",
        "ارتيكل", "أرتيكل", "مقال", "المقال", "خبر", "أخبار", "تسريب", "تسريبات", "موقع", "الموقع", "صفحة", "رابط", "الرابط", "لقطة", "لقطات",
        "استمارة", "املأ", "املا", "ملء", "أشر", "اشر", "اضغط", "الخطوة القادمة", "ارشدني", "أرشدني",
    )):
        groups.append({"browser_control", "browser_profiles_tool", "idm_download", "show_desktop_card", "search_web", "open_url", "get_active_window"})
        domains.append("web")

    file_request = any(word in value for word in (
        "file", "folder", "document", "photo", "image", "txt", "pdf", "cours", "course", "lecture",
        "td", "tp", "examen", "exam", "exercice", "organize", "organise", "sort", "tidy", "clean up", "cleanup",
        "ملف", "مجلد", "صورة", "انقل", "نقل", "احذف", "حذف", "انسخ", "نظف", "تنظيف", "رتب", "ترتيب",
        "فرز", "محاضرة", "محاضرات", "درس", "تمارين", "تمرين", "امتحان", "فصل", "صفحة", "صفحات",
    ))
    if file_request:
        file_tools = {"list_files", "search_files", "read_text_file", "open_file"}
        file_mutation_cues = (
            "create", "write", "edit", "delete", "remove", "move", "copy", "organize", "organise", "sort", "tidy", "clean up", "cleanup",
            "أنشئ", "انشئ", "اكتب", "عدّل", "عدل", "احذف", "انقل", "انسخ", "رتب", "نظم", "نظف",
        )
        if any(cue in value for cue in file_mutation_cues):
            file_tools.update({"manage_file", "manage_file_batch"})
        if any(cue in value for cue in ("attach", "attachment", "send file", "مرفق", "أرفق", "ارفق")):
            file_tools.add("prepare_attachment")
        if any(cue in value for cue in (
            "send", "telegram", "ارسل", "أرسل", "ابعث", "ابعت", "صيفط", "سيفط", "هات", "جيب", "مرفق", "أرفق", "ارفق",
        )):
            file_tools.add("send_telegram_file")
        groups.append(file_tools)
        domains.append("files")

    if any(cue in value for cue in (
        "send_telegram_file", "send file", "send me the file", "send it to me", "send me that",
        "ارسل ملف", "أرسل ملف", "ارسل الملف", "أرسل الملف", "ارسله", "أرسله", "ارسلي", "أرسلي",
        "ارسل لي", "أرسل لي", "ابعث لي", "ابعثه", "صيفط", "سيفط",
    )):
        groups.append({"send_telegram_file", "list_files", "search_files"})
        domains.append("telegram_file")

    if any(word in value for word in (
        "pdf", "course", "cours", "lecture", "ocr", "scan", "whiten", "clean pdf", "certificate", "document",
        "محاضرة", "محاضرات", "تنظيف", "تبييض", "صفحة بيضاء", "وثيقة", "شهادة", "بطاقة", "سكان", "استخرج النص", "اقرأ الصورة", "اقرا الصورة",
    )):
        groups.append({"read_pdf_document", "local_ocr", "clean_document_to_pdf", "create_pdf_document", "list_files", "search_files"})
        domains.append("pdf")

    if any(word in value for word in ("code", "project", "website", "unishaire", "كود", "مشروع", "برمج", "موقع", "خطأ", "اصلح", "أصلح")):
        groups.append({
            "inspect_project_structure", "read_project_file", "link_university_workspace", "diagnose_project",
            "prepare_project_change", "apply_code_edit", "search_project_code", "read_text_file", "search_files", "list_files",
        })
        domains.append("code")

    # Isolated Discord vs WhatsApp routing (eliminates 42-tool combined dumps!)
    discord_hit = any(w in value for w in (
        "discord", "voice channel", "voice channels", "guild", "server channel", "channels",
        "room", "rooms", "delete channel", "remove channel", "embed", "poll", "pin", "thread", "rules",
        "ديسكورد", "سيرفر", "قناة", "قنوات", "القنوات", "القناة", "روم", "رومات", "غرفة", "غرف",
        "صوتية", "تصويت", "استطلاع", "تثبيت", "قوانين",
    ))
    whatsapp_hit = any(w in value for w in (
        "whatsapp", "واتساب", "واتس", "كروب", "مجموعة واتساب", "مجموعه واتساب", "vip",
    ))
    generic_msg_hit = any(w in value for w in ("message", "رسالة", "رسائل")) and not (discord_hit or whatsapp_hit)

    if discord_hit:
        groups.append(set(DISCORD_TOOLS) | {"open_url"})
        domains.append("discord")
    if whatsapp_hit:
        groups.append(set(WHATSAPP_TOOLS) | {"local_timer_reminder", "open_url"})
        domains.append("whatsapp")
    if generic_msg_hit:
        # Lean messaging subset when platform wasn't named (instead of all 42 tools!)
        groups.append({
            "send_discord_message", "check_discord_messages",
            "send_whatsapp_message", "check_whatsapp_notifications", "read_whatsapp_chat",
            "send_telegram_message", "list_contacts",
        })
        domains.append("messaging")

    if any(w in value for w in ("email", "inbox", "gmail", "outlook", "hotmail", "إيميل", "ايميل", "بريد", "البريد", "رسائل البريد")):
        groups.append({"check_recent_emails", "get_email_watcher_status"})
        domains.append("email")
    if any(w in value for w in ("telegram", "تليجرام", "تيليجرام", "تلغرام")):
        groups.append({"send_telegram_message", "list_telegram_groups", "send_telegram_file", "manage_learning"})
        domains.append("telegram")
    if any(w in value for w in (
        "tv", "smart tv", "eshare", "smarttube", "cast",
        "تلفاز", "التلفاز", "تلفزيون", "التلفزيون", "تلفزة", "التلفزة", "تيفي", "التيفي",
        "آيشير", "ايشير", "كاست", "للتلفاز", "فالتلفاز", "فالتلفزة",
    )):
        groups.append({"tv_control", "list_files", "search_files"})
        domains.append("tv")
    if any(w in value for w in ("مراجعة", "اختبار", "اختبارات", "مجال", "مجالات", "ارفع المستوى", "تعلم", "تعلّم", "بطاقة", "quiz", "spaced repetition", "learning")):
        groups.append({"manage_learning", "read_pdf_document"})
        domains.append("learning")
    if any(w in value for w in ("script", "video script", "content", "سكربت", "سيناريو", "محتوى", "فيديو")):
        groups.append({"generate_video_script", "list_saved_scripts", "save_research_report"})
        domains.append("video_studio")

    # MCP tool routing
    if any(term in value for term in (
        "knowledge graph", "knowledge-graph", "project relationship", "entity relationship",
        "graph memory", "memory graph", "entities", "relations", "remember project",
        "رسم المعرفة", "ذاكرة المشاريع", "علاقات المشروع", "كيانات", "احفظ في الذاكرة", "ابحث في الذاكرة",
    )):
        mcp_mem = {str(item["name"]) for item in mcp_catalog if str(item["name"]).startswith("mcp_memory_")}
        if mcp_mem:
            groups.append(mcp_mem)
            domains.append("mcp_memory")
    if any(term in value for term in (
        "documentation", "docs", "api reference", "library", "sdk", "framework", "hyperframes", "gsap",
        "مكتبة", "توثيق", "مرجع",
    )):
        c7 = {str(item["name"]) for item in mcp_catalog if str(item["name"]).startswith("mcp_context7_")}
        if c7:
            groups.append(c7)
            domains.append("mcp_docs")
    if any(term in value for term in ("mcp browser", "playwright", "mcp fetch", "fetch url", "inspect dom", "scrape")):
        pf = {str(item["name"]) for item in mcp_catalog if str(item["name"]).startswith(("mcp_playwright_", "mcp_fetch_"))}
        if pf:
            groups.append(pf)
            domains.append("mcp_web")
    builtin_mcp_prefixes = ("mcp_memory_", "mcp_context7_", "mcp_playwright_", "mcp_fetch_")
    custom_mcp_names: set[str] = set()
    for item in mcp_catalog:
        tool_name = str(item.get("name", ""))
        if not tool_name.startswith(builtin_mcp_prefixes):
            parts = tool_name.split("_", 2)
            server_token = parts[1].casefold() if len(parts) > 1 else ""
            if "mcp" in value or (server_token and server_token in value):
                custom_mcp_names.add(tool_name)
    if custom_mcp_names:
        groups.append(custom_mcp_names)
        domains.append("mcp_custom")
    elif "mcp" in value and mcp_catalog:
        groups.append({
            str(item["name"]) for item in mcp_catalog
            if not str(item["name"]).startswith("mcp_memory_")
        })
        domains.append("mcp_any")

    if any(w in value for w in (
        "screenshot", "capture screen", "see my screen", "read my screen", "صورة الشاشة", "لقطة شاشة", "لقطة الشاشة",
        "صور الشاشة", "صور شاشة", "التقط لقطة", "اقرأ الشاشة", "اقرا الشاشة", "شوف الشاشة", "ترجم الشاشة",
    )):
        groups.append({"take_screenshot", "analyze_screen", "inspect_screen_selection_or_cursor", "inspect_desktop_controls", "get_active_window"})
        domains.append("screen")
    if phone_companion_enabled() and any(w in value for w in ("phone inbox", "check inbox", "صندوق الهاتف", "رسائل الهاتف")):
        groups.append({"check_phone_inbox"})
        domains.append("phone_inbox")
    if any(w in value for w in (
        "open app", "launch", "volume", "fullscreen", "full screen", "notepad", "notebook", "notes app", "text editor",
        "write in", "type in", "type into", "type text", "keyboard",
        "صوت", "افتح تطبيق", "شغل تطبيق", "الشاشة", "شاشتي", "المفكرة", "مفكرة", "دفتر الملاحظات", "نوت باد", "نوتباد", "محرر النصوص",
        "اكتب في", "اكتب داخل", "اكتب على الشاشة", "لوحة المفاتيح",
    )):
        groups.append({
            "browser_control", "launch_application", "search_installed_apps", "list_available_apps",
            "get_active_window", "get_system_status", "media_control", "adjust_system_volume",
            "mute_system_volume", "universal_input", "find_open_desktop_windows",
            "activate_open_desktop_window", "inspect_desktop_controls", "activate_desktop_control",
        })
        domains.append("desktop")

    if desktop_app_action:
        if existing_app_window:
            groups.append({
                "close_application", "search_installed_apps", "list_available_apps",
                "get_active_window", "find_open_desktop_windows", "inspect_desktop_controls",
                "activate_open_desktop_window",
            })
        else:
            groups.append({
                "close_application", "launch_application", "launch_discovered_app",
                "search_installed_apps", "list_available_apps",
            })
        domains.append("desktop_app")

    fts_hits: list[str] = []
    method = "domain"

    # Check how many domain-selected tools actually exist in the active catalog
    domain_allowed = (set().union(*groups) - excluded) if groups else set()
    domain_matched_catalog = domain_allowed & (catalog_names | {str(d["name"]) for d in mcp_catalog})

    if enable_fts_fallback and (_has_action_intent(norm_val) or any(n in value for n in catalog_names)):
        if not domain_matched_catalog:
            # Layer 2 (Fallback): Automatic FTS5 Trigram Discovery for any phrased action or newly added tool
            fts_hits = search_tool_index(task, [*catalog, *mcp_catalog], limit=6, exclude=excluded)
            if fts_hits:
                groups = [set(fts_hits)]
                method = "fts5"
        else:
            # Layer 2 (Augment): Also surface up to 2 high-match catalog tools not covered by hardcoded domain groups
            extra_candidates = [d for d in [*catalog, *mcp_catalog] if str(d.get("name")) not in domain_allowed]
            if extra_candidates:
                known_domain_pool = (
                    DISCORD_TOOLS | WHATSAPP_TOOLS | PRIVATE_CHAT_COMPANION_TOOLS | DESKTOP_LAUNCH_TOOLS
                    | set(_TOOL_BILINGUAL_TAGS.keys())
                    | {"list_files", "search_files", "read_text_file", "open_file", "manage_file", "manage_file_batch",
                       "prepare_attachment", "find_open_desktop_windows", "activate_open_desktop_window",
                       "inspect_desktop_controls", "activate_desktop_control", "universal_input", "get_active_window",
                       "search_installed_apps", "list_available_apps", "schedule_voice_reminder", "list_voice_reminders",
                       "cancel_voice_reminder", "inspect_project_structure", "read_project_file",
                       "link_university_workspace", "diagnose_project", "prepare_project_change",
                       "apply_code_edit", "search_project_code", "generate_video_script",
                       "list_saved_scripts", "save_research_report"}
                )
                novel_catalog = [d for d in extra_candidates if str(d.get("name")) not in known_domain_pool]
                if novel_catalog:
                    fts_hits = search_tool_index(task, novel_catalog, limit=2, exclude=excluded)
                    if fts_hits:
                        groups.append(set(fts_hits))
                        method = "domain+fts5"

        if fts_hits:
            try:
                from modules.core.background_log import log_background_event

                log_background_event(
                    "tool_router",
                    "fts5_routed",
                    ok=True,
                    detail=f"method={method} hits={fts_hits}",
                    data={"method": method, "tools": fts_hits, "query_len": len(task)},
                )
            except Exception:
                pass

    if groups:
        allowed = set().union(*groups)
        private_chat_tools = {
            "check_whatsapp_notifications", "read_whatsapp_chat", "send_whatsapp_message", "get_whatsapp_group_digest",
            "send_discord_message", "check_discord_messages", "search_discord_messages",
        }
        if allowed & private_chat_tools:
            allowed.update(PRIVATE_CHAT_COMPANION_TOOLS)
        if existing_app_window:
            allowed.difference_update(DESKTOP_LAUNCH_TOOLS)
        if _is_discord_batch_setup_request(value):
            allowed = {"configure_discord_server"}
        allowed.difference_update(excluded)
        declarations = [
            item for item in [*catalog, *mcp_catalog]
            if item.get("name") in allowed
        ]
        final_allowed = {str(item["name"]) for item in declarations if item.get("name")}
        return ToolRouteResult(
            declarations=declarations,
            allowed=final_allowed,
            method=method,
            domains=tuple(dict.fromkeys(domains)),
            fts_hits=tuple(fts_hits),
        )

    return ToolRouteResult(declarations=[], allowed=set(), method="none")
