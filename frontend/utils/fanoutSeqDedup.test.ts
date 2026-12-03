// Regression test for the `_rseq` dedup logic lifted from
// useTranslationSocket.ts:374–381 and the companion `fanoutSeqRef`
// reset on `ws.onopen` at line 304.
//
// WHY A REPLICA, NOT A LIVE-HOOK TEST
// ===================================
// The dedup logic lives inside the `useTranslationSocket` React hook's
// `ws.onmessage` closure (frontend/utils/useTranslationSocket.ts:348–509).
// It is not reachable from a plain Node test runner without either
//   (a) setting up React + jsdom + a mock WebSocket, or
//   (b) extracting the three-line dedup block into a pure function
//       and importing it from both the hook and this test.
//
// Option (a) is large and brings a test framework dependency the
// project does not currently use. Option (b) is the recommended
// testability change; it is a one-import, two-line production refactor.
// Until that extraction lands, this test re-encodes the dedup logic
// verbatim and asserts the SAME failure mode the live hook exhibits.
//
// WHEN THE REFACTOR LANDS, this test should be replaced by one that
// imports the real `fanoutSeqDedup` function from
// `frontend/utils/fanoutSeqDedup.ts` and exercises it directly.
//
// This test asserts the CORRECT behavior the fix must deliver —
// legitimate post-reset messages must be accepted — so it FAILS
// against the current replica of the shipped dedup. Running this
// file is how we observe the defect; the test turning green is how
// we observe the fix. This avoids the "permanently passing
// regression test that treats incorrect behavior as the desired
// contract" anti-pattern.
//
// Under `--max-instances=1` the live hook never sees `_rseq`
// stamped (see redis_pubsub.py:186–188 — only the Redis-fanout copy
// carries the stamp), so production is unaffected today; this test
// exercises the dedup block directly, bypassing the max-instances
// guard, which is appropriate because the bump to max-instances=2
// is a planned rollout and the defect activates at that boundary.

import { test } from 'node:test';
import assert from 'node:assert/strict';

// -----------------------------------------------------------------
// Replica of the dedup block from useTranslationSocket.ts:374–381.
// Keep this byte-identical in behavior to the live hook. Update it
// and the hook together, in the same commit, whenever the logic
// changes.
// -----------------------------------------------------------------
type RseqMessage = { _rseq?: number; [k: string]: unknown };

class FanoutDedupReplica {
  private fanoutSeqRef: number | null = null;

  reset(): void {
    // Mirrors the `onopen` reset at useTranslationSocket.ts:304.
    this.fanoutSeqRef = null;
  }

  // Returns true if the hook would keep the message (accept + process),
  // false if the hook would drop it as a duplicate. Mirrors
  // useTranslationSocket.ts:374–381.
  accept(msg: RseqMessage): boolean {
    if (typeof msg._rseq === 'number') {
      const last = this.fanoutSeqRef;
      if (last !== null && msg._rseq <= last) {
        return false;
      }
      this.fanoutSeqRef = msg._rseq;
    }
    return true;
  }
}

// -----------------------------------------------------------------
// Baseline sanity: ascending seqs accepted, equal/lower dropped.
// -----------------------------------------------------------------
test('ascending _rseq values are accepted', () => {
  const d = new FanoutDedupReplica();
  for (let i = 1; i <= 50; i++) {
    assert.equal(d.accept({ _rseq: i, type: 'translation' }), true, `seq=${i} must be accepted`);
  }
});

test('equal _rseq is dropped (ordinary cross-instance duplicate)', () => {
  const d = new FanoutDedupReplica();
  assert.equal(d.accept({ _rseq: 10 }), true);
  assert.equal(d.accept({ _rseq: 10 }), false, 'duplicate seq must drop');
});

test('messages without _rseq always pass (legacy / local delivery)', () => {
  const d = new FanoutDedupReplica();
  assert.equal(d.accept({ _rseq: 10 }), true);
  // Local-delivery messages carry no _rseq (redis_pubsub.py:186 stamps
  // only the published copy). They must not be dedup-gated.
  assert.equal(d.accept({ type: 'translation', payload: 'hi' } as RseqMessage), true);
});

