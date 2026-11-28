// Chromium recorder for the public listener page. During a local
// backend run, this opens the listener URL in a headless Chromium,
// intercepts every /ws/translate WebSocket frame it receives (both the
// new {mode,text} shape and the legacy {type:"translation"} shape),
// and records every change to the visible English caption via a
// MutationObserver. Saves both streams to one JSON file with
// timestamps so you can line them up against the backend's
// PMM_GEMINI_CAPTURE_FILE JSONL for the same run.
//
// Usage (from backend/):
//   node scripts/listener_caption_recorder.mjs \
//        --url 'http://localhost:3000/c/<slug>/s/<serviceKey>' \
//        --out /abs/path/listener.jsonl \
//        [--duration 600]
//
// Writes JSONL (one event per line):
//   { t_ms, kind: "ws_frame", url, data_json }
//   { t_ms, kind: "caption_change", text, prior }
//   { t_ms, kind: "meta", event: "open" | "page_close" | "stop", ... }
//
// Press Ctrl-C to stop; the file is flushed on every event.

import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
const require = createRequire('/home/namju/projects/deepgram/frontend/package.json');
const puppeteer = require('puppeteer');

function arg(name, fallback) {
  const i = process.argv.indexOf(`--${name}`);
  if (i < 0) return fallback;
  return process.argv[i + 1];
}

const URL_IN = arg('url');
const OUT = arg('out');
const DURATION_S = parseInt(arg('duration', '0'), 10);
if (!URL_IN || !OUT) {
  console.error('usage: listener_caption_recorder.mjs --url <listener-url> --out <abs-path> [--duration <seconds>]');
  process.exit(64);
}

fs.mkdirSync(path.dirname(OUT), { recursive: true });
const out = fs.openSync(OUT, 'w');
function write(rec) {
  fs.writeSync(out, JSON.stringify(rec) + '\n');
}

const browser = await puppeteer.launch({
  headless: 'new',
  args: ['--no-sandbox', '--disable-setuid-sandbox'],
});
const page = await browser.newPage();

page.on('pageerror', (e) => console.error('[pageerror]', e.message));
page.on('console', (m) => {
  const t = m.text();
  if (/\[REC\]|\[CAP\]/.test(t)) console.log('[browser]', t.slice(0, 200));
});

// Everything in this init script runs before the listener page loads.
// 1) Wrap the real WebSocket so every /ws/translate message is
//    reported back to the Node side via exposeFunction binding.
// 2) Hook a MutationObserver to the subtitle container and report
//    each text change.
await page.evaluateOnNewDocument(() => {
  const OrigWS = window.WebSocket;
  class RecWS extends OrigWS {
    constructor(url, protocols) {
      super(url, protocols);
      this.addEventListener('message', (ev) => {
        try {
          const payload = typeof ev.data === 'string' ? ev.data : null;
          if (!payload) return;
          window.__recordWs && window.__recordWs(String(url), payload);
        } catch (_) {}
      });
      this.addEventListener('open', () => {
        try { window.__recordMeta && window.__recordMeta('ws_open', { url: String(url) }); } catch (_) {}
      });
      this.addEventListener('close', (ev) => {
        try { window.__recordMeta && window.__recordMeta('ws_close', { url: String(url), code: ev.code, reason: ev.reason }); } catch (_) {}
      });
    }
  }
  RecWS.CONNECTING = OrigWS.CONNECTING;
  RecWS.OPEN = OrigWS.OPEN;
  RecWS.CLOSING = OrigWS.CLOSING;
  RecWS.CLOSED = OrigWS.CLOSED;
  window.WebSocket = RecWS;

  // Caption-change observer. The listener page renders subtitle rows
  // as <div> with inline fontSize: clamp(...). The CURRENT row uses
  // the largest clamp (starts with "clamp(28px"). We watch the whole
  // body for text changes and report when the current row's text
  // differs from the last reported value.
  let lastCurrent = '';
  function readCurrent() {
    for (const d of document.querySelectorAll('div')) {
      const fs = d.style?.fontSize || '';
      if (!fs.startsWith('clamp(28px')) continue;
      const t = (d.textContent || '').trim();
      if (t) return t;
    }
    return '';
  }
  function poll() {
    const cur = readCurrent();
    if (cur !== lastCurrent) {
      const prior = lastCurrent;
      lastCurrent = cur;
      try { window.__recordCaption && window.__recordCaption(cur, prior); } catch (_) {}
    }
  }
  const obs = new MutationObserver(poll);
  function startObserving() {
    if (document.body) {
      obs.observe(document.body, { subtree: true, childList: true, characterData: true });
      // Also poll every 250ms as a belt-and-braces check (some
      // caption updates happen without a text-mutation event if the
      // node itself is swapped).
      setInterval(poll, 250);
    } else {
      requestAnimationFrame(startObserving);
    }
  }
  startObserving();
});

await page.exposeFunction('__recordWs', (url, data) => {
  const t_ms = Date.now();
  let dataJson = null;
  try { dataJson = JSON.parse(data); } catch (_) { dataJson = data; }
  write({ t_ms, kind: 'ws_frame', url, data_json: dataJson });
});
await page.exposeFunction('__recordCaption', (text, prior) => {
  write({ t_ms: Date.now(), kind: 'caption_change', text, prior });
});
await page.exposeFunction('__recordMeta', (event, fields) => {
  write({ t_ms: Date.now(), kind: 'meta', event, ...(fields || {}) });
});

write({ t_ms: Date.now(), kind: 'meta', event: 'session_start', url: URL_IN, out: OUT });
console.log(`[recorder] navigating to ${URL_IN}`);
console.log(`[recorder] writing to ${OUT}`);

await page.goto(URL_IN, { waitUntil: 'domcontentloaded', timeout: 30000 });
console.log('[recorder] page open. recording. Ctrl-C to stop.');

let stopped = false;
async function stop(reason) {
  if (stopped) return;
  stopped = true;
  write({ t_ms: Date.now(), kind: 'meta', event: 'stop', reason });
  try { fs.fsyncSync(out); fs.closeSync(out); } catch (_) {}
  try { await browser.close(); } catch (_) {}
  process.exit(0);
}
process.on('SIGINT', () => stop('SIGINT'));
process.on('SIGTERM', () => stop('SIGTERM'));
if (DURATION_S > 0) {
  setTimeout(() => stop('duration_elapsed'), DURATION_S * 1000);
}

// Keep process alive.
await new Promise(() => {});
