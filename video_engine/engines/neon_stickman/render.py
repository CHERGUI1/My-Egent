import numpy as np, cv2, math, subprocess, sys, os
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

# Arabic text reshaping (no libraqm needed on Windows)
try:
    import arabic_reshaper
    from bidi.algorithm import get_display as bidi_display
    _HAS_ARABIC = True
except ImportError:
    _HAS_ARABIC = False

def _prep_arabic(txt):
    """Reshape and apply BiDi so Arabic renders correctly without libraqm."""
    if not _HAS_ARABIC:
        return txt
    reshaped = arabic_reshaper.reshape(txt)
    return bidi_display(reshaped)

W, H, FPS = 1080, 1920, 30

def _find_file(names, dirs, exts=None):
    for d in dirs:
        if not os.path.isdir(d): continue
        for f in sorted(os.listdir(d)):
            if (names and f.lower() in names) or (exts and f.lower().endswith(exts)):
                return os.path.join(d, f)
    return None

_DIRS = [
    os.path.dirname(os.path.abspath(__file__)),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), 'public'),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'athar_remotion', 'public'),
    'C:\\Windows\\Fonts',
]

# Audio file: accept from command line or discover automatically
if len(sys.argv) > 2 and os.path.isfile(sys.argv[2]):
    AUDIO = sys.argv[2]
else:
    AUDIO = _find_file(None, _DIRS, exts=('.mp3', '.wav', '.m4a')) or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'voix.mp3')

# Font: Cairo-Bold if present, otherwise Arial Bold or Tahoma Bold in Windows
FONT = _find_file(['cairo-bold.ttf', 'cairo.ttf'], _DIRS) or 'C:\\Windows\\Fonts\\arialbd.ttf'
if not os.path.isfile(FONT):
    FONT = 'C:\\Windows\\Fonts\\tahomabd.ttf'

if os.path.isfile(AUDIO):
    DUR_OUT = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=nw=1:nk=1', AUDIO],
                             capture_output=True, text=True).stdout.strip()
    try:
        DUR = float(DUR_OUT)
    except Exception:
        DUR = 42.0
else:
    DUR = 42.0

NF = int(math.ceil(DUR * FPS))
print('AUDIO:', AUDIO, '| FONT:', FONT, '| DUR:', DUR, '| NF:', NF, flush=True)

def hx(s): return tuple(int(s[i:i+2], 16) for i in (1, 3, 5))
CYAN = hx('#38BDF8'); PINK = hx('#FF2A5F'); GOLD = hx('#FBBF24'); WHITE = (235, 246, 255)
T = [0, 4.35, 14.93, 24.41, 30.04]
ACCENT = [PINK, CYAN, GOLD, PINK, CYAN]
TITLES = ['علاش دماغك كيعيا؟', 'إرهاق اتخاذ القرار', '30,000 قرار فاليوم', 'نفاد طاقة التركيز', 'الحل: التخطيط المسبق']
EXPR = ['tired', 'tired', 'stress', 'dead', 'ok']
CHECKS = [33.0, 35.4, 37.9, 40.0]

# --- Dynamic config override from CLI --config <path> ---
import json
for _idx, _arg in enumerate(sys.argv):
    if _arg == '--config' and _idx + 1 < len(sys.argv):
        _cfg_file = sys.argv[_idx + 1]
        if os.path.isfile(_cfg_file):
            try:
                with open(_cfg_file, 'r', encoding='utf-8') as _cf:
                    _data = json.load(_cf)
                if 'titles' in _data and _data['titles']:
                    TITLES = _data['titles']
                if 'times' in _data and _data['times']:
                    T = [float(x) for x in _data['times']]
                if 'expressions' in _data and _data['expressions']:
                    EXPR = _data['expressions']
                if 'checks' in _data and _data['checks']:
                    CHECKS = [float(x) for x in _data['checks']]
                # Ensure ACCENT and EXPR match length of TITLES
                while len(ACCENT) < len(TITLES):
                    ACCENT.append(CYAN)
                while len(EXPR) < len(TITLES):
                    EXPR.append('ok')
                while len(T) < len(TITLES):
                    T.append(T[-1] + 5.0)
                print(f"[neon_stickman] Loaded dynamic config from {_cfg_file} with {len(TITLES)} scenes", flush=True)
            except Exception as _e:
                print(f"[neon_stickman] Config load error: {_e}", flush=True)

def clamp(x, a=0.0, b=1.0): return max(a, min(b, x))
def smooth(x): x = clamp(x); return x * x * (3 - 2 * x)
def lerp(a, b, u): return a + (b - a) * u
def mix(c1, c2, u): return tuple(lerp(c1[i], c2[i], u) for i in range(3))
def out_back(x):
    x = clamp(x); c1 = 1.70158; c3 = c1 + 1
    return 1 + c3 * (x - 1) ** 3 + c1 * (x - 1) ** 2
def fade(t, a, b, d=0.3):
    return smooth((t - a) / d) * (1 - smooth((t - b) / d))
