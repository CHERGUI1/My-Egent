---
name: graphic-motion-expert
description: >-
  World-class expert in code-driven graphic motion design, cinematic launch films,
  animated explainers, UI loops, and video prompting. Encodes the complete engineering
  knowledge base from prompt-motion.com, Cinetic, Product Film Skill, and Generative Film.
  Enforces mathematical motion scaling, critical damping, velocity-matched transitions,
  beat-locked timeline grids, hard anti-AI slop bans, and procedural audio synthesis.
---

# 🎬 Graphic Motion Expert & Cinematic Code Director

This skill establishes the highest professional standard for creating, prompting, scripting, and rendering code-driven motion graphics videos. Every frame is a pure mathematical function of time ($t$ or frame $f$), and audio is locked to a musical beat grid.

Whenever the user asks to create, prompt, code, critique, or render an animation, explainer, launch film, showreel, landing-page loop, logo sting, or kinetic typography piece, activate this skill.

---

## 1. The Core Engines & When to Choose Each

1. **Remotion 4 (React + Frame-Driven)**:
   - **Best for:** Commercial launch films, SaaS landing page heroes, product teasers with real React components, design system tokens.
   - **Architecture:** Every frame computed via `useCurrentFrame()`. Absolute beat grid in `timeline.ts`.
2. **HyperFrames 0.8 (HTML + Headless Chrome + GSAP)**:
   - **Best for:** Lightweight HTML/CSS/SVG motion without React overhead, batch processing with variable injection.
3. **Pure Code Generative Film (`pycairo` + Pillow + `numpy`)**:
   - **Best for:** High-concept cultural, scientific, mathematical, or risograph-style films (e.g. *SŪTRA*). Complex script shaping (Devanagari, Arabic, Tamil) via Raqm.
4. **Three.js (WebGL 3D)**:
   - **Best for:** Real 3D scenes requiring lighting (key, fill, rim), physical materials, and film camera movement.

---

## 2. The Five Laws of Motion Design

1. **One Idea, Specific to the Product**: Show what this product/feature does that a simpler or competing version wouldn't. No generic tours.
2. **One Story Device**: A single anchor object, shape, or accent token travels through every scene at 100% opacity without blinking across cuts.
3. **One Meaning Accent**: Exactly one accent token carrying one narrative meaning (e.g., `#00E599` = "resolved"), occupying $\le 8\%$ of frame pixels.
4. **One House Motion System**: A small palette of named easing tokens and critically damped springs. Ad-hoc curves and raw beziers are forbidden.
5. **Verification by Measurement**: Animations are judged by rendering actual frames and auditing speed, safe areas, overlap, and audio sync—never in preview viewports.

---

## 2.1 The Master Law of Dual-Concept Motion Economy & Peak Transmutation

A hallmark of master motion design is **extreme motion economy**: never use multiple disjointed movements when **one or two continuous motions can carry up to two interrelated concepts**.

1. **The Dual-Concept Principle (One Motion, Two Truths)**:
   - A single unbroken motion must serve two distinct, connected conceptual states.
   - *Mathematical Example:* A single helical 3D rotation simultaneously represents complex rotation on the unit circle ($e^{i\theta}$) AND a 2D harmonic wave ($\sin \theta$) when the camera perspective rotates.
   - *Proof Example:* A single unrolling motion of concentric rings simultaneously illustrates circumference ($2\pi r$) AND calculates the area of the circle by straightening into a right triangle ($\frac{1}{2}(2\pi r)(r) = \pi r^2$).
   - *Product Example:* A single fanning gesture of a dinner bill simultaneously represents the total shared sum AND the individual itemized split for each participant.

2. **Mobilizing Motion to Its Kinetic Peak**:
   - Every motion must have a complete physical and narrative trajectory—never start a motion and abandon it half-finished:
     - **Phase 1: Impetus (The Spark):** The motion originates from a clear physical cause or user intent.
     - **Phase 2: Acceleration (The Kinetic Ramp):** Velocity gathers according to mathematical easing curves (`E.out` or `E.exit`), driving toward a peak.
     - **Phase 3: Peak Transmutation (The Apex):** At maximum kinetic velocity ($v_{\max}$) or peak scale, Concept 1 transmutes into Concept 2! The energy of the first state directly powers the birth of the second.
     - **Phase 4: Settle & Gravitas (The Landing):** Settles into its new resolved state using critical damping ($\zeta \ge 1.0$), holding still with weight so the viewer absorbs the conceptual breakthrough.


