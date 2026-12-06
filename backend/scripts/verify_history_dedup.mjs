// History-row verification for the reviewed-preview→final dedup fix.
// Runs against the real listener hook (only /ws/translate mocked).
// Records every visible subtitle row after each injected test input
// so a reviewer can see exactly where the duplicate sentence enters
// history. All synthetic payloads carry meta.__test_input=true.
//
// Scenarios in one browser session:
//   Q1: show_preview S008 → reviewed_final S008 (new shape) →
//       reviewed_final S008 (legacy shape) → off-script live partial+final
//       Snapshot after EACH inject; report rows.
//   Q2-c: later, a different seg (S009) whose text includes one
//       sentence the earlier S008 happened to contain. Verify it still
//       displays (intentional cross-segment repetition).
//
// Usage:
//   node backend/scripts/verify_history_dedup.mjs --out <abs-path>
//     [--url http://localhost:3000/c/<slug>/s/<svc>]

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
  console.error('usage: verify_history_dedup.mjs --out <abs-path> [--url <listener-url>]');
  process.exit(64);
}

fs.mkdirSync(path.dirname(OUT), { recursive: true });
const out = fs.openSync(OUT, 'w');
const write = (rec) => fs.writeSync(out, JSON.stringify(rec) + '\n');

const FAKE_ROOM_ID = 'room_dedup_fixture';
const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
  'Access-Control-Allow-Headers': '*',
};

const S008_FULL = "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?";
const S008_SENT1 = "Why tell them this before they even set foot in the land?";
const S008_SENT2 = "Why not wait until they'd brought in their first harvest?";
const OFF_SCRIPT = "This afternoon we're taking the kids to the park.";
// S009 intentionally shares one sentence with S008 for the cross-segment
// repetition case.
const S009_FULL = "Why not wait until they'd brought in their first harvest? Keep that question in mind.";

const browser = await puppeteer.launch({ headless: 'new', args: ['--no-sandbox', '--disable-setuid-sandbox'] });
const page = await browser.newPage();
page.on('pageerror', (e) => console.error('[pageerror]', e.message));
page.on('console', (m) => {
  const t = m.text();
  if (/\[mock-ws\]|\[VER\]/.test(t)) console.log('[browser]', t.slice(0, 200));
});

