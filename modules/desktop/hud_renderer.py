"""Modern Rounded Glassmorphic Floating HUD Card Renderer for J.A.R.V.I.S.

Runs inside `jarvis_pet.pyw` (zero extra Python processes, auto-hides in Gaming Mode).
Uses 2x-supersampled Pillow anti-aliased rounded glass surfaces, pill buttons,
rounded progress bars, smooth fade-in, and full Arabic RTL support.

Supported card types:
- `approval` / editable message draft (approve/send or cancel directly on desktop)
- `pomodoro` / `timer` (live local 1s countdown, rounded progress bar, pause/+5m/end)
- `stopwatch` (live count-up chronometer, pause/reset/end)
- `checklist` (interactive rounded hover rows with emerald check badges & progress bar)
- `flashcard` (interactive question/answer flip card + 1-click Save to SM-2)
- `code` (dark terminal snippet with language badge + 1-click Copy)
- `links` (clickable rounded link pills opening directly in the browser)
- `note` / `summary` (auto-RTL readable text + Copy + Save to SM-2)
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
import webbrowser

from PIL import Image, ImageDraw, ImageTk

# Palette — sleek dark smoked glass matching desktop_pc_next.html
TRANSPARENT_KEY = "#010101"
BG_TOP = "#14192e"
BG_BOTTOM = "#0b0e1a"
BG_CARD = "#0f1323"
BG_SURFACE = "#171c32"
BG_SURFACE_HOVER = "#1f2644"
BG_CODE = "#090c15"
BG_BTN = "#1f2540"
BG_BTN_HOVER = "#2b3357"
BORDER_SUBTLE = "#2b3358"
BORDER_GLOW = "#424d82"

ACCENT_VIOLET = "#8b6eff"
ACCENT_VIOLET_HOVER = "#9f87ff"
ACCENT_EMERALD = "#10b981"
ACCENT_EMERALD_HOVER = "#18c98e"
ACCENT_CYAN = "#38bdf8"
ACCENT_AMBER = "#f59e0b"
ACCENT_RED = "#f43f5e"
ACCENT_RED_BG = "#2b1622"
ACCENT_RED_HOVER = "#3d1d2e"

TEXT_MAIN = "#f8fafc"
TEXT_SOFT = "#cbd5e1"
TEXT_MUTED = "#8892b0"

CARD_WIDTH = 392
CARD_WIDTH_WIDE = 468
CARD_RADIUS = 20
CARD_GAP = 14
TARGET_ALPHA = 0.95

_TYPE_META: dict[str, tuple[str, str, str]] = {
    "pomodoro": ("بومودورو", "●", ACCENT_VIOLET),
    "timer": ("مؤقّت", "●", ACCENT_VIOLET),
    "stopwatch": ("كرونو", "●", ACCENT_CYAN),
    "checklist": ("قائمة مهام", "●", ACCENT_EMERALD),
    "summary": ("ملخّص", "●", ACCENT_VIOLET),
    "note": ("بطاقة", "●", ACCENT_VIOLET),
    "code": ("كود", "●", ACCENT_CYAN),
    "links": ("روابط", "●", ACCENT_CYAN),
    "flashcard": ("مراجعة", "●", ACCENT_AMBER),
    "quiz": ("اختبار MCQ", "●", ACCENT_AMBER),
    "unishare_plan": ("خطة UniShare", "●", ACCENT_CYAN),
    "download": ("تحميل", "●", ACCENT_CYAN),
}


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    c = color.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _blend_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        int(c1[0] + (c2[0] - c1[0]) * t),
        int(c1[1] + (c2[1] - c1[1]) * t),
        int(c1[2] + (c2[2] - c1[2]) * t),
    )


def _make_glass_card_image(width: int, height: int, accent_hex: str, radius: int = CARD_RADIUS) -> ImageTk.PhotoImage:
    """Render a 2x-supersampled rounded dark glass card with specular top rim & accent glow."""
    s = 2
    w, h, r = max(80, int(width)) * s, max(80, int(height)) * s, radius * s
    base = Image.new("RGB", (w, h), _hex_to_rgb(TRANSPARENT_KEY))

    # Build smooth dark glass surface (subtle top sheen blending seamlessly into BG_CARD)
    grad = Image.new("RGB", (w, h), _hex_to_rgb(BG_CARD))
    gdraw = ImageDraw.Draw(grad)
    top_rgb = _hex_to_rgb(BG_TOP)
    card_rgb = _hex_to_rgb(BG_CARD)
    sheen_h = min(h // 3, 72 * s)
    for y in range(sheen_h):
        rgb = _blend_rgb(top_rgb, card_rgb, y / max(1, sheen_h - 1))
        gdraw.line([(0, y), (w, y)], fill=rgb)

    # Rounded mask
    mask = Image.new("L", (w, h), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle([2, 2, w - 3, h - 3], radius=r, fill=255)
    base.paste(grad, (0, 0), mask)

    draw = ImageDraw.Draw(base)
    # Crisp outer glass border
    draw.rounded_rectangle([2, 2, w - 3, h - 3], radius=r, outline=_hex_to_rgb(BORDER_SUBTLE), width=2)
    # Subtle top specular highlight rim
    draw.line([(r + 8, 4), (w - r - 8, 4)], fill=_hex_to_rgb(BORDER_GLOW), width=2)
    # Signature top glowing accent bar
    bar_w = min(130 * s, w // 3)
    bx1 = (w - bar_w) // 2
    draw.rounded_rectangle([bx1, 2, bx1 + bar_w, 7], radius=3, fill=_hex_to_rgb(accent_hex))

    final = base.resize((max(80, int(width)), max(80, int(height))), Image.Resampling.LANCZOS)
    return ImageTk.PhotoImage(final)


def _make_pill_image(
    width: int,
    height: int,
    bg_hex: str,
    fill_hex: str,
    outline_hex: str | None = None,
    radius: int = 12,
) -> ImageTk.PhotoImage:
    """Render a 2x-supersampled anti-aliased rounded pill/surface."""
    s = 2
    w, h = max(18, int(width)) * s, max(18, int(height)) * s
    r = min(radius * s, h // 2)
    img = Image.new("RGB", (w, h), _hex_to_rgb(bg_hex))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [1, 1, w - 2, h - 2],
        radius=r,
        fill=_hex_to_rgb(fill_hex),
        outline=_hex_to_rgb(outline_hex) if outline_hex else None,
        width=2 if outline_hex else 0,
    )
    final = img.resize((max(18, int(width)), max(18, int(height))), Image.Resampling.LANCZOS)
    return ImageTk.PhotoImage(final)


def _primary_work_area() -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) of the primary Windows desktop work area."""
    try:
        rect = wintypes.RECT()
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


