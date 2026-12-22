"""Native Tkinter Floating HUD Card Manager for J.A.R.V.I.S.

Runs inside the existing `jarvis_pet.pyw` process (zero extra Python processes,
zero extra RAM, auto-pauses and hides during Gaming Mode).
Renders sleek floating desktop cards for:
- Live Approval & Editable Message Drafts (approve/send or reject directly on desktop)
- Interactive Pomodoro / Timer countdowns (local 1s tick, pause/resume/+5m)
- Interactive Checklists (click to check/uncheck items)
- On-demand Note / Summary cards (copy + 1-click Save to SM-2 Learning Bot)
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import threading
import time
import tkinter as tk
from tkinter import scrolledtext
from typing import Any, Callable
from urllib.request import Request, urlopen

BG_CARD = "#0d101c"
BG_INNER = "#15192b"
BG_BTN = "#1e233b"
BG_BTN_HOVER = "#2c3354"
BORDER = "#2f365c"
ACCENT = "#8b6eff"
ACCENT_HOVER = "#a089ff"
GREEN = "#10b981"
RED = "#ef4444"
AMBER = "#f59e0b"
TEXT_MAIN = "#f3f4f6"
TEXT_MUTED = "#9ca3af"

CARD_WIDTH = 370
CARD_GAP = 12


def _primary_work_area() -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) of the primary Windows desktop work area."""
    try:
        rect = wintypes.RECT()
        # SPI_GETWORKAREA = 0x0030
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    except Exception:
        pass
    return 0, 0, 1280, 720


def _is_arabic_dominant(text: str) -> bool:
    if not text:
        return False
    ar = sum(1 for ch in text if "\u0600" <= ch <= "\u06ff")
    return ar > len(text) * 0.16


