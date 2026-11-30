"""Android phone integration for Jarvis via Wireless Debugging (ADB)."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

from notifier import notify

ROOT = Path(__file__).resolve().parent

# Check local project platform-tools first, fallback to user's Android SDK platform-tools
DEFAULT_ADB = ROOT / "platform-tools" / "adb.exe"
SDK_ADB = Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk" / "platform-tools" / "adb.exe"
CODEX_ADB = Path(r"C:\Users\user\Documents\Codex\2026-10-13\master-prompt-to-copy-and-paste\work\android-sdk\sdk\platform-tools\adb.exe")

if DEFAULT_ADB.is_file():
    ADB_PATH = DEFAULT_ADB
elif CODEX_ADB.is_file():
    ADB_PATH = CODEX_ADB
elif SDK_ADB.is_file():
    ADB_PATH = SDK_ADB
else:
    ADB_PATH = DEFAULT_ADB

SCREENSHOTS_DIR = ROOT / "outputs" / "screenshots"
CONFIG_FILE = ROOT / "work" / "android_config.json"

COMMON_APPS = {
    "youtube": "com.google.android.youtube",
    "whatsapp": "com.whatsapp",
    "spotify": "com.spotify.music",
    "instagram": "com.instagram.android",
    "tiktok": "com.zhiliaoapp.musically",
    "discord": "com.discord",
    "chrome": "com.android.chrome",
    "browser": "com.android.chrome",
    "clock": "com.google.android.deskclock",
    "alarm": "com.google.android.deskclock",
    "calculator": "com.google.android.calculator",
    "settings": "com.android.settings",
    "telegram": "org.telegram.messenger",
    "maps": "com.google.android.apps.maps",
    "photos": "com.google.android.apps.photos",
    "gallery": "com.google.android.apps.photos",
    "playstore": "com.android.vending",
    "gmail": "com.google.android.gm",
    "email": "com.google.android.gm",
    "twitter": "com.twitter.android",
    "x": "com.twitter.android",
    "netflix": "com.netflix.mediaclient",
    "twitch": "tv.twitch.android.app",
    "reddit": "com.reddit.frontpage",
}


def _get_active_device_serial() -> str | None:
    try:
        proc = subprocess.run(
            [str(ADB_PATH), "devices"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=False,
        )
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        devices = []
        for line in lines[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                devices.append(parts[0])
        if not devices and CONFIG_FILE.is_file():
            try:
                cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                candidates = [cfg.get("ip"), cfg.get("tailscale_ip")]
                port = int(cfg.get("port", 5555))
                for ip in candidates:
                    if not ip:
                        continue
                    subprocess.run(
                        [str(ADB_PATH), "connect", f"{ip}:{port}"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                        check=False,
                    )
                    p2 = subprocess.run(
                        [str(ADB_PATH), "devices"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                        check=False,
                    )
                    for l2 in p2.stdout.splitlines()[1:]:
                        pt2 = l2.split()
                        if len(pt2) >= 2 and pt2[1] == "device":
                            devices.append(pt2[0])
                    if devices:
                        break
            except Exception:
                pass

        if not devices:
            return None
        # Prefer Wi-Fi address (IP:port), then USB serial, ignoring TLS mDNS duplicates
        wifi_devices = [d for d in devices if ":" in d and not d.startswith("adb-")]
        if wifi_devices:
            return wifi_devices[0]
        direct_devices = [d for d in devices if not d.startswith("adb-")]
        if direct_devices:
            return direct_devices[0]
        return devices[0]
    except Exception:
        return None


def _run_adb(*args: str, timeout: int = 10) -> subprocess.CompletedProcess[str]:
    if not ADB_PATH.is_file():
        raise FileNotFoundError(f"ADB not found at {ADB_PATH}")
    cmd = [str(ADB_PATH)]
    skip_device = args and args[0] in {"devices", "connect", "disconnect", "pair", "tcpip", "kill-server", "start-server", "-s"}
    if not skip_device:
        serial = _get_active_device_serial()
        if serial:
            cmd.extend(["-s", serial])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW,
        check=False,
    )


def auto_reconnect() -> bool:
    """Attempt to reconnect using the last known working IP and port from config or Tailscale."""
    ips: list[str] = []
    port = 5555
    if CONFIG_FILE.is_file():
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            port = int(cfg.get("port", 5555))
            for key in ("tailscale_ip", "ip"):
                val = cfg.get(key)
                if val and val not in ips:
                    ips.append(val)
        except Exception:
            pass

    # Dynamically discover any Android peer on Tailnet
    try:
        ts_proc = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=4)
        if ts_proc.returncode == 0:
            ts_data = json.loads(ts_proc.stdout)
            for peer in ts_data.get("Peer", {}).values():
                if peer.get("OS", "").lower() == "android" or "redmi" in peer.get("HostName", "").lower():
                    for ts_ip in peer.get("TailscaleIPs", []):
                        if ":" not in ts_ip and ts_ip not in ips:
                            ips.insert(0, ts_ip)
    except Exception:
        pass

    for ip in ips:
        res = connect_phone(ip, port)
        if res.get("ok"):
            return True
    return False


def get_device_status() -> dict[str, Any]:
    """Check if an Android phone is connected and authorized."""
    try:
        proc = _run_adb("devices")
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        devices = []
        for line in lines[1:]:  # skip 'List of devices attached'
            parts = line.split()
            if len(parts) >= 2:
                devices.append({"id": parts[0], "state": parts[1]})

        connected = any(d["state"] == "device" for d in devices)

        # If not connected, attempt auto-reconnect from saved config once
        if not connected and CONFIG_FILE.is_file():
            if auto_reconnect():
                proc = _run_adb("devices")
                lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
                devices = []
                for line in lines[1:]:
                    parts = line.split()
                    if len(parts) >= 2:
                        devices.append({"id": parts[0], "state": parts[1]})
                connected = any(d["state"] == "device" for d in devices)

        return {
            "ok": True,
            "connected": connected,
            "total_devices": len(devices),
            "devices": devices,
            "hint": "Phone connected and ready!" if connected else "No phone connected. Use connect_phone with your phone's Wi-Fi IP and port.",
        }
    except Exception as exc:
        return {"ok": False, "connected": False, "error": str(exc)}


def _is_port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    """Fast pre-flight socket probe (350ms) to prevent slow ADB command blocking if phone is offline."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, socket.timeout):
        return False


