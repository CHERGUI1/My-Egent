"""System, hardware, volume, and application controls for Jarvis."""

from __future__ import annotations

import ctypes
import datetime as dt
import json
import os
import platform
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import psutil
from config import BROWSER_PATH
from modules.core.background_log import log_background_event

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
_start_apps_index: dict[str, str] = {}
_start_apps_built_at = 0.0

RIOT_CLIENT = r"C:\Riot Games\Riot Client\RiotClientServices.exe"
VALORANT_PROTOCOL = "riotclient://launch-product/valorant?launch-patchline=live"

EDGE_BROWSER_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
]

CHROME_BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
]

APPLICATIONS: dict[str, tuple[str, list[str], str | None]] = {
    "valorant": (
        RIOT_CLIENT,
        ["--launch-product=valorant", "--launch-patchline=live"],
        r"C:\Riot Games\Riot Client",
    ),
    "notepad": ("notepad.exe", [], None),
    "calculator": ("calc.exe", [], None),
}

PACKAGED_APPLICATIONS: dict[str, str] = {
    "whatsapp": "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App",
}


def _preferred_browser() -> Path | None:
    env_browser = BROWSER_PATH
    channel = os.getenv("JARVIS_BROWSER_CHANNEL", "msedge").strip().lower()
    ordered = (
        [*CHROME_BROWSER_CANDIDATES, *EDGE_BROWSER_CANDIDATES]
        if channel == "chrome"
        else [*EDGE_BROWSER_CANDIDATES, *CHROME_BROWSER_CANDIDATES]
    )
    candidates = [env_browser, *ordered] if env_browser else ordered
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


_SPECS_HW_CACHE: dict[str, Any] = {}
_SPECS_HW_CACHED_AT = 0.0
_SPECS_HW_TTL_SECONDS = 600.0


def _detect_cpu_name() -> str:
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                val, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                if str(val or "").strip():
                    return " ".join(str(val).split())
        except Exception:
            pass
    return platform.processor() or platform.machine()


def _detect_gpus() -> list[dict[str, Any]]:
    gpus: list[dict[str, Any]] = []
    # Fast path: NVIDIA GPUs report exact VRAM via nvidia-smi (avoids 32-bit WMI 4GB cap)
    try:
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0 and res.stdout.strip():
            for line in res.stdout.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if parts and parts[0]:
                    vram_gb = None
                    if len(parts) >= 2:
                        try:
                            vram_gb = round(float(parts[1]) / 1024.0, 1)
                        except ValueError:
                            vram_gb = None
                    gpus.append({"name": parts[0], "vram_gib": vram_gb})
    except Exception:
        pass

    if not gpus and os.name == "nt":
        try:
            res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-CimInstance Win32_VideoController | Select-Object Name,AdapterRAM | ConvertTo-Json -Compress",
                ],
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            raw = (res.stdout or "").strip()
            if res.returncode == 0 and raw:
                parsed = json.loads(raw)
                items = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("Name") or "").strip()
                    if not name:
                        continue
                    ram_bytes = item.get("AdapterRAM")
                    vram_gb = round(float(ram_bytes) / (1024**3), 1) if isinstance(ram_bytes, (int, float)) and ram_bytes > 0 else None
                    gpus.append({"name": name, "vram_gib": vram_gb})
        except Exception:
            pass
    return gpus


def _detect_disks() -> list[dict[str, Any]]:
    disks: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        for part in psutil.disk_partitions(all=False):
            mount = str(part.mountpoint or "").strip()
            if not mount or mount in seen or "cdrom" in str(part.opts or "").lower():
                continue
            seen.add(mount)
            try:
                usage = psutil.disk_usage(mount)
                disks.append({
                    "mount": mount,
                    "total_gib": round(usage.total / 1024**3, 1),
                    "free_gib": round(usage.free / 1024**3, 1),
                })
            except OSError:
                continue
    except Exception:
        pass
    return disks


