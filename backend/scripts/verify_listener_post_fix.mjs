// Chromium verification of the useSubtitleSocket.ts fix via the real
// listener page (no mocks of the hook itself; only the /ws/translate
// WebSocket is mocked). Drives three scenarios in a single browser
// session, labelling synthetic payloads as test inputs.
//
//   Q1 "queued-partial-cancellation":
//     1. Inject a gemini_live_translate partial "Why did Moses say to"
//        at t_rel=0.
//     2. Inject a reviewed preview seg_id=S008 at t_rel=60 ms (before
//        the 120 ms throttle timer fires).
//     3. Wait 400 ms (past the timer deadline) and snapshot the
//        current caption row. It MUST be the reviewed preview text,
//        not the partial.
//
//   Q2 "off-script-after-reviewed":
//     4. Inject the reviewed final for S008 at t_rel=+500 ms.
//     5. Inject a fresh gemini_live_translate partial+final for an
//        unrelated sentence at t_rel=+1500 ms / +3000 ms.
//     6. Snapshot caption + history. Current row MUST be the off-
//        script final; the reviewed caption MUST remain in history.
//
// All synthetic payloads carry a `__test_input: true` marker on the
// meta so a reader can distinguish them from captured real frames.
// The marker is non-breaking (unused by the hook).
//
// Writes a jsonl trace to --out with { t_ms, kind, ... } events.
//
// Usage:
//   node backend/scripts/verify_listener_post_fix.mjs \
//        --url http://localhost:3000/c/gemini-local-test/s/sun-11am \
//        --out /abs/path/verify.jsonl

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

const URL_IN = arg('url', 'http://localhost:3000/c/gemini-local-test/s/sun-11am');
const OUT = arg('out');
if (!OUT) {
  console.error('usage: verify_listener_post_fix.mjs --out <abs-path> [--url <listener-url>]');
  process.exit(64);
}

fs.mkdirSync(path.dirname(OUT), { recursive: true });
const out = fs.openSync(OUT, 'w');
const write = (rec) => fs.writeSync(out, JSON.stringify(rec) + '\n');

const FAKE_ROOM_ID = 'room_verify_fixture';
const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
  'Access-Control-Allow-Headers': '*',
};

const browser = await puppeteer.launch({
  headless: 'new',
  args: ['--no-sandbox', '--disable-setuid-sandbox'],
});
const page = await browser.newPage();
page.on('pageerror', (e) => console.error('[pageerror]', e.message));
page.on('console', (m) => {
  const t = m.text();
  if (/\[mock-ws\]|\[VER\]/.test(t)) console.log('[browser]', t.slice(0, 200));
});

await page.setRequestInterception(true);
page.on('request', async (req) => {
  const url = req.url();
  if (req.method() === 'OPTIONS') return req.respond({ status: 204, headers: CORS, body: '' });
  const u = new URL(url);
  if (u.pathname.endsWith('/resolve')) {
    return req.respond({
      status: 200, headers: { ...CORS, 'content-type': 'application/json' },
      body: JSON.stringify({
        orgId: 'gemini-local-test', slug: 'gemini-local-test', serviceKey: 'sun-11am',
        activeRoomId: FAKE_ROOM_ID, roomStatus: 'live',
        languagePair: { source: 'ko', target: 'en' },
      }),
    });
  }
  if (u.pathname.endsWith('/segments/latest')) {
    return req.respond({
      status: 200, headers: { ...CORS, 'content-type': 'application/json' },
      body: JSON.stringify({ activeRoomId: FAKE_ROOM_ID, roomStatus: 'live', segments: [] }),
    });
  }
  if (u.pathname.includes('/api/billing/')) {
    return req.respond({
      status: 200, headers: { ...CORS, 'content-type': 'application/json' },
      body: JSON.stringify({ hardCapReached: false, plan: 'trial' }),
    });
  }
  req.continue();
});