def _extract_editable_draft_field(approval: dict[str, Any]) -> tuple[str, str]:
    """Return (field_name, current_value) if the pending approval has an editable message body."""
    args = approval.get("arguments")
    if not isinstance(args, dict):
        return "", ""
    for key in ("message", "content", "text", "body"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return key, val
    return "", ""


def _approval_recipient_label(approval: dict[str, Any]) -> str:
    args = approval.get("arguments")
    if not isinstance(args, dict):
        return ""
    for key in ("target", "channel", "channel_name", "recipient", "contact", "to", "chat_id", "path"):
        val = args.get(key)
        if val not in (None, ""):
            return f"{key}: {str(val)[:55]}"
    return ""


class _FloatingCardWindow:
    """One sleek draggable floating desktop card (tk.Toplevel)."""

    def __init__(
        self,
        parent: tk.Tk,
        key: str,
        *,
        on_action: Callable[[dict[str, Any]], None],
        on_decision: Callable[[str, bool, dict[str, Any] | None], None],
        on_local_close: Callable[[str], None],
    ) -> None:
        self.key = key
        self.on_action = on_action
        self.on_decision = on_decision
        self.on_local_close = on_local_close

        self.win = tk.Toplevel(parent)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=BORDER)

        self.outer = tk.Frame(self.win, bg=BG_CARD, padx=12, pady=10)
        self.outer.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        self._drag_origin: tuple[int, int] | None = None
        self.manually_moved = False
        self._signature = ""
        self._card_data: dict[str, Any] = {}
        self._is_approval = False
        self._timer_label: tk.Label | None = None
        self._timer_bar_canvas: tk.Canvas | None = None
        self._timer_notified = False
        self._draft_text_widget: tk.Text | None = None
        self._draft_field_name = ""
        self._status_lbl: tk.Label | None = None

    def destroy(self) -> None:
        try:
            self.win.destroy()
        except Exception:
            pass

    def hide(self) -> None:
        try:
            self.win.withdraw()
        except Exception:
            pass

    def show(self) -> None:
        try:
            self.win.deiconify()
            self.win.attributes("-topmost", True)
        except Exception:
            pass

    def _bind_drag(self, widget: tk.Widget) -> None:
        widget.bind("<ButtonPress-1>", self._start_drag)
        widget.bind("<B1-Motion>", self._on_drag)

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_origin = (event.x_root - self.win.winfo_x(), event.y_root - self.win.winfo_y())

    def _on_drag(self, event: tk.Event) -> None:
        if self._drag_origin is None:
            return
        self.manually_moved = True
        x = event.x_root - self._drag_origin[0]
        y = event.y_root - self._drag_origin[1]
        self.win.geometry(f"+{x}+{y}")

    def _clear_body(self) -> None:
        for child in self.outer.winfo_children():
            child.destroy()
        self._timer_label = None
        self._timer_bar_canvas = None
        self._draft_text_widget = None
        self._draft_field_name = ""
        self._status_lbl = None

    def update_from_card(self, card: dict[str, Any]) -> None:
        self._is_approval = False
        self._card_data = card
        sig = json.dumps(
            {
                "t": card.get("type"),
                "title": card.get("title"),
                "c": card.get("content"),
                "items": card.get("items"),
                "paused": card.get("paused"),
                "ends": card.get("ends_at"),
                "rem": card.get("remaining_seconds"),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        if sig == self._signature:
            return
        self._signature = sig
        self._clear_body()

        ctype = str(card.get("type") or "note")
        cid = str(card.get("id") or "")
        title = str(card.get("title") or "بطاقة جارفيس")
        icon = {"pomodoro": "🍅", "timer": "⏱️", "checklist": "☑️", "summary": "📌"}.get(ctype, "✨")

        # Header
        hdr = tk.Frame(self.outer, bg=BG_CARD)
        hdr.pack(fill=tk.X, pady=(0, 8))
        self._bind_drag(hdr)

        lbl = tk.Label(
            hdr,
            text=f"{icon}  {title}",
            font=("Segoe UI", 10, "bold"),
            fg=TEXT_MAIN,
            bg=BG_CARD,
            anchor="w",
        )
        lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._bind_drag(lbl)

        close_btn = tk.Button(
            hdr,
            text="✕",
            font=("Segoe UI", 9, "bold"),
            fg=TEXT_MUTED,
            bg=BG_CARD,
            activebackground=BG_BTN,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            command=lambda: self._dismiss_card(cid),
        )
        close_btn.pack(side=tk.RIGHT)

        if ctype in {"pomodoro", "timer"}:
            self._build_timer_body(card, cid)
        elif ctype == "checklist":
            self._build_checklist_body(card, cid)
        else:
            self._build_note_body(card, cid)

        self.win.update_idletasks()

    def _build_timer_body(self, card: dict[str, Any], cid: str) -> None:
        note = str(card.get("content") or "").strip()
        if note:
            tk.Label(
                self.outer,
                text=note[:120],
                font=("Segoe UI", 9),
                fg=TEXT_MUTED,
                bg=BG_CARD,
                wraplength=CARD_WIDTH - 36,
                justify=tk.RIGHT if _is_arabic_dominant(note) else tk.LEFT,
            ).pack(fill=tk.X, pady=(0, 6))

        self._timer_label = tk.Label(
            self.outer,
            text="00:00",
            font=("Consolas", 26, "bold"),
            fg=ACCENT,
            bg=BG_INNER,
            pady=10,
        )
        self._timer_label.pack(fill=tk.X, pady=(0, 6))

        self._timer_bar_canvas = tk.Canvas(
            self.outer,
            height=6,
            bg=BG_INNER,
            highlightthickness=0,
        )
        self._timer_bar_canvas.pack(fill=tk.X, pady=(0, 10))

        paused = bool(card.get("paused", False))
        btns = tk.Frame(self.outer, bg=BG_CARD)
        btns.pack(fill=tk.X)

        tk.Button(
            btns,
            text="▶️ استئناف" if paused else "⏸️ إيقاف مؤقت",
            font=("Segoe UI", 9, "bold"),
            fg=TEXT_MAIN,
            bg=ACCENT if paused else BG_BTN,
            activebackground=ACCENT_HOVER,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            padx=10,
            pady=4,
            cursor="hand2",
            command=lambda: self.on_action({"action": "timer", "card_id": cid, "timer_action": "toggle_pause"}),
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            btns,
            text="+5 د",
            font=("Segoe UI", 9),
            fg=TEXT_MAIN,
            bg=BG_BTN,
            activebackground=BG_BTN_HOVER,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            padx=8,
            pady=4,
            cursor="hand2",
            command=lambda: self.on_action({"action": "timer", "card_id": cid, "timer_action": "extend", "add_seconds": 300}),
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            btns,
            text="إنهاء",
            font=("Segoe UI", 9),
            fg=RED,
            bg=BG_BTN,
            activebackground=BG_BTN_HOVER,
            activeforeground=RED,
            relief=tk.FLAT,
            bd=0,
            padx=10,
            pady=4,
            cursor="hand2",
            command=lambda: self._dismiss_card(cid),
        ).pack(side=tk.RIGHT)

        self.tick_timer(time.time())

    def tick_timer(self, now: float) -> None:
        if self._is_approval or self._timer_label is None:
            return
        card = self._card_data
        dur = max(1, int(card.get("duration_seconds") or 1500))
        paused = bool(card.get("paused", False))
        if paused:
            rem = max(0, int(round(float(card.get("remaining_seconds") or 0))))
        else:
            rem = max(0, int(round(float(card.get("ends_at") or now) - now)))

        mins, secs = divmod(rem, 60)
        hours, mins = divmod(mins, 60)
        txt = f"{hours:02d}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"
        if rem <= 0 and not paused:
            self._timer_label.configure(text="✅ انتهى الوقت!", fg=GREEN)
            if not self._timer_notified:
                self._timer_notified = True
                try:
                    import winsound
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                except Exception:
                    pass
        elif paused:
            self._timer_label.configure(text=f"⏸ {txt}", fg=AMBER)
        else:
            self._timer_label.configure(text=txt, fg=ACCENT)

        if self._timer_bar_canvas is not None:
            w = max(CARD_WIDTH - 28, self._timer_bar_canvas.winfo_width())
            frac = max(0.0, min(1.0, (dur - rem) / float(dur)))
            self._timer_bar_canvas.delete("all")
            self._timer_bar_canvas.create_rectangle(0, 0, int(w * frac), 6, fill=GREEN if rem <= 0 else ACCENT, outline="")

    def _build_checklist_body(self, card: dict[str, Any], cid: str) -> None:
        items = card.get("items") or []
        done_count = sum(1 for it in items if it.get("done"))
        tk.Label(
            self.outer,
            text=f"الإنجاز: {done_count} / {len(items)}",
            font=("Segoe UI", 8),
            fg=GREEN if (items and done_count == len(items)) else TEXT_MUTED,
            bg=BG_CARD,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 6))

        box = tk.Frame(self.outer, bg=BG_INNER, padx=8, pady=6)
        box.pack(fill=tk.X, pady=(0, 8))

        for idx, it in enumerate(items[:12]):
            is_done = bool(it.get("done"))
            text = str(it.get("text") or "")
            mark = "☑" if is_done else "☐"
            btn = tk.Button(
                box,
                text=f" {mark}  {text}",
                font=("Segoe UI", 9),
                fg=TEXT_MUTED if is_done else TEXT_MAIN,
                bg=BG_INNER,
                activebackground=BG_BTN,
                activeforeground=TEXT_MAIN,
                anchor="e" if _is_arabic_dominant(text) else "w",
                justify=tk.RIGHT if _is_arabic_dominant(text) else tk.LEFT,
                wraplength=CARD_WIDTH - 56,
                relief=tk.FLAT,
                bd=0,
                pady=3,
                cursor="hand2",
                command=lambda i=idx: self.on_action({"action": "toggle_item", "card_id": cid, "index": i}),
            )
            btn.pack(fill=tk.X)

    def _build_note_body(self, card: dict[str, Any], cid: str) -> None:
        content = str(card.get("content") or "")
        line_count = min(11, max(3, content.count("\n") + (len(content) // 42) + 2))
        txt = scrolledtext.ScrolledText(
            self.outer,
            wrap=tk.WORD,
            font=("Segoe UI", 9),
            fg=TEXT_MAIN,
            bg=BG_INNER,
            relief=tk.FLAT,
            bd=0,
            padx=8,
            pady=6,
            height=line_count,
            width=40,
        )
        txt.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        txt.tag_configure("rtl", justify="right")
        txt.tag_configure("ltr", justify="left")
        txt.insert("1.0", content, "rtl" if _is_arabic_dominant(content) else "ltr")
        txt.configure(state=tk.DISABLED)

        self._status_lbl = tk.Label(self.outer, text="", font=("Segoe UI", 8), fg=GREEN, bg=BG_CARD, anchor="w")

        btns = tk.Frame(self.outer, bg=BG_CARD)
        btns.pack(fill=tk.X)

        def _copy() -> None:
            try:
                self.win.clipboard_clear()
                self.win.clipboard_append(content)
                self.win.update()
                if self._status_lbl is not None:
                    self._status_lbl.configure(text="✓ تم النسخ إلى الحافظة", fg=GREEN)
                    self._status_lbl.pack(fill=tk.X, pady=(4, 0))
            except Exception:
                pass

        def _save_learn() -> None:
            self.on_action({"action": "save_learning", "card_id": cid})
            if self._status_lbl is not None:
                self._status_lbl.configure(text="✓ تم الحفظ في بوت التعلّم (SM-2)", fg=GREEN)
                self._status_lbl.pack(fill=tk.X, pady=(4, 0))

        tk.Button(
            btns,
            text="📋 نسخ",
            font=("Segoe UI", 8, "bold"),
            fg=TEXT_MAIN,
            bg=BG_BTN,
            activebackground=BG_BTN_HOVER,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            padx=9,
            pady=4,
            cursor="hand2",
            command=_copy,
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            btns,
            text="🧠 احفظ للمراجعة",
            font=("Segoe UI", 8, "bold"),
            fg=TEXT_MAIN,
            bg=BG_BTN,
            activebackground=BG_BTN_HOVER,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            padx=9,
            pady=4,
            cursor="hand2",
            command=_save_learn,
        ).pack(side=tk.LEFT)

    def update_from_approval(self, approval: dict[str, Any]) -> None:
        self._is_approval = True
        tok = str(approval.get("token") or "")
        # Never overwrite the user's in-progress edits while this approval card is already rendered!
        if self._signature == f"approval:{tok}":
            return
        self._signature = f"approval:{tok}"
        self._card_data = approval
        self._clear_body()

        tool_name = str(approval.get("tool") or "action")
        summary = str(approval.get("summary") or f"تأكيد تنفيذ {tool_name}").strip()
        recipient = _approval_recipient_label(approval)
        draft_field, draft_val = _extract_editable_draft_field(approval)
        self._draft_field_name = draft_field

        # Header
        hdr = tk.Frame(self.outer, bg=BG_CARD)
        hdr.pack(fill=tk.X, pady=(0, 6))
        self._bind_drag(hdr)

        header_text = "✉️ مسودة جاهزة للإرسال" if draft_field else f"🛡️ موافقة مطلوبة — {tool_name}"
        lbl = tk.Label(
            hdr,
            text=header_text,
            font=("Segoe UI", 10, "bold"),
            fg=ACCENT if draft_field else AMBER,
            bg=BG_CARD,
            anchor="w",
        )
        lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._bind_drag(lbl)

        if recipient:
            tk.Label(
                self.outer,
                text=recipient,
                font=("Segoe UI", 8, "bold"),
                fg=TEXT_MUTED,
                bg=BG_INNER,
                anchor="w",
                padx=8,
                pady=4,
            ).pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            self.outer,
            text=summary[:240],
            font=("Segoe UI", 9),
            fg=TEXT_MAIN,
            bg=BG_CARD,
            wraplength=CARD_WIDTH - 32,
            justify=tk.RIGHT if _is_arabic_dominant(summary) else tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 6))

        if draft_field:
            self._draft_text_widget = tk.Text(
                self.outer,
                wrap=tk.WORD,
                font=("Segoe UI", 9),
                fg=TEXT_MAIN,
                bg=BG_INNER,
                insertbackground=ACCENT,
                relief=tk.FLAT,
                bd=0,
                padx=8,
                pady=6,
                height=5,
                width=40,
            )
            self._draft_text_widget.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
            self._draft_text_widget.insert("1.0", draft_val)

        btns = tk.Frame(self.outer, bg=BG_CARD)
        btns.pack(fill=tk.X)

        def _approve() -> None:
            edited = None
            if self._draft_text_widget is not None and self._draft_field_name:
                edited = {self._draft_field_name: self._draft_text_widget.get("1.0", tk.END).strip()}
            self.on_decision(tok, True, edited)
            self.on_local_close(self.key)

        def _reject() -> None:
            self.on_decision(tok, False, None)
            self.on_local_close(self.key)

        tk.Button(
            btns,
            text="✓ إرسال" if draft_field else "✓ موافقة",
            font=("Segoe UI", 9, "bold"),
            fg=TEXT_MAIN,
            bg=ACCENT if draft_field else GREEN,
            activebackground=ACCENT_HOVER,
            activeforeground=TEXT_MAIN,
            relief=tk.FLAT,
            bd=0,
            padx=14,
            pady=5,
            cursor="hand2",
            command=_approve,
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            btns,
            text="✕ إلغاء",
            font=("Segoe UI", 9),
            fg=TEXT_MUTED,
            bg=BG_BTN,
            activebackground=BG_BTN_HOVER,
            activeforeground=RED,
            relief=tk.FLAT,
            bd=0,
            padx=12,
            pady=5,
            cursor="hand2",
            command=_reject,
        ).pack(side=tk.LEFT)

        self.win.update_idletasks()

    def _dismiss_card(self, cid: str) -> None:
        self.on_action({"action": "dismiss", "card_id": cid})
        self.on_local_close(self.key)


class FloatingHudManager:
    """Synchronizes active JARVIS cards & live approvals with floating desktop windows."""

    def __init__(
        self,
        root: tk.Tk,
        *,
        api_base: str = "http://127.0.0.1:8765",
        token_fn: Callable[[], str],
    ) -> None:
        self.root = root
        self.api_base = api_base.rstrip("/")
        self.token_fn = token_fn
        self._windows: dict[str, _FloatingCardWindow] = {}
        self._hidden_for_gaming = False

    def _post_async(self, path: str, payload: dict[str, Any]) -> None:
        def _worker() -> None:
            try:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = Request(
                    f"{self.api_base}{path}",
                    data=data,
                    headers={
                        "Content-Type": "application/json",
                        "X-Jarvis-Token": self.token_fn(),
                    },
                    method="POST",
                )
                with urlopen(req, timeout=4.0):
                    pass
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _handle_card_action(self, payload: dict[str, Any]) -> None:
        self._post_async("/api/hud/action", payload)

    def _handle_decision(self, token: str, approved: bool, edited: dict[str, Any] | None) -> None:
        endpoint = "/api/permissions/approve" if approved else "/api/permissions/reject"
        body: dict[str, Any] = {"token": token}
        if approved and edited:
            body["edited_arguments"] = edited
        self._post_async(endpoint, body)

    def _close_local(self, key: str) -> None:
        win = self._windows.pop(key, None)
        if win is not None:
            win.destroy()
            self._layout_stack()

    def sync(
        self,
        *,
        gaming_mode: bool,
        hud_enabled: bool,
        cards: list[dict[str, Any]],
        pending_approvals: list[dict[str, Any]],
    ) -> None:
        if gaming_mode or not hud_enabled:
            if not self._hidden_for_gaming:
                for w in self._windows.values():
                    w.hide()
                self._hidden_for_gaming = True
            return

        if self._hidden_for_gaming:
            for w in self._windows.values():
                w.show()
            self._hidden_for_gaming = False

        desired_keys: list[str] = []

        # Approvals first (highest priority, bottom-most / most visible)
        for appr in pending_approvals[:2]:
            tok = str(appr.get("token") or "").strip()
            if not tok:
                continue
            key = f"approval:{tok}"
            desired_keys.append(key)
            if key not in self._windows:
                self._windows[key] = _FloatingCardWindow(
                    self.root,
                    key,
                    on_action=self._handle_card_action,
                    on_decision=self._handle_decision,
                    on_local_close=self._close_local,
                )
            self._windows[key].update_from_approval(appr)

        for card in cards[:4]:
            cid = str(card.get("id") or "").strip()
            if not cid:
                continue
            key = f"card:{cid}"
            desired_keys.append(key)
            if key not in self._windows:
                self._windows[key] = _FloatingCardWindow(
                    self.root,
                    key,
                    on_action=self._handle_card_action,
                    on_decision=self._handle_decision,
                    on_local_close=self._close_local,
                )
            self._windows[key].update_from_card(card)

        # Remove stale windows
        for old_key in list(self._windows.keys()):
            if old_key not in desired_keys:
                self._windows.pop(old_key).destroy()

        if desired_keys:
            self._layout_stack(order=desired_keys)

    def tick_timers(self) -> None:
        if self._hidden_for_gaming:
            return
        now = time.time()
        for w in list(self._windows.values()):
            w.tick_timer(now)

    def _layout_stack(self, order: list[str] | None = None) -> None:
        keys = order if order is not None else list(self._windows.keys())
        _, top, right, bottom = _primary_work_area()
        cursor_y = bottom - 18
        for key in keys:
            w = self._windows.get(key)
            if w is None or w.manually_moved:
                continue
            w.win.update_idletasks()
            req_h = max(110, min(420, w.win.winfo_reqheight()))
            x = max(12, right - CARD_WIDTH - 18)
            y = max(top + 12, cursor_y - req_h)
            w.win.geometry(f"{CARD_WIDTH}x{req_h}+{x}+{y}")
            cursor_y = y - CARD_GAP