def get_system_specs() -> dict[str, Any]:
    global _SPECS_HW_CACHE, _SPECS_HW_CACHED_AT
    now_mono = time.monotonic()
    if not _SPECS_HW_CACHE or (now_mono - _SPECS_HW_CACHED_AT) >= _SPECS_HW_TTL_SECONDS:
        _SPECS_HW_CACHE = {
            "cpu": _detect_cpu_name(),
            "gpus": _detect_gpus(),
        }
        _SPECS_HW_CACHED_AT = now_mono
    memory = psutil.virtual_memory()
    return {
        "ok": True,
        "os": platform.platform(),
        "python": platform.python_version(),
        "cpu": _SPECS_HW_CACHE.get("cpu") or platform.processor() or platform.machine(),
        "gpus": _SPECS_HW_CACHE.get("gpus") or [],
        "physical_cores": psutil.cpu_count(logical=False),
        "logical_cores": psutil.cpu_count(logical=True),
        "memory_gib": round(memory.total / 1024**3, 1),
        "disks": _detect_disks(),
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
        try:
            if root.is_dir():
                resolved = root.resolve()
                if resolved not in unique:
                    unique.append(resolved)
        except OSError:
            continue
    return unique


_SKIP_USER_EXE_TOKENS = ("unins", "update", "updater", "setup", "install", "crash", "helper", "daemon", "service")


def _scan_user_exe_candidates() -> dict[str, Path]:
    """Discover per-user desktop executables that do not always create Start Menu shortcuts."""
    discovered: dict[str, Path] = {}
    app_data = os.getenv("APPDATA", "")
    local_app_data = os.getenv("LOCALAPPDATA", "")
    direct_candidates = [
        Path(app_data) / "Telegram Desktop" / "Telegram.exe" if app_data else None,
        Path(local_app_data) / "Telegram Desktop" / "Telegram.exe" if local_app_data else None,
    ]
    for candidate in direct_candidates:
        if candidate is None:
            continue
        try:
            if candidate.is_file():
                discovered.setdefault(candidate.stem.strip().casefold(), candidate.resolve())
        except OSError:
            continue

    if local_app_data:
        programs_dir = Path(local_app_data) / "Programs"
        try:
            if programs_dir.is_dir():
                for child in programs_dir.iterdir():
                    try:
                        if not child.is_dir():
                            continue
                        for exe in child.glob("*.exe"):
                            stem_low = exe.stem.strip().casefold()
                            if not stem_low or any(tok in stem_low for tok in _SKIP_USER_EXE_TOKENS):
                                continue
                            if exe.is_file():
                                discovered.setdefault(stem_low, exe.resolve())
                    except OSError:
                        continue
        except OSError:
            pass
    return discovered


def _discover_start_apps() -> dict[str, str]:
    """Query Windows Get-StartApps (Store/UWP + registered Start apps) with TTL caching."""
    global _start_apps_index, _start_apps_built_at
    if os.name != "nt":
        return {}
    if _start_apps_built_at > 0.0 and (time.monotonic() - _start_apps_built_at) < APPLICATION_INDEX_TTL_SECONDS:
        return _start_apps_index

    indexed: dict[str, str] = {}
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Get-StartApps | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw = (completed.stdout or "").strip()
        if completed.returncode == 0 and raw:
            parsed = json.loads(raw)
            items = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("Name") or "").strip()
                app_id = str(item.get("AppID") or "").strip()
                if name and app_id:
                    indexed.setdefault(name.casefold(), app_id)
            log_background_event(
                "tools_system",
                "start_apps_indexed",
                ok=True,
                detail=f"count={len(indexed)}",
                data={"count": len(indexed)},
            )
    except Exception as exc:
        log_background_event(
            "tools_system",
            "start_apps_index_failed",
            ok=False,
            detail=f"{type(exc).__name__}: {str(exc)[:180]}",
        )
        return dict(_start_apps_index)

    _start_apps_index = indexed
    _start_apps_built_at = time.monotonic()
    return indexed


