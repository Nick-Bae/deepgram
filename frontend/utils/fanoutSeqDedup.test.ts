// Regression tests for `frontend/utils/fanoutSeqDedup.ts` — the
// fanout-layer dedup that useTranslationSocket.ts uses. Covers both
// the legacy `_rseq` HWM (retained for backward compatibility) and
// the S6 `_rid` bounded insertion-ordered Set.
//
// Tests exercise the real production module via direct import; the
// hook uses the same functions, so these tests exercise the shipped
// behavior.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_RID_CAP,
  MAX_RID_LENGTH,
  classifyRid,
  createFanoutSeqState,
  createRidDedup,
  resetFanoutSeqState,
  resetRidDedup,
  shouldAcceptFanoutMessage,
  shouldAcceptRid,
} from './fanoutSeqDedup.ts';

// ---------------------------------------------------------------
// Legacy `_rseq` HWM path — unchanged by S6, retained for
// mixed-revision backward compatibility. These tests guard the
// legacy path from accidental drift.
// ---------------------------------------------------------------

test('legacy: ascending _rseq values are accepted', () => {
  const s = createFanoutSeqState();
  for (let i = 1; i <= 50; i++) {
    assert.equal(shouldAcceptFanoutMessage(s, i), true);
  }
});

test('legacy: equal _rseq is dropped', () => {
  const s = createFanoutSeqState();
  assert.equal(shouldAcceptFanoutMessage(s, 10), true);
  assert.equal(shouldAcceptFanoutMessage(s, 10), false);
});

test('legacy: non-numeric _rseq is treated as absent (accepted)', () => {
  const s = createFanoutSeqState();
  assert.equal(shouldAcceptFanoutMessage(s, undefined), true);
  assert.equal(shouldAcceptFanoutMessage(s, 'abc'), true);
});

test('legacy: reset clears HWM', () => {
  const s = createFanoutSeqState();
  for (let i = 1; i <= 50; i++) shouldAcceptFanoutMessage(s, i);
  resetFanoutSeqState(s);
  for (let i = 1; i <= 10; i++) {
    assert.equal(shouldAcceptFanoutMessage(s, i), true);
  }
});

// ---------------------------------------------------------------
// S6 — `_rid` dedup, the preferred path.
// ---------------------------------------------------------------

test('rid: first time seen is accepted', () => {
  const s = createRidDedup();
  assert.equal(shouldAcceptRid(s, 'abc123'), true);
});

test('rid: same id delivered twice is suppressed', () => {
  const s = createRidDedup();
  assert.equal(shouldAcceptRid(s, 'abc123'), true);
  assert.equal(shouldAcceptRid(s, 'abc123'), false);
});

test('rid: different ids with identical content are accepted', () => {
  const s = createRidDedup();
  assert.equal(shouldAcceptRid(s, 'rid-one'), true);
  assert.equal(shouldAcceptRid(s, 'rid-two'), true);
});

test('rid: non-string and empty are treated as absent (accepted)', () => {
  const s = createRidDedup();
  assert.equal(shouldAcceptRid(s, undefined), true);
  assert.equal(shouldAcceptRid(s, null), true);
  assert.equal(shouldAcceptRid(s, 42), true);
  assert.equal(shouldAcceptRid(s, ''), true);
  // Non-string inputs do not consume capacity.
  assert.equal(s.ids.size, 0);
});

test('rid: bounded eviction — oldest id is evicted when cap exceeded', () => {
  const s = createRidDedup(3);
  shouldAcceptRid(s, 'a');
  shouldAcceptRid(s, 'b');
  shouldAcceptRid(s, 'c');
  shouldAcceptRid(s, 'd'); // forces eviction of 'a'
  assert.equal(s.ids.has('a'), false, 'oldest id was evicted');
  assert.equal(s.ids.has('b'), true);
  assert.equal(s.ids.has('c'), true);
  assert.equal(s.ids.has('d'), true);
  // 'a' is now outside the retention window — it will be re-accepted
  // the next time it arrives. This is the documented limitation.
  assert.equal(shouldAcceptRid(s, 'a'), true);
});

test('rid: memory stays bounded under a flood of distinct ids', () => {
  const s = createRidDedup(100);
  for (let i = 0; i < 10_000; i++) shouldAcceptRid(s, `id-${i}`);
  assert.equal(s.ids.size, 100, 'set must never exceed cap');
});