def scene_idx(t): return sum(1 for b in T[1:] if t >= b)
def blend(vals, t):
    i = scene_idx(t)
    if i == 0: return np.array(vals[0], float)
    u = smooth((t - T[i]) / 0.55)
    return lerp(np.array(vals[i - 1], float), np.array(vals[i], float), u)

# ---------- audio envelope ----------
def audio_env():
    if not os.path.isfile(AUDIO):
        return np.zeros(int(DUR * FPS), dtype=np.float32)
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', AUDIO, '-f', 'f32le', '-ac', '1', '-ar', '22050', '-'],
                         capture_output=True).stdout
    a = np.frombuffer(raw, np.float32)
    hop = 22050 // FPS
    if len(a) < hop:
        return np.zeros(int(DUR * FPS), dtype=np.float32)
    n = len(a) // hop
    r = np.sqrt((a[:n * hop].reshape(n, hop) ** 2).mean(1))
    r = r / (np.percentile(r, 95) + 1e-6)
    r = np.clip(r, 0, 1.2)
    s = np.zeros_like(r); v = 0
    for i, x in enumerate(r):
        v = v * 0.6 + x * 0.4; s[i] = v
    return np.clip(s, 0, 1)

ENV = audio_env()
def env(t):
    if len(ENV) == 0: return 0.5
    i = int(t * FPS)
    return float(ENV[min(i, len(ENV) - 1)])

# ---------- text ----------
_font_cache = {}; _mask_cache = {}
def font(sz):
    if sz not in _font_cache: _font_cache[sz] = ImageFont.truetype(FONT, sz)
    return _font_cache[sz]

def text_mask(txt, sz, rtl=False):
    key = (txt, sz, rtl)
    if key in _mask_cache: return _mask_cache[key]
    # On Windows without libraqm, use arabic_reshaper + bidi for Arabic RTL
    display_txt = _prep_arabic(txt) if rtl else txt
    f = font(sz)
    bb = f.getbbox(display_txt)
    w = bb[2] - bb[0] + 8; h = bb[3] - bb[1] + 8
    im = Image.new('L', (w, h), 0)
    ImageDraw.Draw(im).text((4 - bb[0], 4 - bb[1]), display_txt, font=f, fill=255)
    m = np.asarray(im, np.float32) / 255.0
    if len(_mask_cache) > 400: _mask_cache.clear()
    _mask_cache[key] = m
    return m

def add_mask(N, m, x, y, col, a=1.0):
    h, w = m.shape; x0 = max(0, x); y0 = max(0, y); x1 = min(W, x + w); y1 = min(H, y + h)
    if x1 <= x0 or y1 <= y0 or a <= 0: return
    mm = m[y0 - y:y1 - y, x0 - x:x1 - x]
    roi = N[y0:y1, x0:x1].astype(np.float32) + mm[..., None] * np.array(col, np.float32) * a
    N[y0:y1, x0:x1] = np.clip(roi, 0, 255).astype(np.uint8)

def put_text(N, txt, sz, cx, top, col, a=1.0, rtl=False):
    m = text_mask(txt, sz, rtl)
    add_mask(N, m, int(cx - m.shape[1] / 2), int(top), col, a)
    return m.shape

# ---------- drawing helpers (RGB, additive neon layer N) ----------
def sh(pts): return np.round(np.array(pts, np.float64) * 16).astype(np.int32)
def tube(N, pts, col, th, a=1.0, closed=False, halo=True):
    if a <= 0.01: return
    arr = sh(pts).reshape(-1, 1, 2)
    c1 = tuple(int(v * a * 0.15) for v in col)
    c2 = tuple(int(min(255, (v * 0.8 + 255 * 0.2) * a)) for v in col)
    if halo: cv2.polylines(N, [arr], closed, c1, max(1, int(th * 2.4)), cv2.LINE_AA, 4)
    cv2.polylines(N, [arr], closed, c2, max(1, int(th)), cv2.LINE_AA, 4)

def circ(N, c, r, col, th, a=1.0, fill=False):
    if a <= 0.01 or r <= 0: return
    cc = (int(round(c[0] * 16)), int(round(c[1] * 16)))
    rr = int(round(r * 16))
    c1 = tuple(int(v * a * 0.15) for v in col)
    c2 = tuple(int(min(255, (v * 0.8 + 255 * 0.2) * a)) for v in col)
    if fill:
        cv2.circle(N, cc, int(rr * 1.5), c1, -1, cv2.LINE_AA, 4)
        cv2.circle(N, cc, rr, c2, -1, cv2.LINE_AA, 4)
    else:
        cv2.circle(N, cc, rr, c1, max(1, int(th * 2.4)), cv2.LINE_AA, 4)
        cv2.circle(N, cc, rr, c2, max(1, int(th)), cv2.LINE_AA, 4)

def rrect_pts(x0, y0, x1, y1, r, n=8):
    pts = []
    for (cx, cy, a0) in [(x1 - r, y0 + r, -90), (x1 - r, y1 - r, 0), (x0 + r, y1 - r, 90), (x0 + r, y0 + r, 180)]:
        for k in range(n + 1):
            a = math.radians(a0 + 90 * k / n)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts

def fill_poly_blend(base, pts, col, alpha):
    p = np.array(pts); x0 = max(0, int(p[:, 0].min()) - 2); x1 = min(W, int(p[:, 0].max()) + 3)
    y0 = max(0, int(p[:, 1].min()) - 2); y1 = min(H, int(p[:, 1].max()) + 3)
    if x1 <= x0 or y1 <= y0: return
    m = np.zeros((y1 - y0, x1 - x0), np.uint8)
    cv2.fillPoly(m, [sh(p - np.array([x0, y0])).reshape(-1, 1, 2)], 255, cv2.LINE_AA, 4)
    mf = (m.astype(np.float32) / 255.0 * alpha)[..., None]
    roi = base[y0:y1, x0:x1].astype(np.float32)
    base[y0:y1, x0:x1] = (roi * (1 - mf) + np.array(col, np.float32) * mf).astype(np.uint8)

def rot(dx, dy, ang):
    ca, sa = math.cos(math.radians(ang)), math.sin(math.radians(ang))
    return dx * ca - dy * sa, dx * sa + dy * ca

# ---------- background ----------
yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
vig = 1 - 0.55 * np.clip(((xx - W / 2) / (W * 0.75)) ** 2 + ((yy - H * 0.5) / (H * 0.7)) ** 2, 0, 1)
BG = np.zeros((H, W, 3), np.float32)
grad = (yy / H)
BG[..., 0] = (7 + 8 * (1 - grad)) * vig
BG[..., 1] = (9 + 14 * (1 - grad)) * vig
BG[..., 2] = (22 + 26 * (1 - grad)) * vig
BG = BG.astype(np.uint8)
REDV = np.zeros((H, W, 3), np.uint8)
edge = np.clip(((xx - W / 2) / (W * 0.5)) ** 2 + ((yy - H * 0.5) / (H * 0.5)) ** 2, 0, 1.5) ** 1.6
REDV[..., 0] = np.clip(edge * 55, 0, 255).astype(np.uint8)
REDV[..., 1] = np.clip(edge * 8, 0, 255).astype(np.uint8)
REDV[..., 2] = np.clip(edge * 25, 0, 255).astype(np.uint8)

def danger(t):
    return smooth((t - 24.41) / 1.0) * (1 - smooth((t - 29.8) / 1.2))