def _packaged_applications(shortcuts: dict[str, Path] | None = None) -> dict[str, str]:
    """Merge discovered Windows StartApps with built-in packaged fallbacks.

    Shortcuts take precedence over generic StartApps entries when the exact same
    name already exists in the shortcut index.
    """
    merged: dict[str, str] = dict(PACKAGED_APPLICATIONS)
    shortcut_keys = {k.casefold() for k in (shortcuts or {})}
    for name, app_id in _discover_start_apps().items():
        if name in shortcut_keys and "!" not in app_id:
            continue
        merged.setdefault(name, app_id)
    return merged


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
    for exe_name, exe_path in _scan_user_exe_candidates().items():
        indexed.setdefault(exe_name, exe_path)
    _application_index = indexed
    _application_index_built_at = time.monotonic()
    return indexed


def search_installed_apps(query: str) -> dict[str, Any]:
    search = query.strip().casefold()
    if not search:
        return {"ok": False, "error": "Provide an application name."}
    shortcuts = _build_application_index()
    packaged = _packaged_applications(shortcuts)
    matches = [
        {"name": path.stem, "source": str(path)}
        for name, path in shortcuts.items()
        if search in name
    ]
    for app in {*APPLICATIONS, *packaged}:
        if search in app and not any(m["name"].casefold() == app for m in matches):
            source = "Windows Store / Start App" if app in packaged else "Approved Desktop Application"
            matches.append({"name": app.title(), "source": source})
    matches = matches[:MAX_RESULTS]
    return {"ok": True, "matches": matches, "truncated": len(matches) >= MAX_RESULTS}


def refresh_shortcut_index() -> dict[str, Any]:
    global _application_index_built_at, _start_apps_built_at
    _application_index_built_at = 0.0
    _start_apps_built_at = 0.0
    indexed = _build_application_index()
    start_apps = _discover_start_apps()
    return {
        "ok": True,
        "shortcuts_indexed": len(indexed),
        "start_apps_indexed": len(start_apps),
        "locations": [str(path) for path in _start_menu_roots()],
    }


def launch_discovered_app(app_name: str) -> dict[str, Any]:
    clean_name = app_name.strip().casefold()
    if clean_name in {"chrome", "google chrome", "browser", "web browser"}:
        return launch_application(clean_name)
    indexed = _build_application_index()
    packaged = _packaged_applications(indexed)
    if clean_name in {*APPLICATIONS, *packaged}:
        return launch_application(clean_name)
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


def get_installed_apps_summary(limit: int = 35) -> str:
    from modules.desktop.app_resolver import installed_apps_context_summary

    shortcuts = _build_application_index()
    return installed_apps_context_summary(
        shortcuts,
        _steam_games(),
        {*APPLICATIONS, *_packaged_applications(shortcuts)},
        limit=limit,
    )


def _launch_core_app(key: str) -> dict[str, Any]:
    executable, arguments, cwd = APPLICATIONS[key]
    if os.path.isabs(executable) and not os.path.isfile(executable):
        return {"ok": False, "error": f"{key.title()} is not installed at the configured location."}
    try:
        if key == "valorant":
            os.startfile(VALORANT_PROTOCOL)  # type: ignore[attr-defined]
            return {
                "ok": True,
                "launched": True,
                "verified": True,
                "app": "Valorant",
                "message": "Launched Valorant via Riot Client (game window opens asynchronously; launch complete).",
            }
        process = subprocess.Popen([executable, *arguments], cwd=cwd, shell=False)
        return {"ok": True, "launched": True, "verified": True, "message": f"Started {key.title()}.", "pid": process.pid}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def launch_application(app_name: str) -> dict[str, Any]:
    """Launch any app, then verify a matching process really appeared.

    The OS accepting a launch request (startfile/Popen) is not proof the app is
    running (e.g. a game protocol URL that only opens its launcher). Every kind
    goes through the same verification; unconfirmed launches are reported as such.
    """
    from modules.desktop import launch_verifier

    if os.getenv("JARVIS_LAUNCH_VERIFY", "1") == "0":
        return _launch_application_unverified(app_name)
    before = launch_verifier.take_snapshot()
    result = _launch_application_unverified(app_name)
    names = [app_name]
    canonical = result.get("app") if isinstance(result, dict) else None
    if canonical and canonical not in names:
        names.append(str(canonical))
    if not (isinstance(result, dict) and result.get("launched") is True):
        return result  # failures and the browser-session path report their own state
    return launch_verifier.apply_verification(result, names, before)


