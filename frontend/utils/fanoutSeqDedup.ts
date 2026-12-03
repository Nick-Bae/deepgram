// Fanout-layer deduplication for messages arriving on the listener
// WebSocket. The hook calls these functions on every incoming frame.
//
// Two tiers:
//
//   1. `_rid` dedup (S6, preferred). Every broadcast event is stamped
//      with an opaque, globally-unique `_rid` at the backend fanout
//      boundary (ConnectionManager.broadcast_room). The frontend keeps
//      a bounded, insertion-ordered Set of recently seen IDs. A seen
//      ID means a duplicate (local + cross-instance delivery of the
//      same event); an unseen ID means a fresh event, accepted and
//      recorded.
//
//      LIMITATION: duplicate suppression is bounded by the retention
//      window (default 3,000 IDs ≈ 5 minutes of continuous speech at
//      10 broadcasts/sec). A duplicate arriving after its ID has been
//      evicted will be accepted a second time. This is acceptable
//      because the fanout's actual delivery latency is on the order
//      of milliseconds and in-flight duplicates exist only within a
//      Redis-roundtrip window.
//
//      SCOPE: an unseen `_rid` establishes event identity for
//      duplicate suppression ONLY. It does NOT establish that the
//      message belongs to the current room session, and existing
//      stale-session and lifecycle validation elsewhere in the hook
//      must remain intact.
//
//   2. `_rseq` HWM dedup (legacy, retained for backward compatibility).
//      Used when a message has no `_rid` — i.e. produced by an older
//      backend revision during a mixed-revision deploy. Mirrors the
//      exact drop condition the hook shipped before S6: any `_rseq`
//      less than or equal to the last-seen value is a duplicate.
//      This path carries the known reset-and-terminal defects; it is
//      kept because removing it would break mixed-revision
//      compatibility. Remove in a future stage, after fleet-wide S6
//      adoption.
//
// Messages carrying neither `_rid` nor `_rseq` are accepted (local
// delivery below pubsub, or a legacy synthesis path).

export type FanoutSeqState = { last: number | null };

export const createFanoutSeqState = (): FanoutSeqState => ({ last: null });

export const resetFanoutSeqState = (state: FanoutSeqState): void => {
  state.last = null;
};

/**
 * Legacy `_rseq` HWM dedup. Byte-equivalent to the pre-S6 shipped
 * logic. Returns true to accept + advance HWM; false to drop.
 */
export const shouldAcceptFanoutMessage = (
  state: FanoutSeqState,
  rseq: unknown,
): boolean => {
  if (typeof rseq !== 'number') return true;
  if (state.last !== null && rseq <= state.last) return false;
  state.last = rseq;
  return true;
};

// ---------------------------------------------------------------
// S6 — `_rid` dedup with bounded insertion-ordered Set.
// ---------------------------------------------------------------

export type RidDedupState = {
  readonly ids: Set<string>;
  cap: number;
};

export const DEFAULT_RID_CAP = 3000;

// Longest `_rid` the frontend will trust. The server generates
// `uuid.uuid4().hex` → 32 characters. 128 is 4× headroom and
// still bounds malicious / mixed-revision payloads to a known-small
// per-entry size. A `_rid` longer than this is treated as absent
// (fallback to legacy `_rseq` path).
export const MAX_RID_LENGTH = 128;

export const createRidDedup = (cap: number = DEFAULT_RID_CAP): RidDedupState => ({
  ids: new Set<string>(),
  cap: Math.max(1, Math.floor(cap)),
});

export const resetRidDedup = (state: RidDedupState): void => {
  state.ids.clear();
};

const _validRid = (rid: unknown): rid is string =>
  typeof rid === 'string' && rid.length > 0 && rid.length <= MAX_RID_LENGTH;

/**
 * Returns true to ACCEPT the message (and record its `_rid`), false
 * to DROP it as a duplicate. Non-string or empty `_rid` values are
 * treated as absent and ACCEPTED (the caller's responsibility to
 * pass through to the legacy `_rseq` path).
 *
 * Insertion-ordered Set. `Set` iteration order is insertion order in
 * ES2015+, so when the Set exceeds `cap` we evict the oldest entry
 * (first iteration result). O(1) amortized per call.
 *
 * Bounded: a malformed or adversarial stream that keeps producing
 * new `_rid` values cannot grow memory beyond `cap` entries.
 */
export const shouldAcceptRid = (
  state: RidDedupState,
  rid: unknown,
): boolean => {
  if (!_validRid(rid)) {
    // Not an S6 id — caller decides whether to fall back to `_rseq`.
    return true;
  }
  if (state.ids.has(rid)) return false;
  state.ids.add(rid);
  if (state.ids.size > state.cap) {
    // Evict the oldest. `Set.values()` iterates in insertion order;
    // `next()` returns the first inserted value still present.
    const iter = state.ids.values();
    const first = iter.next();
    if (!first.done) state.ids.delete(first.value);
  }
  return true;
};

/**
 * Convenience: did a given _rid-bearing message get accepted? Returns
 * - 'accept-rid'   — had a valid `_rid`, first time seen
 * - 'drop-rid'     — had a valid `_rid`, previously seen
 * - 'fallback'     — no valid `_rid`; caller should use legacy path
 *
 * The hook can switch on this return value to choose whether to run
 * the legacy `_rseq` check.
 */
export type RidDecision = 'accept-rid' | 'drop-rid' | 'fallback';

export const classifyRid = (
  state: RidDedupState,
  rid: unknown,
): RidDecision => {
  if (!_validRid(rid)) return 'fallback';
  if (state.ids.has(rid)) return 'drop-rid';
  state.ids.add(rid);
  if (state.ids.size > state.cap) {
    const iter = state.ids.values();
    const first = iter.next();
    if (!first.done) state.ids.delete(first.value);
  }
  return 'accept-rid';
};
