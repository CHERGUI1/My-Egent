"""Universal Application Navigator and Controller for Jarvis.

Enables Jarvis to control Discord, Steam, Web Browsers (Edge/Chrome),
WhatsApp, Riot/Valorant, and any desktop window or media player.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any
from urllib.parse import quote_plus

import httpx
import psutil
import pyautogui
import pyperclip

# Configure PyAutoGUI safe defaults
pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0.05


# ==========================================
# 1. DISCORD CONTROLLER
# ==========================================
def discord_control(action: str, message: str = "") -> dict[str, Any]:
    """Control Discord desktop app: toggle mute, deafen, focus window, or send a message."""
    act = action.strip().lower()

    if act == "mute":
        # Global Discord mute shortcut: Ctrl + Shift + M
        pyautogui.hotkey("ctrl", "shift", "m")
        return {"ok": True, "action": "mute", "message": "Discord microphone mute toggled."}

    elif act == "deafen":
        # Global Discord deafen shortcut: Ctrl + Shift + D
        pyautogui.hotkey("ctrl", "shift", "d")
        return {"ok": True, "action": "deafen", "message": "Discord deafen toggled."}

    elif act in {"focus", "open"}:
        # Bring Discord to foreground
        os.startfile("discord://")
        return {"ok": True, "action": "focus", "message": "Discord brought to foreground."}

    elif act == "send_message":
        # Check if Discord webhook is configured for instant silent messaging
        webhook_url = os.getenv("JARVIS_DISCORD_WEBHOOK", "").strip()
        if webhook_url and webhook_url.startswith("http"):
            try:
                resp = httpx.post(webhook_url, json={"content": message}, timeout=5)
                if resp.status_code in {200, 204}:
                    return {"ok": True, "message": f"Discord message sent via webhook: '{message}'."}
            except Exception:
                pass

        # Otherwise: focus Discord, paste message, and press Enter
        os.startfile("discord://")
        time.sleep(0.6)
        pyperclip.copy(message)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.1)
        pyautogui.press("enter")
        return {"ok": True, "message": f"Sent message in active Discord chat: '{message}'."}

    else:
        return {"ok": False, "error": f"Unknown Discord action: '{action}'. Use mute, deafen, focus, or send_message."}


# ==========================================
# 2. STEAM CONTROLLER
# ==========================================
def steam_control(action: str, query: str = "") -> dict[str, Any]:
    """Control Steam client: launch games, view friends, browse store, check downloads."""
    act = action.strip().lower()

    if act in {"friends", "open_friends"}:
        os.startfile("steam://open/friends")
        return {"ok": True, "message": "Opened Steam friends list."}

    elif act in {"store", "open_store"}:
        os.startfile("steam://store")
        return {"ok": True, "message": "Opened Steam Store."}

    elif act in {"downloads", "open_downloads"}:
        os.startfile("steam://open/downloads")
        return {"ok": True, "message": "Opened Steam Downloads."}

    elif act in {"search", "search_store"}:
        encoded = quote_plus(query.strip())
        os.startfile(f"steam://open/search/{encoded}")
        return {"ok": True, "message": f"Searching Steam Store for '{query}'."}

    elif act in {"launch", "launch_game"}:
        # If numeric, launch by AppID directly
        if query.strip().isdigit():
            appid = query.strip()
            os.startfile(f"steam://run/{appid}")
            return {"ok": True, "message": f"Launched Steam AppID {appid}."}

        # Otherwise, search local Steam games
        from tools import launch_steam_game, search_steam_games
        games = search_steam_games(query)
        matches = games.get("matches") if games.get("ok") else None
        if matches:
            first = matches[0]
            app_id = first.get("app_id") or first.get("appid")
            if not app_id:
                return {"ok": False, "error": f"Steam found '{first.get('name', query)}' but returned no AppID."}
            launched = launch_steam_game(str(first.get("name") or query))
            if not launched.get("ok"):
                return {"ok": False, "game": first.get("name"), "appid": str(app_id), "error": launched.get("error") or "Steam did not accept the launch request."}
            return {
                "ok": True,
                "game": first.get("name"),
                "appid": str(app_id),
                "launch_requested": True,
                "message": launched.get("message") or f"Steam accepted the launch request for {first.get('name') or query} (AppID {app_id}).",
            }
        else:
            return {"ok": False, "error": f"Could not find a Steam game matching '{query}'."}

    else:
        return {"ok": False, "error": f"Unknown Steam action: '{action}'. Use friends, store, downloads, search, or launch."}


# ==========================================
# 3. BROWSER CONTROLLER (Edge / Chrome)
# ==========================================
def browser_control(
    action: str,
    target: str = "",
    *,
    value: str = "",
    ref: str = "",
    label: str = "",
    fields: list[dict[str, Any]] | None = None,
    submit_ref: str = "",
    seconds: int | None = None,
    auto_play: bool = False,
) -> dict[str, Any]:
    """Control JARVIS's live browser (Chrome MV3 Bridge first on dedicated profile; never silently opens Edge)."""
    act = action.strip().lower()
    supported = {
        "open", "open_url", "search", "search_web", "site_search", "new_tab", "close_tab",
        "list_tabs", "switch_tab", "refresh", "scroll_down", "scroll_up", "back", "history_back",
        "extract_page", "read_page", "read_page_visual", "click", "click_text", "fill", "fill_form",
        "highlight", "clear_highlight", "ensure",
        "sniff_media", "list_media", "youtube_search", "youtube_latest", "open_video",
        "skip_ad", "video_volume_up", "video_volume_down", "set_video_volume", "fullscreen", "exit_fullscreen",
    }
    if act not in supported:
        return {"ok": False, "error": f"Unknown browser action: '{action}'."}

    # Chrome-Bridge-First routing whenever a dedicated Chrome profile is configured OR extension is connected.
    chrome_only_actions = {
        "site_search", "read_page_visual", "click", "fill", "fill_form", "highlight", "clear_highlight",
        "list_tabs", "switch_tab", "sniff_media", "list_media",
    }
    try:
        from modules.desktop.browser_profiles import get_dedicated_chrome_profile
        from modules.desktop.chrome_bridge import chrome_action, get_bridge_status

        dedicated_chrome = get_dedicated_chrome_profile()
        bridge_connected = bool(get_bridge_status().get("connected"))
        if dedicated_chrome or bridge_connected or act in chrome_only_actions:
            extra: dict[str, Any] = {}
            if value:
                extra["value"] = value
            if ref:
                extra["ref"] = ref
            if label:
                extra["label"] = label
            if isinstance(fields, list) and fields:
                extra["fields"] = fields
            if submit_ref:
                extra["submit_ref"] = submit_ref
            if seconds is not None:
                extra["seconds"] = int(seconds)
            if auto_play:
                extra["auto_play"] = True
            res = chrome_action(act, target, extra=extra)
            if res.get("ok") or not (os.getenv("JARVIS_ALLOW_PLAYWRIGHT_FALLBACK", "0").strip() == "1"):
                return res
    except Exception as exc:
        if act in chrome_only_actions or os.getenv("JARVIS_ALLOW_PLAYWRIGHT_FALLBACK", "0").strip() != "1":
            return {"ok": False, "error": f"Chrome live bridge error: {type(exc).__name__}: {exc}"}

    from modules.desktop.browser_automation import browser_action
    return browser_action(act, target)