def connect_phone(ip_address: str, port: int = 5555) -> dict[str, Any]:
    """Connect to Android phone over Wi-Fi (e.g. 192.168.x.x:5555 or Wireless Debugging port)."""
    ip_clean = ip_address.strip()
    target = f"{ip_clean}:{port}"

    # Fast check: probe port before blocking on full adb connect
    if not _is_port_open(ip_clean, port):
        return {"ok": False, "error": f"Phone at {target} is unreachable (port closed or phone asleep). Probe took <400ms."}

    try:
        proc = _run_adb("connect", target, timeout=8)
        out = (proc.stdout + proc.stderr).strip()
        connected = "connected to" in out.lower()
        if connected:
            CONFIG_FILE.parent.mkdir(exist_ok=True)
            CONFIG_FILE.write_text(json.dumps({"ip": ip_address, "port": port}, indent=2), encoding="utf-8")
            notify("Jarvis Android Link", f"Connected to phone at {target}")
        return {"ok": connected, "output": out, "target": target}
    except Exception as exc:
        return {"ok": False, "error": f"Connection failed: {exc}"}


def pair_phone(ip_address: str, port: int, pairing_code: str) -> dict[str, Any]:
    """Pair with Android 11+ Wireless Debugging pairing code."""
    target = f"{ip_address.strip()}:{port}"
    try:
        proc = _run_adb("pair", target, pairing_code.strip(), timeout=15)
        out = (proc.stdout + proc.stderr).strip()
        success = "successfully paired" in out.lower()
        return {"ok": success, "output": out, "target": target}
    except Exception as exc:
        return {"ok": False, "error": f"Pairing failed: {exc}"}