test('rid: reset clears the set', () => {
  const s = createRidDedup();
  shouldAcceptRid(s, 'abc123');
  assert.equal(shouldAcceptRid(s, 'abc123'), false);
  resetRidDedup(s);
  assert.equal(shouldAcceptRid(s, 'abc123'), true);
});

test('rid: default cap is 3000', () => {
  assert.equal(DEFAULT_RID_CAP, 3000);
});

test('rid: id longer than MAX_RID_LENGTH is treated as absent (fallback)', () => {
  const s = createRidDedup();
  const longId = 'x'.repeat(MAX_RID_LENGTH + 1);
  // Must NOT consume capacity.
  assert.equal(shouldAcceptRid(s, longId), true);
  assert.equal(s.ids.size, 0,
    'over-length rid must not be stored — bounded memory requirement');
  assert.equal(classifyRid(s, longId), 'fallback');
});

test('rid: id exactly at MAX_RID_LENGTH is accepted', () => {
  const s = createRidDedup();
  const boundary = 'y'.repeat(MAX_RID_LENGTH);
  assert.equal(shouldAcceptRid(s, boundary), true);
  assert.equal(s.ids.size, 1);
});

test('rid: constants exported — MAX_RID_LENGTH, DEFAULT_RID_CAP', () => {
  assert.equal(MAX_RID_LENGTH, 128);
});

// ---------------------------------------------------------------
// S6 — classifyRid: the three-way decision the hook uses to pick
// between the S6 path and the legacy fallback.
// ---------------------------------------------------------------

test('classify: valid rid first time → accept-rid', () => {
  const s = createRidDedup();
  assert.equal(classifyRid(s, 'abc'), 'accept-rid');
});

test('classify: valid rid repeated → drop-rid', () => {
  const s = createRidDedup();
  classifyRid(s, 'abc');
  assert.equal(classifyRid(s, 'abc'), 'drop-rid');
});

test('classify: missing rid → fallback', () => {
  const s = createRidDedup();
  assert.equal(classifyRid(s, undefined), 'fallback');
  assert.equal(classifyRid(s, 42), 'fallback');
  assert.equal(classifyRid(s, ''), 'fallback');
});

// ---------------------------------------------------------------
// Integration-shaped tests — the hook calls classifyRid first,
// then falls back to shouldAcceptFanoutMessage when classifyRid
// returned 'fallback'. These tests encode that composed decision.
// ---------------------------------------------------------------

type Msg = { _rid?: unknown; _rseq?: unknown; [k: string]: unknown };

// Same composed decision the hook uses. Keep this helper in step
// with the hook when the hook changes.
const hookDecide = (
  rid: ReturnType<typeof createRidDedup>,
  seq: ReturnType<typeof createFanoutSeqState>,
  msg: Msg,
): 'accept' | 'drop' => {
  const r = classifyRid(rid, msg._rid);
  if (r === 'drop-rid') return 'drop';
  if (r === 'fallback' && typeof msg._rseq === 'number') {
    if (!shouldAcceptFanoutMessage(seq, msg._rseq)) return 'drop';
  }
  return 'accept';
};

// The previously-red tests — now green because every genuine new
// broadcast event carries a unique `_rid`.
test('previously-red: post-Redis-reset legitimate event is accepted when stamped with _rid', () => {
  const rid = createRidDedup();
  const seq = createFanoutSeqState();
  for (let i = 1; i <= 50; i++) {
    hookDecide(rid, seq, { _rid: `pre-${i}`, _rseq: i, payload: `pre-${i}` });
  }
  // Redis seq-key wipe — backend's INCR returns 1 for the next event,
  // but the new-revision backend ALSO stamps a fresh `_rid`.
  const decision = hookDecide(rid, seq, {
    _rid: 'post-1-unique-id',
    _rseq: 1,
    payload: 'post-1',
  });
  assert.equal(decision, 'accept',
    'event with a fresh _rid must be accepted even if _rseq looks like a duplicate');
});

test('previously-red: terminal roomStatus=ended is accepted when stamped with _rid', () => {
  const rid = createRidDedup();
  const seq = createFanoutSeqState();
  hookDecide(rid, seq, { _rid: 'translation-rid', _rseq: 999, type: 'translation' });
  const decision = hookDecide(rid, seq, {
    _rid: 'terminal-rid',
    _rseq: 1,
    type: 'STATUS',
    roomStatus: 'ended',
  });
  assert.equal(decision, 'accept', 'terminal event with its own _rid must be accepted');
});

// Additional scenarios from the S6 requirements list.

