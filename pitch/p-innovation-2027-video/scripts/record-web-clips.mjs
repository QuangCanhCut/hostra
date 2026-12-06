import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const videoRoot = path.resolve(__dirname, '..');
const repoRoot = path.resolve(videoRoot, '../..');
const webRoot = path.resolve(repoRoot, 'apps/web');
const outDir = path.resolve(videoRoot, 'public/recordings');
const tmpDir = path.resolve(videoRoot, '.tmp-recordings');
const metaPath = path.resolve(videoRoot, 'src/config/recordingsMeta.ts');

const PORT = 4179;
const BASE_URL = `http://127.0.0.1:${PORT}`;
const VIEWPORT = { width: 1440, height: 780 };
const FPS = 30;

const requireFromWeb = createRequire(path.join(webRoot, 'package.json'));
const { chromium } = requireFromWeb('playwright');

function findFfmpeg() {
  const candidates = [
    path.join(
      videoRoot,
      'node_modules/@remotion/compositor-win32-x64-msvc/ffmpeg.exe',
    ),
    path.join(
      videoRoot,
      'node_modules/@remotion/compositor-linux-x64-gnu/ffmpeg',
    ),
    path.join(
      videoRoot,
      'node_modules/@remotion/compositor-darwin-arm64/ffmpeg',
    ),
  ];
  for (const candidate of candidates) {
    if (fs.existsSync(candidate)) {
      return candidate;
    }
  }
  return 'ffmpeg';
}

function findFallbackChrome() {
  const remotionCache = path.join(
    videoRoot,
    'node_modules/.remotion/chrome-headless-shell',
  );
  if (!fs.existsSync(remotionCache)) return null;
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        const hit = walk(full);
        if (hit) return hit;
      } else if (entry.name === 'chrome-headless-shell.exe') {
        return full;
      }
    }
    return null;
  };
  return walk(remotionCache);
}

async function launchBrowser() {
  try {
    return await chromium.launch({ headless: true });
  } catch (err) {
    const fallback = findFallbackChrome();
    if (!fallback) throw err;
    console.log('Using Remotion cached browser:', fallback);
    return await chromium.launch({
      executablePath: fallback,
      headless: true,
      args: ['--no-sandbox', '--disable-gpu-sandbox'],
    });
  }
}

async function waitForServer(url, timeoutMs = 40000) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    try {
      const res = await fetch(url);
      if (res.ok) return;
    } catch {
      // keep polling
    }
    await new Promise((r) => setTimeout(r, 350));
  }
  throw new Error(`Timed out waiting for Vite server at ${url}`);
}

const CURSOR_INIT_SCRIPT = () => {
  window.localStorage.setItem('hostra-ui-theme-v1', 'dark');

  let mx = 720;
  let my = 390;

  const ensureCursor = () => {
    if (document.getElementById('hostra-demo-cursor')) return;
    if (!document.body) return;

    const style = document.createElement('style');
    style.textContent = `
      @keyframes hostraRipple {
        0% { transform: translate(-50%, -50%) scale(0.35); opacity: 0.95; }
        100% { transform: translate(-50%, -50%) scale(2.35); opacity: 0; }
      }
      #hostra-demo-cursor {
        position: fixed;
        top: 0;
        left: 0;
        width: 26px;
        height: 26px;
        pointer-events: none;
        z-index: 2147483647;
        transform: translate(${mx}px, ${my}px);
        filter: drop-shadow(0 3px 8px rgba(0,0,0,0.65));
      }
      .hostra-demo-ripple {
        position: fixed;
        width: 26px;
        height: 26px;
        border-radius: 999px;
        border: 2.5px solid #E6C485;
        background: rgba(230, 196, 133, 0.2);
        pointer-events: none;
        z-index: 2147483646;
        animation: hostraRipple 460ms cubic-bezier(0.16, 1, 0.3, 1) forwards;
      }
    `;
    document.head.appendChild(style);

    const el = document.createElement('div');
    el.id = 'hostra-demo-cursor';
    el.innerHTML = `<svg width="26" height="26" viewBox="0 0 24 24" fill="none">
      <path d="M4 2.5L19.5 11.2L12.3 13.4L9.2 20.5L4 2.5Z" fill="#FAF6EE" stroke="#120F0D" stroke-width="1.8" stroke-linejoin="round"/>
      <circle cx="17.5" cy="17.5" r="3" fill="#E6C485" opacity="0.9"/>
    </svg>`;
    document.body.appendChild(el);
  };

  window.addEventListener('DOMContentLoaded', ensureCursor);
  window.addEventListener(
    'mousemove',
    (e) => {
      mx = e.clientX;
      my = e.clientY;
      ensureCursor();
      const el = document.getElementById('hostra-demo-cursor');
      if (el) el.style.transform = `translate(${mx}px, ${my}px)`;
    },
    true,
  );
  window.addEventListener(
    'mousedown',
    (e) => {
      mx = e.clientX;
      my = e.clientY;
      ensureCursor();
      const ring = document.createElement('div');
      ring.className = 'hostra-demo-ripple';
      ring.style.left = `${mx}px`;
      ring.style.top = `${my}px`;
      document.body.appendChild(ring);
      setTimeout(() => ring.remove(), 500);
    },
    true,
  );
};