await page.setRequestInterception(true);
page.on('request', async (req) => {
  const url = req.url(); const u = new URL(url);
  if (req.method() === 'OPTIONS') return req.respond({ status: 204, headers: CORS, body: '' });
  if (u.pathname.endsWith('/resolve')) {
    return req.respond({ status: 200, headers: { ...CORS, 'content-type': 'application/json' },
      body: JSON.stringify({ orgId: 'gemini-local-test', slug: 'gemini-local-test', serviceKey: 'sun-11am',
        activeRoomId: FAKE_ROOM_ID, roomStatus: 'live', languagePair: { source: 'ko', target: 'en' } }) });
  }
  if (u.pathname.endsWith('/segments/latest')) {
    return req.respond({ status: 200, headers: { ...CORS, 'content-type': 'application/json' },
      body: JSON.stringify({ activeRoomId: FAKE_ROOM_ID, roomStatus: 'live', segments: [] }) });
  }
  if (u.pathname.includes('/api/billing/')) {
    return req.respond({ status: 200, headers: { ...CORS, 'content-type': 'application/json' },
      body: JSON.stringify({ hardCapReached: false, plan: 'trial' }) });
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
  // Return ALL visible subtitle rows in document order with size tag.
  window.__rows = () => {
    const out = [];
    for (const d of document.querySelectorAll('div')) {
      const fs = d.style?.fontSize || '';
      const t = (d.textContent || '').trim();
      if (!t) continue;
      if (fs.startsWith('clamp(28px')) out.push({ role: 'current', text: t });
      else if (fs.startsWith('clamp(16px')) out.push({ role: 'history', text: t });
    }
    return out;
  };
});

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

await page.goto(URL_IN, { waitUntil: 'domcontentloaded', timeout: 30000 });
await page.waitForFunction(() => window.__activeWsUrl && window.__activeWsUrl(), { timeout: 15000 });
write({ t_ms: Date.now(), kind: 'meta', event: 'session_start', url: URL_IN });

async function snapshot(label) {
  const rows = await page.evaluate(() => window.__rows());
  write({ t_ms: Date.now(), kind: 'snapshot', label, rows });
  console.log(`\n[${label}] rows (${rows.length}):`);
  for (const r of rows) console.log(`  ${r.role.padEnd(7)} | ${r.text.slice(0, 120)}`);
  return rows;
}
async function inject(payload, label) {
  await page.evaluate((p) => window.__inject(p), payload);
  await sleep(120);
  return await snapshot(label);
}

// ----------------- Q1 sequence -----------------

await snapshot('t0-before-anything');

await inject({
  type: 'translation', text: S008_FULL, payload: S008_FULL, lang: 'en',
  meta: { mode: 'reviewed', kind: 'preview', seg_id: 'S008',
    utterance_id: null, source_version: 'sermon-review', __test_input: true },
  orgId: 'gemini-local-test', roomId: FAKE_ROOM_ID,
}, 'after S008 preview');

// Reviewed final NEW shape (mode/text/seq/meta.mode=reviewed).
await inject({
  mode: 'live', text: S008_FULL, seq: 2001,
  meta: { mode: 'reviewed', partial: false, is_final: true, segment_id: 2001,
    reviewed_segment_id: 'S008', rev: 0, seq: 2001,
    source_text: '왜 모세는 첫 수확을 거둔 다음에 들려주어도 될 것 같은 말씀을 땅에 들어가기도 전에 들려주었을까요?',
    source_lang: 'ko', source_version: 'sermon-review', __test_input: true },
  orgId: 'gemini-local-test', roomId: FAKE_ROOM_ID,
}, 'after S008 reviewed final (new shape)');

// Reviewed final LEGACY shape (type:translation, same seq+text+meta).
await inject({
  type: 'translation', payload: S008_FULL, lang: 'en',
  meta: { mode: 'reviewed', partial: false, is_final: true, segment_id: 2001,
    reviewed_segment_id: 'S008', rev: 0, seq: 2001,
    source_text: '왜 모세는 첫 수확을 거둔 다음에 들려주어도 될 것 같은 말씀을 땅에 들어가기도 전에 들려주었을까요?',
    source_lang: 'ko', source_version: 'sermon-review', __test_input: true },
  orgId: 'gemini-local-test', roomId: FAKE_ROOM_ID,
}, 'after S008 reviewed final (legacy shape)');

// Off-script live partial + final
await inject({
  mode: 'realtime', text: 'This afternoon', seq: 2002,
  meta: { mode: 'gemini_live_translate', provider: 'google', engine: 'gemini-live',
    partial: true, is_final: false, segment_id: 2002, seq: 2002, preview_epoch: 0,
    source_text: '오후에', source_lang: 'ko', __test_input: true },
  orgId: 'gemini-local-test', roomId: FAKE_ROOM_ID,
}, 'after off-script live partial');
await inject({
  mode: 'live', text: OFF_SCRIPT, seq: 2002,
  meta: { mode: 'gemini_live_translate', provider: 'google', engine: 'gemini-live',
    partial: false, is_final: true, segment_id: 2002, seq: 2002, preview_epoch: 0,
    source_text: '오후에 아이들이랑 공원 가기로 했어요.', source_lang: 'ko',
    finalization_reason: 'idle', __test_input: true },
  orgId: 'gemini-local-test', roomId: FAKE_ROOM_ID,
}, 'after off-script live final');

// Count S008 sentence occurrences across all visible rows
const finalRows = await page.evaluate(() => window.__rows());
const sent1Count = finalRows.filter((r) => r.text === S008_SENT1 || r.text.includes(S008_SENT1)).length;
const sent2Count = finalRows.filter((r) => r.text === S008_SENT2 || r.text === S008_FULL || r.text.endsWith(S008_SENT2)).length;
const preserves_offscript = finalRows.some((r) => r.text === OFF_SCRIPT);
write({ t_ms: Date.now(), kind: 'count',
  scenario: 'Q1', sent1_occurrences: sent1Count,
  sent2_occurrences_fullOrSuffix: sent2Count,
  off_script_current: preserves_offscript });
console.log(`\n[Q1 counts] sent1=${sent1Count} sent2(full-or-suffix)=${sent2Count} off_script_present=${preserves_offscript}`);

// ----------------- Q2 cross-segment repetition -----------------
// A different seg (S009) whose text re-uses the same last-sentence
// wording from S008. The hook must still display it even though
// textually equivalent entries exist in history.
await inject({
  type: 'translation', text: S009_FULL, payload: S009_FULL, lang: 'en',
  meta: { mode: 'reviewed', kind: 'preview', seg_id: 'S009',
    utterance_id: null, source_version: 'sermon-review', __test_input: true },
  orgId: 'gemini-local-test', roomId: FAKE_ROOM_ID,
}, 'after S009 preview (shares a sentence with S008)');

await inject({
  mode: 'live', text: S009_FULL, seq: 2003,
  meta: { mode: 'reviewed', partial: false, is_final: true, segment_id: 2003,
    reviewed_segment_id: 'S009', rev: 0, seq: 2003,
    source_text: '첫 수확을 거두기 전에 그 말을 기억해라.', source_lang: 'ko',
    source_version: 'sermon-review', __test_input: true },
  orgId: 'gemini-local-test', roomId: FAKE_ROOM_ID,
}, 'after S009 reviewed final');

// Let the pacing queue (enqueueEnglish → updateEnglishPace) drain.
// `computeLingerMs` gives each short sentence a few seconds dwell.
await sleep(6000);
await snapshot('after S009 reviewed final +6s (pacing drain)');

const s009Rows = await page.evaluate(() => window.__rows());
const s009VisibleAsCurrent = s009Rows.some((r) => r.role === 'current'
  && (r.text.includes('Keep that question in mind') || r.text === 'Keep that question in mind.'));
// Does the repeated sentence appear twice (once for S008 seq=2001 and
// once for S009 seq=2003)? Row text alone can't distinguish; we're
// relying on the composeDisplayLines output plus the seq-aware dedup
// unit tests to confirm ownership.
const repeatedCount = s009Rows.filter((r) =>
  r.text === "Why not wait until they'd brought in their first harvest?").length;
write({ t_ms: Date.now(), kind: 'count', scenario: 'Q2c',
  s009_current_contains_unique_sentence: s009VisibleAsCurrent,
  repeated_sentence_row_count: repeatedCount });
console.log(`\n[Q2c counts] S009 current contains 'Keep that question in mind.': ${s009VisibleAsCurrent}`);
console.log(`[Q2c counts] Repeated-sentence occurrences across visible rows: ${repeatedCount}`);

write({ t_ms: Date.now(), kind: 'meta', event: 'done' });
try { fs.fsyncSync(out); fs.closeSync(out); } catch (_) {}
await browser.close();
console.log('\n[verify] wrote', OUT);