// -----------------------------------------------------------------
// THE DEFECT: after a backend-side seq counter reset, legitimate new
// messages are silently dropped by the frontend. No reconnect occurs,
// so the onopen reset path does not fire.
// -----------------------------------------------------------------
test('post-reset legitimate messages MUST be accepted (fails under current replica)', () => {
  const d = new FanoutDedupReplica();

  // Phase 1 — pre-restart publishes.
  for (let i = 1; i <= 50; i++) {
    assert.equal(d.accept({ _rseq: i, payload: `pre-${i}` }), true);
  }

  // Phase 2 — Memorystore restarts. Persistence is DISABLED on the
  // BASIC tier (verified against production configuration), so all
  // keys including `worshiptranslate:seq:{org}:{room}` are wiped.
  // The backend's reader task reconnects, the subscriber resubscribes,
  // and the next `publish_room` runs `INCR` on a now-empty key →
  // returns 1 → stamps `_rseq=1`. The frontend WebSocket has NOT
  // dropped, so `onopen` did not fire, and `fanoutSeqRef` is still 50.
  //
  // Correctness contract: a LEGITIMATE new message (post-reset
  // seq=1 from the SAME backend-publisher, delivered through Redis
  // fanout, intended for the listener) must be accepted. Dropping
  // it strands the listener until seq exceeds the pre-restart high
  // water, which can take an entire sermon's worth of broadcasts.
  const postResetMsg = { _rseq: 1, payload: 'post-1' };
  const accepted = d.accept(postResetMsg);
  assert.equal(
    accepted,
    true,
    'post-reset seq=1 must be accepted — currently dropped by useTranslationSocket.ts:374–381',
  );
});

// -----------------------------------------------------------------
// Legitimate repetition of translated text is NOT this test's
// concern. Ensure the dedup is purely seq-based, not text-based —
// this guards against future "fixes" that would trade one bug for
// another. Reference: feat/maintenance-lock commit ec299e7e
// (seq-aware caption dedup allows cross-segment repetition) — that
// listener-side fix is unrelated to `_rseq` but establishes the
// project principle that text-identity cannot be a dedup key.
// -----------------------------------------------------------------
test('intentional cross-segment text repetition is NOT dropped by _rseq', () => {
  const d = new FanoutDedupReplica();
  // S008 and S009 legitimately repeat the same translated sentence
  // for emphasis — a real pattern in sermons. Each carries its own
  // monotonically higher `_rseq`.
  assert.equal(d.accept({ _rseq: 100, text: 'God is love.' }), true);
  assert.equal(d.accept({ _rseq: 101, text: 'God is love.' }), true,
    'repeated text with a higher _rseq must still be accepted');
});

// -----------------------------------------------------------------
// Reconnect correctness — onopen reset lets a fresh stream through
// (this path works TODAY; included to protect against a fix that
// would accidentally break it).
// -----------------------------------------------------------------
test('ws reconnect resets the dedup state', () => {
  const d = new FanoutDedupReplica();
  for (let i = 1; i <= 50; i++) {
    d.accept({ _rseq: i });
  }

  // Simulated WS reconnect — onopen clears fanoutSeqRef.
  d.reset();

  // A fresh stream with low seqs is accepted.
  for (let i = 1; i <= 10; i++) {
    assert.equal(d.accept({ _rseq: i }), true, `post-reconnect seq=${i} must be accepted`);
  }
});

// -----------------------------------------------------------------
// Terminal roomStatus=ended broadcasts are also stamped with _rseq
// (they go through the same `broadcast_room` path). A naive dedup
// bug that drops terminal events would leave listeners hanging on
// end-of-service. Documented regression.
// -----------------------------------------------------------------
test('terminal roomStatus=ended MUST be delivered even if seq was reset', () => {
  const d = new FanoutDedupReplica();
  d.accept({ _rseq: 999, type: 'translation' });
  // A terminal event arriving after a Redis seq-key reset carries a
  // low seq. Dropping it would strand listeners on an ended service —
  // their browser never sees roomStatus=ended, never auto-closes,
  // and the "disconnected" banner never appears. The fix must
  // accept this.
  const accepted = d.accept({
    _rseq: 1,
    type: 'STATUS',
    roomStatus: 'ended',
    viewerCount: 0,
  });
  assert.equal(
    accepted,
    true,
    'terminal event must not be dedup-gated on seq-reset — currently dropped',
  );
});
