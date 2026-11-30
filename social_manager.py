"""Social Media Manager & Daily Inbox Scanner for JARVIS.

Integrates social media inbox monitoring, automated daily scanning,
and AI-assisted cross-platform posting for Instagram, LinkedIn, WhatsApp,
Discord, and X (Twitter).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import threading
import unicodedata
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from config import MODEL_ROLE_FAST_TOOLS, MODEL_ROLE_FAST_TOOLS_FALLBACKS, get_api_keys

ROOT = Path(__file__).resolve().parent
WORK_DIR = ROOT / "work"
WORK_DIR.mkdir(exist_ok=True)
load_dotenv(ROOT / ".env")

SOCIAL_BRIEFING_FILE = WORK_DIR / "social_inbox_briefing.json"
SOCIAL_DRAFTS_FILE = WORK_DIR / "social_drafts.json"
SOCIAL_CONFIG_FILE = WORK_DIR / "social_config.json"
PRIORITY_WHATSAPP_LOG = WORK_DIR / "priority_whatsapp_announcements.json"

DEFAULT_ADB = r"C:\Users\user\Desktop\ai youtube important\manhwa video\ADB_AppControl\adb\adb.exe"

# Targeted priority watch groups (e.g. Master's university announcements)
PRIORITY_WHATSAPP_GROUPS = [
    "Priority Announcements",
    "Priority Announcements",
    "Priority Group",
    "Announcements",
    "Priority",
]

SOCIAL_PACKAGES = {
    "instagram": "com.instagram.android",
    "whatsapp": "com.whatsapp",
    "linkedin": "com.linkedin.android",
    "twitter": "com.twitter.android",
    "discord": "com.discord",
}


def _speak_french_alert(chat_name: str, preview: str) -> None:
    """Speak a French vocal alert via Windows SAPI Microsoft Hortense Desktop voice.
    Works even during Valorant or any full-screen app."""
    try:
        import base64
        user_name = os.getenv("JARVIS_USER_NAME", "Sir").strip() or "Sir"
        text = (
            f"Attention {user_name}. "
            f"Nouveau message reçu. "
            f"{chat_name} a envoyé: {preview}"
        )
        # Escape single quotes for PowerShell here-string
        text_safe = text.replace("'", "\\'")
        script = (
            "Add-Type -AssemblyName System.Speech\n"
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
            "try { $s.SelectVoice('Microsoft Hortense Desktop') } catch {}\n"
            "$s.Rate = 0\n"
            f"$s.Speak(@'\n{text_safe}\n'@)"
        )
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except Exception as exc:
        print(f"[social-manager] French TTS error: {exc}")


def _speak_english_alert(text: str) -> None:
    """Speak an English alert via Windows SAPI Microsoft David Desktop voice."""
    try:
        import base64
        text_safe = text.replace("'", "\\'")
        script = (
            "Add-Type -AssemblyName System.Speech\n"
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
            "try { $s.SelectVoice('Microsoft David Desktop') } catch {}\n"
            "$s.Rate = -1\n"
            f"$s.Speak(@'\n{text_safe}\n'@)"
        )
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except Exception as exc:
        print(f"[social-manager] English TTS error: {exc}")


def _record_priority_announcement(entry: dict[str, Any]) -> None:
    """Log priority university announcements, speak a French vocal alert, and push to phone."""
    try:
        announcements: list[dict[str, Any]] = []
        if PRIORITY_WHATSAPP_LOG.is_file():
            try:
                announcements = json.loads(PRIORITY_WHATSAPP_LOG.read_text(encoding="utf-8"))
            except Exception:
                announcements = []

        # Check if already logged (dedup by chat + preview)
        if any(a.get("sender_or_chat") == entry.get("sender_or_chat") and a.get("preview") == entry.get("preview") for a in announcements):
            return

        announcements.append(entry)
        PRIORITY_WHATSAPP_LOG.write_text(json.dumps(announcements[-50:], ensure_ascii=False, indent=2), encoding="utf-8")

        chat_name = entry.get("sender_or_chat", "Priority Group")
        preview = entry.get("preview", "")

        # 1. Speak the alert in French via PC headset (works during Valorant)
        _speak_french_alert(chat_name, preview)

        # 2. Dispatch immediate high-priority alert to phone
        import tools
        tools.send_phone_notification(
            title="🎓 Priority Announcement",
            message=f"{chat_name}: {preview}",
            priority="high",
        )
        tools.send_phone_chat_message(
            f"🎓 **Urgent Priority Announcement**\n"
            f"**Chat**: {chat_name}\n"
            f"**Message**: {preview}\n"
            f"*(Extracted wirelessly via notification watcher)*"
        )
    except Exception as exc:
        print(f"[social-manager] Priority announcement recording error: {exc}")


def _get_adb_device() -> str | None:
    """Find the active wireless or USB connected Android device."""
    adb = DEFAULT_ADB if Path(DEFAULT_ADB).is_file() else "adb"
    # Ensure connected to Tailscale IP or configured IP
    tailscale_ip = os.getenv("JARVIS_PHONE_TAILSCALE_IP", "100.74.211.119")
    try:
        subprocess.run([adb, "connect", f"{tailscale_ip}:5555"], capture_output=True, timeout=4)
        out = subprocess.run([adb, "devices"], capture_output=True, text=True, timeout=4).stdout
        for line in out.splitlines():
            line = line.strip()
            if "\tdevice" in line:
                return line.split("\t")[0]
    except Exception:
        pass
    return None


def scan_social_inboxes(platforms: list[str] | str = "all") -> dict[str, Any]:
    """Scan all active social media inboxes (Instagram, LinkedIn, WhatsApp, Discord, X/Twitter).
    
    Extracts unread DMs, new messages, mentions, and notifications wirelessly from the device
    and connected services.
    """
    target_platforms = (
        list(SOCIAL_PACKAGES.keys())
        if platforms == "all" or not platforms
        else [platforms] if isinstance(platforms, str) else list(platforms)
    )

    findings: dict[str, list[dict[str, Any]]] = {p: [] for p in target_platforms}
    total_unread = 0

    # 1. Android Notification Stream (Instagram, WhatsApp, LinkedIn, X, Discord)
    adb = DEFAULT_ADB if Path(DEFAULT_ADB).is_file() else "adb"
    device = _get_adb_device()
    if device:
        try:
            cmd = [adb, "-s", device, "shell", "dumpsys notification --noredact"]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=12, encoding="utf-8", errors="replace")
            dump = res.stdout

            # Parse notifications by block
            records = dump.split("NotificationRecord(")
            for block in records[1:]:
                header = block.split(":", 1)[0]
                pkg_match = re.search(r"pkg=([a-zA-Z0-9_\.]+)", block)
                if not pkg_match:
                    continue
                pkg = pkg_match.group(1).lower()

                matched_platform = None
                for plat, p_name in SOCIAL_PACKAGES.items():
                    if plat in target_platforms and p_name.lower() in pkg:
                        matched_platform = plat
                        break

                if not matched_platform:
                    continue

                # Extract title and text
                title_match = re.search(r"android\.title=String \((.*?)\)\r?\n", block)
                text_match = re.search(r"android\.text=String \((.*?)\)\r?\n", block)
                big_text_match = re.search(r"android\.bigText=String \((.*?)\)\r?\n", block)
                lines_match = re.findall(r"\[\d+\]\s+(.*?)\r?\n", block)

                title = unicodedata.normalize("NFKC", title_match.group(1).strip()) if title_match else ""
                content = (
                    unicodedata.normalize("NFKC", big_text_match.group(1).strip())
                    if big_text_match
                    else unicodedata.normalize("NFKC", text_match.group(1).strip()) if text_match else ""
                )

                # Filter out generic system alerts
                if not title and not content:
                    continue
                if title.lower() in {"checking for new messages", "whatsapp web", "backup in progress"}:
                    continue

                entry = {
                    "platform": matched_platform,
                    "sender_or_chat": title,
                    "preview": content,
                    "details": lines_match[:3] if lines_match else [],
                    "timestamp": dt.datetime.now().astimezone().isoformat(),
                }

                # High-priority watch check for Master's academic announcements
                if matched_platform == "whatsapp" and any(g.lower() in title.lower() for g in PRIORITY_WHATSAPP_GROUPS):
                    entry["priority"] = "HIGH_ACADEMIC_ANNOUNCEMENT"
                    _record_priority_announcement(entry)

                # Prevent duplicates
                if not any(f["sender_or_chat"] == title and f["preview"] == content for f in findings[matched_platform]):
                    findings[matched_platform].append(entry)
                    total_unread += 1
        except Exception as exc:
            print(f"[social-manager] ADB notification dump warning: {exc}")

    # 2. Discord bot notifications & unread server mentions
    if "discord" in target_platforms:
        try:
            import discord_service
            discord_notifs = discord_service.get_discord_notifications(limit=8)
            if discord_notifs.get("ok"):
                for notif in discord_notifs.get("notifications", []):
                    entry = {
                        "platform": "discord",
                        "sender_or_chat": f"Discord: {notif.get('author', 'Unknown')} ({notif.get('channel', 'general')})",
                        "preview": notif.get("content", ""),
                        "details": [],
                        "timestamp": notif.get("timestamp", dt.datetime.now().astimezone().isoformat()),
                    }
                    if not any(f["preview"] == entry["preview"] for f in findings["discord"]):
                        findings["discord"].append(entry)
                        total_unread += 1
        except Exception as exc:
            print(f"[social-manager] Discord inbox warning: {exc}")

    # Compile natural language summary
    summary_parts = []
    for plat, items in findings.items():
        if items:
            summary_parts.append(f"{plat.capitalize()}: {len(items)} unread/alert(s)")
            for it in items[:2]:
                summary_parts.append(f"  • {it['sender_or_chat']}: {it['preview']}")

    briefing_text = (
        "Social Inboxes Clean: No pending unread messages or mentions."
        if total_unread == 0
        else f"Found {total_unread} unread item(s):\n" + "\n".join(summary_parts)
    )

    result = {
        "ok": True,
        "total_unread": total_unread,
        "platforms": {p: items for p, items in findings.items() if items},
        "summary": briefing_text,
        "scanned_at": dt.datetime.now().astimezone().isoformat(),
    }

    # Save latest briefing
    try:
        SOCIAL_BRIEFING_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

    return result


def run_startup_social_briefing() -> dict[str, Any]:
    """Run on JARVIS startup: scan all inboxes, speak English briefing via PC headset, send to phone."""
    scan = scan_social_inboxes("all")
    total = scan.get("total_unread", 0)
    summary = scan.get("summary", "")

    if total > 0:
        spoken = (
            f"Good morning Sir. Social briefing on startup: "
            f"{total} new message{'s' if total != 1 else ''} "
            f"require your attention. {summary}"
        )
        phone_msg = f"📱 Jarvis Startup Social Briefing:\n{summary}"
    else:
        spoken = "Good morning Sir. Social scan complete. All inboxes are clear."
        phone_msg = "📱 Jarvis Startup Social Briefing:\nAll inboxes are clear — no pending messages."

    # 1. Speak via PC headset (English)
    _speak_english_alert(spoken)

    # 2. Send same content to phone as a text message
    try:
        import tools
        tools.send_phone_notification("📱 Jarvis Social Briefing", phone_msg[:250], priority="normal")
        tools.send_phone_chat_message(phone_msg)
    except Exception as exc:
        print(f"[social-manager] Startup briefing phone delivery error: {exc}")

    return {"ok": True, "delivered": True, "total_unread": total, "briefing": spoken}


# Backward-compat alias
def run_daily_scan_and_alert() -> dict[str, Any]:
    """Alias kept for backward compatibility — calls run_startup_social_briefing()."""
    return run_startup_social_briefing()


def schedule_daily_social_scan(time_of_day: str = "09:00") -> dict[str, Any]:
    """Configure or update the Windows Scheduled Task for daily social scanning."""
    valid_time = re.match(r"^([01]?[0-9]|2[0-3]):[0-5][0-9]$", time_of_day.strip())
    scheduled_time = valid_time.group(0) if valid_time else "09:00"

    task_name = "JarvisSocialDailyScan"
    python_exe = Path(os.sys.executable).resolve()
    script_path = ROOT / "social_manager.py"

    cmd = f'schtasks /create /tn "{task_name}" /tr "\"{python_exe}\" \"{script_path}\"" /sc daily /st {scheduled_time} /f'
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, shell=True, timeout=10)
        if proc.returncode == 0:
            config = {"scheduled_time": scheduled_time, "enabled": True, "updated_at": dt.datetime.now().astimezone().isoformat()}
            SOCIAL_CONFIG_FILE.write_text(json.dumps(config, indent=2), encoding="utf-8")
            return {
                "ok": True,
                "message": f"Daily social inbox scan successfully scheduled at {scheduled_time} every day (Task: {task_name}).",
                "scheduled_time": scheduled_time,
            }
        return {"ok": False, "error": f"schtasks failed: {proc.stderr or proc.stdout}"}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to register scheduled task: {exc}"}


if __name__ == "__main__":
    result = run_startup_social_briefing()
    print("Startup social briefing executed:", result.get("delivered"))


def draft_social_post(platform: str, topic_or_text: str, tone: str = "engaging", hashtags: str = "") -> dict[str, Any]:
    """Generate and store an optimized, humanized social media post for Instagram, LinkedIn, or X."""
    plat = platform.lower().strip()
    topic = topic_or_text.strip()
    if not topic:
        return {"ok": False, "error": "Specify a topic or outline for the social media post."}

    # Prompt Gemini Flash for platform-tailored copywriting
    import google.genai as genai
    from google.genai import types

    keys = get_api_keys()
    if not keys:
        return {"ok": False, "error": "GEMINI_API_KEY is not configured."}

    if plat == "linkedin":
        prompt = (
            f"You are a top-tier LinkedIn content strategist and copywriter. Write a high-converting, {tone} LinkedIn post about: {topic}.\n"
            "Format with:\n"
            "1. A scroll-stopping opening hook (1-2 short punchy lines).\n"
            "2. Value-packed insights with clean bullet points or line breaks.\n"
            "3. A provocative closing question / call to action (CTA).\n"
            "4. 3-5 high-relevance hashtags.\n"
            "Avoid corporate jargon and avoid AI clichés. Sound authentic, sharp, and authoritative."
        )
    elif plat in {"instagram", "ig"}:
        prompt = (
            f"You are an expert Instagram creator. Write an engaging, {tone} Instagram caption about: {topic}.\n"
            "Format with:\n"
            "1. An intriguing first line before the '...more' cut.\n"
            "2. Micro-story or concise value drops with clean spacing.\n"
            "3. Engaging engagement prompt (e.g. 'Drop a 🔥 if you agree').\n"
            "4. 15 carefully curated, relevant hashtags grouped at the bottom."
        )
    elif plat in {"twitter", "x"}:
        prompt = (
            f"You are a viral X (Twitter) ghostwriter. Write a punchy {tone} post or 3-tweet mini thread about: {topic}.\n"
            "Each tweet must be under 275 characters, bold, crisp, and high-engagement."
        )
    else:
        prompt = f"Draft an engaging, high-quality {tone} social media update for {plat} about: {topic}."

    candidate_models = list(dict.fromkeys([MODEL_ROLE_FAST_TOOLS, *MODEL_ROLE_FAST_TOOLS_FALLBACKS]))

    last_err = None
    for k in keys:
        for model_name in candidate_models:
            try:
                client = genai.Client(api_key=k)
                resp = client.models.generate_content(
                    model=model_name,
                    contents=[types.Content(role="user", parts=[types.Part(text=prompt)])],
                    config=types.GenerateContentConfig(max_output_tokens=900, temperature=0.7),
                )
                draft = (resp.text or "").strip()
                if draft:
                    drafts = []
                    if SOCIAL_DRAFTS_FILE.is_file():
                        try:
                            drafts = json.loads(SOCIAL_DRAFTS_FILE.read_text(encoding="utf-8"))
                        except Exception:
                            drafts = []
                    entry = {
                        "id": dt.datetime.now().strftime("%Y%m%d%H%M%S"),
                        "platform": plat,
                        "topic": topic,
                        "draft": draft,
                        "created_at": dt.datetime.now().astimezone().isoformat(),
                    }
                    drafts.append(entry)
                    SOCIAL_DRAFTS_FILE.write_text(json.dumps(drafts[-50:], ensure_ascii=False, indent=2), encoding="utf-8")
                    return {"ok": True, "platform": plat, "draft": draft, "message": f"Draft created for {plat}."}
            except Exception as exc:
                last_err = exc
                continue

    return {"ok": False, "error": f"Failed to generate draft: {last_err}"}