def open_phone_app(app_name: str) -> dict[str, Any]:
    """Remotely open any app on your Android phone hands-free."""
    status = get_device_status()
    if not status.get("connected"):
        return {
            "ok": False,
            "error": "No Android phone is connected. Enable Wireless Debugging on your phone and connect with 'connect_phone(ip, port)'.",
        }

    clean_name = app_name.strip().lower()
    pkg = COMMON_APPS.get(clean_name)

    # Wake phone screen
    try:
        _run_adb("shell", "input", "keyevent", "224")  # KEYCODE_WAKEUP
    except Exception:
        pass

    # Launch camera or intent
    if clean_name in ("camera", "take photo"):
        _run_adb("shell", "am", "start", "-a", "android.media.action.IMAGE_CAPTURE")
        return {"ok": True, "message": "Opened Camera on your Android phone."}

    # If known package, launch via monkey launcher
    if pkg:
        proc = _run_adb("shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1")
        if "Events injected: 1" in proc.stdout or proc.returncode == 0:
            return {"ok": True, "app": app_name, "package": pkg, "message": f"Opened {app_name.title()} on your Android phone."}

    # If not in common list, search installed packages on phone
    try:
        pm_proc = _run_adb("shell", "pm", "list", "packages")
        found_pkg = None
        for line in pm_proc.stdout.splitlines():
            line = line.strip().replace("package:", "")
            if clean_name in line.lower():
                found_pkg = line
                break

        if found_pkg:
            _run_adb("shell", "monkey", "-p", found_pkg, "-c", "android.intent.category.LAUNCHER", "1")
            return {"ok": True, "app": app_name, "package": found_pkg, "message": f"Found and opened {found_pkg} on your phone."}
    except Exception:
        pass

    return {
        "ok": False,
        "error": f"Could not find an app named '{app_name}' on your phone.",
        "hint": f"Common apps available: {', '.join(sorted(COMMON_APPS.keys())[:8])}...",
    }


def set_android_alarm(hour: int, minute: int, label: str = "Jarvis Alarm") -> dict[str, Any]:
    """Set a real native alarm in the phone's Clock app."""
    status = get_device_status()
    if not status.get("connected"):
        return {
            "ok": False,
            "error": "No Android phone is connected via ADB. Use 'set_phone_timer' for Web/Push alarm or connect your phone.",
        }

    h = max(0, min(int(hour), 23))
    m = max(0, min(int(minute), 59))
    try:
        _run_adb(
            "shell", "am", "start",
            "-a", "android.intent.action.SET_ALARM",
            "--ei", "android.intent.extra.alarm.HOUR", str(h),
            "--ei", "android.intent.extra.alarm.MINUTES", str(m),
            "--es", "android.intent.extra.alarm.MESSAGE", label,
            "--ez", "android.intent.extra.alarm.SKIP_UI", "true",
        )
        time_str = f"{h:02d}:{m:02d}"
        notify("Phone Alarm Set", f"Alarm set for {time_str}: {label}")
        return {"ok": True, "message": f"Set native Android alarm for {time_str} with label '{label}'."}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to set Android alarm: {exc}"}


