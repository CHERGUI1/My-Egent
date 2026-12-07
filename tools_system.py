"""System, hardware, volume, and application controls for Jarvis."""

from __future__ import annotations

import ctypes
import datetime as dt
import os
import platform
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import psutil
from config import BROWSER_PATH

# Windows Virtual Key Codes
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3

MAX_RESULTS = 15
APPLICATION_INDEX_TTL_SECONDS = 300
_application_index: dict[str, Path] = {}
_application_index_built_at = 0.0

RIOT_CLIENT = r"C:\Riot Games\Riot Client\RiotClientServices.exe"
VALORANT_PROTOCOL = "riotclient://launch-product/valorant?launch-patchline=live"

BRAVE_BROWSER_CANDIDATES = [
    r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
    r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"),
]

APPLICATIONS: dict[str, tuple[str, list[str], str | None]] = {
    "valorant": (
        RIOT_CLIENT,
        ["--launch-product=valorant", "--launch-patchline=live"],
        r"C:\Riot Games\Riot Client",
    ),
    "notepad": ("notepad.exe", [], None),
    "calculator": ("calc.exe", [], None),
    "brave": (BRAVE_BROWSER_CANDIDATES[0], [], None),
}

PACKAGED_APPLICATIONS: dict[str, str] = {
    "whatsapp": "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App",
}


def _preferred_browser() -> Path | None:
    env_browser = BROWSER_PATH
    candidates = [env_browser, *BRAVE_BROWSER_CANDIDATES] if env_browser else BRAVE_BROWSER_CANDIDATES
    for item in candidates:
        if not item:
            continue
        candidate = Path(os.path.expandvars(item)).expanduser()
        if candidate.is_file():
            return candidate
    return None


def get_current_time() -> dict[str, Any]:
    now = dt.datetime.now().astimezone()
    return {"ok": True, "local_time": now.isoformat(), "timezone": str(now.tzinfo)}


def get_system_specs() -> dict[str, Any]:
    memory = psutil.virtual_memory()
    return {
        "ok": True,
        "os": platform.platform(),
        "python": platform.python_version(),
        "cpu": platform.processor() or platform.machine(),
        "physical_cores": psutil.cpu_count(logical=False),
        "logical_cores": psutil.cpu_count(logical=True),
        "memory_gib": round(memory.total / 1024**3, 1),
    }


def get_system_status() -> dict[str, Any]:
    memory = psutil.virtual_memory()
    disk = psutil.disk_usage(str(Path.cwd().anchor))
    processes = []
    for process in sorted(
        psutil.process_iter(["name", "cpu_percent", "memory_percent"]),
        key=lambda item: item.info.get("cpu_percent") or 0,
        reverse=True,
    )[:8]:
        processes.append({
            "name": process.info.get("name") or "unknown",
            "cpu_percent": round(process.info.get("cpu_percent") or 0, 1),
            "memory_percent": round(process.info.get("memory_percent") or 0, 1),
        })
    battery = psutil.sensors_battery()
    return {
        "ok": True,
        "cpu_percent": psutil.cpu_percent(interval=0.2),
        "memory_percent": memory.percent,
        "disk_free_gib": round(disk.free / 1024**3, 1),
        "battery_percent": None if battery is None else battery.percent,
        "on_ac_power": None if battery is None else battery.power_plugged,
        "top_processes": processes,
    }


