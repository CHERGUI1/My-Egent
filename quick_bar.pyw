"""JARVIS Instant Quick Bar (Alt+Space) — Zero-CPU-Idle Native Desktop Overlay.

Features:
- Native Win32 RegisterHotKey (no keyboard hooks, 0% CPU when hidden, anti-cheat safe).
- Captures active window + clipboard (text or screenshot image) BEFORE stealing focus.
- Appears centered in the upper-third of the active monitor (multi-monitor aware).
- One-click / one-word actions: اشرح, احفظ للمراجعة (SM-2), لخص, ترجم, صلح, or any JARVIS command.
- Routes through JARVIS's unified local dashboard API (POST /api/quick).
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import io
import json
import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import scrolledtext
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import PHONE_TOKEN
from modules.core.background_log import log_background_event
from modules.desktop.quick_actions import (
    capture_foreground_window,
    hotkey_candidates,
)

# Theme matching JARVIS Desktop Panel (desktop_pc_next.html)
BG_FRAME = "#0b0d17"
BG_CARD = "#141726"
BG_INPUT = "#0f1220"
BG_CHIP = "#1c2036"
BG_CHIP_ACTIVE = "#3a2d6b"
BG_RESULT = "#0e111d"
BORDER_COLOR = "#2e3456"
ACCENT = "#8b6eff"
ACCENT_HOVER = "#9f87ff"
SUCCESS = "#10b981"
WARNING = "#f59e0b"
DANGER = "#ef4444"
TEXT_MAIN = "#f3f4f6"
TEXT_MUTED = "#9ca3af"

DASHBOARD_URL = os.getenv("JARVIS_QUICK_API_URL", "http://127.0.0.1:8765/api/quick").strip()
WM_HOTKEY = 0x0312
HOTKEY_ID = 0x4A51  # 'JQ'
_MUTEX_HANDLE = None


def _claim_single_instance() -> bool:
    global _MUTEX_HANDLE
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\JarvisQuickBarOverlay")
        if not handle:
            return True
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _MUTEX_HANDLE = handle
        return True
    except Exception:
        return True


def _active_monitor_work_area() -> tuple[int, int, int, int]:
    """Return (left, top, width, height) of the monitor containing the cursor (multi-monitor safe)."""
    try:
        user32 = ctypes.windll.user32

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", RECT),
                ("rcWork", RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        pt = POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            hmon = user32.MonitorFromPoint(pt, 2)  # MONITOR_DEFAULTTONEAREST
            if hmon:
                info = MONITORINFO()
                info.cbSize = ctypes.sizeof(MONITORINFO)
                if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                    r = info.rcWork
                    return int(r.left), int(r.top), max(640, int(r.right - r.left)), max(480, int(r.bottom - r.top))
    except Exception:
        pass
    return 0, 0, 1280, 720


def _capture_clipboard_payload() -> dict[str, Any]:
    """Read clipboard text or image safely without blocking or mutating clipboard state."""
    result: dict[str, Any] = {
        "clipboard_text": "",
        "clipboard_image_b64": "",
        "clipboard_image_mime": "",
        "clipboard_image_dims": "",
    }
    # 1. Check for an image (e.g. Win+Shift+S screenshot or copied image file)
    try:
        from PIL import Image, ImageGrab

        grabbed = ImageGrab.grabclipboard()
        img: Image.Image | None = None
        if isinstance(grabbed, Image.Image):
            img = grabbed
        elif isinstance(grabbed, list) and len(grabbed) == 1:
            p = Path(str(grabbed[0]))
            if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
                img = Image.open(p)
        if img is not None:
            orig_w, orig_h = img.size
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            max_side = 1600
            if max(img.size) > max_side:
                img.thumbnail((max_side, max_side))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=85, optimize=True)
            raw_bytes = buf.getvalue()
            if len(raw_bytes) <= 3_200_000:
                result["clipboard_image_b64"] = base64.b64encode(raw_bytes).decode("ascii")
                result["clipboard_image_mime"] = "image/jpeg"
                result["clipboard_image_dims"] = f"{orig_w}×{orig_h}"
                return result
    except Exception:
        pass

    # 2. Check for Unicode text via Win32 clipboard
    try:
        import win32clipboard
        import win32con

        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                txt = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                if isinstance(txt, str):
                    result["clipboard_text"] = txt.strip()[:6_000]
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        pass
    return result


class JarvisQuickBar:
    """Floating Spotlight-style command bar powered by JARVIS's unified brain."""

    BAR_WIDTH = 660
    COMPACT_HEIGHT = 138
    EXPANDED_HEIGHT = 470

    def __init__(self, *, show_on_start: bool = False) -> None:
        self.root = tk.Tk()
        self.root.title("J.A.R.V.I.S. Quick Bar")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=BORDER_COLOR)

        self._events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._visible = False
        self._busy = False
        self._clipboard_user_override: bool | None = None
        self._bound_hotkey = "Alt+Space"
        self._last_reply = ""
        self._context: dict[str, Any] = {
            "window_title": "",
            "window_app": "",
            "clipboard_text": "",
            "clipboard_image_b64": "",
            "clipboard_image_mime": "",
            "clipboard_image_dims": "",
        }
        self._drag_offset = (0, 0)

        self._build_ui()
        self.root.withdraw()

        self._start_hotkey_thread()
        self.root.after(40, self._poll_queue)
        if show_on_start:
            self.root.after(120, self._summon)

    def _build_ui(self) -> None:
        outer = tk.Frame(self.root, bg=BG_FRAME, padx=14, pady=12)
        outer.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        # --- Top header bar (draggable) ---
        header = tk.Frame(outer, bg=BG_FRAME)
        header.pack(fill=tk.X, pady=(0, 8))
        header.bind("<ButtonPress-1>", self._start_drag)
        header.bind("<B1-Motion>", self._on_drag)

        brand = tk.Label(
            header,
            text="⚡ J.A.R.V.I.S.",
            font=("Segoe UI", 10, "bold"),
            fg=ACCENT,
            bg=BG_FRAME,
        )
        brand.pack(side=tk.LEFT)
        brand.bind("<ButtonPress-1>", self._start_drag)
        brand.bind("<B1-Motion>", self._on_drag)

        self.hotkey_badge = tk.Label(
            header,
            text="Alt+Space",
            font=("Consolas", 8),
            fg=TEXT_MUTED,
            bg=BG_CHIP,
            padx=6,
            pady=1,
        )
        self.hotkey_badge.pack(side=tk.LEFT, padx=(8, 0))

        self.window_badge = tk.Label(
            header,
            text="",
            font=("Segoe UI", 8),
            fg=TEXT_MUTED,
            bg=BG_FRAME,
        )
        self.window_badge.pack(side=tk.LEFT, padx=(10, 0))

        close_btn = tk.Button(
            header,
            text="✕",
            font=("Segoe UI", 9, "bold"),
            fg=TEXT_MUTED,
            bg=BG_FRAME,
            activebackground=BG_CHIP,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            command=self._hide,
        )
        close_btn.pack(side=tk.RIGHT)

        # --- Main command input row ---
        input_wrap = tk.Frame(outer, bg=BORDER_COLOR, padx=1, pady=1)
        input_wrap.pack(fill=tk.X)

        input_inner = tk.Frame(input_wrap, bg=BG_INPUT, padx=10, pady=7)
        input_inner.pack(fill=tk.X)

        self.input_var = tk.StringVar()
        self.entry = tk.Entry(
            input_inner,
            textvariable=self.input_var,
            font=("Segoe UI", 12),
            fg=TEXT_MAIN,
            bg=BG_INPUT,
            insertbackground=ACCENT,
            relief=tk.FLAT,
            bd=0,
        )
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.entry.bind("<Return>", lambda _e: self._submit())
        self.entry.bind("<Escape>", lambda _e: self._hide())
        self.entry.bind("<Control-b>", lambda _e: self._toggle_clipboard())
        self.entry.bind("<Control-B>", lambda _e: self._toggle_clipboard())

        self.send_btn = tk.Button(
            input_inner,
            text="إرسال ↵",
            font=("Segoe UI", 9, "bold"),
            fg=TEXT_MAIN,
            bg=ACCENT,
            activebackground=ACCENT_HOVER,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            padx=12,
            pady=4,
            cursor="hand2",
            command=self._submit,
        )
        self.send_btn.pack(side=tk.RIGHT, padx=(8, 0))

        # --- Quick Action Chips + Clipboard Toggle ---
        chips = tk.Frame(outer, bg=BG_FRAME)
        chips.pack(fill=tk.X, pady=(8, 0))

        for label, cmd in (
            ("💡 اشرح", "اشرح"),
            ("🧠 احفظ للمراجعة", "احفظ للمراجعة"),
            ("📝 لخص", "لخص"),
            ("🌐 ترجم", "ترجم"),
            ("🛠️ صلح", "صلح"),
        ):
            btn = tk.Button(
                chips,
                text=label,
                font=("Segoe UI", 9),
                fg=TEXT_MAIN,
                bg=BG_CHIP,
                activebackground=BG_CHIP_ACTIVE,
                activeforeground=TEXT_MAIN,
                relief=tk.FLAT,
                bd=0,
                padx=9,
                pady=3,
                cursor="hand2",
                command=lambda c=cmd: self._trigger_chip(c),
            )
            btn.pack(side=tk.LEFT, padx=(0, 6))

        self.clip_pill = tk.Button(
            chips,
            text="📎 الحافظة: فارغة",
            font=("Segoe UI", 8, "bold"),
            fg=TEXT_MUTED,
            bg=BG_CHIP,
            activebackground=BG_CHIP_ACTIVE,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            padx=8,
            pady=3,
            cursor="hand2",
            command=self._toggle_clipboard,
        )
        self.clip_pill.pack(side=tk.RIGHT)

        # --- Expandable Result Panel (hidden when compact) ---
        self.result_frame = tk.Frame(outer, bg=BG_FRAME)

        self.status_lbl = tk.Label(
            self.result_frame,
            text="",
            font=("Segoe UI", 9),
            fg=ACCENT,
            bg=BG_FRAME,
            anchor="w",
        )
        self.status_lbl.pack(fill=tk.X, pady=(8, 4))

        self.result_box = scrolledtext.ScrolledText(
            self.result_frame,
            wrap=tk.WORD,
            font=("Segoe UI", 10),
            fg=TEXT_MAIN,
            bg=BG_RESULT,
            insertbackground=ACCENT,
            relief=tk.FLAT,
            bd=0,
            padx=10,
            pady=8,
            height=13,
        )
        self.result_box.pack(fill=tk.BOTH, expand=True)
        self.result_box.configure(state=tk.DISABLED)

        footer = tk.Frame(self.result_frame, bg=BG_FRAME)
        footer.pack(fill=tk.X, pady=(8, 0))

        self.copy_btn = tk.Button(
            footer,
            text="📋 نسخ الرد",
            font=("Segoe UI", 9),
            fg=TEXT_MAIN,
            bg=BG_CHIP,
            activebackground=BG_CHIP_ACTIVE,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._copy_reply,
        )
        self.copy_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.save_reply_btn = tk.Button(
            footer,
            text="🧠 احفظ الرد للمراجعة",
            font=("Segoe UI", 9),
            fg=TEXT_MAIN,
            bg=BG_CHIP,
            activebackground=BG_CHIP_ACTIVE,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._save_reply_to_learning,
        )
        self.save_reply_btn.pack(side=tk.LEFT, padx=(0, 6))

        clear_btn = tk.Button(
            footer,
            text="🧹 مسح",
            font=("Segoe UI", 9),
            fg=TEXT_MUTED,
            bg=BG_CHIP,
            activebackground=BG_CHIP_ACTIVE,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._collapse_result,
        )
        clear_btn.pack(side=tk.RIGHT)

        self.root.bind("<Escape>", lambda _e: self._hide())

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_offset = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _on_drag(self, event: tk.Event) -> None:
        x = event.x_root - self._drag_offset[0]
        y = event.y_root - self._drag_offset[1]
        self.root.geometry(f"+{x}+{y}")

    def _start_hotkey_thread(self) -> None:
        def _loop() -> None:
            user32 = ctypes.windll.user32
            bound_label = ""
            for mods, vk, label in hotkey_candidates():
                if user32.RegisterHotKey(None, HOTKEY_ID, mods, vk):
                    bound_label = label
                    break
            if not bound_label:
                log_background_event(
                    "quick_bar",
                    "hotkey_bind_failed",
                    ok=False,
                    detail="Could not register any global hotkey (Alt+Space / Ctrl+Shift+Space / Alt+Q).",
                )
                return
            self._events.put(("hotkey_bound", bound_label))
            log_background_event(
                "quick_bar",
                "hotkey_bound",
                ok=True,
                detail=f"Global Quick Bar hotkey registered: {bound_label}",
            )
            try:
                msg = wintypes.MSG()
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                        # Capture active foreground window & clipboard BEFORE UI steals focus!
                        ctx = capture_foreground_window()
                        ctx.update(_capture_clipboard_payload())
                        self._events.put(("toggle", ctx))
            finally:
                user32.UnregisterHotKey(None, HOTKEY_ID)

        threading.Thread(target=_loop, daemon=True, name="JarvisQuickHotkey").start()

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self._events.get_nowait()
                if kind == "hotkey_bound":
                    self._bound_hotkey = str(payload)
                    self.hotkey_badge.configure(text=self._bound_hotkey)
                elif kind == "toggle":
                    if self._visible:
                        self._hide()
                    else:
                        self._summon(payload)
                elif kind == "result":
                    self._on_api_result(payload)
        except queue.Empty:
            pass
        # Lightweight 50ms check only while visible, slower 180ms when hidden (negligible CPU)
        self.root.after(50 if self._visible else 180, self._poll_queue)

    def _position_on_active_monitor(self, height: int) -> None:
        left, top, width, work_h = _active_monitor_work_area()
        x = left + max(0, (width - self.BAR_WIDTH) // 2)
        y = top + max(24, int(work_h * 0.16))
        self.root.geometry(f"{self.BAR_WIDTH}x{height}+{x}+{y}")

    def _update_clip_pill(self) -> None:
        has_img = bool(self._context.get("clipboard_image_b64"))
        clip_txt = str(self._context.get("clipboard_text") or "")
        if not has_img and not clip_txt:
            self.clip_pill.configure(text="📎 الحافظة: فارغة", fg=TEXT_MUTED, bg=BG_CHIP)
            return
        state = self._clipboard_user_override
        if has_img:
            dims = self._context.get("clipboard_image_dims") or "صورة"
            if state is False:
                txt = "🖼️ صورة (متجاهَلة)"
            elif state is True:
                txt = f"🖼️ صورة ({dims} · مرفقة)"
            else:
                txt = f"🖼️ صورة ({dims} · تلقائي)"
        else:
            if state is False:
                txt = "📎 الحافظة (متجاهَلة)"
            elif state is True:
                txt = f"📎 الحافظة ({len(clip_txt)} حرف · مرفقة)"
            else:
                txt = f"📎 الحافظة ({len(clip_txt)} حرف · تلقائي)"
        active = state is not False
        self.clip_pill.configure(
            text=txt,
            fg=TEXT_MAIN if active else TEXT_MUTED,
            bg=BG_CHIP_ACTIVE if state is True else BG_CHIP,
        )

    def _toggle_clipboard(self) -> None:
        # Cycle: auto (None) -> force OFF (False) -> force ON (True) -> auto (None)
        if self._clipboard_user_override is None:
            self._clipboard_user_override = False
        elif self._clipboard_user_override is False:
            self._clipboard_user_override = True
        else:
            self._clipboard_user_override = None
        self._update_clip_pill()

    def _summon(self, ctx: dict[str, Any] | None = None) -> None:
        if ctx is None:
            ctx = capture_foreground_window()
            ctx.update(_capture_clipboard_payload())
        self._context = ctx
        self._clipboard_user_override = None
        self._update_clip_pill()

        win_app = str(ctx.get("window_app") or "").strip()
        win_title = str(ctx.get("window_title") or "").strip()
        badge = ""
        if win_app and win_title:
            badge = f"{win_app} — {win_title[:42]}"
        elif win_title:
            badge = win_title[:48]
        elif win_app:
            badge = win_app
        self.window_badge.configure(text=badge)

        self.input_var.set("")
        self._collapse_result()
        self._position_on_active_monitor(self.COMPACT_HEIGHT)
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.focus_force()
        self.entry.focus_set()
        self._visible = True

    def _hide(self) -> None:
        self._visible = False
        self.root.withdraw()

    def _collapse_result(self) -> None:
        self._last_reply = ""
        self.result_frame.pack_forget()
        if self._visible:
            x, y = self.root.winfo_x(), self.root.winfo_y()
            self.root.geometry(f"{self.BAR_WIDTH}x{self.COMPACT_HEIGHT}+{x}+{y}")

    def _expand_result(self, status_text: str, body_text: str = "", *, status_color: str = ACCENT) -> None:
        if not self.result_frame.winfo_ismapped():
            self.result_frame.pack(fill=tk.BOTH, expand=True)
        self.status_lbl.configure(text=status_text, fg=status_color)
        self.result_box.configure(state=tk.NORMAL)
        self.result_box.delete("1.0", tk.END)
        if body_text:
            ar_chars = sum(1 for ch in body_text if "\u0600" <= ch <= "\u06ff")
            self.result_box.tag_configure("rtl", justify="right")
            self.result_box.tag_configure("ltr", justify="left")
            tag = "rtl" if ar_chars > len(body_text) * 0.18 else "ltr"
            self.result_box.insert("1.0", body_text, tag)
        self.result_box.configure(state=tk.DISABLED)
        x, y = self.root.winfo_x(), self.root.winfo_y()
        self.root.geometry(f"{self.BAR_WIDTH}x{self.EXPANDED_HEIGHT}+{x}+{y}")

    def _trigger_chip(self, command: str) -> None:
        if self._busy:
            return
        self.input_var.set(command)
        self._submit()

    def _submit(self, *, override_payload: dict[str, Any] | None = None) -> None:
        if self._busy:
            return
        payload = override_payload or {
            "input": self.input_var.get().strip(),
            "clipboard_text": self._context.get("clipboard_text", ""),
            "clipboard_image_b64": self._context.get("clipboard_image_b64", ""),
            "clipboard_image_mime": self._context.get("clipboard_image_mime", "image/jpeg"),
            "window_title": self._context.get("window_title", ""),
            "window_app": self._context.get("window_app", ""),
            "include_clipboard": self._clipboard_user_override,
        }
        has_clip_for_empty = (payload.get("include_clipboard") is not False) and bool(
            payload.get("clipboard_text") or payload.get("clipboard_image_b64")
        )
        if not payload.get("input") and not has_clip_for_empty:
            self._expand_result("اكتب أمراً أو انسخ نصاً/صورة أولاً.", status_color=WARNING)
            return

        self._busy = True
        self.send_btn.configure(state=tk.DISABLED, text="⏳ ...")
        self._expand_result("⏳ جاري المعالجة عبر عقل جارفيس الموحّد...", "", status_color=ACCENT)

        def _worker() -> None:
            headers = {"Content-Type": "application/json"}
            if PHONE_TOKEN:
                headers["X-Jarvis-Token"] = PHONE_TOKEN
            try:
                with httpx.Client(timeout=95.0) as client:
                    resp = client.post(DASHBOARD_URL, json=payload, headers=headers)
                try:
                    data = resp.json()
                except Exception:
                    data = {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:240]}"}
                self._events.put(("result", data))
            except httpx.ConnectError:
                self._events.put(
                    (
                        "result",
                        {
                            "ok": False,
                            "error": "تعذّر الاتصال بخدمة جارفيس المحلية (127.0.0.1:8765). تأكد من تشغيل start_jarvis.bat.",
                        },
                    )
                )
            except Exception as exc:
                self._events.put(("result", {"ok": False, "error": f"خطأ أثناء الاتصال: {exc}"}))

        threading.Thread(target=_worker, daemon=True, name="JarvisQuickRequest").start()

    def _on_api_result(self, data: dict[str, Any]) -> None:
        self._busy = False
        self.send_btn.configure(state=tk.NORMAL, text="إرسال ↵")
        if data.get("ok"):
            reply = str(data.get("reply") or "").strip()
            self._last_reply = reply
            kind = str(data.get("kind") or "chat")
            status = "✅ تم الحفظ في بوت التعلّم (SM-2)" if kind == "learning_card" else "✅ رد جارفيس"
            self._expand_result(status, reply, status_color=SUCCESS)
            self.copy_btn.configure(text="📋 نسخ الرد")
        else:
            err = str(data.get("error") or "حدث خطأ غير متوقع.").strip()
            self._expand_result("❌ تعذّر التنفيذ", err, status_color=DANGER)

    def _copy_reply(self) -> None:
        if not self._last_reply:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self._last_reply)
            self.root.update()
            self.copy_btn.configure(text="✓ تم النسخ")
        except Exception:
            pass

    def _save_reply_to_learning(self) -> None:
        if not self._last_reply or self._busy:
            return
        self._submit(
            override_payload={
                "input": "احفظ للمراجعة",
                "clipboard_text": self._last_reply,
                "clipboard_image_b64": "",
                "window_title": self._context.get("window_title", ""),
                "window_app": self._context.get("window_app", ""),
                "include_clipboard": True,
            }
        )

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    if not _claim_single_instance():
        return
    show_now = "--show" in sys.argv
    app = JarvisQuickBar(show_on_start=show_now)
    app.run()


if __name__ == "__main__":
    main()