---

## 3. Hard Anti-Slop Bans (Zero AI Tells)

Enforce these strict negative constraints in every script and prompt:

| Category | Banned (The "Generated" Look) | Bespoke Rule |
|---|---|---|
| **Words & Copy** | Eyebrow/kicker labels ("NEW FEATURE", "01 / SPEED"), stacked taglines, "Introducing...", filler text, lorem ipsum | One line at a time opening inside the problem. Statement hierarchy from scale ($88\text{--}128\,\text{px}$) and order. |
| **Type** | Serif typefaces, italic or faux-shear oblique styles | One clean modern sans, plus an optional monospace for code/numbers. |
| **Color** | Orange/amber/beige/cream defaults, neon glow/bloom, purple-to-blue gradients | Neutral/cool paper ($L \approx 0.96$) or tinted ink ($L \approx 0.16$, Chroma $0.005$ toward accent). Never dead `#000000`. |
| **Decoration** | Sparkles for "AI", particles, confetti, lens flares, code rain, emoji, stock icons | Every visual element has a functional purpose or is deleted. |
| **Motion** | Bouncy cartoonish springs with multiple oscillations | Critical damping ($\zeta \ge 1.0$) or clean exponential decays. Max 1-7% overshoot on true physical landings only. |
| **Transitions** | Unmotivated crossfades, blur-dissolves | Relay handoffs, container morphs, or velocity-matched hard cuts. |
| **Code** | `Math.random()` | Deterministic seeded PRNG so every frame is 100% reproducible. |

---

## 4. Mathematical Laws & Motion Token Engine

### 4.1 Duration Scaling Formula
$$\text{Duration (seconds)} = 0.35 + 0.00135 \times \Delta\text{px} \quad (\text{camera clamped to } 0.6\text{--}2.4\,\text{s})$$

### 4.2 The Shot Velocity U-Curve
- **Entrance:** $20\text{--}45\,\text{px/f}$, decaying $\times 0.92/\text{f}$ ($\tau \approx 12\,\text{f}$).
- **Cruise / Reading Plateau:** $1.5\text{--}8\,\text{px/f}$ (max $3\,\text{px/f}$ under readable text).
- **Exit Ramp:** Last $10\text{--}24\,\text{frames}$ accelerating $\times 1.14/\text{f}$ to $14\text{--}72\,\text{px/f}$.
- **Cut:** Lands on the peak velocity frame.

### 4.3 Easing Token Matrix (`src/lib/anim.ts`)
- `E.out`: `(0.16, 1.0, 0.3, 1.0)` — Peak at frame 0. Arrivals, reveals, text entrances.
- `E.outSoft`: `(0.22, 1.0, 0.36, 1.0)` — Secondary elements, soft settles.
- `E.in`: `(0.7, 0.0, 0.84, 0.0)` — Implosions, hard snaps out.
- `E.exit`: `(0.55, 0.055, 0.675, 0.19)` — Exits into a cut over final 10–24f ($2.7\times$ mean speed at cut).
- `E.inOut`: `(0.87, 0.0, 0.13, 1.0)` — Whips, lockup slides, morphs.
- `E.smooth`: `(0.65, 0.0, 0.35, 1.0)` — Fades (10–14f), holds, breathing.
- `E.cam`: `(0.48, 0.1, 0.0, 0.9)` — Camera pushes (slow start, early peak, long settle).
- `E.contact`: `(0.55, 0.0, 0.9, 0.55)` — Acceleration into an impact surface.

### 4.4 Spring Physics Matrix (`SPR`)
$$\zeta = \frac{\text{damping}}{2\sqrt{\text{stiffness} \times \text{mass}}}$$
- `SPR.firm`: `24 / 140 / 1.0` ($\zeta = 1.01$, 0% overshoot, settles 38f) — UI workhorse.
- `SPR.soft`: `26 / 120 / 1.0` ($\zeta = 1.19$, 0% overshoot, settles 41f) — Panels, cards, modal sheets.
- `SPR.heavy`: `30 / 90 / 1.4` ($\zeta = 1.34$, 0% overshoot, settles 56f) — Full-screen surfaces.
- `SPR.micro`: `30 / 500 / 0.6` ($\zeta = 0.87$, 0.4% overshoot, settles 11f) — Badges, chips, micro-states.
- `SPR.snap`: `18 / 260 / 0.7` ($\zeta = 0.67$, 6% overshoot, settles 22f) — Physical line locks, impacts.