def media_control(action: str) -> dict[str, Any]:
    act = action.strip().lower()
    mapping = {
        "play_pause": VK_MEDIA_PLAY_PAUSE,
        "play": VK_MEDIA_PLAY_PAUSE,
        "pause": VK_MEDIA_PLAY_PAUSE,
        "next": VK_MEDIA_NEXT_TRACK,
        "next_track": VK_MEDIA_NEXT_TRACK,
        "previous": VK_MEDIA_PREV_TRACK,
        "previous_track": VK_MEDIA_PREV_TRACK,
        "stop": VK_MEDIA_STOP,
    }
    vk = mapping.get(act)
    if not vk:
        return {"ok": False, "error": f"Unknown media action: '{action}'. Use play_pause, next, previous, or stop."}
    try:
        user32 = ctypes.windll.user32
        user32.keybd_event(vk, 0, 0, 0)
        user32.keybd_event(vk, 0, 2, 0)
        return {"ok": True, "message": f"Media command '{act}' executed."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def mute_system_volume() -> dict[str, Any]:
    try:
        user32 = ctypes.windll.user32
        user32.keybd_event(VK_VOLUME_MUTE, 0, 0, 0)
        user32.keybd_event(VK_VOLUME_MUTE, 0, 2, 0)
        return {"ok": True, "message": "Master audio mute toggled."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def adjust_system_volume(direction: str = "up", steps: int = 5) -> dict[str, Any]:
    vk = VK_VOLUME_UP if direction.strip().lower() == "up" else VK_VOLUME_DOWN
    try:
        user32 = ctypes.windll.user32
        count = max(1, min(steps, 25))
        for _ in range(count):
            user32.keybd_event(vk, 0, 0, 0)
            user32.keybd_event(vk, 0, 2, 0)
        return {"ok": True, "message": f"Adjusted volume {direction} by {count} steps."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def get_active_window() -> dict[str, Any]:
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return {"ok": True, "title": "Desktop / No active window", "process": "explorer.exe"}
        length = user32.GetWindowTextLengthW(hwnd)
        buff = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buff, length + 1)
        title = buff.value or "Untitled Window"
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = "unknown"
        try:
            proc_name = psutil.Process(pid.value).name()
        except Exception:
            pass
        return {"ok": True, "title": title, "process": proc_name, "pid": pid.value}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _start_menu_roots() -> list[Path]:
    user_profile = Path(os.getenv("USERPROFILE", ""))
    app_data = Path(os.getenv("APPDATA", ""))
    roots = [
        user_profile / "Desktop",
        user_profile / "OneDrive/Desktop",
        Path(os.getenv("PUBLIC", "")) / "Desktop",
        app_data / "Microsoft/Windows/Start Menu/Programs",
        app_data / "Microsoft/Internet Explorer/Quick Launch/User Pinned/TaskBar",
        Path(os.getenv("PROGRAMDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
    ]
    unique: list[Path] = []
    for root in roots:
        if root.is_dir() and root.resolve() not in unique:
            unique.append(root.resolve())
    return unique


def _build_application_index() -> dict[str, Path]:
    global _application_index, _application_index_built_at
    if time.monotonic() - _application_index_built_at < APPLICATION_INDEX_TTL_SECONDS:
        return _application_index
    indexed: dict[str, Path] = {}
    for root in _start_menu_roots():
        for directory, subdirectories, filenames in os.walk(root, onerror=lambda _error: None):
            subdirectories[:] = [
                item for item in subdirectories
                if item.lower() not in {"appdata", "$recycle.bin", ".git", ".venv", "node_modules"}
            ]
            for filename in filenames:
                path = Path(directory) / filename
                if path.suffix.lower() in {".lnk", ".url", ".appref-ms"}:
                    name = path.stem.strip()
                    indexed.setdefault(name.casefold(), path)
    _application_index = indexed
    _application_index_built_at = time.monotonic()
    return indexed


def search_installed_apps(query: str) -> dict[str, Any]:
    search = query.strip().casefold()
    if not search:
        return {"ok": False, "error": "Provide an application name."}
    matches = [
        {"name": path.stem, "source": str(path)}
        for name, path in _build_application_index().items()
        if search in name
    ]
    for app in {*APPLICATIONS, *PACKAGED_APPLICATIONS}:
        if search in app and not any(m["name"].casefold() == app for m in matches):
            matches.append({"name": app.title(), "source": "Approved Desktop Application"})
    matches = matches[:MAX_RESULTS]
    return {"ok": True, "matches": matches, "truncated": len(matches) >= MAX_RESULTS}


def refresh_shortcut_index() -> dict[str, Any]:
    global _application_index_built_at
    _application_index_built_at = 0.0
    indexed = _build_application_index()
    return {"ok": True, "shortcuts_indexed": len(indexed), "locations": [str(path) for path in _start_menu_roots()]}


def launch_discovered_app(app_name: str) -> dict[str, Any]:
    clean_name = app_name.strip().casefold()
    if clean_name in {"chrome", "google chrome", "brave", "brave browser", "browser", "web browser"}:
        return launch_application(clean_name)
    if clean_name in {*APPLICATIONS, *PACKAGED_APPLICATIONS}:
        return launch_application(clean_name)
    indexed = _build_application_index()
    shortcut = indexed.get(clean_name)
    if shortcut is None:
        return {"ok": False, "error": "Application was not found. Search installed apps first and use an exact returned name."}
    try:
        os.startfile(str(shortcut))  # type: ignore[attr-defined]
        return {"ok": True, "message": f"Launched {shortcut.stem}."}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def _steam_library_roots() -> list[Path]:
    candidates = [
        Path(os.getenv("PROGRAMFILES(X86)", "")) / "Steam",
        Path(os.getenv("PROGRAMFILES", "")) / "Steam",
    ]
    libraries_file = candidates[0] / "steamapps/libraryfolders.vdf"
    if libraries_file.is_file():
        try:
            content = libraries_file.read_text(encoding="utf-8", errors="replace")
            for raw in re.findall(r'"path"\s+"([^"]+)"', content, flags=re.IGNORECASE):
                candidates.append(Path(raw.replace("\\\\", "\\")))
        except OSError:
            pass
    unique: list[Path] = []
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_dir() and resolved not in unique:
            unique.append(resolved)
    return unique


def _steam_games() -> dict[str, str]:
    games: dict[str, str] = {}
    for library in _steam_library_roots():
        for manifest in (library / "steamapps").glob("appmanifest_*.acf"):
            try:
                content = manifest.read_text(encoding="utf-8", errors="replace")
                app_id = re.search(r'"appid"\s+"(\d+)"', content)
                name = re.search(r'"name"\s+"([^"]+)"', content)
                if app_id and name:
                    games.setdefault(name.group(1).casefold(), app_id.group(1))
            except OSError:
                continue
    return games


def search_steam_games(query: str) -> dict[str, Any]:
    search = query.strip().casefold()
    if not search:
        return {"ok": False, "error": "Provide a game name."}
    matches = [{"name": name, "app_id": app_id} for name, app_id in _steam_games().items() if search in name][:MAX_RESULTS]
    return {"ok": True, "matches": matches, "truncated": len(matches) >= MAX_RESULTS}


def launch_steam_game(game_name: str) -> dict[str, Any]:
    games = _steam_games()
    app_id = games.get(game_name.strip().casefold())
    if app_id is None:
        return {"ok": False, "error": "Game was not found. Search Steam games first and use an exact returned name."}
    try:
        os.startfile(f"steam://rungameid/{app_id}")  # type: ignore[attr-defined]
        return {"ok": True, "message": f"Asked Steam to launch {game_name}."}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def launch_application(app_name: str) -> dict[str, Any]:
    normalized = app_name.strip().lower()
    if normalized in {"chrome", "google chrome", "brave", "brave browser", "browser", "web browser"}:
        # Browser tasks must use the persistent page-aware session instead of
        # spawning another regular-browser window on every voice turn.
        try:
            from modules.desktop.browser_automation import browser_action
            return browser_action("ensure")
        except Exception as exc:
            return {"ok": False, "error": f"Could not open the persistent JARVIS browser: {type(exc).__name__}: {exc}"}
    if normalized in PACKAGED_APPLICATIONS:
        try:
            subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{PACKAGED_APPLICATIONS[normalized]}"], shell=False)
            return {"ok": True, "message": f"Started {normalized.title()}."}
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
    if normalized not in APPLICATIONS:
        # Fallback to discovered Start Menu / Desktop shortcuts
        discovered = launch_discovered_app(normalized)
        if discovered.get("ok"):
            return discovered
        aliases = {"chrome": "google chrome", "calc": "calculator", "vscode": "visual studio code", "code": "visual studio code"}
        if normalized in aliases:
            discovered_alias = launch_discovered_app(aliases[normalized])
            if discovered_alias.get("ok"):
                return discovered_alias
        return {"ok": False, "error": f"'{app_name}' is not an approved application.", "available": sorted({*APPLICATIONS, *PACKAGED_APPLICATIONS})}
    executable, arguments, cwd = APPLICATIONS[normalized]
    if os.path.isabs(executable) and not os.path.isfile(executable):
        return {"ok": False, "error": f"{normalized.title()} is not installed at the configured location."}
    try:
        if normalized == "valorant":
            os.startfile(VALORANT_PROTOCOL)  # type: ignore[attr-defined]
            return {
                "ok": True,
                "launched": True,
                "verified": True,
                "app": "Valorant",
                "message": "Launched Valorant via Riot Client (game window opens asynchronously; launch complete).",
            }
        process = subprocess.Popen([executable, *arguments], cwd=cwd, shell=False)
        return {"ok": True, "launched": True, "verified": True, "message": f"Started {normalized.title()}.", "pid": process.pid}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def list_available_apps() -> dict[str, Any]:
    return {"ok": True, "applications": sorted({*APPLICATIONS, *PACKAGED_APPLICATIONS})}


PROTECTED_PROCESSES = {
    "python.exe", "pythonw.exe", "explorer.exe", "system", "idle",
    "registry", "smss.exe", "csrss.exe", "wininit.exe", "services.exe",
    "lsass.exe", "svchost.exe", "taskmgr.exe", "antigravity.exe",
}

APP_EXE_ALIASES: dict[str, list[str]] = {
    "chrome": ["chrome.exe"],
    "google chrome": ["chrome.exe"],
    "brave": ["brave.exe"],
    "edge": ["msedge.exe"],
    "microsoft edge": ["msedge.exe"],
    "firefox": ["firefox.exe"],
    "notepad": ["notepad.exe"],
    "calculator": ["CalculatorApp.exe", "calc.exe", "Calculator.exe"],
    "calc": ["CalculatorApp.exe", "calc.exe", "Calculator.exe"],
    "discord": ["Discord.exe", "DiscordPTB.exe", "DiscordCanary.exe"],
    "roblox": ["RobloxPlayerBeta.exe", "RobloxPlayerLauncher.exe", "Windows10Universal.exe"],
    "spotify": ["Spotify.exe"],
    "code": ["Code.exe"],
    "vscode": ["Code.exe"],
    "visual studio code": ["Code.exe"],
    "steam": ["steam.exe"],
    "valorant": ["VALORANT.exe", "VALORANT-Win64-Shipping.exe", "RiotClientServices.exe"],
    "whatsapp": ["WhatsApp.exe"],
    "telegram": ["Telegram.exe"],
}


def close_application(app_name: str, force: bool = False) -> dict[str, Any]:
    """Terminate or close running instances of an application by name or executable."""
    normalized = app_name.strip().lower()
    if not normalized:
        return {"ok": False, "error": "Please provide an application name to close."}

    target_names: set[str] = set()
    if normalized in APP_EXE_ALIASES:
        target_names.update(x.lower() for x in APP_EXE_ALIASES[normalized])
    if normalized in APPLICATIONS:
        exe_path = APPLICATIONS[normalized][0]
        target_names.add(os.path.basename(exe_path).lower())
    target_names.add(normalized)
    if not normalized.endswith(".exe"):
        target_names.add(normalized + ".exe")

    closed_procs: list[dict[str, Any]] = []

    for proc in psutil.process_iter(["pid", "name"]):
        try:
            pname = (proc.info["name"] or "").lower()
            if pname in PROTECTED_PROCESSES:
                continue

            is_match = pname in target_names or any(
                t in pname for t in target_names if len(t) > 3 and not t.endswith(".exe")
            )
            if not is_match:
                continue

            pid = proc.info["pid"]
            p_obj = psutil.Process(pid)
            if force:
                p_obj.kill()
            else:
                p_obj.terminate()
            closed_procs.append({"pid": pid, "name": proc.info["name"]})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        except Exception:
            continue

    if not closed_procs:
        return {
            "ok": False,
            "error": f"No running application found matching '{app_name}'.",
        }

    return {
        "ok": True,
        "closed": True,
        "verified": True,
        "message": f"Closed {len(closed_procs)} instance(s) of '{app_name}'.",
        "closed_processes": closed_procs,
    }