test('S6: identical translation text, different _rid → both accepted', () => {
  const rid = createRidDedup();
  const seq = createFanoutSeqState();
  assert.equal(
    hookDecide(rid, seq, { _rid: 'a', text: 'God is love.' }),
    'accept',
  );
  assert.equal(
    hookDecide(rid, seq, { _rid: 'b', text: 'God is love.' }),
    'accept',
  );
});

test('S6: identical _rseq, different _rid → both accepted (hook prefers rid)', () => {
  const rid = createRidDedup();
  const seq = createFanoutSeqState();
  assert.equal(hookDecide(rid, seq, { _rid: 'a', _rseq: 5 }), 'accept');
  assert.equal(hookDecide(rid, seq, { _rid: 'b', _rseq: 5 }), 'accept');
});

test('S6: _rids arriving out of sequence are each accepted (order-insensitive)', () => {
  const rid = createRidDedup();
  const seq = createFanoutSeqState();
  // Arrival order is 3-1-2; the hook does not require ordering.
  assert.equal(hookDecide(rid, seq, { _rid: 'id-3', _rseq: 3 }), 'accept');
  assert.equal(hookDecide(rid, seq, { _rid: 'id-1', _rseq: 1 }), 'accept');
  assert.equal(hookDecide(rid, seq, { _rid: 'id-2', _rseq: 2 }), 'accept');
});

test('S6: same _rid arriving twice is dropped once', () => {
  const rid = createRidDedup();
  const seq = createFanoutSeqState();
  assert.equal(hookDecide(rid, seq, { _rid: 'dup' }), 'accept');
  assert.equal(hookDecide(rid, seq, { _rid: 'dup' }), 'drop');
});

test('S6: mixed-revision: event with no _rid falls back to legacy _rseq path', () => {
  const rid = createRidDedup();
  const seq = createFanoutSeqState();
  // Legacy-stamped event (old backend, pre-S6).
  assert.equal(hookDecide(rid, seq, { _rseq: 10 }), 'accept');
  // Same _rseq from legacy backend — the legacy path treats it as a
  // duplicate. This is the shipped legacy behavior.
  assert.equal(hookDecide(rid, seq, { _rseq: 10 }), 'drop');
});

test('S6: mixed-revision: S6 events do NOT advance the legacy HWM', () => {
  const rid = createRidDedup();
  const seq = createFanoutSeqState();
  // S6 event comes through with a high _rseq — hook takes rid path.
  hookDecide(rid, seq, { _rid: 'from-new-be', _rseq: 999 });
  // Legacy event arrives next with _rseq=1 — should still be accepted,
  // because the rid path didn't advance the legacy HWM.
  assert.equal(hookDecide(rid, seq, { _rseq: 1 }), 'accept',
    'S6 rid-based events must not corrupt the legacy fallback state');
});

test('S6: message with no _rid and no _rseq → accepted (local delivery / display_config)', () => {
  const rid = createRidDedup();
  const seq = createFanoutSeqState();
  assert.equal(hookDecide(rid, seq, { type: 'display_config', speed: 1.0 }), 'accept');
});

// A stale terminal from a prior room session (type STATUS,
// roomStatus=ended) would still arrive with a fresh server-generated
// `_rid`, so the fanout dedup will NOT drop it. Stale-session
// protection is the lifecycle layer's responsibility — not this
// module's. This test documents that scope boundary so a future
// change doesn't mistakenly try to layer session-identity attestation
// onto the fanout dedup.
test('scope: fanout dedup does NOT attest session identity (stale terminal passes dedup)', () => {
  const rid = createRidDedup();
  const seq = createFanoutSeqState();
  const r = classifyRid(rid, 'stale-session-A-terminal-rid');
  assert.equal(r, 'accept-rid',
    'a fanout dedup decision cannot determine whether a terminal belongs ' +
    'to the current session — downstream lifecycle validation must.');
});

test('S6: legitimate cross-segment text repetition remains accepted', () => {
  // ec299e7e principle: text-identity is never a dedup key.
  const rid = createRidDedup();
  const seq = createFanoutSeqState();
  assert.equal(
    hookDecide(rid, seq, { _rid: 's008-row-last', text: 'And He is faithful.' }),
    'accept',
  );
  assert.equal(
    hookDecide(rid, seq, { _rid: 's009-row-emphasis', text: 'And He is faithful.' }),
    'accept',
    'repeated text with a fresh _rid must be accepted');
});