### 4.5 Momentum Conservation at Cuts
$$\text{exitSpeed}(D, T, \text{ease}) = D \times \left(\text{ease}(1) - \text{ease}\left(1 - \frac{1}{T}\right)\right)$$
$$\text{entryDistance}(v, T, \text{ease}) = \frac{v}{\text{ease}\left(\frac{1}{T}\right) - \text{ease}(0)}$$

---

## 5. Beat Grid & Audio Synchronization Architecture

### 5.1 Beat Frame Calculation
$$\text{Beat Frames} = \frac{60}{\text{BPM}} \times \text{FPS} \in \mathbb{Z}^+$$
At **60 FPS**:
- **120 BPM** (Standard): Beat = 30f, Bar = 120f (2.0s), 8th = 15f.
- **100 BPM** (Calm): Beat = 36f, Bar = 144f (2.4s), 8th = 18f, 16th = 9f.

### 5.2 Helper Formula (`timeline.ts`)
```typescript
export const b = (bar: number, beat = 0, sub = 0): number => 
  Math.round(((bar - 1) * 4 + beat) * BEAT + sub * (BEAT / 4));
```

### 5.3 Picture-Driven Cue Extraction (`src/sync.ts`)
Never hardcode audio timestamps. Compute them mathematically from animation code:
- **Impact / Landing:** `f = hit(start, cfg, 1.0)`
- **Element Pop:** `f = hit(start, cfg, 0.5)`
- **Tween Settle:** `f = settleOf(start, end, ease)` (97% point, never the tween end)
- **Whoosh Apex:** `apex = peak(from, to, ease)`

### 5.4 Audio Standards & Mastering
- **Integrated Loudness:** $-14.0\,\text{LUFS} \pm 0.5\,\text{LU}$ for social; $-16.0\,\text{LUFS}$ for broadcast.
- **True Peak:** $\le -1.5\,\text{dBTP}$ (with $4\times$ oversampling).
- **Dynamic Contrast (LRA):** $5.0\text{--}8.0\,\text{LU}$.
- **Silence as Spotlight:** Drop sub-bass and drums 12–18 frames before major drops/reveals.

---

## 6. Text Timing & Cognitive Dwell

- **Reading Dwell:** $\ge 0.4\,\text{s}$ per word minimum ($24\,\text{frames/word}$ at 60 FPS).
- **Minimum Card Hold:** $\ge 0.5\,\text{s}$ ($30\,\text{frames}$).
- **Hold Duration Formula:** $\text{Hold} = 36\,\text{frames} + 6\,\text{frames} \times \text{Word Count}$.
- **Text Speed Ceiling:** Readable text must move $\le 3\,\text{px/f}$.

---

## 7. Master Production Prompt Templates

### Universal Master Prompt Structure
When generating or prompting an AI agent to build a motion graphic:
```
Make a [LENGTH]-second [FORMAT: launch teaser / feature loop / explainer] at [BPM] BPM, 60fps.

1. CONCEPT & STORY DEVICE:
   - One sentence promise: [PROMISE]
   - The unbroken story device: [OBJECT/SHAPE/TOKEN] travels through every scene at 100% opacity.
   - Story arc: Problem (felt by 1s) -> Turn -> Proof (non-obvious feature mechanism) -> Payoff -> Lockup.

2. VISUAL DIRECTION:
   - Palette: Paper [HEX], Ink [HEX], Accent [HEX with stated meaning, <= 8% pixel share].
   - Type: One modern sans ([GOOGLE_FONT]).
   - No dead #000000 black; tint dark stages toward the accent.

3. HARD BANS:
   - BANNED: Eyebrow labels, stacked taglines, "Introducing...", filler copy.
   - BANNED: Serifs, faux italics, neon glows, bloom, frosted glassmorphism, multi-hue gradients.
   - BANNED: Bouncy cartoon overshoot, particle bursts, confetti, code rain, emoji, stock icons.
   - BANNED: Unmotivated crossfades, Math.random().

4. TIMING & CHOREOGRAPHY:
   - Strictly on the [BPM] beat grid. Every cut lands on a downbeat.
   - Every shot follows a U-velocity curve (fast enter -> reading plateau <= 3 px/f -> accelerate into cut).
   - Easing: E.out for arrivals, E.exit for cuts, E.smooth for fades, SPR.firm (critical damping) for UI cards.
   - Hold formula: 36f + 6f per word.

5. BUILD & REVIEW:
   - Pure function of time seek(t) / useCurrentFrame().
   - Render frame-by-frame with headless browser; blend subframes for motion blur on moves > 40 px/f.
   - Render contact sheet previews before full render.
   - Output: 1920x1080 (or 1080x1920), 60fps, MP4.
```

