#!/usr/bin/env node
/**
 * Node.js Playwright-Core + Full Google Chrome Ultra 1080p Chunk Renderer (`render_html_chunk.mjs`)
 * - In-memory HTTP server (zero disk thrash, zero page.route(), zero audio tag overhead)
 * - Hard timeout on every single browser/CDP operation (never hangs silently!)
 * - Lossless PNG CDP capture -> exact BT.709 full-to-tv color conversion -> FFmpeg `libx264 -preset veryfast -crf 16`
 */
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { spawn, execFileSync } from 'node:child_process';
import { once } from 'node:events';
import { chromium } from 'playwright-core';

function parseArgs(argv) {
  const out = {};
  for (let i = 2; i < argv.length; i++) {
    const k = argv[i];
    if (k.startsWith('--')) {
      out[k.slice(2)] = argv[i + 1];
      i++;
    }
  }
  return out;
}

function withTimeout(promise, ms, label) {
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`TIMEOUT after ${ms}ms at: ${label}`)), ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

async function main() {
  const args = parseArgs(process.argv);
  const info = JSON.parse(fs.readFileSync(args.info, 'utf8'));
  const outMp4 = path.resolve(args.out);
  const outMeta = path.resolve(args.meta);
  const crf = String(args.crf || '16');
  const preset = String(args.preset || 'veryfast');

  fs.mkdirSync(path.dirname(outMp4), { recursive: true });
  const cleanHtml = fs.readFileSync(info.html_path);
  const gsapJs = fs.readFileSync(info.gsap_path);

  const tStart = Date.now();
  const log = (msg) => {
    const el = ((Date.now() - tStart) / 1000).toFixed(1);
    console.log(`[${info.slice_id} +${el}s] ${msg}`);
  };

  // 1. In-memory zero-latency HTTP server
  const server = http.createServer((req, res) => {
    const u = (req.url || '/').split('?')[0];
    if (u === '/' || u === '/index.html') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      res.end(cleanHtml);
    } else if (u.endsWith('/gsap.min.js') || u === '/gsap.min.js') {
      res.writeHead(200, { 'Content-Type': 'application/javascript; charset=utf-8' });
      res.end(gsapJs);
    } else {
      res.writeHead(204);
      res.end();
    }
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  const url = `http://127.0.0.1:${port}/index.html?render=1`;
  log(`HTTP server ready at ${url}`);

  // 2. Launch Full Google Chrome (channel: 'chrome' -> fallback default chromium)
  const launchArgs = [
    '--no-sandbox',
    '--disable-setuid-sandbox',
    '--disable-dev-shm-usage',
    '--disable-gpu',
    '--font-render-hinting=none',
    '--disable-background-timer-throttling',
    '--disable-renderer-backgrounding',
    '--disable-ipc-flooding-protection',
    '--hide-scrollbars',
    '--mute-audio',
  ];
  const tLaunch0 = Date.now();
  let browser;
  let browserEngine = 'chrome';
  try {
    browser = await withTimeout(
      chromium.launch({ channel: 'chrome', headless: true, args: launchArgs }),
      30000,
      'chromium.launch(channel=chrome)'
    );
  } catch (e) {
    log(`channel=chrome unavailable (${e.message}), falling back to bundled chromium...`);
    browserEngine = 'chromium';
    browser = await withTimeout(
      chromium.launch({ headless: true, args: launchArgs }),
      30000,
      'chromium.launch(default)'
    );
  }
  const launchSec = (Date.now() - tLaunch0) / 1000;
  log(`Launched ${browserEngine} v${browser.version()} in ${launchSec.toFixed(2)}s`);

  const errLogPath = outMp4 + '.fferr.log';
  const errFd = fs.openSync(errLogPath, 'w');
  let errFdOpen = true;
  let ff;
  try {
    const tLoad0 = Date.now();
    const context = await browser.newContext({ viewport: { width: 1920, height: 1080 }, deviceScaleFactor: 1 });
    const page = await context.newPage();
    await withTimeout(page.goto(url, { waitUntil: 'load', timeout: 30000 }), 32000, 'page.goto');
    await withTimeout(
      page.evaluate(() => Promise.race([document.fonts.ready, new Promise((r) => setTimeout(r, 8000))])),
      10000,
      'document.fonts.ready'
    );
    const check = await withTimeout(
      page.evaluate(() => {
        const hasTl = !!(window.__docuTimeline && typeof window.__docuTimeline.seek === 'function');
        const fontOk = document.fonts.check("700 24px 'Hind Siliguri'", 'বাংলা');
        if (hasTl) {
          window.__docuTimeline.pause();
          window.seekTime = (t) => {
            window.__docuTimeline.seek(t);
            void document.documentElement.offsetHeight;
          };
        }
        return { hasTl, fontOk };
      }),
      10000,
      'setup window.seekTime'
    );
    if (!check.hasTl) throw new Error('window.__docuTimeline missing in page!');
    const loadSec = (Date.now() - tLoad0) / 1000;
    log(`Page loaded & fonts ready in ${loadSec.toFixed(2)}s (HindSiliguri=${check.fontOk})`);

    const cdp = await context.newCDPSession(page);
    const capParams = { format: 'png', optimizeForSpeed: true };

    // Warmup seek to first frame of this slice + probe optimizeForSpeed
    const tFirst = Math.min(info.start_frame / info.fps, info.meta_dur);
    await withTimeout(
      cdp.send('Runtime.evaluate', { expression: `window.seekTime(${tFirst.toFixed(6)});0` }),
      10000,
      'warmup seek'
    );
    let probePng;
    try {
      probePng = await withTimeout(cdp.send('Page.captureScreenshot', capParams), 15000, 'probe screenshot');
    } catch (e) {
      delete capParams.optimizeForSpeed;
      probePng = await withTimeout(cdp.send('Page.captureScreenshot', capParams), 15000, 'probe screenshot fallback');
    }
    const probeBytes = Buffer.from(probePng.data, 'base64').length;
    log(`Preflight capture OK (${(probeBytes / 1024).toFixed(1)} KB lossless PNG) -> starting FFmpeg libx264 CRF=${crf} preset=${preset}`);

    // 3. Start FFmpeg direct lossless PNG pipe -> BT.709 full-to-tv -> libx264 veryfast CRF 16 (NO forced timescale 60000)
    const sliceVf = 'scale=in_range=full:out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv';
    const ffArgs = [
      '-y', '-v', 'error',
      '-f', 'image2pipe', '-vcodec', 'png', '-framerate', String(info.fps), '-i', '-',
      '-vf', sliceVf,
      '-c:v', 'libx264', '-preset', preset, '-crf', crf,
      '-pix_fmt', 'yuv420p',
      '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-color_range', 'tv',
      '-bf', '0', '-g', String(info.fps * 2),
      '-movflags', '+write_colr',
      outMp4,
    ];
    ff = spawn('ffmpeg', ffArgs, { stdio: ['pipe', 'ignore', errFd] });
    const ffExitPromise = once(ff, 'close');

    // 4. Frame render loop
    const tRen0 = Date.now();
    const total = info.slice_frames;
    const reportEvery = Math.max(50, Math.floor(total / 6));
    for (let i = 0; i < total; i++) {
      const f = info.start_frame + i;
      const t = Math.min(f / info.fps, info.meta_dur);
      await withTimeout(
        cdp.send('Runtime.evaluate', { expression: `window.seekTime(${t.toFixed(6)});0` }),
        10000,
        `seek frame ${f}`
      );
      const shot = await withTimeout(
        cdp.send('Page.captureScreenshot', capParams),
        15000,
        `capture frame ${f}`
      );
      const buf = Buffer.from(shot.data, 'base64');
      if (!ff.stdin.write(buf)) {
        await once(ff.stdin, 'drain');
      }
      const done = i + 1;
      if (done % reportEvery === 0 || done === total) {
        const dt = Math.max(0.01, (Date.now() - tRen0) / 1000);
        log(`Frames ${done}/${total} (${Math.round((done * 100) / total)}%) | ${(done / dt).toFixed(2)} fps`);
      }
    }

    ff.stdin.end();
    const [rc] = await ffExitPromise;
    if (errFdOpen) { fs.closeSync(errFd); errFdOpen = false; }
    const errTxt = fs.existsSync(errLogPath) ? fs.readFileSync(errLogPath, 'utf8').trim() : '';
    if (fs.existsSync(errLogPath)) fs.unlinkSync(errLogPath);
    if (rc !== 0) throw new Error(`FFmpeg exited rc=${rc}: ${errTxt}`);

    const actualFrames = Number(
      execFileSync('ffprobe', [
        '-v', 'error', '-select_streams', 'v:0',
        '-show_entries', 'stream=nb_frames',
        '-of', 'default=noprint_wrappers=1:nokey=1', outMp4,
      ], { encoding: 'utf8' }).trim()
    );
    if (actualFrames !== total) {
      throw new Error(`Frame count mismatch: expected=${total}, actual=${actualFrames}`);
    }

    const renderSec = (Date.now() - tRen0) / 1000;
    const sizeMb = fs.statSync(outMp4).size / 1e6;
    const meta = {
      ...info,
      browser_engine: browserEngine,
      browser_version: browser.version(),
      crf: Number(crf),
      preset,
      launch_s: Number(launchSec.toFixed(2)),
      load_s: Number(loadSec.toFixed(2)),
      render_s: Number(renderSec.toFixed(2)),
      total_s: Number(((Date.now() - tStart) / 1000).toFixed(2)),
      eff_fps: Number((total / Math.max(0.01, renderSec)).toFixed(2)),
      size_mb: Number(sizeMb.toFixed(2)),
    };
    fs.writeFileSync(outMeta, JSON.stringify(meta, null, 2));
    log(`SLICE COMPLETE: ${total}f in ${renderSec.toFixed(1)}s (${meta.eff_fps} fps) | ${sizeMb.toFixed(2)} MB`);
  } finally {
    if (errFdOpen) { try { fs.closeSync(errFd); } catch {} errFdOpen = false; }
    if (browser) await browser.close().catch(() => {});
    server.close();
  }
}

main().catch((err) => {
  console.error('FATAL:', err?.stack || err);
  process.exit(1);
});