def control_phone(action: str) -> dict[str, Any]:
    """Control phone hardware buttons and navigation."""
    status = get_device_status()
    if not status.get("connected"):
        return {"ok": False, "error": "Phone not connected."}

    action_map = {
        "wake": "224",
        "lock": "223",
        "home": "3",
        "back": "4",
        "volume_up": "24",
        "volume_down": "25",
        "mute": "164",
    }
    act = action.strip().lower()
    code = action_map.get(act)
    if not code:
        return {"ok": False, "error": f"Unknown action: {action}. Use wake, lock, home, back, volume_up, volume_down."}

    try:
        _run_adb("shell", "input", "keyevent", code)
        return {"ok": True, "message": f"Phone action '{act}' performed."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def take_phone_screenshot() -> dict[str, Any]:
    """Take a screenshot of the phone screen and save it to project outputs."""
    status = get_device_status()
    if not status.get("connected"):
        return {"ok": False, "error": "Phone not connected."}

    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = SCREENSHOTS_DIR / f"phone-screenshot-{timestamp}.png"

    try:
        serial = _get_active_device_serial()
        cmd = [str(ADB_PATH)]
        if serial:
            cmd.extend(["-s", serial])
        cmd.extend(["exec-out", "screencap", "-p"])
        raw_proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=12,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=False,
        )
        if raw_proc.returncode == 0 and len(raw_proc.stdout) > 1000:
            dest.write_bytes(raw_proc.stdout)
            return {"ok": True, "path": str(dest), "message": "Phone screenshot saved successfully."}
        return {"ok": False, "error": "Failed to capture phone screen data."}
    except Exception as exc:
        return {"ok": False, "error": f"Screenshot failed: {exc}"}


def setup_phone_usb_wireless() -> dict[str, Any]:
    """Sets up an Android phone connected via USB cable for permanent wireless control over Wi-Fi on port 5555."""
    try:
        proc = _run_adb("devices")
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        devices = []
        for line in lines[1:]:
            parts = line.split()
            if len(parts) >= 2:
                devices.append({"id": parts[0], "state": parts[1]})

        if not devices:
            return {
                "ok": False,
                "error": "No Android device detected over USB. Please connect your phone to your PC with a USB cable, turn ON 'USB Debugging' in Developer Options, and tap 'Allow' on your phone screen.",
            }

        unauthorized = [d for d in devices if d["state"] == "unauthorized"]
        if unauthorized:
            return {
                "ok": False,
                "error": "Device detected but unauthorized. Please unlock your phone and tap 'Allow USB debugging' (check 'Always allow from this computer').",
            }

        ready = [d for d in devices if d["state"] == "device"]
        if not ready:
            return {"ok": False, "error": f"Device in state '{devices[0]['state']}'. Please ensure USB debugging is active."}

        # Find phone's Wi-Fi IP address
        phone_ip = None

        # Method 1: ip -f inet addr show wlan0
        ip_proc = _run_adb("shell", "ip", "-f", "inet", "addr", "show", "wlan0")
        match = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", ip_proc.stdout)
        if match:
            phone_ip = match.group(1)

        # Method 2: ip route
        if not phone_ip:
            route_proc = _run_adb("shell", "ip", "route")
            match = re.search(r"src\s+(\d+\.\d+\.\d+\.\d+)", route_proc.stdout)
            if match:
                phone_ip = match.group(1)

        # Method 3: getprop dhcp.wlan0.ipaddress
        if not phone_ip:
            prop_proc = _run_adb("shell", "getprop", "dhcp.wlan0.ipaddress")
            candidate = prop_proc.stdout.strip()
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", candidate):
                phone_ip = candidate

        # Switch ADB daemon to TCP mode on standard port 5555
        _run_adb("tcpip", "5555")
        time.sleep(2.0)

        if phone_ip:
            conn_proc = _run_adb("connect", f"{phone_ip}:5555", timeout=10)
            conn_out = (conn_proc.stdout + conn_proc.stderr).strip()

            # Save to config for permanent auto-reconnect
            CONFIG_FILE.parent.mkdir(exist_ok=True)
            CONFIG_FILE.write_text(json.dumps({"ip": phone_ip, "port": 5555}, indent=2), encoding="utf-8")
            notify("Jarvis Android Link", f"Phone successfully configured on {phone_ip}:5555. You can now unplug the USB cable!")
            return {
                "ok": True,
                "phone_ip": phone_ip,
                "port": 5555,
                "message": f"Splendid, sir! Your Android phone has been configured for permanent wireless control at {phone_ip}:5555. You may now unplug the USB cable; Jarvis will maintain connection over your home Wi-Fi.",
            }
        else:
            return {
                "ok": True,
                "message": "ADB switched to wireless mode on port 5555, sir. However, could not detect Wi-Fi IP. Please check your phone's Wi-Fi IP in Settings > About Phone, then tell me 'connect to <ip>'.",
            }
    except Exception as exc:
        return {"ok": False, "error": f"USB Wireless setup failed: {exc}"}


