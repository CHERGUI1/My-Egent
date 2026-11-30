---
name: hyperframes-onetake
description: Programmatic video-as-code engine for creating high-end OneTake continuous camera motion graphics, product launch films, and academic presentations using HTML/GSAP and FFmpeg.
---

# JARVIS HyperFrames & OneTake Video Motion Engine

This skill equips JARVIS with the exact autonomous motion graphics, programmatic video rendering, and single-camera continuous "OneTake" animation capabilities popularized by Claude Code and HeyGen HyperFrames.

---

## 1. Core Architecture: Video as Code

Instead of probabilistic diffusion video models that hallucinate text, deform shapes, and lack frame precision:
- **Exact typography & brands:** Pixel-crisp SVGs, exact Hex `#000000` colors, and custom fonts.
- **Deterministic timelines:** `window.__timelines[id]` and seekable timelines (GSAP / Web Animations) where time $t$ always renders the exact same visual frame.
- **Continuous OneTake Camera:** Zero jarring cuts. A continuous, single-sequence movement using smooth spring physics, camera translation/scale transitions, and fluid spatial handoffs.

---

## 2. Technical Rules & Constraints

1. **Transform Origin & Centering Pitfall (`gsap_css_transform_conflict`):**
   - **NEVER** use `transform: translate(-50%, -50%)` in CSS on an element that GSAP animates via `x` or `y`. It causes transform matrix overwrites.
   - **INSTEAD**: Use Flexbox (`display: flex; align-items: center; justify-content: center;`), CSS Grid, CSS Inset, or GSAP `xPercent: -50, yPercent: -50`.

2. **Deterministic Timeline Contract:**
   - Any animation must be bound to a paused GSAP timeline indexed under `window.__timelines[compositionId]`:
   ```javascript
   const tl = gsap.timeline({ paused: true });
   window.__timelines = window.__timelines || {};
   window.__timelines["main"] = tl;
   ```
   - The rendering runner advances `tl.seek(timeInSeconds)` frame by frame. **Never** rely on autonomous `setInterval`, unpaused `requestAnimationFrame`, or live system clocks for animation timing.

3. **DOM Clip Duration & Visibility:**
   - Clips define their presence using data attributes or opacity transitions.
   - Do **NOT** manually inject `tl.set(el, { visibility: "hidden" })` at the end of every clip; manage smooth fades or parent scale transitions.

4. **Aspect Ratios & Dimensions:**
   - Default 16:9 Landscape: `1920x1080`
   - Vertical Shorts / TikTok / Reels: `1080x1920` (9:16)
   - Ensure root container has `overflow: hidden; width: 100%; height: 100%; position: relative; perspective: 1200px;`.

---

## 3. OneTake Motion Mastery (The Continuous Camera Paradigm)

The "OneTake" design language relies on **spatial continuity**.

### The 5 Laws of OneTake:
1. **Never Cut to Black / Hard Cut:** The camera never blinks. Every transition is a zoom-in, whip-pan, depth-of-field rack, or seamless layer expansion.
2. **Anchor Persistence:** In any transition from Beat A to Beat B, at least one visual element from Beat A must transform, morph, or lead the eye into Beat B (e.g. an icon expanding to become a device bezel).
3. **Velocity Matching:** When the camera moves, easing must preserve momentum. Use cubic beziers or power curves (`power4.out`, `expo.inOut`) where peak velocity connects the outgoing and incoming visual states.
4. **Kinetic Typography:** Staggered letter/word reveal, physics-driven blur-in (`filter: blur(8px) -> blur(0px)`), and subtle continuous breathing float.
5. **Dynamic Depth & Vignette:** Dark luxury aesthetics, subtle radial glows (`radial-gradient(circle at center, rgba(120,119,198,0.15) 0%, transparent 70%)`), and subtle noise textures.

---

## 4. Execution Pipeline (Node.js + Chrome/Edge + FFmpeg)

```javascript
// render_video.js
const puppeteer = require('puppeteer-core');
const { execSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const BROWSER = fs.existsSync(CHROME) ? CHROME : EDGE;

async function renderComposition(htmlPath, outMp4, durationSec = 10, fps = 30) {
  const framesDir = path.resolve('./temp_frames');
  if (fs.existsSync(framesDir)) fs.rmSync(framesDir, { recursive: true });
  fs.mkdirSync(framesDir, { recursive: true });

  const browser = await puppeteer.launch({
    executablePath: BROWSER,
    headless: 'new',
    args: ['--no-sandbox', '--window-size=1920,1080']
  });

  const page = await browser.newPage();
  await page.setViewport({ width: 1920, height: 1080 });
  await page.goto('file://' + path.resolve(htmlPath), { waitUntil: 'networkidle0' });

  const totalFrames = Math.round(durationSec * fps);
  for (let i = 0; i < totalFrames; i++) {
    const t = i / fps;
    await page.evaluate((time) => {
      if (window.__timelines && window.__timelines.main) {
        window.__timelines.main.seek(time);
      }
    }, t);
    const frameNum = String(i).padStart(5, '0');
    await page.screenshot({ path: path.join(framesDir, `frame_${frameNum}.png`) });
  }
  await browser.close();

  execSync(`ffmpeg -y -framerate ${fps} -i "${framesDir}/frame_%05d.png" -c:v libx264 -preset fast -crf 18 -pix_fmt yuv420p "${outMp4}"`);
  fs.rmSync(framesDir, { recursive: true, force: true });
  console.log('Finished rendering:', outMp4);
}
```
