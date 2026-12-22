"""Cute, sleek, animated Desktop Companion Robot for J.A.R.V.I.S.
- Transparent canvas with sleek rounded cyber-capsule base
- Mini Robot character with reactive states:
    * SLEEP: Floating robot curled softly with closed eye arcs, breathing gently, floating Zzz particles.
    * WORKING: Robot focused, glowing cyber-goggles, animated typing/spark gears, energetic bobbing motion.
    * READY / IDLE: Friendly glowing eyes, gentle floating hover, cute antenna ping.
- Draggable anywhere on screen; click opens Dashboard.
"""
from __future__ import annotations

import json
import math
import os
import sys
import tkinter as tk
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import PHONE_TOKEN
from modules.desktop.hud_renderer import FloatingHudManager

def token() -> str:
    return PHONE_TOKEN

class RobotPet:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title('JARVIS Robot')
        self.root.overrideredirect(True)
        self.root.attributes('-topmost', True)

        # Transparent window background
        # Windows supports transparent color keys
        self.bg_color = '#050a12'
        self.root.configure(bg=self.bg_color)
        try:
            self.root.wm_attributes('-transparentcolor', self.bg_color)
        except Exception:
            pass

        self._drag_origin = None
        self._moved = False
        self._position_file = ROOT / 'work' / 'jarvis-pet-position.json'
        x, y = self._load_position()

        self.w, self.h = 190, 100
        self.root.geometry(f'{self.w}x{self.h}+{x}+{y}')

        self.canvas = tk.Canvas(self.root, width=self.w, height=self.h, bg=self.bg_color, highlightthickness=0)
        self.canvas.pack(fill='both', expand=True)

        self.canvas.bind('<ButtonPress-1>', self._drag_start)
        self.canvas.bind('<B1-Motion>', self._drag_motion)
        self.canvas.bind('<ButtonRelease-1>', self._drag_end)
        self.canvas.bind('<Button-3>', lambda _e: self.root.destroy())

        self.state = 'SLEEP'
        self.task_detail = ''
        self.gaming_mode = False
        self.phase = 0.0
        self.zzz_phase = 0.0
        self.hud = FloatingHudManager(self.root, token_fn=token)

        self.tick()
        self.root.after(1000, self._tick_hud_timers)
        self.root.after(1200, self.poll)
        self.root.mainloop()

    def _load_position(self) -> tuple[int, int]:
        try:
            data = json.loads(self._position_file.read_text(encoding='utf-8'))
            return max(0, int(data.get('x', 30))), max(0, int(data.get('y', 30)))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return 30, 30

    def _save_position(self) -> None:
        try:
            self._position_file.parent.mkdir(parents=True, exist_ok=True)
            self._position_file.write_text(json.dumps({'x': self.root.winfo_x(), 'y': self.root.winfo_y()}), encoding='utf-8')
        except OSError:
            pass

    def _drag_start(self, event) -> None:
        self._drag_origin = (event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y())
        self._moved = False

    def _drag_motion(self, event) -> None:
        if not self._drag_origin:
            return
        ox, oy, wx, wy = self._drag_origin
        dx, dy = event.x_root - ox, event.y_root - oy
        if abs(dx) > 3 or abs(dy) > 3:
            self._moved = True
        self.root.geometry(f'+{max(0, wx + dx)}+{max(0, wy + dy)}')

    def _drag_end(self, _event) -> None:
        if self._drag_origin:
            self._save_position()
        if not self._moved:
            self._open_dashboard()
        self._drag_origin = None

    def _open_dashboard(self) -> None:
        import subprocess
        launcher = ROOT / 'open_jarvis_dashboard.pyw'
        pyw = ROOT / '.venv' / 'Scripts' / 'pythonw.exe'
        if not pyw.exists():
            pyw = ROOT / '.venv' / 'Scripts' / 'python.exe'
        subprocess.Popen([str(pyw), str(launcher)], cwd=ROOT)

    def _tick_hud_timers(self) -> None:
        try:
            self.hud.tick_timers()
        except Exception:
            pass
        self.root.after(1000, self._tick_hud_timers)

    def poll(self) -> None:
        try:
            req = Request('http://127.0.0.1:8765/api/hud/state', headers={'X-Jarvis-Token': token()})
            with urlopen(req, timeout=1.5) as response:
                data = json.loads(response.read().decode('utf-8'))

            self.gaming_mode = bool(data.get('gaming_mode', False))
            active_task = str(data.get('active_task') or '').strip()
            if active_task:
                self.state = 'WORKING'
                self.task_detail = active_task[:24]
            else:
                self.state = 'READY'
                self.task_detail = ''

            self.hud.sync(
                gaming_mode=self.gaming_mode,
                hud_enabled=bool(data.get('hud_enabled', True)),
                cards=data.get('cards') or [],
                pending_approvals=data.get('pending_approvals') or [],
            )
        except Exception:
            self.state = 'SLEEP'
            self.task_detail = ''

        # Slow down polling in Gaming Mode so Valorant FPS stays untouched
        self.root.after(5000 if self.gaming_mode else 1500, self.poll)

    def draw_rounded_pill(self, x1, y1, x2, y2, r, fill, outline, width=1):
        points = [
            x1 + r, y1,
            x2 - r, y1,
            x2, y1,
            x2, y1 + r,
            x2, y2 - r,
            x2, y2,
            x2 - r, y2,
            x1 + r, y2,
            x1, y2,
            x1, y2 - r,
            x1, y1 + r,
            x1, y1
        ]
        return self.canvas.create_polygon(points, fill=fill, outline=outline, width=width, smooth=True)

    def tick(self) -> None:
        self.phase = (self.phase + 0.05) % (math.tau)
        self.zzz_phase = (self.zzz_phase + 0.03) % (math.tau)
        self.canvas.delete('all')

        # Hover bobbing calculation
        bob = math.sin(self.phase * 1.5) * 3 if self.state != 'WORKING' else math.sin(self.phase * 4.0) * 2

        # Color palette
        accent_color = {
            'WORKING': '#54d9ff',   # Neon Cyan
            'READY':   '#52d99a',   # Cyber Green
            'SLEEP':   '#647b94'    # Soft Slate Blue
        }.get(self.state, '#647b94')

        # 1. Background Capsule (Sleek Glassmorphic Pill)
        self.draw_rounded_pill(4, 12, 186, 88, 16, fill='#0d1624', outline='#1e3247', width=1)
        self.canvas.create_line(24, 13, 166, 13, fill='#2a4461', width=1) # subtle top rim highlight

        # 2. Robot Character Position (Centered left: cx=44, cy=50)
        cx = 44
        cy = 50 + bob

        # Robot Shadows
        self.canvas.create_oval(cx - 20, 78, cx + 20, 84, fill='#070c14', outline='')

        # Antenna
        ant_top_y = cy - 28
        self.canvas.create_line(cx, cy - 16, cx, ant_top_y, fill='#2c4159', width=2)
        # Antenna bulb glows when awake / working
        bulb_glow = accent_color if self.state != 'SLEEP' else '#3d5269'
        self.canvas.create_oval(cx - 3, ant_top_y - 3, cx + 3, ant_top_y + 3, fill=bulb_glow, outline='')

        # Robot Head (Cute rounded squircle)
        head_w, head_h = 32, 24
        self.draw_rounded_pill(cx - head_w//2, cy - head_h//2, cx + head_w//2, cy + head_h//2, 8, fill='#162538', outline='#2c4159', width=1)

        # Robot Ears / Side bolts
        self.canvas.create_rectangle(cx - head_w//2 - 2, cy - 4, cx - head_w//2, cy + 4, fill=accent_color, outline='')
        self.canvas.create_rectangle(cx + head_w//2, cy - 4, cx + head_w//2 + 2, cy + 4, fill=accent_color, outline='')

        # Robot Visor / Screen
        vx1, vy1, vx2, vy2 = cx - 11, cy - 6, cx + 11, cy + 6
        self.canvas.create_rectangle(vx1, vy1, vx2, vy2, fill='#080e18', outline='#1a2d42', width=1)

        # Reactive Face / Eyes
        if self.state == 'SLEEP':
            # Soft closed eye curves (sleeping peacefully)
            self.canvas.create_arc(cx - 8, cy - 3, cx - 2, cy + 3, start=0, extent=-180, style='arc', outline='#506782', width=2)
            self.canvas.create_arc(cx + 2, cy - 3, cx + 8, cy + 3, start=0, extent=-180, style='arc', outline='#506782', width=2)

            # Floating Zzz particles
            z_offset = (self.phase * 8) % 35
            z1_x, z1_y = cx + 18 + z_offset*0.4, cy - 12 - z_offset*0.8
            z2_x, z2_y = cx + 24 + z_offset*0.3, cy - 22 - z_offset*0.9
            if z_offset < 30:
                self.canvas.create_text(z1_x, z1_y, text='z', fill='#506782', font=('Segoe UI', 8, 'bold'))
            if z_offset < 25:
                self.canvas.create_text(z2_x, z2_y, text='Z', fill='#6e8ba8', font=('Segoe UI', 10, 'bold'))

        elif self.state == 'WORKING':
            # Focused cyber goggles / scanning eye line + typing arms
            scan_x = cx + math.sin(self.phase * 5.0) * 6
            self.canvas.create_line(cx - 8, cy, cx + 8, cy, fill='#1b3754', width=3)
            self.canvas.create_oval(scan_x - 3, cy - 2, scan_x + 3, cy + 2, fill='#54d9ff', outline='')

            # Hardworking little mechanical arms typing rapidly
            arm_swing = math.sin(self.phase * 8.0) * 4
            self.canvas.create_line(cx - 10, cy + 12, cx - 4, cy + 16 + arm_swing, fill='#54d9ff', width=2)
            self.canvas.create_line(cx + 10, cy + 12, cx + 4, cy + 16 - arm_swing, fill='#54d9ff', width=2)

            # Mini gear / sparks above head
            spark_rot = self.phase * 4.0
            sp_x = cx + 18
            sp_y = cy - 14
            self.canvas.create_text(sp_x, sp_y, text='⚙', fill='#54d9ff', font=('Segoe UI', 10))

        else: # READY / AWAKE
            # Happy open glowing cyan/green eyes
            blink = 1 if (int(self.phase * 10) % 40) != 0 else 0
            if blink:
                self.canvas.create_oval(cx - 7, cy - 3, cx - 3, cy + 3, fill='#52d99a', outline='')
                self.canvas.create_oval(cx + 3, cy - 3, cx + 7, cy + 3, fill='#52d99a', outline='')
            else:
                self.canvas.create_line(cx - 7, cy, cx - 3, cy, fill='#52d99a', width=2)
                self.canvas.create_line(cx + 3, cy, cx + 7, cy, fill='#52d99a', width=2)

        # 3. Text & Info Panel (Right side: x=72)
        tx = 74
        self.canvas.create_text(tx, 32, text='J.A.R.V.I.S.', fill='#edf4fb', anchor='w', font=('Segoe UI', 10, 'bold'))

        status_text = {
            'WORKING': 'Working on task...',
            'READY':   'Jarvis Ready',
            'SLEEP':   'Jarvis Sleeping'
        }.get(self.state, self.state)

        self.canvas.create_text(tx, 49, text=status_text, fill=accent_color, anchor='w', font=('Segoe UI', 8, 'bold'))

        sub_desc = self.task_detail if self.state == 'WORKING' else ('Click to open dashboard' if self.state == 'READY' else 'Zzz · Idle')
        self.canvas.create_text(tx, 66, text=sub_desc, fill='#6c829c', anchor='w', font=('Segoe UI', 7))

        # Pause 60fps pet animation during Gaming Mode to protect Valorant FPS
        self.root.after(1200 if self.gaming_mode else 16, self.tick)

if __name__ == '__main__':
    RobotPet()