async function createRecordedSession(browser, subdir) {
  const framesDir = path.join(tmpDir, subdir);
  fs.mkdirSync(framesDir, { recursive: true });

  const context = await browser.newContext({
    viewport: VIEWPORT,
    deviceScaleFactor: 1,
    colorScheme: 'dark',
  });
  await context.addInitScript(CURSOR_INIT_SCRIPT);
  const page = await context.newPage();
  const cdp = await context.newCDPSession(page);

  const captured = [];
  let recording = false;
  let startMs = 0;

  cdp.on('Page.screencastFrame', async (event) => {
    try {
      await cdp.send('Page.screencastFrameAck', {
        sessionId: event.sessionId,
      });
    } catch {
      // ignore if closing
    }
    if (!recording) return;
    const nowMs = Date.now();
    const idx = captured.length;
    const filename = `frame-${String(idx).padStart(5, '0')}.jpg`;
    fs.writeFileSync(
      path.join(framesDir, filename),
      Buffer.from(event.data, 'base64'),
    );
    captured.push({ filename, tSec: Math.max(0, (nowMs - startMs) / 1000) });
  });

  const startCapture = async () => {
    // Take an initial screenshot so t=0 always has a crisp frame
    const firstBuf = await page.screenshot({ type: 'jpeg', quality: 95 });
    const firstName = 'frame-00000.jpg';
    fs.writeFileSync(path.join(framesDir, firstName), firstBuf);
    startMs = Date.now();
    captured.push({ filename: firstName, tSec: 0 });
    recording = true;
    await cdp.send('Page.startScreencast', {
      format: 'jpeg',
      quality: 95,
      maxWidth: VIEWPORT.width,
      maxHeight: VIEWPORT.height,
      everyNthFrame: 1,
    });
  };

  const stopAndEncode = async (ffmpegBin, targetSec, destMp4) => {
    // Capture one final crisp screenshot at the end
    const endSec = (Date.now() - startMs) / 1000;
    recording = false;
    await cdp.send('Page.stopScreencast').catch(() => {});
    const lastBuf = await page.screenshot({ type: 'jpeg', quality: 95 });
    const lastName = `frame-${String(captured.length).padStart(5, '0')}.jpg`;
    fs.writeFileSync(path.join(framesDir, lastName), lastBuf);
    captured.push({ filename: lastName, tSec: endSec });

    const finalDuration = Math.max(targetSec, endSec);
    const lines = ['ffconcat version 1.0'];
    for (let i = 0; i < captured.length; i++) {
      const cur = captured[i];
      const nextT =
        i + 1 < captured.length ? captured[i + 1].tSec : finalDuration;
      const dur = Math.max(0.016, nextT - cur.tSec);
      const safePath = path.join(framesDir, cur.filename).replace(/\\/g, '/');
      lines.push(`file '${safePath}'`);
      lines.push(`duration ${dur.toFixed(4)}`);
    }
    const lastSafePath = path
      .join(framesDir, captured[captured.length - 1].filename)
      .replace(/\\/g, '/');
    lines.push(`file '${lastSafePath}'`);

    const concatPath = path.join(framesDir, 'frames.ffconcat');
    fs.writeFileSync(concatPath, lines.join('\n'), 'utf8');

    fs.mkdirSync(path.dirname(destMp4), { recursive: true });
    const res = spawnSync(
      ffmpegBin,
      [
        '-y',
        '-f',
        'concat',
        '-safe',
        '0',
        '-i',
        concatPath,
        '-t',
        targetSec.toFixed(3),
        '-r',
        String(FPS),
        '-pix_fmt',
        'yuv420p',
        '-c:v',
        'libx264',
        '-g',
        '15',
        '-crf',
        '18',
        '-an',
        '-movflags',
        '+faststart',
        destMp4,
      ],
      { encoding: 'utf8' },
    );
    if (res.status !== 0) {
      throw new Error(
        `FFmpeg failed (status=${res.status}, err=${res.error?.message ?? ''}) for ${destMp4}:\n${res.stderr}\n${res.stdout}`,
      );
    }
    await context.close();
  };

  const mouseState = { x: 720, y: 390 };
  const elapsedSec = () => (Date.now() - startMs) / 1000;

  return { page, mouseState, startCapture, stopAndEncode, elapsedSec };
}