---

## 8. Mathematical Motion Graphics, Visual Proofs & Function Sonification

When building educational, mathematical, or scientific animations (Manim, Blender Python, Cairo, WebGL):

1. **Topological & Geometric Unrolling (Visual Proofs Without Words)**:
   - To prove area or volume equivalence (e.g. Archimedes' method of exhaustion unrolling a circle of radius $r$ into a triangle of base $2\pi r$ and height $r$):
   - Parameterize concentric shells $\rho \in (0, r]$ and continuously unroll them into stacked horizontal segments using curvature reduction: $\kappa(u) \to 0$ as $u \in [0, 1]$.
   - Show dynamic braces with LaTeX formulas ($2\pi r$, $r$, $\text{Area} = \pi r^2$).

2. **3D Helical Duality & Orthogonal Projections (Euler's Formula $e^{ix} = \cos x + i\sin x$)**:
   - Represent complex exponentials and periodic waveforms as a 3D helix $\mathbf{r}(x) = (x, \cos x, \sin x)^T$.
   - Use dynamic 3D camera orbits to reveal that 2D sine and cosine waves are simply orthogonal shadows of the 3D rotating trajectory.
   - Color code orthogonal projections: Cyan for Real/Cosine, Red for Imaginary/Sine, Yellow for the 3D path.

3. **Direct Geometric & Function Sonification**:
   - Synthesize audio directly from mathematical properties of the geometry in real time:
     $$f(t) = f_{\text{base}} + k \cdot |r(\theta(t))|$$
   - Modulate carrier wave frequency from polar radius $r(\theta)$, curvature $\kappa$, or velocity $v(t)$, creating organic audiovisual causality where the math directly generates its own music.

---

## 9. Turnkey Local Production Suite (CLI Pipeline)

The skill includes automated local tooling to take an animation from raw HTML/code to a finished 60fps scored video in seconds:

1. **Deterministic HTML5 Canvas Boilerplate**:
   - `templates/boilerplate_canvas.html`
   - Pre-configured with tokenized easing curves, critically damped springs, High-DPI viewport scaling, and an interactive scrubber bar.

2. **Automated Code Linter (`scripts/lint_motion.py`)**:
   - Audits animation code for hard bans (cliché copy, uncalibrated black, neon glows, glassmorphism, `Math.random()`, uncurbed springs).
   ```bash
   python scripts/lint_motion.py animation.html
   ```

3. **Memory-Piped Headless Renderer (`scripts/render_html.py`)**:
   - Launches headless Chromium via Playwright and pipes uncompressed video buffers directly into an FFmpeg H.264 BT.709 process (zero intermediate image disk writes).
   - Supports multi-subframe motion blur blending (`--subframes 2` or `4`).
   ```bash
   python scripts/render_html.py animation.html -o video.mp4 -d 5.0 --fps 60 --subframes 2
   ```

4. **Procedural Score Synthesizer & Video Muxer (`scripts/score_synthesizer.py`)**:
   - Generates beat-locked procedural soundtracks (ambient drone, rhythmic clock ticks, hero sub-bass drop, resolution bell chords) mastered to $-14.0\,\text{LUFS}$ and muxes them into MP4 video with sample-accurate alignment.
   ```bash
   python scripts/score_synthesizer.py -d 5.0 --bpm 120 --key G --video video.mp4 --mux-out final.mp4
   ```

5. **Motion Physics & Beat Grid Calculator (`scripts/motion_calculator.py`)**:
   - Calculates exact frame counts from travel distance, validates spring damping ratios $\zeta$, and computes integer beat grids.
   ```bash
   python scripts/motion_calculator.py dur 350 --fps 60
   python scripts/motion_calculator.py spring --damping 24 --stiffness 140
   python scripts/motion_calculator.py grid --bpm 120 --fps 60
   ```