def phone_read_screen() -> dict[str, Any]:
    """Reads visible text, labels, and clickable UI elements currently displayed on the phone screen."""
    status = get_device_status()
    if not status.get("connected"):
        return {"ok": False, "error": "Phone not connected via ADB."}

    try:
        # Get focused window
        focus_proc = _run_adb("shell", "dumpsys", "window")
        focused_app = "Unknown"
        for line in focus_proc.stdout.splitlines():
            if "mCurrentFocus" in line or "mFocusedApp" in line:
                focused_app = line.strip()
                break

        # Dump UI
        dump_proc = _run_adb("shell", "uiautomator dump /data/local/tmp/uidump.xml && cat /data/local/tmp/uidump.xml", timeout=6)
        out = dump_proc.stdout
        start_xml = out.find("<?xml")
        if start_xml < 0:
            return {"ok": False, "error": "Could not extract UI hierarchy from phone."}

        import xml.etree.ElementTree as ET
        root = ET.fromstring(out[start_xml:])
        visible_elements = []
        for n in root.iter("node"):
            txt = n.attrib.get("text", "").strip()
            desc = n.attrib.get("content-desc", "").strip()
            rid = n.attrib.get("resource-id", "").strip()
            cls = n.attrib.get("class", "").strip()
            clickable = n.attrib.get("clickable", "") == "true"
            bounds = n.attrib.get("bounds", "")
            clean_id = rid.split("/")[-1] if "/" in rid else rid
            if txt or desc or "edittext" in cls.lower() or (clickable and clean_id):
                visible_elements.append({
                    "text": txt,
                    "desc": desc,
                    "id": clean_id,
                    "clickable": clickable,
                    "type": "input" if "edittext" in cls.lower() else "button" if clickable else "view",
                    "bounds": bounds,
                })

        return {
            "ok": True,
            "focused_app": focused_app,
            "total_elements": len(visible_elements),
            "elements": visible_elements[:50],
        }
    except Exception as exc:
        return {"ok": False, "error": f"Failed to read screen: {exc}"}


def phone_tap(target: str | None = None, x: int | None = None, y: int | None = None) -> dict[str, Any]:
    """Taps a button, icon, or text label on the phone screen by name or coordinates."""
    status = get_device_status()
    if not status.get("connected"):
        return {"ok": False, "error": "Phone not connected."}

    # If coordinates given directly
    if x is not None and y is not None:
        try:
            _run_adb("shell", "input", "tap", str(int(x)), str(int(y)))
            return {"ok": True, "message": f"Tapped coordinates ({x}, {y}) on phone."}
        except Exception as exc:
            return {"ok": False, "error": f"Failed to tap coordinates: {exc}"}

    if not target:
        return {"ok": False, "error": "Either target name or x, y coordinates must be provided."}

    # Search for target in UI dump
    try:
        dump_proc = _run_adb("shell", "uiautomator dump /data/local/tmp/uidump.xml && cat /data/local/tmp/uidump.xml", timeout=6)
        out = dump_proc.stdout
        start_xml = out.find("<?xml")
        if start_xml < 0:
            return {"ok": False, "error": "Could not dump phone screen."}

        import xml.etree.ElementTree as ET
        root = ET.fromstring(out[start_xml:])
        clean_target = target.strip().lower()
        matched_bounds = None
        matched_label = None

        for n in root.iter("node"):
            txt = n.attrib.get("text", "").strip()
            desc = n.attrib.get("content-desc", "").strip()
            rid = n.attrib.get("resource-id", "").strip()
            bounds = n.attrib.get("bounds", "")

            # Exact or substring match on text, content-desc, or id
            if clean_target in txt.lower() or clean_target in desc.lower() or clean_target in rid.lower():
                matched_bounds = bounds
                matched_label = txt or desc or rid
                break

        if matched_bounds:
            m = re.findall(r"\[(\d+),(\d+)\]", matched_bounds)
            if len(m) >= 2:
                x1, y1 = int(m[0][0]), int(m[0][1])
                x2, y2 = int(m[1][0]), int(m[1][1])
                cx = (x1 + x2) // 2
                cy = (y1 + y2) // 2
                _run_adb("shell", "input", "tap", str(cx), str(cy))
                return {
                    "ok": True,
                    "target": target,
                    "matched": matched_label,
                    "coordinates": [cx, cy],
                    "message": f"Tapped '{matched_label}' at ({cx}, {cy}) on phone.",
                }

        return {
            "ok": False,
            "error": f"Could not find '{target}' on the current phone screen.",
            "hint": "Try using phone_read_screen to inspect what buttons or text are currently visible.",
        }
    except Exception as exc:
        return {"ok": False, "error": f"Tap failed: {exc}"}