async function moveTo(page, mouseState, targetX, targetY, steps = 16) {
  await page.mouse.move(targetX, targetY, { steps });
  mouseState.x = targetX;
  mouseState.y = targetY;
}

async function moveAndClick(page, mouseState, locator, pauseAfterMs = 450) {
  await locator.scrollIntoViewIfNeeded();
  const box = await locator.boundingBox();
  if (!box) throw new Error('Target locator has no bounding box');
  const tx = box.x + box.width * 0.5;
  const ty = box.y + box.height * 0.5;
  await moveTo(page, mouseState, tx, ty, 18);
  await page.waitForTimeout(150);
  await page.mouse.down();
  await page.waitForTimeout(70);
  await page.mouse.up();
  if (pauseAfterMs > 0) {
    await page.waitForTimeout(pauseAfterMs);
  }
}

async function moveAndHover(page, mouseState, locator, holdMs = 700) {
  await locator.scrollIntoViewIfNeeded();
  const box = await locator.boundingBox();
  if (!box) return;
  await moveTo(
    page,
    mouseState,
    box.x + box.width * 0.5,
    box.y + box.height * 0.5,
    18,
  );
  await page.waitForTimeout(holdMs);
}

async function recordClipS2(browser, ffmpegBin) {
  const targetSec = 15.2;
  const { page, mouseState, startCapture, stopAndEncode, elapsedSec } =
    await createRecordedSession(browser, 's2');

  await page.goto(`${BASE_URL}/studio/presenters?theme=dark`, {
    waitUntil: 'networkidle',
  });
  await page.getByRole('heading', { name: 'Thư viện AI Presenter' }).waitFor();
  await page.waitForTimeout(350);

  await startCapture();
  await page.mouse.move(mouseState.x, mouseState.y);
  await page.waitForTimeout(650);

  await moveAndClick(
    page,
    mouseState,
    page.getByRole('button', { name: 'Đã duyệt', exact: true }),
    900,
  );
  await moveAndClick(
    page,
    mouseState,
    page.getByRole('button', { name: 'Chờ quyền', exact: true }),
    1000,
  );
  await moveAndClick(
    page,
    mouseState,
    page.getByRole('button', { name: 'Tất cả', exact: true }),
    500,
  );

  // Navigate to Products & OCOP via Sidebar link
  await moveAndClick(
    page,
    mouseState,
    page.getByRole('link', { name: 'Sản phẩm & OCOP' }).first(),
    800,
  );
  await page.getByRole('heading', { name: 'Sản phẩm & Hồ sơ OCOP' }).waitFor();
  const switchedToProductsSec = elapsedSec();

  const addBtn = page.locator('a[href="/studio/products/new"]').first();
  await moveAndClick(page, mouseState, addBtn, 650);
  await page.locator('#prod-name').waitFor();

  // Live-type Product Name
  await moveAndClick(page, mouseState, page.locator('#prod-name'), 200);
  await page.keyboard.press('Control+A');
  await page.keyboard.type('Hạt mắc ca sấy nứt vỏ OCOP', { delay: 30 });
  await page.waitForTimeout(350);

  // Click Next -> Step 2 (Tài liệu OCOP)
  await moveAndClick(
    page,
    mouseState,
    page.getByRole('button', { name: 'Tiếp tục' }),
    600,
  );
  await page.locator('#prod-ocop').waitFor();
  const enteredOcopStepSec = elapsedSec();

  await moveAndClick(page, mouseState, page.locator('#prod-ocop'), 200);
  await page.keyboard.press('Control+A');
  await page.keyboard.type('OCOP-TH-2026-0301', { delay: 32 });
  await page.waitForTimeout(450);

  await moveAndHover(
    page,
    mouseState,
    page.getByText('Kéo thả PDF/ảnh quyết định OCOP vào đây'),
    1100,
  );

  await moveAndClick(
    page,
    mouseState,
    page.getByRole('button', { name: 'Tiếp tục' }),
    600,
  );

  const remainingMs = Math.max(400, (targetSec + 0.3 - elapsedSec()) * 1000);
  await page.waitForTimeout(remainingMs);

  const dest = path.join(outDir, 'clip-s2-prep-ocop.mp4');
  await stopAndEncode(ffmpegBin, targetSec, dest);

  return {
    file: 'recordings/clip-s2-prep-ocop.mp4',
    durationSec: targetSec,
    switchedToProductsSec: Number(switchedToProductsSec.toFixed(2)),
    enteredOcopStepSec: Number(enteredOcopStepSec.toFixed(2)),
  };
}