await page.evaluateOnNewDocument(() => {
  let activeSocket = null;
  const OriginalWS = window.WebSocket;
  class MockWS extends EventTarget {
    constructor(url) {
      super();
      this.url = String(url);
      this.readyState = 0; this.binaryType = 'blob';
      if (!this.url.includes('/ws/translate')) return new OriginalWS(url);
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

  // Snapshot helper: return current + all subtitle rows in order.
  window.__snapshot = () => {
    const current = [];
    const history = [];
    for (const d of document.querySelectorAll('div')) {
      const fs = d.style?.fontSize || '';
      const txt = (d.textContent || '').trim();
      if (!txt) continue;
      if (fs.startsWith('clamp(28px')) {
        current.push(txt);
      } else if (fs.startsWith('clamp(16px')) {
        history.push(txt);
      }
    }
    return { current: current[0] || '', history };
  };
});

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

await page.goto(URL_IN, { waitUntil: 'domcontentloaded', timeout: 30000 });
await page.waitForFunction(() => window.__activeWsUrl && window.__activeWsUrl(), { timeout: 15000 });
write({ t_ms: Date.now(), kind: 'meta', event: 'session_start', url: URL_IN });
console.log('[verify] listener socket open, running scenarios');

// Helper to inject + log
let seqCounter = 100;
async function inject(payload, note) {
  seqCounter += 1;
  await page.evaluate((p) => window.__inject(p), payload);
  await sleep(50);
  const snap = await page.evaluate(() => window.__snapshot());
  write({ t_ms: Date.now(), kind: 'inject', note, payload, snapshot: snap });
  return snap;
}

async function snap(note) {
  const snapshot = await page.evaluate(() => window.__snapshot());
  write({ t_ms: Date.now(), kind: 'snapshot', note, snapshot });
  return snapshot;
}

// ---------------------------------------------------------------
// Q1: queued-partial-cancellation
// ---------------------------------------------------------------
console.log('\n[verify] Q1 queued-partial-cancellation');
await inject({
  mode: 'realtime',
  text: 'Why did Moses say to',
  seq: 1001,
  meta: {
    mode: 'gemini_live_translate',
    provider: 'google',
    engine: 'gemini-live',
    partial: true,
    is_final: false,
    segment_id: 1001,
    seq: 1001,
    preview_epoch: 0,
    source_text: '왜 모세는',
    source_lang: 'ko',
    __test_input: true,
  },
  orgId: 'gemini-local-test',
  roomId: FAKE_ROOM_ID,
}, 'Q1: live partial queued');

// Inject reviewed preview BEFORE the 120ms partial throttle timer fires.
// Deliberately short: ~60ms since we yield 50ms inside inject().
await inject({
  type: 'translation',
  text: "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?",
  payload: "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?",
  lang: 'en',
  meta: {
    mode: 'reviewed',
    kind: 'preview',
    seg_id: 'S008',
    utterance_id: null,
    source_version: 'sermon-review',
    __test_input: true,
  },
  orgId: 'gemini-local-test',
  roomId: FAKE_ROOM_ID,
}, 'Q1: reviewed preview arrives before throttle timer');

// Wait well past the 120ms throttle; also past any dwell floors
await sleep(500);
const q1Snap = await snap('Q1: 500ms past preview, past throttle timer');
const Q1_EXPECTED = "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?";
const q1Pass = q1Snap.current === Q1_EXPECTED;
write({ t_ms: Date.now(), kind: 'assert', scenario: 'Q1', pass: q1Pass,
        expected_current: Q1_EXPECTED, got_current: q1Snap.current });
console.log(`[verify] Q1 ${q1Pass ? 'PASS' : 'FAIL'}  current=${JSON.stringify(q1Snap.current).slice(0, 120)}`);

// ---------------------------------------------------------------
// Q2: off-script-after-reviewed
// ---------------------------------------------------------------
console.log('\n[verify] Q2 off-script-after-reviewed');

// Reviewed final for S008 — matches backend broadcast_reviewed_final shape
// (mode=reviewed, no kind field, is_final=true, seq=next).
await inject({
  mode: 'live',
  text: "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?",
  seq: 1002,
  meta: {
    mode: 'reviewed',
    partial: false,
    is_final: true,
    segment_id: 1002,
    reviewed_segment_id: 'S008',
    rev: 0,
    seq: 1002,
    source_text: '왜 모세는 첫 수확을 거둔 다음에 들려주어도 될 것 같은 말씀을 땅에 들어가기도 전에 들려주었을까요?',
    source_lang: 'ko',
    source_version: 'sermon-review',
    provider: 'google',
    engine: 'gemini-live',
    __test_input: true,
  },
  orgId: 'gemini-local-test',
  roomId: FAKE_ROOM_ID,
}, 'Q2: reviewed final for S008');
await sleep(300);

// Fresh off-script live partial + final for an UNRELATED sentence.
// (The service's bulletin would not have this prepared.)
const OFF_SCRIPT = "This afternoon we're taking the kids to the park.";
await inject({
  mode: 'realtime',
  text: 'This afternoon',
  seq: 1003,
  meta: {
    mode: 'gemini_live_translate',
    provider: 'google',
    engine: 'gemini-live',
    partial: true,
    is_final: false,
    segment_id: 1003,
    seq: 1003,
    preview_epoch: 0,
    source_text: '오후에',
    source_lang: 'ko',
    __test_input: true,
  },
  orgId: 'gemini-local-test',
  roomId: FAKE_ROOM_ID,
}, 'Q2: off-script live partial');
await sleep(200);
await inject({
  mode: 'live',
  text: OFF_SCRIPT,
  seq: 1003,
  meta: {
    mode: 'gemini_live_translate',
    provider: 'google',
    engine: 'gemini-live',
    partial: false,
    is_final: true,
    segment_id: 1003,
    seq: 1003,
    preview_epoch: 0,
    source_text: '오후에 아이들이랑 공원 가기로 했어요.',
    source_lang: 'ko',
    finalization_reason: 'idle',
    __test_input: true,
  },
  orgId: 'gemini-local-test',
  roomId: FAKE_ROOM_ID,
}, 'Q2: off-script live final');
await sleep(500);

const q2Snap = await snap('Q2: after off-script final');
const q2CurrentPass = q2Snap.current === OFF_SCRIPT;
const q2HistoryContainsReviewed = q2Snap.history.some((h) =>
  h.includes('set foot in the land') || h.includes("Why not wait until"));
write({ t_ms: Date.now(), kind: 'assert', scenario: 'Q2', current_pass: q2CurrentPass,
        history_contains_reviewed: q2HistoryContainsReviewed,
        expected_current: OFF_SCRIPT, got_current: q2Snap.current, history: q2Snap.history });
console.log(`[verify] Q2 current  ${q2CurrentPass ? 'PASS' : 'FAIL'}  current=${JSON.stringify(q2Snap.current).slice(0, 120)}`);
console.log(`[verify] Q2 history  ${q2HistoryContainsReviewed ? 'PASS' : 'FAIL'}  history=${JSON.stringify(q2Snap.history).slice(0, 200)}`);

write({ t_ms: Date.now(), kind: 'meta', event: 'done' });
try { fs.fsyncSync(out); fs.closeSync(out); } catch (_) {}
await browser.close();
console.log('\n[verify] wrote', OUT);