class _PillButton(tk.Canvas):
    """Sleek rounded pill button with smooth hover transitions (zero boxy Tk edges)."""

    def __init__(
        self,
        parent: tk.Widget,
        text: str,
        *,
        command: Callable[[], None],
        bg_parent: str = BG_CARD,
        fill: str = BG_BTN,
        hover_fill: str = BG_BTN_HOVER,
        fg: str = TEXT_MAIN,
        outline: str | None = None,
        font: tuple[Any, ...] = ("Segoe UI", 9, "bold"),
        height: int = 32,
        padx: int = 14,
        min_width: int = 34,
        radius: int = 12,
    ) -> None:
        approx_w = max(min_width, len(text) * 8 + padx * 2)
        super().__init__(
            parent,
            width=approx_w,
            height=height,
            bg=bg_parent,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._cmd = command
        self._text = text
        self._bg_parent = bg_parent
        self._fill = fill
        self._hover_fill = hover_fill
        self._fg = fg
        self._outline = outline
        self._font = font
        self._btn_h = height
        self._r = radius
        self._btn_w = approx_w

        # Measure real text width via temporary canvas item
        tmp_id = self.create_text(0, 0, text=text, font=font)
        bbox = self.bbox(tmp_id)
        self.delete(tmp_id)
        if bbox:
            self._btn_w = max(min_width, int(bbox[2] - bbox[0]) + padx * 2)
            self.configure(width=self._btn_w)

        self._img_normal = _make_pill_image(self._btn_w, self._btn_h, bg_parent, fill, outline, radius=radius)
        self._img_hover = _make_pill_image(self._btn_w, self._btn_h, bg_parent, hover_fill, outline, radius=radius)
        self._bg_id = self.create_image(0, 0, anchor="nw", image=self._img_normal)
        self._txt_id = self.create_text(self._btn_w // 2, self._btn_h // 2, text=text, fill=fg, font=font)

        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonRelease-1>", self._on_click)

    def _on_enter(self, _e: tk.Event) -> None:
        self.itemconfigure(self._bg_id, image=self._img_hover)

    def _on_leave(self, _e: tk.Event) -> None:
        self.itemconfigure(self._bg_id, image=self._img_normal)

    def _on_click(self, _e: tk.Event) -> None:
        try:
            self._cmd()
        except Exception:
            pass


class _RoundedProgressBar(tk.Canvas):
    """Sleek rounded pill progress track with glowing fill."""

    def __init__(self, parent: tk.Widget, *, width: int = 340, height: int = 8, bg_parent: str = BG_CARD, accent: str = ACCENT_VIOLET) -> None:
        super().__init__(parent, width=width, height=height, bg=bg_parent, highlightthickness=0, bd=0)
        self._bg_parent = bg_parent
        self._accent = accent
        self._h = height
        self._last_state: tuple[int, int, str] = (0, 0, "")
        self._photo: ImageTk.PhotoImage | None = None

    def set_progress(self, fraction: float, *, color: str | None = None) -> None:
        w = max(120, self.winfo_width() if self.winfo_width() > 20 else int(self["width"]))
        h = self._h
        fill_col = color or self._accent
        clamped = max(0.0, min(1.0, float(fraction)))
        fill_w = int(round(w * clamped))
        state = (w, fill_w, fill_col)
        if state == self._last_state:
            return
        self._last_state = state

        s = 2
        img = Image.new("RGB", (w * s, h * s), _hex_to_rgb(self._bg_parent))
        draw = ImageDraw.Draw(img)
        r = (h * s) // 2
        draw.rounded_rectangle([0, 0, w * s - 1, h * s - 1], radius=r, fill=_hex_to_rgb(BG_SURFACE))
        if fill_w > 0:
            fw = max(h * s, fill_w * s)
            draw.rounded_rectangle([0, 0, min(w * s - 1, fw), h * s - 1], radius=r, fill=_hex_to_rgb(fill_col))
        self._photo = ImageTk.PhotoImage(img.resize((w, h), Image.Resampling.LANCZOS))
        self.delete("all")
        self.create_image(0, 0, anchor="nw", image=self._photo)


class _FloatingCardWindow:
    """One sleek rounded glassmorphic floating desktop card (tk.Toplevel)."""

    def __init__(
        self,
        parent: tk.Tk,
        key: str,
        *,
        on_action: Callable[[dict[str, Any]], None],
        on_decision: Callable[[str, bool, dict[str, Any] | None], None],
        on_local_close: Callable[[str], None],
        on_relayout: Callable[[], None] | None = None,
    ) -> None:
        self.key = key
        self.on_action = on_action
        self.on_decision = on_decision
        self.on_local_close = on_local_close
        self.on_relayout = on_relayout

        self.win = tk.Toplevel(parent)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=TRANSPARENT_KEY)
        try:
            self.win.wm_attributes("-transparentcolor", TRANSPARENT_KEY)
        except Exception:
            pass
        try:
            self.win.attributes("-alpha", 0.0)
        except Exception:
            pass

        # Background canvas paints the smooth rounded glass backdrop
        self._bg_canvas = tk.Canvas(self.win, bg=TRANSPARENT_KEY, highlightthickness=0, bd=0)
        self._bg_canvas.place(x=0, y=0, relwidth=1.0, relheight=1.0)
        self._bg_photo: ImageTk.PhotoImage | None = None
        self._bg_size: tuple[int, int, str] = (0, 0, "")
        self._accent = ACCENT_VIOLET

        # Foreground content container sits strictly inside the 20px rounded corner inset
        # (inset 14px -> corner distance sqrt(6^2+6^2)=8.5px < 20px radius, zero square poke-through!)
        self.outer = tk.Frame(self.win, bg=BG_CARD, padx=4, pady=2)
        self.outer.pack(fill=tk.BOTH, expand=True, padx=14, pady=14)
        self.outer.lift()

        self._drag_origin: tuple[int, int] | None = None
        self.manually_moved = False
        self._signature = ""
        self._card_data: dict[str, Any] = {}
        self._is_approval = False
        self._timer_label: tk.Label | None = None
        self._timer_sub: tk.Label | None = None
        self._timer_bar: _RoundedProgressBar | None = None
        self._timer_notified = False
        self._draft_text_widget: tk.Text | None = None
        self._draft_field_name = ""
        self._status_lbl: tk.Label | None = None
        self._flash_revealed = False
        self._minimized = False
        self._body_frame: tk.Frame | None = None
        self._header_title_lbl: tk.Label | None = None
        self._min_btn: _PillButton | None = None
        self._base_title = ""
        self._last_timer_ends_at = 0.0
        self._card_w = CARD_WIDTH

        self.win.bind("<Configure>", self._on_configure)
        self._fade_in(0.15)

    def _fade_in(self, alpha: float) -> None:
        try:
            if not self.win.winfo_exists():
                return
            self.win.attributes("-alpha", min(TARGET_ALPHA, alpha))
            if alpha < TARGET_ALPHA:
                self.win.after(18, lambda: self._fade_in(alpha + 0.16))
        except Exception:
            pass

    def _on_configure(self, _e: tk.Event | None = None) -> None:
        w = self.win.winfo_width()
        h = self.win.winfo_height()
        if w < 60 or h < 60:
            return
        sig = (w, h, self._accent)
        if sig == self._bg_size:
            return
        self._bg_size = sig
        try:
            self._bg_photo = _make_glass_card_image(w, h, self._accent, radius=CARD_RADIUS)
            self._bg_canvas.delete("all")
            self._bg_canvas.create_image(0, 0, anchor="nw", image=self._bg_photo)
            self.outer.lift()
        except Exception:
            pass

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
        self._timer_sub = None
        self._timer_bar = None
        self._draft_text_widget = None
        self._draft_field_name = ""
        self._status_lbl = None
        self._body_frame = None
        self._header_title_lbl = None
        self._min_btn = None

    def _collapsed_summary_text(self, now: float | None = None) -> str:
        card = self._card_data
        title = self._base_title or str(card.get("title") or "بطاقة")
        ctype = str(card.get("type") or "note")
        ts = time.time() if now is None else float(now)
        if ctype in {"pomodoro", "timer"}:
            paused = bool(card.get("paused", False))
            rem = max(0, int(round(float(card.get("remaining_seconds") or 0)))) if paused else max(0, int(round(float(card.get("ends_at") or ts) - ts)))
            mins, secs = divmod(rem, 60)
            icon = "☕" if card.get("phase") == "break" else ("🍅" if ctype == "pomodoro" else "⏱")
            return f"{icon} {mins:02d}:{secs:02d}  ·  {title[:22]}"
        if ctype == "stopwatch":
            paused = bool(card.get("paused", False))
            elap = int(round(float(card.get("elapsed_seconds") or 0))) if paused else max(0, int(round(ts - float(card.get("started_at") or ts))))
            mins, secs = divmod(elap, 60)
            return f"⏱ {mins:02d}:{secs:02d}  ·  {title[:22]}"
        if ctype == "checklist":
            items = card.get("items") or []
            done = sum(1 for it in items if it.get("done"))
            return f"☑ {done}/{len(items)}  ·  {title[:24]}"
        if ctype == "quiz":
            qs = card.get("questions") or []
            cur = int(card.get("current_index") or 0) + 1
            return f"MCQ {cur}/{len(qs)}  ·  {title[:22]}"
        if ctype == "unishare_plan":
            ps = card.get("plan_summary") or {}
            pitems = card.get("plan_items") or []
            total_p = int(ps.get("total_in_plan") or len(pitems))
            sel = int(ps["selected_count"]) if "selected_count" in ps else sum(1 for it in pitems if it.get("selected") and it.get("status") != "published")
            return f"📦 {sel}/{total_p} محدد  ·  UniShare"
        return title[:32]

    def _toggle_minimize(self) -> None:
        if self._body_frame is None:
            return
        self._minimized = not self._minimized
        if self._minimized:
            self._body_frame.pack_forget()
            if self._header_title_lbl is not None:
                self._header_title_lbl.configure(text=self._collapsed_summary_text())
        else:
            self._body_frame.pack(fill=tk.BOTH, expand=True)
            if self._header_title_lbl is not None:
                self._header_title_lbl.configure(text=self._base_title)
        self._resize_to_fit()

    def _build_header(
        self,
        title: str,
        badge_label: str,
        accent: str,
        on_close: Callable[[], None] | None,
        *,
        allow_minimize: bool = True,
    ) -> None:
        self._accent = accent
        self._bg_size = (0, 0, "")
        self._base_title = title
        rtl = _is_arabic_dominant(title) or _is_arabic_dominant(badge_label)

        hdr = tk.Frame(self.outer, bg=BG_CARD)
        hdr.pack(fill=tk.X, pady=(2, 8))
        self._bind_drag(hdr)

        ctrl_side = tk.LEFT if rtl else tk.RIGHT
        if on_close is not None:
            close_btn = _PillButton(
                hdr,
                "✕",
                command=on_close,
                bg_parent=BG_CARD,
                fill=BG_SURFACE,
                hover_fill=ACCENT_RED_HOVER,
                fg=TEXT_MUTED,
                font=("Segoe UI", 9, "bold"),
                height=26,
                padx=8,
                min_width=26,
                radius=13,
            )
            close_btn.pack(side=ctrl_side, padx=(0, 4) if rtl else (4, 0))

        if allow_minimize:
            self._min_btn = _PillButton(
                hdr,
                "─",
                command=self._toggle_minimize,
                bg_parent=BG_CARD,
                fill=BG_SURFACE,
                hover_fill=BG_BTN_HOVER,
                fg=TEXT_MUTED,
                font=("Segoe UI", 9, "bold"),
                height=26,
                padx=8,
                min_width=26,
                radius=13,
            )
            self._min_btn.pack(side=ctrl_side, padx=(0, 4) if rtl else (4, 0))

        # Glowing rounded category pill badge (no sharp Tk label corners)
        badge = _PillButton(
            hdr,
            f"●  {badge_label}",
            command=lambda: None,
            bg_parent=BG_CARD,
            fill=BG_SURFACE,
            hover_fill=BG_SURFACE,
            fg=accent,
            font=("Segoe UI", 8, "bold"),
            height=24,
            padx=10,
            min_width=44,
            radius=12,
        )
        badge.configure(cursor="fleur")
        badge.pack(side=tk.RIGHT if rtl else tk.LEFT)
        self._bind_drag(badge)

        lbl = tk.Label(
            hdr,
            text=self._collapsed_summary_text() if self._minimized else title,
            font=("Segoe UI", 11, "bold"),
            fg=TEXT_MAIN,
            bg=BG_CARD,
            anchor="e" if rtl else "w",
        )
        lbl.pack(side=tk.RIGHT if rtl else tk.LEFT, fill=tk.X, expand=True, padx=(8, 8))
        self._bind_drag(lbl)
        if allow_minimize:
            lbl.bind("<Double-Button-1>", lambda _e: self._toggle_minimize())
        self._header_title_lbl = lbl

        # Body container that can be cleanly collapsed/expanded without destroying state
        self._body_frame = tk.Frame(self.outer, bg=BG_CARD)
        if not self._minimized:
            self._body_frame.pack(fill=tk.BOTH, expand=True)

    @property
    def _content_parent(self) -> tk.Frame:
        return self._body_frame if self._body_frame is not None else self.outer

    def _make_surface_box(self, *, bg: str = BG_SURFACE, pad: int = 12) -> tk.Frame:
        box = tk.Frame(self._content_parent, bg=bg, padx=pad, pady=pad)
        box.pack(fill=tk.BOTH, expand=True, pady=(0, 10))
        return box

    def _resize_to_fit(self) -> None:
        """Dynamically resize this floating window to fit expanded/collapsed content cleanly."""
        try:
            self.win.update_idletasks()
            min_h = 58 if self._minimized else 136
            max_h = 620 if self._card_data.get("type") == "unishare_plan" else 560
            new_h = max(min_h, min(max_h, self.outer.winfo_reqheight() + 30))
            cw = self._card_w
            if self.manually_moved:
                x = self.win.winfo_x()
                old_bottom = self.win.winfo_y() + max(self.win.winfo_height(), min_h)
                _, top, _, bottom = _primary_work_area()
                new_y = max(top + 12, min(bottom - new_h - 12, old_bottom - new_h))
                self.win.geometry(f"{cw}x{new_h}+{x}+{new_y}")
                self._bg_size = (0, 0, "")
                self._on_configure()
            elif self.on_relayout is not None:
                self._bg_size = (0, 0, "")
                self.on_relayout()
            else:
                x = self.win.winfo_x()
                y = self.win.winfo_y()
                self.win.geometry(f"{cw}x{new_h}+{x}+{y}")
                self._bg_size = (0, 0, "")
                self._on_configure()
        except Exception:
            pass

    def update_from_card(self, card: dict[str, Any]) -> None:
        self._is_approval = False
        self._card_data = card
        sig = json.dumps(
            {
                "t": card.get("type"),
                "title": card.get("title"),
                "c": card.get("content"),
                "items": card.get("items"),
                "links": card.get("links"),
                "qs": card.get("questions"),
                "qidx": card.get("current_index"),
                "q": card.get("question"),
                "a": card.get("answer"),
                "lang": card.get("language"),
                "paused": card.get("paused"),
                "phase": card.get("phase"),
                "sess": card.get("sessions_completed"),
                "ends": card.get("ends_at"),
                "rem": card.get("remaining_seconds"),
                "start": card.get("started_at"),
                "elap": card.get("elapsed_seconds"),
                "plan_items": card.get("plan_items"),
                "plan_summary": card.get("plan_summary"),
                "download_meta": card.get("download_meta"),
                "publishing": card.get("publishing"),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        if sig == self._signature:
            return
        self._signature = sig
        self._flash_revealed = False
        ends_now = float(card.get("ends_at") or 0.0)
        if ends_now != self._last_timer_ends_at:
            self._last_timer_ends_at = ends_now
            self._timer_notified = False
        self._clear_body()

        ctype = str(card.get("type") or "note")
        self._card_w = CARD_WIDTH_WIDE if ctype == "unishare_plan" else CARD_WIDTH
        cid = str(card.get("id") or "")
        title = str(card.get("title") or "بطاقة جارفيس")
        badge_label, _, accent = _TYPE_META.get(ctype, ("بطاقة", "●", ACCENT_VIOLET))
        if ctype == "pomodoro":
            if card.get("phase") == "break":
                badge_label = "استراحة"
                accent = ACCENT_EMERALD
            else:
                sess = int(card.get("sessions_completed") or 0)
                if sess > 0:
                    badge_label = f"بومودورو #{sess + 1}"
        elif ctype == "code" and card.get("language"):
            badge_label = str(card["language"]).upper()[:14]
        elif ctype == "download":
            dm = card.get("download_meta") or {}
            st = str(dm.get("status") or "downloading").lower()
            qual = str(dm.get("quality") or "").strip()
            if st == "completed":
                badge_label = f"اكتمل ✓ · {qual}" if qual else "اكتمل ✓"
                accent = ACCENT_EMERALD
            elif st == "muxing":
                badge_label = "جاري الدمج"
                accent = ACCENT_AMBER
            elif st == "failed":
                badge_label = "فشل التحميل"
                accent = ACCENT_RED
            elif st == "cancelled":
                badge_label = "ملغى"
                accent = TEXT_MUTED
            else:
                badge_label = f"تحميل · {qual}" if qual else "تحميل"
                accent = ACCENT_CYAN

        self._build_header(title, badge_label, accent, on_close=lambda: self._dismiss_card(cid))

        if ctype in {"pomodoro", "timer", "stopwatch"}:
            self._build_clock_body(card, cid, ctype, accent)
        elif ctype == "download":
            self._build_download_body(card, cid, accent)
        elif ctype == "unishare_plan":
            self._build_unishare_plan_body(card, cid)
        elif ctype == "quiz":
            self._build_quiz_body(card, cid)
        elif ctype == "checklist":
            self._build_checklist_body(card, cid)
        elif ctype == "flashcard":
            self._build_flashcard_body(card, cid)
        elif ctype == "code":
            self._build_code_body(card, cid)
        elif ctype == "links":
            self._build_links_body(card, cid)
        else:
            self._build_note_body(card, cid)

        self._resize_to_fit()

    def _build_clock_body(self, card: dict[str, Any], cid: str, ctype: str, accent: str) -> None:
        parent = self._content_parent
        note = str(card.get("content") or "").strip()
        if note:
            tk.Label(
                parent,
                text=note[:120],
                font=("Segoe UI", 9),
                fg=TEXT_MUTED,
                bg=BG_CARD,
                wraplength=CARD_WIDTH - 48,
                justify=tk.RIGHT if _is_arabic_dominant(note) else tk.LEFT,
            ).pack(fill=tk.X, pady=(0, 8))

        box = self._make_surface_box(bg=BG_SURFACE, pad=12)

        self._timer_label = tk.Label(
            box,
            text="00:00",
            font=("Cascadia Mono", 30, "bold"),
            fg=accent,
            bg=BG_SURFACE,
        )
        self._timer_label.pack(fill=tk.X, pady=(2, 2))

        self._timer_sub = tk.Label(
            box,
            text="☕ وقت الاستراحة" if card.get("phase") == "break" else "● قيد التشغيل",
            font=("Segoe UI", 8, "bold"),
            fg=accent if card.get("phase") == "break" else TEXT_MUTED,
            bg=BG_SURFACE,
        )
        self._timer_sub.pack(pady=(0, 6))

        if ctype != "stopwatch":
            self._timer_bar = _RoundedProgressBar(box, width=CARD_WIDTH - 68, height=8, bg_parent=BG_SURFACE, accent=accent)
            self._timer_bar.pack(fill=tk.X, pady=(2, 2))

        paused = bool(card.get("paused", False))
        btns = tk.Frame(parent, bg=BG_CARD)
        btns.pack(fill=tk.X)

        _PillButton(
            btns,
            "▶ استئناف" if paused else "⏸ إيقاف",
            command=lambda: self.on_action({"action": "timer", "card_id": cid, "timer_action": "toggle_pause"}),
            fill=accent if paused else BG_BTN,
            hover_fill=ACCENT_VIOLET_HOVER if paused else BG_BTN_HOVER,
            fg=TEXT_MAIN,
            padx=11,
        ).pack(side=tk.RIGHT, padx=(5, 0))

        if ctype == "stopwatch":
            _PillButton(
                btns,
                "↺ تصفير",
                command=lambda: self.on_action({"action": "timer", "card_id": cid, "timer_action": "reset"}),
                fill=BG_BTN,
                hover_fill=BG_BTN_HOVER,
                padx=11,
            ).pack(side=tk.RIGHT, padx=(5, 0))
        elif ctype == "pomodoro":
            if card.get("phase") == "break":
                _PillButton(
                    btns,
                    "🔁 جلسة 25 د",
                    command=lambda: self.on_action({"action": "timer", "card_id": cid, "timer_action": "start_focus", "add_seconds": 1500}),
                    fill=ACCENT_VIOLET,
                    hover_fill=ACCENT_VIOLET_HOVER,
                    fg=TEXT_MAIN,
                    padx=11,
                ).pack(side=tk.RIGHT, padx=(5, 0))
            else:
                _PillButton(
                    btns,
                    "☕ استراحة 5 د",
                    command=lambda: self.on_action({"action": "timer", "card_id": cid, "timer_action": "start_break", "add_seconds": 300}),
                    fill="#123026",
                    hover_fill="#184234",
                    fg=ACCENT_EMERALD,
                    padx=11,
                ).pack(side=tk.RIGHT, padx=(5, 0))
                _PillButton(
                    btns,
                    "+5 د",
                    command=lambda: self.on_action({"action": "timer", "card_id": cid, "timer_action": "extend", "add_seconds": 300}),
                    fill=BG_BTN,
                    hover_fill=BG_BTN_HOVER,
                    padx=9,
                ).pack(side=tk.RIGHT, padx=(5, 0))
        else:
            _PillButton(
                btns,
                "+5 د",
                command=lambda: self.on_action({"action": "timer", "card_id": cid, "timer_action": "extend", "add_seconds": 300}),
                fill=BG_BTN,
                hover_fill=BG_BTN_HOVER,
                padx=11,
            ).pack(side=tk.RIGHT, padx=(5, 0))

        _PillButton(
            btns,
            "إنهاء",
            command=lambda: self._dismiss_card(cid),
            fill=ACCENT_RED_BG,
            hover_fill=ACCENT_RED_HOVER,
            fg=ACCENT_RED,
            padx=11,
        ).pack(side=tk.LEFT)

        self.tick_timer(time.time())

    def tick_timer(self, now: float) -> None:
        if self._is_approval or self._timer_label is None:
            return
        card = self._card_data
        ctype = str(card.get("type") or "timer")
        paused = bool(card.get("paused", False))
        is_break = card.get("phase") == "break"

        if self._minimized and self._header_title_lbl is not None:
            self._header_title_lbl.configure(text=self._collapsed_summary_text(now))

        if ctype == "stopwatch":
            elap = int(round(float(card.get("elapsed_seconds") or 0))) if paused else max(0, int(round(now - float(card.get("started_at") or now))))
            mins, secs = divmod(elap, 60)
            hours, mins = divmod(mins, 60)
            txt = f"{hours:02d}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"
            self._timer_label.configure(text=txt, fg=ACCENT_AMBER if paused else ACCENT_CYAN)
            if self._timer_sub is not None:
                self._timer_sub.configure(
                    text="⏸ متوقف مؤقتاً" if paused else "● جاري الحساب",
                    fg=ACCENT_AMBER if paused else ACCENT_CYAN,
                )
            return

        dur = max(1, int(card.get("duration_seconds") or 1500))
        rem = max(0, int(round(float(card.get("remaining_seconds") or 0)))) if paused else max(0, int(round(float(card.get("ends_at") or now) - now)))
        mins, secs = divmod(rem, 60)
        hours, mins = divmod(mins, 60)
        txt = f"{hours:02d}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"

        active_color = ACCENT_EMERALD if is_break else ACCENT_VIOLET
        if rem <= 0 and not paused:
            self._timer_label.configure(text="00:00", fg=ACCENT_EMERALD)
            if self._timer_sub is not None:
                done_msg = "✓ انتهت الاستراحة — جاهز لجلسة جديدة!" if is_break else "✓ انتهت الجلسة — اضغط ☕ لاستراحة 5 د!"
                self._timer_sub.configure(text=done_msg, fg=ACCENT_EMERALD)
            if not self._timer_notified:
                self._timer_notified = True
                try:
                    import winsound
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                except Exception:
                    pass
        elif paused:
            self._timer_label.configure(text=txt, fg=ACCENT_AMBER)
            if self._timer_sub is not None:
                self._timer_sub.configure(text="⏸ متوقف مؤقتاً", fg=ACCENT_AMBER)
        else:
            self._timer_label.configure(text=txt, fg=active_color)
            if self._timer_sub is not None:
                self._timer_sub.configure(
                    text="☕ استراحة مستحقة..." if is_break else "● وقت التركيز",
                    fg=ACCENT_EMERALD if is_break else TEXT_MUTED,
                )

        if self._timer_bar is not None:
            frac = max(0.0, min(1.0, (dur - rem) / float(dur)))
            self._timer_bar.set_progress(frac, color=ACCENT_EMERALD if (rem <= 0 or is_break) else ACCENT_VIOLET)

    def _build_checklist_body(self, card: dict[str, Any], cid: str) -> None:
        items = card.get("items") or []
        done_count = sum(1 for it in items if it.get("done"))
        total = max(1, len(items))

        parent = self._content_parent
        meta = tk.Frame(parent, bg=BG_CARD)
        meta.pack(fill=tk.X, pady=(0, 6))
        tk.Label(
            meta,
            text=f"{done_count} / {len(items)} مكتمل",
            font=("Segoe UI", 8, "bold"),
            fg=ACCENT_EMERALD if done_count == len(items) else TEXT_MUTED,
            bg=BG_CARD,
        ).pack(side=tk.RIGHT)

        pbar = _RoundedProgressBar(parent, width=CARD_WIDTH - 40, height=7, bg_parent=BG_CARD, accent=ACCENT_EMERALD)
        pbar.pack(fill=tk.X, pady=(0, 10))
        pbar.set_progress(done_count / float(total), color=ACCENT_EMERALD)

        box = self._make_surface_box(bg=BG_SURFACE, pad=8)

        for idx, it in enumerate(items[:10]):
            is_done = bool(it.get("done"))
            text = str(it.get("text") or "")
            rtl = _is_arabic_dominant(text)

            row = tk.Frame(box, bg=BG_SURFACE, padx=8, pady=6, cursor="hand2")
            row.pack(fill=tk.X, pady=2)

            badge = tk.Label(
                row,
                text="✓" if is_done else "○",
                font=("Segoe UI", 10, "bold"),
                fg=BG_CARD if is_done else TEXT_MUTED,
                bg=ACCENT_EMERALD if is_done else BG_BTN,
                width=2,
            )
            badge.pack(side=tk.RIGHT if rtl else tk.LEFT, padx=(8, 0) if rtl else (0, 8))

            lbl = tk.Label(
                row,
                text=text,
                font=("Segoe UI", 9, "overstrike" if is_done else "normal"),
                fg=TEXT_MUTED if is_done else TEXT_MAIN,
                bg=BG_SURFACE,
                anchor="e" if rtl else "w",
                justify=tk.RIGHT if rtl else tk.LEFT,
                wraplength=CARD_WIDTH - 104,
            )
            lbl.pack(side=tk.RIGHT if rtl else tk.LEFT, fill=tk.X, expand=True)

            def _bind_row(r_frame: tk.Frame, l_lbl: tk.Label, b_lbl: tk.Label, i: int) -> None:
                def _enter(_e: tk.Event) -> None:
                    r_frame.configure(bg=BG_SURFACE_HOVER)
                    l_lbl.configure(bg=BG_SURFACE_HOVER)

                def _leave(_e: tk.Event) -> None:
                    r_frame.configure(bg=BG_SURFACE)
                    l_lbl.configure(bg=BG_SURFACE)

                def _click(_e: tk.Event) -> None:
                    self.on_action({"action": "toggle_item", "card_id": cid, "index": i})

                for w in (r_frame, l_lbl, b_lbl):
                    w.bind("<Enter>", _enter)
                    w.bind("<Leave>", _leave)
                    w.bind("<ButtonRelease-1>", _click)

            _bind_row(row, lbl, badge, idx)

    def _build_quiz_body(self, card: dict[str, Any], cid: str) -> None:
        qs = card.get("questions") or []
        if not qs:
            return
        total = len(qs)
        cur = max(0, min(total - 1, int(card.get("current_index") or 0)))
        q = qs[cur]
        q_text = str(q.get("question") or "")
        opts = q.get("options") or []
        correct_idx = int(q.get("correct_index") or 0)
        selected_idx = q.get("selected_index")
        explanation = str(q.get("explanation") or "").strip()

        answered_count = sum(1 for item in qs if item.get("selected_index") is not None)
        score = sum(
            1 for item in qs
            if item.get("selected_index") is not None and int(item["selected_index"]) == int(item.get("correct_index") or 0)
        )

        parent = self._content_parent
        # Progress + score strip
        meta = tk.Frame(parent, bg=BG_CARD)
        meta.pack(fill=tk.X, pady=(0, 6))
        tk.Label(
            meta,
            text=f"سؤال {cur + 1} من {total}",
            font=("Segoe UI", 8, "bold"),
            fg=ACCENT_AMBER,
            bg=BG_CARD,
        ).pack(side=tk.RIGHT)
        tk.Label(
            meta,
            text=f"النتيجة: {score} / {answered_count}" if answered_count else "اختر الإجابة الصحيحة",
            font=("Segoe UI", 8, "bold"),
            fg=ACCENT_EMERALD if (answered_count and score == answered_count) else TEXT_MUTED,
            bg=BG_CARD,
        ).pack(side=tk.LEFT)

        pbar = _RoundedProgressBar(parent, width=CARD_WIDTH - 48, height=6, bg_parent=BG_CARD, accent=ACCENT_AMBER)
        pbar.pack(fill=tk.X, pady=(0, 10))
        pbar.set_progress((cur + 1) / float(total), color=ACCENT_EMERALD if answered_count == total else ACCENT_AMBER)

        # Question box
        q_box = self._make_surface_box(bg=BG_SURFACE, pad=12)
        rtl_q = _is_arabic_dominant(q_text)
        tk.Label(
            q_box,
            text=q_text,
            font=("Segoe UI", 10, "bold"),
            fg=TEXT_MAIN,
            bg=BG_SURFACE,
            wraplength=CARD_WIDTH - 72,
            justify=tk.RIGHT if rtl_q else tk.LEFT,
            anchor="e" if rtl_q else "w",
        ).pack(fill=tk.X)

        # Clickable MCQ options
        opts_frame = tk.Frame(parent, bg=BG_CARD)
        opts_frame.pack(fill=tk.X, pady=(0, 8))
        letters = ("أ", "ب", "ج", "د", "هـ") if rtl_q else ("A", "B", "C", "D", "E")

        for idx, opt_text in enumerate(opts[:5]):
            rtl_o = _is_arabic_dominant(opt_text) or rtl_q
            row_bg = BG_SURFACE
            fg_col = TEXT_MAIN
            badge_bg = BG_BTN
            badge_fg = TEXT_SOFT
            badge_char = letters[idx] if idx < len(letters) else str(idx + 1)

            if selected_idx is not None:
                if idx == correct_idx:
                    row_bg = "#122b23"
                    fg_col = "#d1fae5"
                    badge_bg = ACCENT_EMERALD
                    badge_fg = BG_BOTTOM
                    badge_char = "✓"
                elif idx == int(selected_idx):
                    row_bg = ACCENT_RED_BG
                    fg_col = "#fecdd3"
                    badge_bg = ACCENT_RED
                    badge_fg = TEXT_MAIN
                    badge_char = "✕"
                else:
                    fg_col = TEXT_MUTED

            row = tk.Frame(opts_frame, bg=row_bg, padx=10, pady=7, cursor="hand2" if selected_idx is None else "arrow")
            row.pack(fill=tk.X, pady=3)

            badge = tk.Label(
                row,
                text=badge_char,
                font=("Segoe UI", 9, "bold"),
                fg=badge_fg,
                bg=badge_bg,
                width=2,
            )
            badge.pack(side=tk.RIGHT if rtl_o else tk.LEFT, padx=(8, 0) if rtl_o else (0, 8))

            olbl = tk.Label(
                row,
                text=opt_text,
                font=("Segoe UI", 9, "bold" if selected_idx is not None and idx == correct_idx else "normal"),
                fg=fg_col,
                bg=row_bg,
                wraplength=CARD_WIDTH - 108,
                justify=tk.RIGHT if rtl_o else tk.LEFT,
                anchor="e" if rtl_o else "w",
            )
            olbl.pack(side=tk.RIGHT if rtl_o else tk.LEFT, fill=tk.X, expand=True)

            if selected_idx is None:
                def _bind_opt(rf: tk.Frame, ol: tk.Label, bl: tk.Label, i: int) -> None:
                    def _ent(_e: tk.Event) -> None:
                        rf.configure(bg=BG_SURFACE_HOVER)
                        ol.configure(bg=BG_SURFACE_HOVER)

                    def _lv(_e: tk.Event) -> None:
                        rf.configure(bg=BG_SURFACE)
                        ol.configure(bg=BG_SURFACE)

                    def _clk(_e: tk.Event) -> None:
                        self.on_action({"action": "quiz", "card_id": cid, "quiz_action": "select", "option_index": i})

                    for w in (rf, ol, bl):
                        w.bind("<Enter>", _ent)
                        w.bind("<Leave>", _lv)
                        w.bind("<ButtonRelease-1>", _clk)

                _bind_opt(row, olbl, badge, idx)

        if selected_idx is not None and explanation:
            exp_box = tk.Frame(parent, bg="#132030", padx=10, pady=8)
            exp_box.pack(fill=tk.X, pady=(0, 8))
            rtl_e = _is_arabic_dominant(explanation)
            tk.Label(
                exp_box,
                text=f"💡 {explanation}",
                font=("Segoe UI", 8),
                fg=TEXT_SOFT,
                bg="#132030",
                wraplength=CARD_WIDTH - 68,
                justify=tk.RIGHT if rtl_e else tk.LEFT,
                anchor="e" if rtl_e else "w",
            ).pack(fill=tk.X)

        self._status_lbl = tk.Label(parent, text="", font=("Segoe UI", 8), fg=ACCENT_EMERALD, bg=BG_CARD, anchor="e")
        nav = tk.Frame(parent, bg=BG_CARD)
        nav.pack(fill=tk.X)

        if cur < total - 1:
            _PillButton(
                nav,
                "التالي ←",
                command=lambda: self.on_action({"action": "quiz", "card_id": cid, "quiz_action": "next"}),
                fill=ACCENT_VIOLET if selected_idx is not None else BG_BTN,
                hover_fill=ACCENT_VIOLET_HOVER if selected_idx is not None else BG_BTN_HOVER,
            ).pack(side=tk.LEFT, padx=(0, 6))
        else:
            _PillButton(
                nav,
                "↺ إعادة",
                command=lambda: self.on_action({"action": "quiz", "card_id": cid, "quiz_action": "restart"}),
                fill=ACCENT_EMERALD if answered_count == total else BG_BTN,
                hover_fill=ACCENT_EMERALD_HOVER if answered_count == total else BG_BTN_HOVER,
                fg=BG_BOTTOM if answered_count == total else TEXT_MAIN,
            ).pack(side=tk.LEFT, padx=(0, 6))

        if cur > 0:
            _PillButton(
                nav,
                "→ السابق",
                command=lambda: self.on_action({"action": "quiz", "card_id": cid, "quiz_action": "prev"}),
                fill=BG_BTN,
                hover_fill=BG_BTN_HOVER,
            ).pack(side=tk.LEFT, padx=(0, 6))

        def _save_quiz() -> None:
            self.on_action({"action": "save_learning", "card_id": cid})
            if self._status_lbl is not None:
                self._status_lbl.configure(text="✓ تم حفظ الأسئلة في بوت التعلّم (SM-2)")
                self._status_lbl.pack(fill=tk.X, pady=(6, 0))
                self._resize_to_fit()

        _PillButton(
            nav,
            "🧠 حفظ للمراجعة",
            command=_save_quiz,
            fill=BG_BTN,
            hover_fill=BG_BTN_HOVER,
        ).pack(side=tk.RIGHT)

    def _build_flashcard_body(self, card: dict[str, Any], cid: str) -> None:
        question = str(card.get("question") or card.get("content") or "")
        answer = str(card.get("answer") or "")

        q_box = self._make_surface_box(bg=BG_SURFACE, pad=12)
        tk.Label(
            q_box,
            text="السؤال",
            font=("Segoe UI", 8, "bold"),
            fg=ACCENT_AMBER,
            bg=BG_SURFACE,
            anchor="e",
        ).pack(fill=tk.X, pady=(0, 4))
        tk.Label(
            q_box,
            text=question,
            font=("Segoe UI", 10, "bold"),
            fg=TEXT_MAIN,
            bg=BG_SURFACE,
            wraplength=CARD_WIDTH - 68,
            justify=tk.RIGHT if _is_arabic_dominant(question) else tk.LEFT,
            anchor="e" if _is_arabic_dominant(question) else "w",
        ).pack(fill=tk.X)

        parent = self._content_parent
        ans_box = tk.Frame(parent, bg="#122822", padx=12, pady=10)
        tk.Label(
            ans_box,
            text="✓ الإجابة",
            font=("Segoe UI", 8, "bold"),
            fg=ACCENT_EMERALD,
            bg="#122822",
            anchor="e",
        ).pack(fill=tk.X, pady=(0, 4))
        tk.Label(
            ans_box,
            text=answer,
            font=("Segoe UI", 10),
            fg="#ecfdf5",
            bg="#122822",
            wraplength=CARD_WIDTH - 68,
            justify=tk.RIGHT if _is_arabic_dominant(answer) else tk.LEFT,
            anchor="e" if _is_arabic_dominant(answer) else "w",
        ).pack(fill=tk.X)

        self._status_lbl = tk.Label(parent, text="", font=("Segoe UI", 8), fg=ACCENT_EMERALD, bg=BG_CARD, anchor="e")
        btns = tk.Frame(parent, bg=BG_CARD)
        btns.pack(fill=tk.X)

        def _toggle_answer() -> None:
            self._flash_revealed = not self._flash_revealed
            if self._flash_revealed:
                ans_box.pack(fill=tk.X, pady=(0, 10), before=btns)
            else:
                ans_box.pack_forget()
            self._resize_to_fit()

        def _save_sm2() -> None:
            self.on_action({"action": "save_learning", "card_id": cid})
            if self._status_lbl is not None:
                self._status_lbl.configure(text="✓ تم الحفظ في بوت التعلّم (SM-2)")
                self._status_lbl.pack(fill=tk.X, pady=(6, 0))
                self._resize_to_fit()

        _PillButton(
            btns,
            "👁 إظهار / إخفاء الجواب",
            command=_toggle_answer,
            fill=ACCENT_AMBER,
            hover_fill="#fbbf24",
            fg=BG_BOTTOM,
        ).pack(side=tk.RIGHT, padx=(6, 0))

        _PillButton(
            btns,
            "🧠 حفظ للمراجعة",
            command=_save_sm2,
            fill=BG_BTN,
            hover_fill=BG_BTN_HOVER,
        ).pack(side=tk.LEFT)

    def _build_code_body(self, card: dict[str, Any], cid: str) -> None:
        code = str(card.get("content") or "")
        line_count = min(12, max(3, code.count("\n") + 2))

        box = self._make_surface_box(bg=BG_CODE, pad=8)
        txt = scrolledtext.ScrolledText(
            box,
            wrap=tk.NONE,
            font=("Cascadia Mono", 9),
            fg="#a5f3fc",
            bg=BG_CODE,
            relief=tk.FLAT,
            bd=0,
            height=line_count,
            width=42,
        )
        txt.pack(fill=tk.BOTH, expand=True)
        txt.insert("1.0", code)
        txt.configure(state=tk.DISABLED)

        parent = self._content_parent
        self._status_lbl = tk.Label(parent, text="", font=("Segoe UI", 8), fg=ACCENT_EMERALD, bg=BG_CARD, anchor="e")
        btns = tk.Frame(parent, bg=BG_CARD)
        btns.pack(fill=tk.X)

        def _copy() -> None:
            try:
                self.win.clipboard_clear()
                self.win.clipboard_append(code)
                self.win.update()
                if self._status_lbl is not None:
                    self._status_lbl.configure(text="✓ تم نسخ الكود")
                    self._status_lbl.pack(fill=tk.X, pady=(6, 0))
                    self._resize_to_fit()
            except Exception:
                pass

        _PillButton(
            btns,
            "📋 نسخ الكود",
            command=_copy,
            fill=ACCENT_CYAN,
            hover_fill="#67d5ff",
            fg=BG_BOTTOM,
        ).pack(side=tk.RIGHT)

    def _build_links_body(self, card: dict[str, Any], cid: str) -> None:
        links = card.get("links") or []
        box = self._make_surface_box(bg=BG_SURFACE, pad=8)
        for lk in links[:8]:
            label = str(lk.get("label") or lk.get("url") or "")
            url = str(lk.get("url") or "")
            if not url:
                continue
            _PillButton(
                box,
                f"↗  {label[:44]}",
                command=lambda u=url: webbrowser.open(u),
                bg_parent=BG_SURFACE,
                fill=BG_BTN,
                hover_fill=BG_BTN_HOVER,
                fg=ACCENT_CYAN,
                font=("Segoe UI", 9, "bold"),
                height=32,
                padx=12,
                min_width=CARD_WIDTH - 68,
                radius=10,
            ).pack(fill=tk.X, pady=3)

    def _build_download_body(self, card: dict[str, Any], cid: str, accent: str) -> None:
        import os
        import subprocess
        from pathlib import Path

        parent = self._content_parent
        dm = card.get("download_meta") or {}
        st = str(dm.get("status") or "downloading").lower()
        try:
            pct = max(0.0, min(100.0, float(dm.get("progress") or 0.0)))
        except (TypeError, ValueError):
            pct = 0.0
        dl_mb = float(dm.get("downloaded_mb") or 0.0)
        tot_mb = dm.get("total_mb")
        spd = float(dm.get("speed_mb_s") or 0.0)
        segs_done = dm.get("segments_done")
        segs_tot = dm.get("segments_total")
        dest_path = str(dm.get("destination_path") or "").strip()
        detail = str(dm.get("detail") or card.get("content") or "").strip()
        engine = str(dm.get("engine") or "").strip()

        box = self._make_surface_box(bg=BG_SURFACE, pad=12)

        top = tk.Frame(box, bg=BG_SURFACE)
        top.pack(fill=tk.X, pady=(0, 8))

        status_text = {
            "starting": "● جاري التجهيز...",
            "downloading": "● جاري التحميل",
            "muxing": "⚙ جاري الدمج النهائي إلى MP4...",
            "completed": "✓ اكتمل التحميل بنجاح",
            "failed": "✕ فشل التحميل",
            "cancelled": "✕ تم إلغاء التحميل",
        }.get(st, "● تحميل")

        tk.Label(
            top,
            text=status_text,
            font=("Segoe UI", 9, "bold"),
            fg=accent,
            bg=BG_SURFACE,
        ).pack(side=tk.RIGHT)

        tk.Label(
            top,
            text=f"{pct:.0f}%",
            font=("Cascadia Mono", 15, "bold"),
            fg=accent if st in {"completed", "failed"} else TEXT_MAIN,
            bg=BG_SURFACE,
        ).pack(side=tk.LEFT)

        pbar = _RoundedProgressBar(box, width=CARD_WIDTH - 68, height=10, bg_parent=BG_SURFACE, accent=accent)
        pbar.pack(fill=tk.X, pady=(0, 8))
        bar_frac = 1.0 if st == "completed" else max(0.02 if st in {"starting", "downloading", "muxing"} else 0.0, pct / 100.0)
        pbar.set_progress(bar_frac, color=accent)

        stat_parts: list[str] = []
        if tot_mb and float(tot_mb) > 0:
            stat_parts.append(f"{dl_mb:.1f} / {float(tot_mb):.1f} MB")
        elif dl_mb > 0 or st in {"downloading", "completed"}:
            stat_parts.append(f"{dl_mb:.1f} MB")
        if segs_tot and int(segs_tot) > 0 and st in {"starting", "downloading"}:
            stat_parts.append(f"{int(segs_done or 0)}/{int(segs_tot)} مقطع")
        if spd > 0 and st == "downloading":
            stat_parts.append(f"{spd:.1f} MB/s")
        if engine:
            eng_lbl = {"jarvis_hls": "HLS", "yt_dlp": "yt-dlp", "ffmpeg": "FFmpeg", "idm": "IDM"}.get(engine, engine)
            stat_parts.append(eng_lbl)

        if stat_parts:
            tk.Label(
                box,
                text=" · ".join(stat_parts),
                font=("Segoe UI", 8, "bold"),
                fg=TEXT_SOFT,
                bg=BG_SURFACE,
                anchor="w",
            ).pack(fill=tk.X, pady=(0, 2))

        if detail and (st in {"failed", "cancelled", "starting"} or not stat_parts):
            rtl_d = _is_arabic_dominant(detail)
            tk.Label(
                box,
                text=detail[:220],
                font=("Segoe UI", 8),
                fg="#fecdd3" if st == "failed" else TEXT_MUTED,
                bg=BG_SURFACE,
                wraplength=CARD_WIDTH - 72,
                justify=tk.RIGHT if rtl_d else tk.LEFT,
                anchor="e" if rtl_d else "w",
            ).pack(fill=tk.X, pady=(4, 0))
        elif dest_path:
            folder_name = str(Path(dest_path).parent)
            tk.Label(
                box,
                text=folder_name,
                font=("Segoe UI", 8),
                fg=TEXT_MUTED,
                bg=BG_SURFACE,
                anchor="w",
            ).pack(fill=tk.X, pady=(2, 0))

        btns = tk.Frame(parent, bg=BG_CARD)
        btns.pack(fill=tk.X)

        def _open_folder() -> None:
            try:
                p = Path(dest_path) if dest_path else (Path.home() / "Downloads")
                if p.is_file():
                    subprocess.Popen(["explorer", "/select,", str(p)], shell=False)
                else:
                    folder_p = p.parent if p.suffix else p
                    folder_p = folder_p if folder_p.is_dir() else (Path.home() / "Downloads")
                    subprocess.Popen(["explorer", str(folder_p)], shell=False)
            except Exception:
                pass

        def _play_file() -> None:
            try:
                if dest_path and Path(dest_path).is_file():
                    os.startfile(dest_path)
            except Exception:
                pass

        if st == "completed":
            _PillButton(
                btns,
                "▶  تشغيل",
                command=_play_file,
                fill=ACCENT_EMERALD,
                hover_fill=ACCENT_EMERALD_HOVER,
                fg=BG_BOTTOM,
            ).pack(side=tk.RIGHT, padx=(6, 0))
            _PillButton(
                btns,
                "📂  فتح المجلد",
                command=_open_folder,
                fill=BG_BTN,
                hover_fill=BG_BTN_HOVER,
            ).pack(side=tk.LEFT)
        elif st in {"starting", "downloading", "muxing"}:
            _PillButton(
                btns,
                "✕  إلغاء التحميل",
                command=lambda: self.on_action({"action": "download_cancel", "card_id": cid}),
                fill=ACCENT_RED_BG,
                hover_fill=ACCENT_RED_HOVER,
                fg=ACCENT_RED,
            ).pack(side=tk.RIGHT, padx=(6, 0))
            _PillButton(
                btns,
                "📂  المجلد",
                command=_open_folder,
                fill=BG_BTN,
                hover_fill=BG_BTN_HOVER,
            ).pack(side=tk.LEFT)
        else:
            _PillButton(
                btns,
                "📂  فتح المجلد",
                command=_open_folder,
                fill=BG_BTN,
                hover_fill=BG_BTN_HOVER,
            ).pack(side=tk.LEFT)
            _PillButton(
                btns,
                "إغلاق",
                command=lambda: self._dismiss_card(cid),
                fill=BG_BTN,
                hover_fill=BG_BTN_HOVER,
            ).pack(side=tk.RIGHT)

    def _build_unishare_plan_body(self, card: dict[str, Any], cid: str) -> None:
        """Interactive, BiDi-safe, paginated UniShare plan card backed by Single Source of Truth `plan_summary`."""
        parent = self._content_parent
        pitems: list[dict[str, Any]] = list(card.get("plan_items") or [])
        summary: dict[str, Any] = dict(card.get("plan_summary") or {})
        publishing = bool(card.get("publishing", False))

        # Single Source of Truth: ALWAYS read aggregate counts from `plan_summary` when provided!
        sum_counts = summary.get("counts") if isinstance(summary.get("counts"), dict) else None
        if sum_counts is not None:
            n_ready = int(sum_counts.get("ready") or 0)
            n_rev = int(sum_counts.get("needs_review") or 0)
            n_rej = int(sum_counts.get("rejected") or 0)
            n_pub = int(sum_counts.get("published") or 0)
            n_fail = int(sum_counts.get("failed") or 0)
            selected_count = int(summary.get("selected_count") or 0)
            total_in_plan = int(summary.get("total_in_plan") or len(pitems))
            total_in_folder = int(summary.get("total_in_folder") or total_in_plan)
            remaining_in_folder = int(summary.get("remaining_in_folder") or 0)
            cur_page = max(1, int(summary.get("page") or 1))
            total_pages = max(1, int(summary.get("total_pages") or 1))
            showing_from = int(summary.get("showing_from") or (1 if pitems else 0))
            showing_to = int(summary.get("showing_to") or len(pitems))
        else:
            n_ready = sum(1 for it in pitems if it.get("status") == "ready")
            n_rev = sum(1 for it in pitems if it.get("status") == "needs_review")
            n_rej = sum(1 for it in pitems if it.get("status") == "rejected")
            n_pub = sum(1 for it in pitems if it.get("status") == "published")
            n_fail = sum(1 for it in pitems if it.get("status") != "published" and bool(it.get("last_error")))
            selected_count = sum(1 for it in pitems if it.get("selected") and it.get("status") != "published")
            total_in_plan = len(pitems)
            total_in_folder = total_in_plan
            remaining_in_folder = 0
            cur_page = 1
            total_pages = 1
            showing_from = 1 if pitems else 0
            showing_to = len(pitems)

        # 1. Authoritative summary count pills (always reflect 100% of plan, never just the current page!)
        summary_bar = tk.Frame(parent, bg=BG_CARD)
        summary_bar.pack(fill=tk.X, pady=(0, 6))

        def _count_chip(txt: str, fg_c: str, bg_c: str) -> None:
            tk.Label(
                summary_bar,
                text=txt,
                font=("Segoe UI", 8, "bold"),
                fg=fg_c,
                bg=bg_c,
                padx=8,
                pady=3,
            ).pack(side=tk.RIGHT, padx=(5, 0))

        if n_ready:
            _count_chip(f"جاهز: {n_ready}", ACCENT_EMERALD, "#122b23")
        if n_rev:
            _count_chip(f"مراجعة: {n_rev}", ACCENT_AMBER, "#2b2113")
        if n_fail:
            _count_chip(f"فشل: {n_fail}", "#fecdd3", "#4c1122")
        if n_rej:
            _count_chip(f"مرفوض: {n_rej}", ACCENT_RED, ACCENT_RED_BG)
        if n_pub:
            _count_chip(f"منشور: {n_pub}", ACCENT_CYAN, "#112433")

        # Transparent batch notice whenever the folder has more files than the current batch
        if remaining_in_folder > 0:
            tk.Label(
                parent,
                text=f"📂 الدفعة الحالية: {total_in_plan} من أصل {total_in_folder} ملف في المجلد ({remaining_in_folder} متبقٍ للدفعة التالية)",
                font=("Segoe UI", 8),
                fg=ACCENT_CYAN,
                bg="#112233",
                anchor="e",
                justify=tk.RIGHT,
                padx=8,
                pady=4,
            ).pack(fill=tk.X, pady=(0, 6))

        # 2. Scrollable rows container (never clips items or hides action buttons)
        list_wrap = tk.Frame(parent, bg=BG_CARD)
        list_wrap.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        canvas_w = self._card_w - 44
        list_canvas = tk.Canvas(
            list_wrap,
            width=canvas_w,
            height=180,
            bg=BG_CARD,
            highlightthickness=0,
            bd=0,
        )
        list_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        inner = tk.Frame(list_canvas, bg=BG_CARD)
        win_id = list_canvas.create_window((0, 0), window=inner, anchor="nw", width=canvas_w)

        def _sync_scroll(_e: tk.Event | None = None) -> None:
            list_canvas.configure(scrollregion=list_canvas.bbox("all"))

        def _sync_width(e: tk.Event) -> None:
            if e.width > 60:
                list_canvas.itemconfigure(win_id, width=e.width)

        inner.bind("<Configure>", _sync_scroll)
        list_canvas.bind("<Configure>", _sync_width)

        def _on_wheel(e: tk.Event) -> None:
            try:
                delta = -1 * int(e.delta / 120) if e.delta else 0
                if delta:
                    list_canvas.yview_scroll(delta, "units")
            except Exception:
                pass

        list_canvas.bind("<MouseWheel>", _on_wheel)
        inner.bind("<MouseWheel>", _on_wheel)

        status_meta = {
            "ready": ("جاهز", ACCENT_EMERALD, BG_SURFACE, BG_SURFACE_HOVER),
            "needs_review": ("مراجعة", ACCENT_AMBER, "#1f1b14", "#2b251a"),
            "rejected": ("مرفوض", ACCENT_RED, "#21141c", "#21141c"),
            "published": ("منشور", ACCENT_CYAN, "#112423", "#112423"),
        }
        cat_labels = {"courses": "cours", "td": "td", "exams": "exam", "youtube": "video"}
        wrap_w = max(240, self._card_w - 116)

        if not pitems:
            note_txt = str(card.get("content") or "لا توجد ملفات في الخطة الحالية.").strip()[:160]
            tk.Label(
                inner,
                text=note_txt,
                font=("Segoe UI", 9),
                fg=ACCENT_AMBER if publishing else TEXT_MUTED,
                bg=BG_SURFACE,
                pady=16,
                wraplength=wrap_w,
            ).pack(fill=tk.X)
        else:
            for it in pitems:
                num = int(it.get("num") or 0)
                st = str(it.get("status") or "needs_review")
                sel = bool(it.get("selected", st == "ready"))
                title_txt = str(it.get("title") or it.get("file_name") or f"File #{num}").strip()
                spec = str(it.get("specialization_id") or "").strip()
                sem = str(it.get("semester_id") or "").strip()
                subj = str(it.get("subject_id") or "").strip()
                cat = str(it.get("category") or "").strip()
                reason = str(it.get("reason") or "").strip()
                last_err = str(it.get("last_error") or "").strip()
                ext_url = str(it.get("external_url") or "").strip()

                st_label, st_color, row_bg, row_hover = status_meta.get(
                    st, ("مراجعة", ACCENT_AMBER, BG_SURFACE, BG_SURFACE_HOVER)
                )
                has_meta = bool(spec and sem and subj)
                can_toggle = (not publishing) and st != "published" and (sel or has_meta)

                row = tk.Frame(
                    inner,
                    bg=row_bg,
                    padx=9,
                    pady=7,
                    cursor="hand2" if can_toggle else "arrow",
                )
                row.pack(fill=tk.X, pady=(0, 5))

                # Left checkbox / status icon
                if st == "published":
                    chk_txt, chk_fg, chk_bg = "✓", BG_BOTTOM, ACCENT_CYAN
                elif st == "rejected" and not sel:
                    chk_txt, chk_fg, chk_bg = "✕", TEXT_MAIN, ACCENT_RED
                elif sel:
                    chk_txt, chk_fg, chk_bg = "✓", BG_BOTTOM, ACCENT_EMERALD
                else:
                    chk_txt, chk_fg, chk_bg = "○", TEXT_MUTED, BG_BTN

                chk_lbl = tk.Label(
                    row,
                    text=chk_txt,
                    font=("Segoe UI", 10, "bold"),
                    fg=chk_fg,
                    bg=chk_bg,
                    width=2,
                    pady=2,
                )
                chk_lbl.pack(side=tk.LEFT, anchor="n", padx=(0, 9), pady=(1, 0))

                body_col = tk.Frame(row, bg=row_bg)
                body_col.pack(side=tk.LEFT, fill=tk.X, expand=True)

                # Line 1: Pure LTR numbered title (zero RTL interference!)
                t_lbl = tk.Label(
                    body_col,
                    text=f"#{num}  {title_txt}",
                    font=("Segoe UI", 9, "bold"),
                    fg=TEXT_MUTED if st == "rejected" else TEXT_MAIN,
                    bg=row_bg,
                    anchor="w",
                    justify=tk.LEFT,
                    wraplength=wrap_w,
                )
                t_lbl.pack(fill=tk.X)

                # Line 2: Separated pure-ASCII path pill (left) + pure Arabic status badge (right)
                meta_row = tk.Frame(body_col, bg=row_bg)
                meta_row.pack(fill=tk.X, pady=(3, 0))

                path_parts = [p for p in (spec, sem, subj, cat_labels.get(cat, cat)) if p]
                path_str = " · ".join(path_parts) if path_parts else "unclassified"
                if it.get("shared_group"):
                    path_str = f"{path_str} 🔗"
                p_lbl = tk.Label(
                    meta_row,
                    text=path_str[:48],
                    font=("Cascadia Mono", 8),
                    fg=ACCENT_CYAN if has_meta else TEXT_MUTED,
                    bg=row_bg,
                    anchor="w",
                )
                p_lbl.pack(side=tk.LEFT)

                st_lbl = tk.Label(
                    meta_row,
                    text=st_label,
                    font=("Segoe UI", 8, "bold"),
                    fg=st_color,
                    bg=row_bg,
                    anchor="e",
                )
                st_lbl.pack(side=tk.RIGHT)

                if st == "published" and ext_url:
                    open_lbl = tk.Label(
                        meta_row,
                        text="↗ فتح",
                        font=("Segoe UI", 8, "bold"),
                        fg=ACCENT_CYAN,
                        bg=row_bg,
                        cursor="hand2",
                        padx=6,
                    )
                    open_lbl.pack(side=tk.RIGHT)
                    open_lbl.bind("<ButtonRelease-1>", lambda _e, u=ext_url: webbrowser.open(u))

                # Line 3: Dedicated pure-Arabic RTL note ONLY when review/rejected or explicit publish error
                r_lbl: tk.Label | None = None
                if last_err and st != "published":
                    r_lbl = tk.Label(
                        body_col,
                        text=f"⚠️ فشل النشر: {last_err}",
                        font=("Segoe UI", 8, "bold"),
                        fg="#fecdd3",
                        bg=row_bg,
                        anchor="e",
                        justify=tk.RIGHT,
                        wraplength=wrap_w,
                    )
                    r_lbl.pack(fill=tk.X, pady=(3, 0))
                elif st in {"needs_review", "rejected"} and reason:
                    r_lbl = tk.Label(
                        body_col,
                        text=reason,
                        font=("Segoe UI", 8),
                        fg="#fcd34d" if st == "needs_review" else "#fda4af",
                        bg=row_bg,
                        anchor="e",
                        justify=tk.RIGHT,
                        wraplength=wrap_w,
                    )
                    r_lbl.pack(fill=tk.X, pady=(3, 0))

                row_widgets = [w for w in (row, body_col, t_lbl, meta_row, p_lbl, st_lbl, r_lbl) if w is not None]
                for w in row_widgets + [chk_lbl]:
                    w.bind("<MouseWheel>", _on_wheel)

                if can_toggle:
                    def _bind_plan_row(
                        widgets: list[tk.Widget],
                        clickables: list[tk.Widget],
                        bg_norm: str,
                        bg_hov: str,
                        item_num: int,
                    ) -> None:
                        def _ent(_e: tk.Event) -> None:
                            for w in widgets:
                                w.configure(bg=bg_hov)

                        def _lv(_e: tk.Event) -> None:
                            for w in widgets:
                                w.configure(bg=bg_norm)

                        def _clk(_e: tk.Event) -> None:
                            self.on_action({"action": "unishare_toggle", "card_id": cid, "num": item_num})

                        for w in clickables:
                            w.bind("<Enter>", _ent)
                            w.bind("<Leave>", _lv)
                            w.bind("<ButtonRelease-1>", _clk)

                    _bind_plan_row(row_widgets, row_widgets + [chk_lbl], row_bg, row_hover, num)

        inner.update_idletasks()
        desired_h = min(310, max(92, inner.winfo_reqheight() + 4))
        list_canvas.configure(height=desired_h)
        _sync_scroll()

        # Real server-backed Pagination Bar whenever plan spans multiple pages
        if total_pages > 1 and not publishing:
            pg_bar = tk.Frame(parent, bg=BG_CARD)
            pg_bar.pack(fill=tk.X, pady=(0, 6))

            if cur_page < total_pages:
                _PillButton(
                    pg_bar,
                    "← التالي",
                    command=lambda np=cur_page + 1: self.on_action({"action": "unishare_page", "card_id": cid, "page": np}),
                    fill=BG_BTN,
                    hover_fill=BG_BTN_HOVER,
                    height=26,
                    padx=10,
                    radius=10,
                ).pack(side=tk.LEFT)

            tk.Label(
                pg_bar,
                text=f"صفحة {cur_page} / {total_pages}  ·  عرض {showing_from}–{showing_to} من {total_in_plan}",
                font=("Segoe UI", 8, "bold"),
                fg=TEXT_SOFT,
                bg=BG_CARD,
            ).pack(side=tk.LEFT, expand=True)

            if cur_page > 1:
                _PillButton(
                    pg_bar,
                    "السابق →",
                    command=lambda pp=cur_page - 1: self.on_action({"action": "unishare_page", "card_id": cid, "page": pp}),
                    fill=BG_BTN,
                    hover_fill=BG_BTN_HOVER,
                    height=26,
                    padx=10,
                    radius=10,
                ).pack(side=tk.RIGHT)

        if n_rev > 0 and not publishing:
            tk.Label(
                parent,
                text="💡 لتعديل اسم أو مادة أي ملف قل لجارفيس: «عدّل رقم 3 إلى ...»",
                font=("Segoe UI", 8),
                fg=TEXT_MUTED,
                bg=BG_CARD,
                anchor="e",
                justify=tk.RIGHT,
            ).pack(fill=tk.X, pady=(0, 7))

        # 3. Bottom action bar — authoritative Single-Source-of-Truth status/Publish button!
        btns = tk.Frame(parent, bg=BG_CARD)
        btns.pack(fill=tk.X)

        if publishing:
            _PillButton(
                btns,
                "⏳ جاري التنفيذ...",
                command=lambda: None,
                fill=ACCENT_AMBER,
                hover_fill=ACCENT_AMBER,
                fg=BG_BOTTOM,
                padx=14,
            ).pack(side=tk.RIGHT)
        elif selected_count > 0:
            btn_txt = f"🔁 إعادة نشر المحدّد ({selected_count})" if n_fail > 0 else f"🚀 نشر المحدّد ({selected_count})"
            _PillButton(
                btns,
                btn_txt,
                command=lambda: self.on_action({"action": "unishare_publish", "card_id": cid}),
                fill=ACCENT_AMBER if n_fail > 0 else ACCENT_EMERALD,
                hover_fill="#fbbf24" if n_fail > 0 else ACCENT_EMERALD_HOVER,
                fg=BG_BOTTOM,
                padx=16,
            ).pack(side=tk.RIGHT)
        elif n_fail > 0:
            _PillButton(
                btns,
                f"⚠️ نُشر {n_pub} · فشل {n_fail}",
                command=lambda: None,
                fill="#4c1122",
                hover_fill="#4c1122",
                fg="#fecdd3",
                padx=14,
            ).pack(side=tk.RIGHT)
        elif n_pub > 0 and n_ready == 0 and n_rev == 0:
            _PillButton(
                btns,
                f"✓ تم نشر {n_pub} ملف بنجاح",
                command=lambda: None,
                fill="#122b23",
                hover_fill="#122b23",
                fg=ACCENT_EMERALD,
                padx=14,
            ).pack(side=tk.RIGHT)
        else:
            _PillButton(
                btns,
                "حدد ملفاً للنشر",
                command=lambda: None,
                fill=BG_BTN,
                hover_fill=BG_BTN,
                fg=TEXT_MUTED,
                padx=14,
            ).pack(side=tk.RIGHT)

        _PillButton(
            btns,
            "✕ إغلاق",
            command=lambda: self._dismiss_card(cid),
            fill=ACCENT_RED_BG,
            hover_fill=ACCENT_RED_HOVER,
            fg=ACCENT_RED,
            padx=12,
        ).pack(side=tk.LEFT)

    def _build_note_body(self, card: dict[str, Any], cid: str) -> None:
        content = str(card.get("content") or "")
        line_count = min(11, max(3, content.count("\n") + (len(content) // 42) + 2))

        box = self._make_surface_box(bg=BG_SURFACE, pad=10)
        # Clean mouse-wheel scrollable Text without clunky Win98 grey scrollbars
        txt = tk.Text(
            box,
            wrap=tk.WORD,
            font=("Segoe UI", 9),
            fg=TEXT_SOFT,
            bg=BG_SURFACE,
            relief=tk.FLAT,
            bd=0,
            height=line_count,
            width=40,
            highlightthickness=0,
        )
        txt.pack(fill=tk.BOTH, expand=True)
        txt.tag_configure("rtl", justify="right")
        txt.tag_configure("ltr", justify="left")
        txt.insert("1.0", content, "rtl" if _is_arabic_dominant(content) else "ltr")
        txt.configure(state=tk.DISABLED)

        parent = self._content_parent
        self._status_lbl = tk.Label(parent, text="", font=("Segoe UI", 8), fg=ACCENT_EMERALD, bg=BG_CARD, anchor="e")
        btns = tk.Frame(parent, bg=BG_CARD)
        btns.pack(fill=tk.X)

        def _copy() -> None:
            try:
                self.win.clipboard_clear()
                self.win.clipboard_append(content)
                self.win.update()
                if self._status_lbl is not None:
                    self._status_lbl.configure(text="✓ تم النسخ إلى الحافظة")
                    self._status_lbl.pack(fill=tk.X, pady=(6, 0))
                    self._resize_to_fit()
            except Exception:
                pass

        def _save_learn() -> None:
            self.on_action({"action": "save_learning", "card_id": cid})
            if self._status_lbl is not None:
                self._status_lbl.configure(text="✓ تم الحفظ في بوت التعلّم (SM-2)")
                self._status_lbl.pack(fill=tk.X, pady=(6, 0))
                self._resize_to_fit()

        _PillButton(btns, "📋 نسخ", command=_copy, fill=BG_BTN, hover_fill=BG_BTN_HOVER).pack(side=tk.RIGHT, padx=(6, 0))
        _PillButton(btns, "🧠 احفظ للمراجعة", command=_save_learn, fill=BG_BTN, hover_fill=BG_BTN_HOVER).pack(side=tk.RIGHT)

    def update_from_approval(self, approval: dict[str, Any]) -> None:
        self._is_approval = True
        self._card_w = CARD_WIDTH
        tok = str(approval.get("token") or "")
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

        accent = ACCENT_VIOLET if draft_field else ACCENT_AMBER
        self._minimized = False
        self._build_header(
            "مسودة جاهزة للإرسال" if draft_field else f"موافقة مطلوبة — {tool_name}",
            "مسودة" if draft_field else "أمان",
            accent,
            on_close=None,
            allow_minimize=False,
        )
        parent = self._content_parent

        if recipient:
            tk.Label(
                parent,
                text=recipient,
                font=("Segoe UI", 8, "bold"),
                fg=ACCENT_CYAN,
                bg=BG_SURFACE,
                anchor="w",
                padx=10,
                pady=5,
            ).pack(fill=tk.X, pady=(0, 8))

        tk.Label(
            parent,
            text=summary[:240],
            font=("Segoe UI", 9),
            fg=TEXT_SOFT,
            bg=BG_CARD,
            wraplength=CARD_WIDTH - 40,
            justify=tk.RIGHT if _is_arabic_dominant(summary) else tk.LEFT,
            anchor="e" if _is_arabic_dominant(summary) else "w",
        ).pack(fill=tk.X, pady=(0, 8))

        if draft_field:
            box = self._make_surface_box(bg=BG_SURFACE, pad=8)
            self._draft_text_widget = tk.Text(
                box,
                wrap=tk.WORD,
                font=("Segoe UI", 9),
                fg=TEXT_MAIN,
                bg=BG_SURFACE,
                insertbackground=ACCENT_VIOLET,
                relief=tk.FLAT,
                bd=0,
                height=5,
                width=40,
            )
            self._draft_text_widget.pack(fill=tk.BOTH, expand=True)
            self._draft_text_widget.insert("1.0", draft_val)

        btns = tk.Frame(parent, bg=BG_CARD)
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

        _PillButton(
            btns,
            "✓ إرسال" if draft_field else "✓ موافقة",
            command=_approve,
            fill=ACCENT_VIOLET if draft_field else ACCENT_EMERALD,
            hover_fill=ACCENT_VIOLET_HOVER if draft_field else ACCENT_EMERALD_HOVER,
            fg=TEXT_MAIN,
            padx=18,
        ).pack(side=tk.RIGHT, padx=(8, 0))

        _PillButton(
            btns,
            "✕ إلغاء",
            command=_reject,
            fill=ACCENT_RED_BG,
            hover_fill=ACCENT_RED_HOVER,
            fg=ACCENT_RED,
            padx=14,
        ).pack(side=tk.LEFT)

        self.win.update_idletasks()
        self._on_configure()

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
                    on_relayout=self._layout_stack,
                )
            self._windows[key].update_from_approval(appr)

        for card in cards[:5]:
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
                    on_relayout=self._layout_stack,
                )
            self._windows[key].update_from_card(card)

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
        cursor_y = bottom - 20
        for key in keys:
            w = self._windows.get(key)
            if w is None or w.manually_moved:
                continue
            w.win.update_idletasks()
            min_h = 58 if w._minimized else 136
            max_h = 620 if w._card_data.get("type") == "unishare_plan" else 560
            req_h = max(min_h, min(max_h, w.outer.winfo_reqheight() + 30))
            cw = getattr(w, "_card_w", CARD_WIDTH)
            x = max(16, right - cw - 20)
            y = max(top + 16, cursor_y - req_h)
            w.win.geometry(f"{cw}x{req_h}+{x}+{y}")
            w._bg_size = (0, 0, "")
            w._on_configure()
            cursor_y = y - CARD_GAP