async function recordClipS3(browser, ffmpegBin) {
  const targetSec = 19.2;
  const { page, mouseState, startCapture, stopAndEncode, elapsedSec } =
    await createRecordedSession(browser, 's3');

  await page.goto(`${BASE_URL}/live/ses-014?theme=dark`, {
    waitUntil: 'networkidle',
  });
  await page.locator('#viewer-nickname').waitFor();
  await page.locator('#viewer-nickname').fill('Minh Anh');
  await page.getByRole('button', { name: 'Vào phòng livestream' }).click();
  await page.locator('input[placeholder="Nhập bình luận..."]').waitFor();
  await page.waitForTimeout(450);

  await startCapture();
  await page.mouse.move(mouseState.x, mouseState.y);
  await page.waitForTimeout(1400);

  await moveAndHover(
    page,
    mouseState,
    page.getByText('OCOP đã xác minh').first(),
    950,
  );

  const chatInput = page.locator('input[placeholder="Nhập bình luận..."]');
  await moveAndClick(page, mouseState, chatInput, 220);
  await page.keyboard.type(
    'Mứt mận có chứng nhận OCOP và bảo quản được bao lâu shop?',
    { delay: 40 },
  );
  await page.waitForTimeout(320);

  const sendBtn = page.getByRole('button', { name: 'Gửi bình luận' });
  await moveAndClick(page, mouseState, sendBtn, 320);
  await page.getByText('Minh Anh', { exact: true }).first().waitFor();
  const commentSentSec = elapsedSec();

  await moveAndHover(
    page,
    mouseState,
    page
      .getByText('Mứt mận có chứng nhận OCOP và bảo quản được bao lâu shop?')
      .first(),
    1300,
  );
  await moveTo(page, mouseState, 960, 480, 20);

  const remainingMs = Math.max(500, (targetSec + 0.3 - elapsedSec()) * 1000);
  await page.waitForTimeout(remainingMs);

  const dest = path.join(outDir, 'clip-s3-live-chat.mp4');
  await stopAndEncode(ffmpegBin, targetSec, dest);

  return {
    file: 'recordings/clip-s3-live-chat.mp4',
    durationSec: targetSec,
    commentSentSec: Number(commentSentSec.toFixed(2)),
  };
}

