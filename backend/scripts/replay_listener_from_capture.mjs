// Chromium replay of listener behaviour from a saved listener.jsonl.
//
// Boots a headless Chromium, points it at the public listener page,
// intercepts the /ws/translate WebSocket, and injects every ws_frame
// from listener.jsonl in the order it was recorded (relative delay
// from the first ws_frame). Records caption_change events the same
// way the live recorder does (MutationObserver + 250 ms poll) and
// writes a parallel jsonl.
//
// Use to verify the useSubtitleSocket.ts fix: compare the recorded
// caption_change sequence from a live run against the replay. If the
// fix works, the reviewed preview text becomes the visible current
// caption at the moment the preview ws_frame is injected.
//
// Usage:
//   node backend/scripts/replay_listener_from_capture.mjs \
//        --input <listener.jsonl> \
//        --url   http://localhost:3000/c/<slug>/s/<svcKey> \
//        --out   <replay-out.jsonl>
//        [--slow <multiplier>]   # default 1.0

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

const INPUT = arg('input');
const URL_IN = arg('url', 'http://localhost:3000/c/gemini-local-test/s/sun-11am');
const OUT = arg('out');
const SLOW = parseFloat(arg('slow', '1.0'));
if (!INPUT || !OUT) {
  console.error('usage: replay_listener_from_capture.mjs --input <listener.jsonl> --out <out.jsonl> [--url <listener-url>] [--slow <n>]');
  process.exit(64);
}

const rows = fs.readFileSync(INPUT, 'utf8').split('\n').filter(Boolean).map((l) => JSON.parse(l));
const wsFrames = rows
  .filter((r) => r.kind === 'ws_frame' && r.url && !String(r.url).includes('_next/webpack-hmr'))
  .map((r) => ({ t_ms: r.t_ms, url: r.url, data_json: r.data_json }));
if (wsFrames.length === 0) {
  console.error('no replayable /ws/translate frames in input');
  process.exit(65);
}
const t0 = wsFrames[0].t_ms;
console.log(`[replay] input ws_frames: ${wsFrames.length} | first t_ms=${t0}`);

fs.mkdirSync(path.dirname(OUT), { recursive: true });
const out = fs.openSync(OUT, 'w');
const write = (rec) => fs.writeSync(out, JSON.stringify(rec) + '\n');

const browser = await puppeteer.launch({
  headless: 'new',
  args: ['--no-sandbox', '--disable-setuid-sandbox'],
});
const page = await browser.newPage();
page.on('pageerror', (e) => console.error('[pageerror]', e.message));
page.on('console', (m) => {
  const t = m.text();
  if (/\[REP\]|\[mock-ws\]/.test(t)) console.log('[browser]', t.slice(0, 200));
});

// Intercept API calls to simulate a live room so the listener opens
// its /ws/translate socket (which we'll mock below).
const FAKE_ROOM_ID = 'room_replay_fixture';
const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
  'Access-Control-Allow-Headers': '*',
};
await page.setRequestInterception(true);
page.on('request', async (req) => {
  const url = req.url();
  if (req.method() === 'OPTIONS') return req.respond({ status: 204, headers: CORS, body: '' });
  const u = new URL(url);
  if (u.pathname.endsWith('/resolve')) {
    return req.respond({
      status: 200,
      headers: { ...CORS, 'content-type': 'application/json' },
      body: JSON.stringify({
        orgId: 'gemini-local-test',
        slug: 'gemini-local-test',
        serviceKey: 'sun-11am',
        activeRoomId: FAKE_ROOM_ID,
        roomStatus: 'live',
        languagePair: { source: 'ko', target: 'en' },
      }),
    });
  }
  if (u.pathname.endsWith('/segments/latest')) {
    return req.respond({
      status: 200,
      headers: { ...CORS, 'content-type': 'application/json' },
      body: JSON.stringify({ activeRoomId: FAKE_ROOM_ID, roomStatus: 'live', segments: [] }),
    });
  }
  if (u.pathname.includes('/api/billing/')) {
    return req.respond({
      status: 200,
      headers: { ...CORS, 'content-type': 'application/json' },
      body: JSON.stringify({ hardCapReached: false, plan: 'trial' }),
    });
  }
  req.continue();
});