def draw_grid(base, t, e, dg):
    pulse = 0.6 + 0.25 * math.sin(2 * math.pi * t / 2.6) + 0.35 * e
    col = mix((20, 58, 98), (110, 28, 52), dg)
    col = tuple(int(v * pulse) for v in col)
    step = 90
    ox = (t * 16) % step; oy = (t * 46) % step
    for k in range(-1, W // step + 2):
        x = k * step + ox
        cv2.line(base, (int(x * 16), 0), (int(x * 16), H * 16), col, 1, cv2.LINE_AA, 4)
    for k in range(-1, H // step + 2):
        y = k * step + oy
        cv2.line(base, (0, int(y * 16)), (W * 16, int(y * 16)), col, 1, cv2.LINE_AA, 4)
    # scan band
    sy = (t * 220) % (H + 400) - 200
    for k in range(-60, 61, 6):
        a = max(0, 1 - abs(k) / 60) * 0.5 * pulse
        c = tuple(int(v * a) for v in mix(CYAN, PINK, dg))
        y = int(sy + k)
        if 0 <= y < H:
            roi = base[y, :, :].astype(np.int16) + np.array(c, np.int16) // 3
            base[y, :, :] = np.clip(roi, 0, 255).astype(np.uint8)

# ---------- stickman ----------
POSES = [
    [5, 20, -8, -4, 8, 5, -6, -3, 6, 3],
    [2, -10, -15, -5, 105, 125, -6, -3, 6, 3],
    [-3, 0, -125, -155, 125, 155, -10, -5, 10, 5],
    [40, 38, 28, 14, 38, 20, 8, -8, 14, -4],
    [-2, -4, -35, 25, 95, 88, -6, -3, 6, 3],
]
LAYOUT = [(540, 1.0, 1330), (265, 0.78, 1300), (265, 0.78, 1300), (265, 0.78, 1300), (300, 0.8, 1300)]

def face(N, c, r, ang, expr, a, t):
    def P(dx, dy):
        x, y = rot(dx, dy, ang); return (c[0] + x * r, c[1] + y * r)
    th = max(2, r * 0.13)
    blink = (t % 3.2) < 0.12 and expr in ('ok',)
    for sx in (-0.4, 0.4):
        if expr == 'tired':
            tube(N, [P(sx - .2, -.1), P(sx + .2, -.1)], WHITE, th, a, halo=False)
            tube(N, [P(sx - .2, .06), P(sx, .13), P(sx + .2, .06)], WHITE, th * .6, a * .6, halo=False)
        elif expr == 'stress':
            circ(N, P(sx, -.05), r * .13, WHITE, th * .8, a, False)
            tube(N, [P(sx - sx * 0 - .25 * (1 if sx > 0 else -1), -.38), P(sx + .15 * (1 if sx > 0 else -1), -.26)], WHITE, th * .8, a, halo=False)
        elif expr == 'dead':
            d = .14; q = P(sx, -.02)
            tube(N, [P(sx - d, -.02 - d), P(sx + d, -.02 + d)], WHITE, th, a, halo=False)
            tube(N, [P(sx - d, -.02 + d), P(sx + d, -.02 - d)], WHITE, th, a, halo=False)
        else:
            if blink: tube(N, [P(sx - .2, -.02), P(sx + .2, -.02)], WHITE, th, a, halo=False)
            else: tube(N, [P(sx - .2, .02), P(sx, -.18), P(sx + .2, .02)], WHITE, th, a, halo=False)
    if expr == 'tired':
        tube(N, [P(-.25, .5), P(0, .45), P(.25, .52)], WHITE, th, a, halo=False)
    elif expr == 'stress':
        tube(N, [P(-.3, .5), P(-.15, .42), P(0, .5), P(.15, .42), P(.3, .5)], WHITE, th, a, halo=False)
    elif expr == 'dead':
        tube(N, [P(-.28, .48), P(.28, .48)], WHITE, th, a, halo=False)
    else:
        tube(N, [P(.4 * u / 10, .5 - .2 * (u / 10) ** 2) for u in range(-10, 11)], WHITE, th, a, halo=False)

def stickman(N, t, cx, s, ground, pose, color, expr, picks=None):
    lean, head, aLu, aLl, aRu, aRl, lLu, lLl, rLu, rLl = pose
    lean += 1.5 * math.sin(2 * math.pi * 0.35 * t)
    head += 2.0 * math.sin(2 * math.pi * 0.5 * t + 1)
    thigh = 125 * s; shin = 125 * s; torso = 170 * s; upper = 95 * s; lower = 92 * s; hr = 46 * s
    d = lambda a: (math.sin(math.radians(a)), math.cos(math.radians(a)))
    ext = lambda u, l: thigh * math.cos(math.radians(u)) + shin * math.cos(math.radians(l))
    hip = (cx, ground - max(ext(lLu, lLl), ext(rLu, rLl)))
    up = (math.sin(math.radians(lean)), -math.cos(math.radians(lean)))
    neck = (hip[0] + torso * up[0], hip[1] + torso * up[1])
    sho = (hip[0] + .88 * torso * up[0], hip[1] + .88 * torso * up[1])
    ha = lean + head
    hc = (neck[0] + (hr + 3 * s) * math.sin(math.radians(ha)), neck[1] - (hr + 3 * s) * math.cos(math.radians(ha)))
    th = 12 * s
    for (u, l) in ((lLu, lLl), (rLu, rLl)):
        k = (hip[0] + thigh * d(u)[0], hip[1] + thigh * d(u)[1])
        f = (k[0] + shin * d(l)[0], k[1] + shin * d(l)[1])
        tube(N, [hip, k, f], color, th)
    tube(N, [hip, neck], color, th)
    hands = []
    for (u, l) in ((aLu, aLl), (aRu, aRl)):
        e = (sho[0] + upper * d(u)[0], sho[1] + upper * d(u)[1])
        h = (e[0] + lower * d(l)[0], e[1] + lower * d(l)[1])
        tube(N, [sho, e, h], color, th)
        circ(N, h, 6 * s, color, 1, 1.0, True)
        hands.append(h)
    circ(N, hc, hr, color, th * .95)
    face(N, hc, hr, ha, expr, 1.0, t)
    return dict(hip=hip, neck=neck, head=hc, hr=hr, hands=hands)

def pose_at(t):
    i = scene_idx(t)
    p = blend(POSES, t)
    if i == 2:
        w = 8 * math.sin(2 * math.pi * 3.0 * t)
        p[3] += w; p[5] -= w
    if i == 4:
        for tc in CHECKS:
            p[5] += 24 * math.exp(-((t - tc) / 0.16) ** 2)
    if i == 3:
        p[0] += 2 * math.sin(2 * math.pi * 0.6 * t)
    return p

# ---------- brain ----------
rng = np.random.RandomState(11)
def _inlobe(p, shrink=1.0):
    x, y = p
    return any(((x - c) / (92 * shrink)) ** 2 + (y / (108 * shrink)) ** 2 <= 1 for c in (-60, 60))

NODES = []
tries = 0
while len(NODES) < 32 and tries < 6000:
    tries += 1
    p = (rng.uniform(-152, 152), rng.uniform(-108, 108))
    if _inlobe(p, .92) and all(math.hypot(p[0] - q[0], p[1] - q[1]) > 30 for q in NODES): NODES.append(p)
EDGES = [(i, j) for i in range(len(NODES)) for j in range(i + 1, len(NODES))
         if math.hypot(NODES[i][0] - NODES[j][0], NODES[i][1] - NODES[j][1]) < 62]
RANK = rng.permutation(len(NODES))
OUTLINE = []
for c, other in ((-60, 60), (60, -60)):
    run = []
    for k in range(0, 121):
        a = 2 * math.pi * k / 120
        p = (c + 92 * math.cos(a), 108 * math.sin(a))
        if ((p[0] - other) / 92) ** 2 + (p[1] / 108) ** 2 < 0.98:
            if len(run) > 1: OUTLINE.append(run)
            run = []
        else: run.append(p)
    if len(run) > 1: OUTLINE.append(run)
FISSURE = [(0, -100), (6, -60), (-5, -20), (5, 20), (-4, 60), (0, 98)]

def brain(N, cx, cy, sc, t, col, alive, a, e):
    if a <= 0.01: return
    tr = lambda p: (cx + p[0] * sc, cy + p[1] * sc)
    for run in OUTLINE: tube(N, [tr(p) for p in run], col, 5 * sc + 1, a * (0.55 + 0.45 * alive))
    tube(N, [tr(p) for p in FISSURE], col, 2.5 * sc + 1, a * .55 * (0.4 + .6 * alive), halo=False)
    tube(N, [tr((20, 104)), tr((30, 150))], col, 5 * sc + 1, a * .6)
    vis = [RANK[i] / len(NODES) < alive for i in range(len(NODES))]
    for (i, j) in EDGES:
        if vis[i] and vis[j]:
            ph = (t * 1.1 + (i * 0.37)) % 1.0
            fl = 0.30 + 0.35 * max(0, math.sin(2 * math.pi * ph)) + 0.3 * e
            cv2.line(N, tuple(int(v * 16) for v in tr(NODES[i])), tuple(int(v * 16) for v in tr(NODES[j])),
                     tuple(int(v * fl * a) for v in col), 1, cv2.LINE_AA, 4)
    for i, p in enumerate(NODES):
        if not vis[i]: continue
        ph = (t * 0.9 + i * 0.173) % 1.0
        r = (4.5 + 3.5 * (0.5 + 0.5 * math.sin(2 * math.pi * ph)) + 3 * e) * sc
        circ(N, tr(p), r, col, 1, a, True)

# ---------- gauge ----------
def gcol(v):
    if v >= 50: return CYAN
    if v >= 38: return mix(CYAN, GOLD, (50 - v) / 12)
    if v >= 14: return GOLD
    if v >= 6: return mix(GOLD, PINK, (14 - v) / 8)
    return PINK

GKEYS = [(0, 0), (4.9, 0), (6.6, 100), (15.0, 100), (16.0, 86), (17.2, 70), (18.4, 55), (19.8, 42), (21.8, 36),
         (24.2, 25), (24.41, 25), (27.6, 6), (29.0, 5), (32.9, 5), (33.9, 25), (35.3, 25), (36.2, 45), (37.8, 45),
         (38.7, 65), (39.9, 65), (41.0, 85), (99, 85)]

def gval(t):
    for k in range(len(GKEYS) - 1):
        (t0, v0), (t1, v1) = GKEYS[k], GKEYS[k + 1]
        if t0 <= t < t1: return lerp(v0, v1, smooth((t - t0) / (t1 - t0)))
    return GKEYS[-1][1]

GX = 900; GY0 = 600; GY1 = 1300; GW = 100
def gauge(N, base, t, a, e):
    v = gval(t)
    col = gcol(v)
    pts = rrect_pts(GX - GW / 2, GY0, GX + GW / 2, GY1, 22)
    fill_poly_blend(base, pts, (6, 10, 24), 0.85 * a)
    fh = (GY1 - GY0 - 16) * v / 100.0
    if fh > 2:
        x0 = int(GX - GW / 2 + 8); x1 = int(GX + GW / 2 - 8); y1 = int(GY1 - 8); y0 = int(y1 - fh)
        g = np.linspace(0.95, 0.45, y1 - y0)[:, None, None]
        arr = (np.array(col, np.float32)[None, None, :] * g * a * (0.85 + 0.15 * math.sin(t * 5))).astype(np.uint8)
        N[y0:y1, x0:x1] = np.maximum(N[y0:y1, x0:x1], arr)
        cv2.line(N, (x0 * 16, y0 * 16), (x1 * 16, y0 * 16), tuple(int(min(255, c * .6 + 150) * a) for c in col), 4, cv2.LINE_AA, 4)
    for k in range(1, 10):
        y = GY1 - 8 - (GY1 - GY0 - 16) * k / 10.0
        cv2.line(N, (int((GX - GW / 2 + 8) * 16), int(y * 16)), (int((GX + GW / 2 - 8) * 16), int(y * 16)), (0, 0, 0), 3, cv2.LINE_AA, 4)
    tube(N, pts, col, 4, a, closed=True)
    put_text(N, 'MENTAL ENERGY', 34, GX - 20, 500, mix(CYAN, WHITE, .3), a * .9)
    put_text(N, f'{int(round(v))}%', 70, GX, 1340, col, a)

# ---------- icons ----------
def icon_shirt(N, c, u, col, a, t):
    k = u / 40.0
    pts = [(-22, -30), (-10, -30), (0, -22), (10, -30), (22, -30), (42, -10), (30, 6), (20, -2), (20, 36), (-20, 36), (-20, -2), (-30, 6), (-42, -10)]
    tube(N, [(c[0] + x * k, c[1] + y * k) for x, y in pts], col, 4 * k + 1, a, closed=True)
def icon_food(N, c, u, col, a, t):
    k = u / 40.0
    circ(N, c, 26 * k, col, 4 * k + 1, a); circ(N, c, 15 * k, col, 3 * k + 1, a * .7)
    for x in (-56, -48, -40): tube(N, [(c[0] + x * k, c[1] - 32 * k), (c[0] + x * k, c[1] - 6 * k)], col, 3 * k + 1, a, halo=False)
    tube(N, [(c[0] - 56 * k, c[1] - 6 * k), (c[0] - 48 * k, c[1] + 2 * k), (c[0] - 40 * k, c[1] - 6 * k)], col, 3 * k + 1, a, halo=False)
    tube(N, [(c[0] - 48 * k, c[1] + 2 * k), (c[0] - 48 * k, c[1] + 34 * k)], col, 3 * k + 1, a, halo=False)
    tube(N, [(c[0] + 48 * k, c[1] - 32 * k), (c[0] + 58 * k, c[1] - 18 * k), (c[0] + 58 * k, c[1] + 2 * k), (c[0] + 48 * k, c[1] + 2 * k), (c[0] + 48 * k, c[1] + 34 * k)], col, 3 * k + 1, a, halo=False)
def icon_phone(N, c, u, col, a, t):
    k = u / 40.0
    tube(N, rrect_pts(c[0] - 22 * k, c[1] - 38 * k, c[0] + 22 * k, c[1] + 38 * k, 8 * k), col, 4 * k + 1, a, closed=True)
    tube(N, [(c[0] - 6 * k, c[1] - 28 * k), (c[0] + 6 * k, c[1] - 28 * k)], col, 2 * k + 1, a, halo=False)
    circ(N, (c[0], c[1] + 30 * k), 3 * k, col, 1, a, True)
    circ(N, (c[0] + 20 * k, c[1] - 36 * k), (6 + 2 * math.sin(t * 8)) * k, PINK, 1, a, True)
def icon_clock(N, c, u, col, a, t):
    k = u / 40.0
    circ(N, c, 34 * k, col, 4 * k + 1, a)
    for i in range(4):
        ang = i * math.pi / 2
        tube(N, [(c[0] + 28 * k * math.sin(ang), c[1] - 28 * k * math.cos(ang)), (c[0] + 33 * k * math.sin(ang), c[1] - 33 * k * math.cos(ang))], col, 2 * k + 1, a, halo=False)
    am = t * 2 * math.pi / 1.4; ah = am / 12
    tube(N, [c, (c[0] + 26 * k * math.sin(am), c[1] - 26 * k * math.cos(am))], col, 2.5 * k + 1, a, halo=False)
    tube(N, [c, (c[0] + 16 * k * math.sin(ah), c[1] - 16 * k * math.cos(ah))], col, 3.5 * k + 1, a, halo=False)

ICONS = [(icon_shirt, (95, 830), 15.55, CYAN), (icon_food, (448, 810), 16.65, GOLD),
         (icon_phone, (92, 1075), 17.75, CYAN), (icon_clock, (448, 1075), 18.85, GOLD)]

def warn_tri(N, c, size, col, a, t):
    h = size * 0.87
    pts = [(c[0], c[1] - h * 2 / 3), (c[0] + size / 2, c[1] + h / 3), (c[0] - size / 2, c[1] + h / 3)]
    tube(N, pts, col, 11, a, closed=True)
    tube(N, [(c[0], c[1] - h * 0.22), (c[0], c[1] + h * 0.06)], col, 14, a)
    circ(N, (c[0], c[1] + h * 0.2), 9, col, 1, a, True)

# crescent moon mask
_cm = np.zeros((220, 220), np.uint8)
cv2.circle(_cm, (110, 110), 80, 255, -1, cv2.LINE_AA)
cv2.circle(_cm, (145, 92), 68, 0, -1, cv2.LINE_AA)
MOON = cv2.GaussianBlur(_cm, (0, 0), 1.2).astype(np.float32) / 255.0

def notepad(N, base, t, a, slide):
    cx = 640 + (1 - slide) * 260; top = 620 + 6 * math.sin(t * 2); w = 320; h = 520
    x0 = cx - w / 2; x1 = cx + w / 2; y0 = top; y1 = top + h
    pts = rrect_pts(x0, y0, x1, y1, 22)
    fill_poly_blend(base, pts, (8, 14, 32), 0.92 * a)
    tube(N, pts, CYAN, 4, a, closed=True)
    for k in range(4): circ(N, (x0 + 55 + k * 70, y0), 9, CYAN, 3, a)
    for r in range(4):
        ry = y0 + 100 + r * 100
        done = clamp((t - CHECKS[r]) / 0.4)
        tube(N, rrect_pts(x0 + 30, ry - 24, x0 + 78, ry + 24, 8), CYAN, 3, a * .8, closed=True, halo=False)
        bar_c = mix(CYAN, (60, 80, 110), smooth(done))
        L = [150, 200, 130, 170][r]
        tube(N, [(x0 + 100, ry), (x0 + 100 + L, ry)], bar_c, 5, a * (0.55 if done < 1 else 0.35), halo=False)
        if done > 0:
            P = [(x0 + 40, ry), (x0 + 52, ry + 13), (x0 + 72, ry - 15)]
            segs = [P[0]]
            u = clamp(done * 1.0)
            if u < .4: segs.append((lerp(P[0][0], P[1][0], u / .4), lerp(P[0][1], P[1][1], u / .4)))
            else:
                segs.append(P[1]); v = (u - .4) / .6
                segs.append((lerp(P[1][0], P[2][0], v), lerp(P[1][1], P[2][1], v)))
            tube(N, segs, (120, 240, 255), 7, a)
    return x0, y0

def draw_scan(N, t):
    for tt in T[1:]:
        u = (t - tt) / 0.5
        if 0 <= u <= 1:
            y = int(260 + u * 1180)
            c = tuple(int(v * (1 - u) * .8) for v in CYAN)
            cv2.line(N, (0, y * 16), (W * 16, y * 16), c, 4, cv2.LINE_AA, 4)

def render(t):
    e = env(t); i = scene_idx(t); dg = danger(t)
    base = BG.copy()
    if dg > 0.01:
        base = cv2.addWeighted(base, 1, REDV, dg * (0.45 + 0.35 * math.sin(2 * math.pi * 1.4 * t) ** 2), 0)
    draw_grid(base, t, e, dg)
    N = np.zeros((H, W, 3), np.uint8)
    accent = ACCENT[i]

    # --- stickman & ground ---
    lay = blend(LAYOUT, t)
    cx, s, ground = lay
    pose = pose_at(t)
    scol = mix((170, 225, 255), (255, 170, 190), dg * 0.8)
    info = stickman(N, t, cx, s, ground, pose, scol, EXPR[i])
    for k in range(24):
        x0 = 40 + k * 42; al = 0.55 * math.sin(math.pi * (k + .5) / 24)
        cv2.line(N, (x0 * 16, int((ground + 10) * 16)), ((x0 + 36) * 16, int((ground + 10) * 16)),
                 tuple(int(v * al) for v in mix(CYAN, PINK, dg)), 3, cv2.LINE_AA, 4)

    # --- scene 1 battery --- DISABLED (removed per user request)

    # --- brain + connector + gauge --- DISABLED (removed per user request)

    # --- scene 3: counter, icons, sweat ---
    s3 = fade(t, 15.0, 24.6, 0.35)
    if s3 > 0.01:
        v = 30000 * smooth((t - 15.5) / 3.8)
        txt = f'{int(v):,}'
        flash = math.exp(-max(0, t - 19.3) * 3) if t > 19.3 else 0
        ccol = mix(GOLD, WHITE, flash * 0.6)
        put_text(N, txt, 108, 455, 470, ccol, s3)
        for (fn, (ax, ay), tp, icol) in ICONS:
            pa = out_back((t - tp) / 0.45)
            if pa > 0.01:
                fn(N, (ax + 10 * math.sin(t * 1.3 + ax), ay + 12 * math.sin(t * 1.7 + ay)), 40 * pa, icol, s3 * clamp(pa), t)
        hx_, hy_ = info['head']
        for k in range(3):
            u = (t * 0.9 + k / 3.0) % 1.0
            px = hx_ + (40 + 14 * k) * (1 if k % 2 else -1) * 0.7; py = hy_ - 20 + u * 90
            circ(N, (px, py), 6, CYAN, 1, s3 * (1 - u) * .9, True)
            tube(N, [(px, py - 18), (px, py - 5)], CYAN, 3, s3 * (1 - u) * .8, halo=False)

    # --- scene 4: warning ---
    s4 = fade(t, 24.5, 30.1, 0.3)
    if s4 > 0.01:
        sc4 = 1 + 0.06 * math.sin(2 * math.pi * 2 * t)
        pa = out_back((t - 24.6) / 0.45)
        flick = 0.6 + 0.4 * (math.sin(2 * math.pi * 2.0 * t) > -0.2)
        warn_tri(N, (640 + 4 * math.sin(t * 40), 800), 320 * sc4 * pa, PINK, s4 * flick, t)

    # --- scene 5: moon + notepad ---
    s5 = fade(t, 30.1, 999, 0.4)
    if s5 > 0.01:
        slide = out_back((t - 30.2) / 0.7)
        px, py = notepad(N, base, t, s5, clamp(slide, 0, 1.05))
        add_mask(N, MOON, 60, 440 + int(6 * math.sin(t * 1.5)), GOLD, s5 * (0.75 + 0.15 * math.sin(t * 2)))
        for k, (sx_, sy_) in enumerate([(240, 470), (200, 590), (300, 530)]):
            tw = 0.4 + 0.6 * max(0, math.sin(t * 2.4 + k * 2))
            tube(N, [(sx_ - 9, sy_), (sx_ + 9, sy_)], GOLD, 2, s5 * tw, halo=False)
            tube(N, [(sx_, sy_ - 9), (sx_, sy_ + 9)], GOLD, 2, s5 * tw, halo=False)
        # pen at hand
        hnd = info['hands'][1]
        tube(N, [(hnd[0], hnd[1]), (hnd[0] + 34, hnd[1] - 26)], GOLD, 6, s5)
        if t > 41.0:
            for k in range(6):
                ang = t * 2 + k * 1.05
                circ(N, (GX + 120 * math.cos(ang), 950 + 330 * math.sin(ang * 0.7)), 4, CYAN, 1, .6, True)

    # --- title ---
    ts = t - T[i]
    al = smooth(ts / 0.35)
    if i < len(T) - 1:
        al *= 1 - smooth((t - (T[i + 1] - 0.40)) / 0.20)
    dy = (1 - smooth(ts / 0.45)) * 46; gl = max(0, 1 - ts / 0.3)
    if al > 0.003:
        txt = TITLES[i]
        sz = 104
        while text_mask(txt, sz, True).shape[1] > 960 and sz > 50: sz -= 4
        m = text_mask(txt, sz, True)
        x = int(W / 2 - m.shape[1] / 2); y = int(262 + dy)
        if gl > 0:
            add_mask(N, m, x + int(12 * gl), y, PINK, al * .9 * gl); add_mask(N, m, x - int(12 * gl), y, CYAN, al * .9 * gl)
        add_mask(N, m, x, y, (245, 250, 255), al)
        ul = 380 * smooth((ts - 0.1) / 0.5)
        tube(N, [(W / 2 - ul / 2, 262 + m.shape[0] + 14), (W / 2 + ul / 2, 262 + m.shape[0] + 14)], ACCENT[i], 5, al)

    draw_scan(N, t)

    # --- glow compose ---
    small = cv2.resize(N, (W // 4, H // 4), interpolation=cv2.INTER_AREA)
    g1 = cv2.GaussianBlur(small, (0, 0), 1.8)
    gain = 0.35 + 0.15 * e
    gl_ = cv2.resize(cv2.convertScaleAbs(g1, alpha=gain), (W, H), interpolation=cv2.INTER_LINEAR)
    out = cv2.add(cv2.add(base, N), gl_)
    return out

if __name__ == '__main__':
    mode = sys.argv[1] if len(sys.argv) > 1 else 'video'
    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'out')
    os.makedirs(out_dir, exist_ok=True)
    if mode == 'still':
        stills_dir = os.path.join(out_dir, 'stills')
        os.makedirs(stills_dir, exist_ok=True)
        times = []
        _skip = False
        for _a in sys.argv[2:]:
            if _skip:
                _skip = False
                continue
            if _a in ('--config', '--output'):
                _skip = True
                continue
            try:
                times.append(float(_a))
            except ValueError:
                pass
        if not times:
            times = [1.0, 5.0, 16.0, 26.0, 32.0]
        for tt in times:
            fr = render(tt)
            out_img = os.path.join(stills_dir, f'f_{tt:05.2f}.png')
            Image.fromarray(fr).save(out_img)
            print(f'Rendered still at {tt}s -> {out_img}')
        print('All stills completed successfully!')
    else:
        outp = os.path.join(out_dir, 'silent.mp4')
        cmd = ['ffmpeg', '-y', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{W}x{H}', '-r', str(FPS), '-i', '-',
               '-c:v', 'libx264', '-preset', 'medium', '-crf', '17', '-pix_fmt', 'yuv420p', outp]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        for n in range(NF):
            p.stdin.write(render(n / FPS).tobytes())
            if n % 60 == 0:
                print(f'Rendered frame {n}/{NF} ({int(n*100/NF)}%)', flush=True)
        p.stdin.close(); p.wait()
        print('Silent video rendered:', outp)

        # Mux with audio if audio exists
        final_mp4 = os.path.join(out_dir, 'neon_stickman_final.mp4')
        for _idx, _arg in enumerate(sys.argv):
            if _arg == '--output' and _idx + 1 < len(sys.argv):
                final_mp4 = os.path.abspath(sys.argv[_idx + 1])
                os.makedirs(os.path.dirname(final_mp4), exist_ok=True)
                break

        if os.path.isfile(AUDIO):
            cmd_mux = ['ffmpeg', '-y', '-i', outp, '-i', AUDIO, '-map', '0:v', '-map', '1:a',
                       '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', '-t', str(DUR), '-movflags', '+faststart', final_mp4]
            subprocess.run(cmd_mux, check=True)
            print('FINAL VIDEO READY:', final_mp4)
        else:
            # If no audio, just copy silent
            import shutil
            shutil.copy2(outp, final_mp4)
            print('FINAL VIDEO READY (SILENT):', final_mp4)