async function recordClipS4(browser, ffmpegBin) {
  const targetSec = 13.4;
  const { page, mouseState, startCapture, stopAndEncode, elapsedSec } =
    await createRecordedSession(browser, 's4');

  await page.goto(`${BASE_URL}/studio/sessions/ses-014/control?theme=dark`, {
    waitUntil: 'networkidle',
  });
  await page.getByTestId('runtime-control-bar').waitFor();
  await page.waitForTimeout(450);

  await startCapture();
  await page.mouse.move(mouseState.x, mouseState.y);
  await page.waitForTimeout(850);

  const prioritizeBtn = page
    .locator('button:visible:has-text("Ưu tiên"):not([disabled])')
    .first();
  if ((await prioritizeBtn.count()) > 0 && (await prioritizeBtn.isVisible())) {
    await moveAndClick(page, mouseState, prioritizeBtn, 1000);
  }

  const pauseBtn = page.getByRole('button', { name: 'Tạm dừng AI' });
  await moveAndClick(page, mouseState, pauseBtn, 1650);
  const aiPausedSec = elapsedSec();

  const resumeBtn = page.getByRole('button', { name: 'Tiếp tục AI' });
  if ((await resumeBtn.count()) > 0 && (await resumeBtn.isVisible())) {
    await moveAndClick(page, mouseState, resumeBtn, 850);
  }

  const switchBtn = page.getByRole('button', { name: 'Chuyển SKU' });
  await moveAndClick(page, mouseState, switchBtn, 1300);
  const drawerOpenedSec = elapsedSec();

  const eligibleSkuBtn = page
    .locator('button:visible:has-text("Đủ điều kiện"):not([disabled])')
    .first();
  if ((await eligibleSkuBtn.count()) > 0 && (await eligibleSkuBtn.isVisible())) {
    await moveAndClick(page, mouseState, eligibleSkuBtn, 900);
  }

  await page.keyboard.press('Escape');
  await page.waitForTimeout(400);

  await moveAndClick(
    page,
    mouseState,
    page.getByRole('link', { name: 'Tổng quan' }).first(),
    800,
  );
  const switchedToOverviewSec = elapsedSec();

  const remainingMs = Math.max(400, (targetSec + 0.3 - elapsedSec()) * 1000);
  await page.waitForTimeout(remainingMs);

  const dest = path.join(outDir, 'clip-s4-control-room.mp4');
  await stopAndEncode(ffmpegBin, targetSec, dest);

  return {
    file: 'recordings/clip-s4-control-room.mp4',
    durationSec: targetSec,
    aiPausedSec: Number(aiPausedSec.toFixed(2)),
    drawerOpenedSec: Number(drawerOpenedSec.toFixed(2)),
    switchedToOverviewSec: Number(switchedToOverviewSec.toFixed(2)),
  };
}

async function main() {
  const ffmpegBin = findFfmpeg();
  const viteBin = path.join(webRoot, 'node_modules/vite/bin/vite.js');
  if (!fs.existsSync(viteBin)) {
    throw new Error(`Vite binary not found at ${viteBin}`);
  }

  fs.rmSync(tmpDir, { recursive: true, force: true });
  fs.mkdirSync(outDir, { recursive: true });

  console.log('Starting apps/web Vite dev server on', BASE_URL);
  const viteProc = spawn(
    process.execPath,
    [viteBin, '--host', '127.0.0.1', '--port', String(PORT), '--strictPort'],
    {
      cwd: webRoot,
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    },
  );

  let browser;
  try {
    await waitForServer(BASE_URL);
    console.log('Vite dev server ready. Launching Playwright...');
    browser = await launchBrowser();

    const s2 = await recordClipS2(browser, ffmpegBin);
    console.log('Recorded S2:', s2);

    const s3 = await recordClipS3(browser, ffmpegBin);
    console.log('Recorded S3:', s3);

    const s4 = await recordClipS4(browser, ffmpegBin);
    console.log('Recorded S4:', s4);

    const meta = { s2, s3, s4 };
    const tsContent = `// Auto-generated by scripts/record-web-clips.mjs\nexport const RECORDINGS_META = ${JSON.stringify(meta, null, 2)} as const;\n`;
    fs.writeFileSync(metaPath, tsContent, 'utf8');
    console.log('Wrote recordings metadata to', metaPath);
  } finally {
    if (browser) await browser.close().catch(() => {});
    viteProc.kill('SIGTERM');
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
