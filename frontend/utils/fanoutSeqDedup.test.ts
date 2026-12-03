// Regression test for the fanout `_rseq` dedup used by
// useTranslationSocket.ts (via a direct import of the production
// module). The two red assertions in this file document shipped
// defects:
//   1. Any `_rseq` ≤ the last-seen value is dropped as a duplicate,
//      including a legitimate new `_rseq` after a Memorystore seq-key
//      reset.
//   2. Terminal roomStatus=ended broadcasts are stamped with `_rseq`
//      and are dedup-gated like any other message, so a reset
//      immediately before the terminal event strands cross-instance
//      listeners.
//
// These assertions MUST remain red until a separate, approved
// production fix lands. The green cases encode the behavior the
// current block already gets right and must preserve.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  createFanoutSeqState,
  resetFanoutSeqState,
  shouldAcceptFanoutMessage,
} from './fanoutSeqDedup.ts';

// The hook calls `shouldAcceptFanoutMessage` only when `_rseq` is a
// number; `wouldAccept` replays the hook's own guard so each test
// name reads like the real path. Keep this helper equivalent to the
// hook's inline block — see useTranslationSocket.ts callsite.
const wouldAccept = (state: ReturnType<typeof createFanoutSeqState>, msg: Record<string, unknown>): boolean => {
  if (typeof msg._rseq !== 'number') return true;
  return shouldAcceptFanoutMessage(state, msg._rseq);
};

test('ascending _rseq values are accepted', () => {
  const s = createFanoutSeqState();
  for (let i = 1; i <= 50; i++) {
    assert.equal(wouldAccept(s, { _rseq: i, type: 'translation' }), true,
      `seq=${i} must be accepted`);
  }
});

test('equal _rseq is dropped (ordinary cross-instance duplicate)', () => {
  const s = createFanoutSeqState();
  assert.equal(wouldAccept(s, { _rseq: 10 }), true);
  assert.equal(wouldAccept(s, { _rseq: 10 }), false, 'duplicate seq must drop');
});

test('messages without _rseq always pass (legacy / local delivery)', () => {
  const s = createFanoutSeqState();
  assert.equal(wouldAccept(s, { _rseq: 10 }), true);
  // Local-delivery messages carry no `_rseq` (redis_pubsub.py:186
  // stamps only the published copy). They must not be dedup-gated.
  assert.equal(wouldAccept(s, { type: 'translation', payload: 'hi' }), true);
});

test('post-reset legitimate messages MUST be accepted (red — documents bug)', () => {
  const s = createFanoutSeqState();
  for (let i = 1; i <= 50; i++) {
    assert.equal(wouldAccept(s, { _rseq: i, payload: `pre-${i}` }), true);
  }
  // Memorystore BASIC-tier maintenance restart (persistence disabled)
  // wipes the `worshiptranslate:seq:{org}:{room}` INCR key. The
  // backend stays alive, its reader reconnects, next `publish_room`
  // runs INCR on the now-empty key and stamps `_rseq=1`. The
  // frontend WS has not dropped (no `onopen` reset), so `last=50`.
  // This LEGITIMATE new message must be accepted. Current shipped
  // logic drops it.
  const accepted = wouldAccept(s, { _rseq: 1, payload: 'post-1' });
  assert.equal(accepted, true,
    'post-reset seq=1 must be accepted — current shipped logic drops it');
});

test('intentional cross-segment text repetition is NOT dropped by _rseq', () => {
  const s = createFanoutSeqState();
  // Reference: feat/maintenance-lock commit ec299e7e — the project
  // principle that text-identity cannot be a dedup key. S008 and
  // S009 legitimately repeat the same translated sentence for
  // emphasis; each carries its own higher `_rseq`.
  assert.equal(wouldAccept(s, { _rseq: 100, text: 'God is love.' }), true);
  assert.equal(wouldAccept(s, { _rseq: 101, text: 'God is love.' }), true,
    'repeated text with a higher _rseq must still be accepted');
});

test('ws reconnect resets the dedup state', () => {
  const s = createFanoutSeqState();
  for (let i = 1; i <= 50; i++) wouldAccept(s, { _rseq: i });
  resetFanoutSeqState(s);
  for (let i = 1; i <= 10; i++) {
    assert.equal(wouldAccept(s, { _rseq: i }), true,
      `post-reconnect seq=${i} must be accepted`);
  }
});

test('terminal roomStatus=ended MUST be delivered even if seq was reset (red — documents bug)', () => {
  const s = createFanoutSeqState();
  wouldAccept(s, { _rseq: 999, type: 'translation' });
  // A terminal roomStatus=ended travels through the same
  // `broadcast_room` path and is stamped with `_rseq`. If the seq
  // key reset before the terminal publish (e.g. maintenance restart
  // close to end-of-service), the terminal carries a low `_rseq`.
  // Dropping it leaves listeners on an "ended" service stranded.
  const accepted = wouldAccept(s, {
    _rseq: 1,
    type: 'STATUS',
    roomStatus: 'ended',
    viewerCount: 0,
  });
  assert.equal(accepted, true,
    'terminal event must not be dedup-gated on seq-reset — current shipped logic drops it');
});