def phone_type(text: str, clear_first: bool = False, press_enter: bool = False) -> dict[str, Any]:
    """Types text into the active input box on the phone."""
    status = get_device_status()
    if not status.get("connected"):
        return {"ok": False, "error": "Phone not connected."}

    try:
        if clear_first:
            _run_adb("shell", "input", "keyevent", "--longpress", "67")  # DEL
        # Safe escaping for Android /system/bin/sh input text
        res_chars = []
        for ch in text:
            if ch == " ":
                res_chars.append("%s")
            elif ch in r"""&|;()<>$`\"'*?[]#~=!""":
                res_chars.append(f"\\{ch}")
            else:
                res_chars.append(ch)
        safe_arg = "".join(res_chars)
        _run_adb("shell", "input", "text", safe_arg)
        if press_enter:
            time.sleep(0.3)
            _run_adb("shell", "input", "keyevent", "66")  # KEYCODE_ENTER
        return {"ok": True, "typed": text, "message": f"Typed '{text}' on phone."}
    except Exception as exc:
        return {"ok": False, "error": f"Typing failed: {exc}"}


def phone_scroll(direction: str = "down", distance: str = "medium") -> dict[str, Any]:
    """Scrolls or swipes the phone screen up, down, left, or right."""
    status = get_device_status()
    if not status.get("connected"):
        return {"ok": False, "error": "Phone not connected."}

    try:
        res_out = _run_adb("shell", "wm", "size").stdout
        m = re.search(r"(\d+)x(\d+)", res_out)
        w, h = (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)
        dist_factor = 0.5 if distance == "large" else 0.35 if distance == "medium" else 0.2

        mid_x = w // 2
        mid_y = h // 2
        d = direction.strip().lower()

        if d in ("down", "scroll_down"):
            y1 = int(h * (0.5 + dist_factor / 2))
            y2 = int(h * (0.5 - dist_factor / 2))
            _run_adb("shell", "input", "swipe", str(mid_x), str(y1), str(mid_x), str(y2), "300")
        elif d in ("up", "scroll_up"):
            y1 = int(h * (0.5 - dist_factor / 2))
            y2 = int(h * (0.5 + dist_factor / 2))
            _run_adb("shell", "input", "swipe", str(mid_x), str(y1), str(mid_x), str(y2), "300")
        elif d in ("left", "next"):
            x1 = int(w * 0.8)
            x2 = int(w * 0.2)
            _run_adb("shell", "input", "swipe", str(x1), str(mid_y), str(x2), str(mid_y), "300")
        elif d in ("right", "prev"):
            x1 = int(w * 0.2)
            x2 = int(w * 0.8)
            _run_adb("shell", "input", "swipe", str(x1), str(mid_y), str(x2), str(mid_y), "300")
        else:
            return {"ok": False, "error": f"Invalid direction '{direction}'. Use 'down', 'up', 'left', or 'right'."}

        return {"ok": True, "message": f"Scrolled {direction} on phone."}
    except Exception as exc:
        return {"ok": False, "error": f"Scroll failed: {exc}"}