# ==========================================
# 4. UNIVERSAL INPUT & WINDOW CONTROLLER
# ==========================================
def universal_input(action: str, text: str = "", key: str = "", x: int = -1, y: int = -1) -> dict[str, Any]:
    """Universal keyboard and mouse controls for any open desktop application."""
    act = action.strip().lower()

    if act in {"type", "write", "type_text"}:
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
        return {"ok": True, "action": "type", "text": text, "action_dispatched": True, "verification_required": False, "message": "Text input was sent and pasted into the active window."}

    elif act in {"press_key", "key", "press"}:
        k = key.strip().lower()
        if k in {"return", "new_line", "newline"}:
            k = "enter"
        if "+" in k:
            keys = [part.strip() for part in k.split("+")]
            pyautogui.hotkey(*keys)
        else:
            pyautogui.press(k)
        return {"ok": True, "action": "press_key", "key": k, "action_dispatched": True, "verification_required": False, "message": f"Key '{k}' was pressed successfully."}

    elif act == "click":
        if x >= 0 and y >= 0:
            pyautogui.click(x, y)
            return {"ok": True, "action": "click", "x": x, "y": y, "action_dispatched": True, "verification_required": False, "message": f"Click was sent at ({x}, {y})."}
        else:
            pyautogui.click()
            return {"ok": True, "action": "click", "position": "current cursor", "action_dispatched": True, "verification_required": False, "message": "Click was sent at the current cursor."}

    elif act == "hotkey":
        keys = [part.strip().lower() for part in key.split("+")]
        pyautogui.hotkey(*keys)
        return {"ok": True, "action": "hotkey", "keys": keys, "action_dispatched": True, "verification_required": False, "message": "Hotkey was sent successfully."}

    else:
        return {"ok": False, "error": f"Unknown universal input action: '{action}'. Use type, press_key, click, or hotkey."}
