"""Jarvis 2.0 Modern Cockpit UI
A lightweight, non-blocking desktop dashboard featuring:
- Live status & Listening indicator
- Interactive Code Approval Card (Review Code, Whitelist, Approve / Reject)
- Active Timers & Reminders monitoring
- Security Audit Log Viewer
"""
from __future__ import annotations

import json
import threading
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext
from pathlib import Path
from typing import Callable, Any

BG_DARK = "#121316"
BG_CARD = "#1c1e24"
BG_CARD_BORDER = "#2a2d36"
ACCENT_BLUE = "#3b82f6"
ACCENT_GREEN = "#10b981"
ACCENT_RED = "#ef4444"
TEXT_WHITE = "#f3f4f6"
TEXT_MUTED = "#9ca3af"


class JarvisCockpit(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Jarvis 2.0 — Cockpit & Security Center")
        self.geometry("750x600")
        self.minsize(650, 500)
        self.configure(bg=BG_DARK)

        self._pending_approval: dict[str, Any] | None = None
        self._approval_callback: Callable[[bool], None] | None = None

        self._build_ui()

    def _build_ui(self):
        # 1. Header Bar
        header = tk.Frame(self, bg=BG_DARK, pady=15, padx=20)
        header.pack(fill=tk.X)

        title_lbl = tk.Label(
            header,
            text="⚡ JARVIS 2.0",
            font=("Segoe UI", 16, "bold"),
            fg=TEXT_WHITE,
            bg=BG_DARK,
        )
        title_lbl.pack(side=tk.LEFT)

        self.status_pill = tk.Label(
            header,
            text="● ONLINE / SECURE",
            font=("Segoe UI", 10, "bold"),
            fg=ACCENT_GREEN,
            bg=BG_CARD,
            padx=12,
            pady=4,
        )
        self.status_pill.pack(side=tk.RIGHT)

        # 2. Main Content Notebook / Tabs
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TNotebook", background=BG_DARK, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=BG_CARD,
            foreground=TEXT_MUTED,
            font=("Segoe UI", 10, "bold"),
            padding=[15, 8],
            borderwidth=0,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", ACCENT_BLUE)],
            foreground=[("selected", TEXT_WHITE)],
        )

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=20, pady=10)

        # Tab 1: Code Approval Center
        self.tab_approval = tk.Frame(self.notebook, bg=BG_DARK, padx=10, pady=10)
        self.notebook.add(self.tab_approval, text="🛡️ Code Approvals")
        self._build_approval_tab()

        # Tab 2: Active Timers & Tasks
        self.tab_timers = tk.Frame(self.notebook, bg=BG_DARK, padx=10, pady=10)
        self.notebook.add(self.tab_timers, text="⏱️ Active Timers")
        self._build_timers_tab()

        # Tab 3: Security Audit Log
        self.tab_audit = tk.Frame(self.notebook, bg=BG_DARK, padx=10, pady=10)
        self.notebook.add(self.tab_audit, text="📋 Audit Log")
        self._build_audit_tab()

    def _build_approval_tab(self):
        self.card_frame = tk.Frame(self.tab_approval, bg=BG_CARD, padx=20, pady=20)
        self.card_frame.pack(fill=tk.BOTH, expand=True)

        self.no_approval_lbl = tk.Label(
            self.card_frame,
            text="✨ No pending approvals.\nJarvis is running safely within sandbox bounds.",
            font=("Segoe UI", 12),
            fg=TEXT_MUTED,
            bg=BG_CARD,
        )
        self.no_approval_lbl.pack(expand=True)

        # Interactive card content (hidden by default)
        self.approval_content = tk.Frame(self.card_frame, bg=BG_CARD)

        self.task_lbl = tk.Label(
            self.approval_content,
            text="",
            font=("Segoe UI", 12, "bold"),
            fg=TEXT_WHITE,
            bg=BG_CARD,
            anchor="w",
        )
        self.task_lbl.pack(fill=tk.X, pady=(0, 5))

        self.details_lbl = tk.Label(
            self.approval_content,
            text="",
            font=("Segoe UI", 9),
            fg=TEXT_MUTED,
            bg=BG_CARD,
            anchor="w",
            justify=tk.LEFT,
        )
        self.details_lbl.pack(fill=tk.X, pady=(0, 10))

        tk.Label(
            self.approval_content,
            text="Proposed Python Sandbox Script:",
            font=("Segoe UI", 10, "bold"),
            fg=ACCENT_BLUE,
            bg=BG_CARD,
            anchor="w",
        ).pack(fill=tk.X)

        self.code_viewer = scrolledtext.ScrolledText(
            self.approval_content,
            height=12,
            bg="#0d1117",
            fg="#c9d1d9",
            insertbackground="white",
            font=("Consolas", 10),
            borderwidth=1,
            relief=tk.FLAT,
        )
        self.code_viewer.pack(fill=tk.BOTH, expand=True, pady=5)

        # Buttons
        btn_frame = tk.Frame(self.approval_content, bg=BG_CARD, pady=10)
        btn_frame.pack(fill=tk.X)

        self.btn_reject = tk.Button(
            btn_frame,
            text="❌ Reject Task",
            font=("Segoe UI", 10, "bold"),
            bg=ACCENT_RED,
            fg=TEXT_WHITE,
            activebackground="#b91c1c",
            activeforeground=TEXT_WHITE,
            relief=tk.FLAT,
            padx=20,
            pady=8,
            cursor="hand2",
            command=self._on_reject,
        )
        self.btn_reject.pack(side=tk.RIGHT, padx=5)

        self.btn_approve = tk.Button(
            btn_frame,
            text="✅ Approve & Execute in Sandbox",
            font=("Segoe UI", 10, "bold"),
            bg=ACCENT_GREEN,
            fg=TEXT_WHITE,
            activebackground="#059669",
            activeforeground=TEXT_WHITE,
            relief=tk.FLAT,
            padx=25,
            pady=8,
            cursor="hand2",
            command=self._on_approve,
        )
        self.btn_approve.pack(side=tk.RIGHT, padx=5)

    def _build_timers_tab(self):
        container = tk.Frame(self.tab_timers, bg=BG_CARD, padx=15, pady=15)
        container.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            container,
            text="Active Verbal Reminders",
            font=("Segoe UI", 12, "bold"),
            fg=TEXT_WHITE,
            bg=BG_CARD,
        ).pack(anchor="w", pady=(0, 10))

        self.timers_list = tk.Listbox(
            container,
            bg="#0d1117",
            fg=TEXT_WHITE,
            font=("Segoe UI", 10),
            selectbackground=ACCENT_BLUE,
            borderwidth=0,
            highlightthickness=0,
        )
        self.timers_list.pack(fill=tk.BOTH, expand=True)

    def _build_audit_tab(self):
        container = tk.Frame(self.tab_audit, bg=BG_CARD, padx=15, pady=15)
        container.pack(fill=tk.BOTH, expand=True)

        header = tk.Frame(container, bg=BG_CARD)
        header.pack(fill=tk.X, pady=(0, 10))

        tk.Label(
            header,
            text="Security & Execution Audit Trail",
            font=("Segoe UI", 12, "bold"),
            fg=TEXT_WHITE,
            bg=BG_CARD,
        ).pack(side=tk.LEFT)

        tk.Button(
            header,
            text="🔄 Refresh",
            font=("Segoe UI", 9),
            bg=BG_DARK,
            fg=TEXT_WHITE,
            relief=tk.FLAT,
            padx=10,
            command=self._refresh_audit,
        ).pack(side=tk.RIGHT)

        self.audit_viewer = scrolledtext.ScrolledText(
            container,
            bg="#0d1117",
            fg=TEXT_MUTED,
            font=("Consolas", 9),
            borderwidth=0,
        )
        self.audit_viewer.pack(fill=tk.BOTH, expand=True)
        self._refresh_audit()

    def _refresh_audit(self):
        audit_file = Path(__file__).resolve().parent / "work" / "audit_log.jsonl"
        self.audit_viewer.delete("1.0", tk.END)
        if audit_file.exists():
            try:
                lines = audit_file.read_text(encoding="utf-8").strip().split("\n")
                for line in reversed(lines[-50:]):
                    data = json.loads(line)
                    fmt = f"[{data.get('timestamp', '')[:19]}] Exit: {data.get('exit_code', 'NA')} | Instruction: {data.get('instruction', '')}\n"
                    self.audit_viewer.insert(tk.END, fmt)
            except Exception as e:
                self.audit_viewer.insert(tk.END, f"Error reading log: {e}\n")
        else:
            self.audit_viewer.insert(tk.END, "No audit logs recorded yet.\n")

    def show_approval_request(self, task_name: str, code: str, packages: list[str], files: list[str], callback: Callable[[bool], None]):
        """Pop up the approval card for Mohamed-Amine to inspect."""
        self._pending_approval = {"task": task_name, "code": code}
        self._approval_callback = callback

        self.no_approval_lbl.pack_forget()
        self.task_lbl.config(text=f"Task: {task_name}")
        details = f"Required Packages: {', '.join(packages) if packages else 'Standard Lib'}\nStaged Files: {', '.join(files) if files else 'None'}"
        self.details_lbl.config(text=details)

        self.code_viewer.delete("1.0", tk.END)
        self.code_viewer.insert(tk.END, code)

        self.approval_content.pack(fill=tk.BOTH, expand=True)
        self.notebook.select(self.tab_approval)
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)
        self.after(500, lambda: self.attributes("-topmost", False))

    def _on_approve(self):
        if self._approval_callback:
            self._approval_callback(True)
        self._clear_approval()

    def _on_reject(self):
        if self._approval_callback:
            self._approval_callback(False)
        self._clear_approval()

    def add_timer_entry(self, reminder_id: str, message: str, due_str: str):
        """Add an active timer to the UI list."""
        self.after(0, lambda: self._safe_add_timer(reminder_id, message, due_str))

    def _safe_add_timer(self, reminder_id: str, message: str, due_str: str):
        display = f"⏳ [{due_str}] {message} (ID: {reminder_id})"
        self.timers_list.insert(tk.END, display)

    def remove_timer_entry(self, reminder_id: str):
        """Remove completed timer from UI list."""
        self.after(0, lambda: self._safe_remove_timer(reminder_id))

    def _safe_remove_timer(self, reminder_id: str):
        for i in range(self.timers_list.size()):
            item = self.timers_list.get(i)
            if f"ID: {reminder_id}" in item:
                self.timers_list.delete(i)
                break

    def _clear_approval(self):
        self.approval_content.pack_forget()
        self.no_approval_lbl.pack(expand=True)
        self._pending_approval = None
        self._approval_callback = None


_ui_instance: JarvisCockpit | None = None


def get_dashboard() -> JarvisCockpit | None:
    return _ui_instance


def launch_dashboard() -> JarvisCockpit:
    """Launch the dashboard in a safe background thread."""
    global _ui_instance
    if _ui_instance is None:
        _ui_instance = JarvisCockpit()
    return _ui_instance


if __name__ == "__main__":
    app = launch_dashboard()
    app.mainloop()