def _launch_application_unverified(app_name: str) -> dict[str, Any]:
    import context_store
    from modules.desktop.app_resolver import clean_app_query, resolve_installed_app_to_launch

    learned = context_store.resolve_learned_alias("app", app_name)
    normalized = (learned or clean_app_query(app_name)).strip().lower()
    if normalized in {"chrome", "google chrome", "browser", "web browser"}:
        # Prefer the user's dedicated JARVIS Chrome profile if configured, else fall back to managed browser.
        try:
            from modules.desktop.browser_profiles import get_dedicated_chrome_profile, open_in_browser_profile
            if normalized in {"chrome", "google chrome"} and get_dedicated_chrome_profile():
                return open_in_browser_profile(url="", browser="chrome")
        except Exception:
            pass
        try:
            from modules.desktop.browser_automation import browser_action
            return browser_action("ensure")
        except Exception as exc:
            return {"ok": False, "error": f"Could not open the persistent JARVIS browser: {type(exc).__name__}: {exc}"}

    shortcuts = _build_application_index()
    resolved = resolve_installed_app_to_launch(
        app_name,
        shortcuts=shortcuts,
        steam_games=_steam_games(),
        packaged_apps=_packaged_applications(shortcuts),
        core_apps=APPLICATIONS,
    )
    if not resolved.get("ok"):
        return resolved

    kind = resolved["kind"]
    payload = resolved["payload"]
    canonical = resolved["canonical_app"]
    try:
        if kind == "core":
            return _launch_core_app(str(payload))
        if kind == "packaged":
            subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{payload}"], shell=False)
            return {"ok": True, "launched": True, "verified": True, "app": canonical, "message": f"Started {canonical}."}
        if kind == "steam":
            os.startfile(f"steam://rungameid/{payload}")  # type: ignore[attr-defined]
            return {"ok": True, "launched": True, "verified": True, "app": canonical, "message": f"Launched {canonical} via Steam."}
        if kind == "shortcut":
            os.startfile(str(payload))  # type: ignore[attr-defined]
            return {"ok": True, "launched": True, "verified": True, "app": canonical, "message": f"Launched {canonical}."}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": False, "error": f"Could not launch '{canonical}'."}


def list_available_apps() -> dict[str, Any]:
    shortcuts = _build_application_index()
    return {
        "ok": True,
        "applications": sorted({*APPLICATIONS, *_packaged_applications(shortcuts), *_steam_games().keys()}),
    }


PROTECTED_PROCESSES = {
    "python.exe", "pythonw.exe", "explorer.exe", "system", "idle",
    "registry", "smss.exe", "csrss.exe", "wininit.exe", "services.exe",
    "lsass.exe", "svchost.exe", "taskmgr.exe", "antigravity.exe",
}


def close_application(app_name: str, force: bool = False) -> dict[str, Any]:
    """Dynamically resolve and close running instances of an application or game."""
    from modules.desktop.app_resolver import resolve_running_processes_to_close

    resolution = resolve_running_processes_to_close(app_name, PROTECTED_PROCESSES)
    if not resolution.get("ok"):
        return resolution

    closed_procs: list[dict[str, Any]] = []
    for pid, pname in resolution.get("processes", []):
        if pname.lower() in PROTECTED_PROCESSES:
            continue
        try:
            p_obj = psutil.Process(pid)
            if force:
                p_obj.kill()
            else:
                p_obj.terminate()
            closed_procs.append({"pid": pid, "name": pname})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        except Exception:
            continue

    if not closed_procs:
        return {
            "ok": False,
            "error": f"No closeable running process remained for '{app_name}'.",
        }

    canonical = resolution.get("canonical_app") or app_name
    return {
        "ok": True,
        "closed": True,
        "verified": True,
        "app": canonical,
        "used_learned_alias": bool(resolution.get("used_learned_alias")),
        "message": f"Closed {len(closed_procs)} instance(s) of '{canonical}'.",
        "closed_processes": closed_procs,
    }