// Mock ONLY /ws/translate. Delegate every other WebSocket (Next HMR
// etc.) to the real WebSocket so the dev page still mounts.
await page.evaluateOnNewDocument(() => {
  let activeSocket = null;
  const OriginalWS = window.WebSocket;
  class MockWS extends EventTarget {
    constructor(url) {
      super();
      this.url = String(url);
      this.readyState = 0;
      this.binaryType = 'blob';
      if (!this.url.includes('/ws/translate')) {
        // not us; delegate to real WS
        return new OriginalWS(url);
      }
      activeSocket = this;
      setTimeout(() => {
        this.readyState = 1;
        if (this.onopen) this.onopen(new Event('open'));
        this.dispatchEvent(new Event('open'));
        console.log('[mock-ws] translate socket open');
      }, 20);
    }
    send() {}
    close() {
      this.readyState = 3;
      if (this.onclose) this.onclose(new CloseEvent('close', { code: 1000, reason: 'test' }));
      this.dispatchEvent(new CloseEvent('close', { code: 1000, reason: 'test' }));
    }
  }
  MockWS.CONNECTING = 0; MockWS.OPEN = 1; MockWS.CLOSING = 2; MockWS.CLOSED = 3;
  window.WebSocket = MockWS;
  window.__inject = (payload) => {
    if (!activeSocket) return { ok: false };
    const data = typeof payload === 'string' ? payload : JSON.stringify(payload);
    const ev = new MessageEvent('message', { data });
    if (activeSocket.onmessage) activeSocket.onmessage(ev);
    activeSocket.dispatchEvent(ev);
    return { ok: true };
  };
  window.__activeWsUrl = () => (activeSocket ? activeSocket.url : null);

  // Caption observer mirroring listener_caption_recorder.mjs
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
      setInterval(poll, 250);
    } else {
      requestAnimationFrame(startObserving);
    }
  }
  startObserving();
});

await page.exposeFunction('__recordCaption', (text, prior) => {
  write({ t_ms: Date.now(), kind: 'caption_change', text, prior });
});

write({ t_ms: Date.now(), kind: 'meta', event: 'replay_start', input: INPUT, url: URL_IN, frames: wsFrames.length });
await page.goto(URL_IN, { waitUntil: 'domcontentloaded', timeout: 30000 });
await page.waitForFunction(() => window.__activeWsUrl && window.__activeWsUrl(), { timeout: 15000 });
console.log('[replay] listener socket mock open — beginning frame injection');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const injectStart = Date.now();
for (let i = 0; i < wsFrames.length; i++) {
  const f = wsFrames[i];
  const rel = (f.t_ms - t0) * SLOW;
  const now = Date.now();
  const wait = injectStart + rel - now;
  if (wait > 0) await sleep(wait);
  const d = f.data_json;
  write({ t_ms: Date.now(), kind: 'inject', rel_ms: Math.round(rel),
          mode: (d?.meta?.mode) || d?.mode, kind_meta: d?.meta?.kind,
          partial: d?.meta?.partial, is_final: d?.meta?.is_final,
          seg_id: d?.meta?.seg_id,
          text_clip: (d?.text || d?.payload || '').slice(0, 80) });
  await page.evaluate((payload) => window.__inject(payload), d);
  // small yield so MutationObserver can catch the resulting DOM change
  await sleep(50);
}

// Hold the page open briefly so trailing mutations are observed
await sleep(1500);
write({ t_ms: Date.now(), kind: 'meta', event: 'replay_done' });
try { fs.fsyncSync(out); fs.closeSync(out); } catch (_) {}
await browser.close();
console.log(`[replay] wrote ${OUT}`);
