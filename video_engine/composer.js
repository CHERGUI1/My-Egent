const puppeteer = require('puppeteer-core');
const { execSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const BROWSER_PATH = fs.existsSync(CHROME) ? CHROME : EDGE;

/**
 * Renders an HTML/GSAP composition into an MP4, optionally muxing narration audio.
 * @param {string} htmlPath - Path to index.html
 * @param {string} outputMp4 - Destination MP4 file
 * @param {number} durationSec - Total video length in seconds
 * @param {string|null} audioPath - Optional voiceover/narration audio file (mp3/wav)
 * @param {number} fps - Framerate (default 30)
 * @param {number} width - Viewport width (1920 for 16:9, 1080 for 9:16)
 * @param {number} height - Viewport height (1080 for 16:9, 1920 for 9:16)
 */
async function renderComposition(htmlPath, outputMp4, durationSec, audioPath = null, fps = 30, width = 1920, height = 1080) {
  const absHtml = path.resolve(htmlPath);
  const absOut = path.resolve(outputMp4);
  const framesDir = path.join(path.dirname(absOut), '__temp_frames_' + Date.now());

  if (fs.existsSync(framesDir)) fs.rmSync(framesDir, { recursive: true, force: true });
  fs.mkdirSync(framesDir, { recursive: true });

  console.log(`[VideoEngine] Launching browser headless: ${BROWSER_PATH}`);
  const browser = await puppeteer.launch({
    executablePath: BROWSER_PATH,
    headless: 'new',
    args: [
      '--no-sandbox',
      '--disable-setuid-sandbox',
      '--disable-web-security',
      '--allow-file-access-from-files',
      `--window-size=${width},${height}`
    ]
  });

  const page = await browser.newPage();
  await page.setViewport({ width, height, deviceScaleFactor: 1 });
  await page.goto(`file://${absHtml}`, { waitUntil: 'networkidle0' });

  // Seek check
  const hasTimeline = await page.evaluate(() => !!(window.__timelines && window.__timelines.main));
  if (!hasTimeline) {
    console.warn('[VideoEngine] window.__timelines.main not found; falling back to realtime or default.');
  }

  const totalFrames = Math.max(1, Math.round(durationSec * fps));
  console.log(`[VideoEngine] Capturing ${totalFrames} frames @ ${fps} FPS (${durationSec.toFixed(1)}s)...`);

  const t0 = Date.now();
  for (let i = 0; i < totalFrames; i++) {
    const t = i / fps;
    await page.evaluate((currTime) => {
      if (window.__timelines && window.__timelines.main) {
        window.__timelines.main.seek(currTime);
      }
    }, t);

    const frameFile = path.join(framesDir, `frame_${String(i).padStart(5, '0')}.png`);
    await page.screenshot({ path: frameFile, type: 'png' });

    if (i % 60 === 0 || i === totalFrames - 1) {
      const pct = Math.round((i / totalFrames) * 100);
      console.log(`  Frame ${i}/${totalFrames} (${pct}%) @ t=${t.toFixed(2)}s`);
    }
  }

  await browser.close();
  const elapsed = ((Date.now() - t0) / 1000).toFixed(1);
  console.log(`[VideoEngine] Captured ${totalFrames} frames in ${elapsed}s.`);

  // FFmpeg Muxing
  console.log(`[VideoEngine] Encoding final MP4 with FFmpeg...`);
  let ffmpegCmd = '';
  if (audioPath && fs.existsSync(audioPath)) {
    // Video + Audio Muxing
    ffmpegCmd = `ffmpeg -y -framerate ${fps} -i "${framesDir}/frame_%05d.png" -i "${path.resolve(audioPath)}" -c:v libx264 -preset fast -crf 18 -c:a aac -b:a 192k -shortest -pix_fmt yuv420p "${absOut}"`;
  } else {
    // Video only
    ffmpegCmd = `ffmpeg -y -framerate ${fps} -i "${framesDir}/frame_%05d.png" -c:v libx264 -preset fast -crf 18 -pix_fmt yuv420p "${absOut}"`;
  }

  execSync(ffmpegCmd, { stdio: 'inherit' });
  fs.rmSync(framesDir, { recursive: true, force: true });
  console.log(`[VideoEngine] Render complete -> ${absOut}`);
}

// CLI entrypoint
if (require.main === module) {
  const args = process.argv.slice(2);
  if (args.length < 3) {
    console.log("Usage: node composer.js <htmlPath> <outputMp4> <durationSec> [audioPath] [fps] [width] [height]");
    process.exit(1);
  }
  const [htmlPath, outputMp4, durationSec, audioPath, fps, width, height] = args;
  renderComposition(
    htmlPath,
    outputMp4,
    parseFloat(durationSec),
    audioPath && audioPath !== 'null' ? audioPath : null,
    fps ? parseInt(fps) : 30,
    width ? parseInt(width) : 1920,
    height ? parseInt(height) : 1080
  ).catch(err => {
    console.error('[VideoEngine Error]:', err);
    process.exit(1);
  });
}

module.exports = { renderComposition };
