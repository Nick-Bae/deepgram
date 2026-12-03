// Pure extraction of the fanout `_rseq` dedup logic from
// useTranslationSocket.ts. The behavior is BYTE-IDENTICAL to the
// inline block that used to live at the two sites marked in the
// hook (declaration + onopen reset + onmessage check). This file
// exists so the dedup can be exercised directly by regression tests
// without React / jsdom / mock-WebSocket machinery.
//
// DO NOT CHANGE BEHAVIOR IN THIS FILE without a paired change to the
// hook callsite. The known dedup defect (silent drop after a Redis
// seq-counter reset, including terminal roomStatus=ended) lives
// HERE — it will be fixed by a separate, approved change.

export type FanoutSeqState = { last: number | null };

export const createFanoutSeqState = (): FanoutSeqState => ({ last: null });

/** Mirrors the onopen path (used to be `fanoutSeqRef.current = null`). */
export const resetFanoutSeqState = (state: FanoutSeqState): void => {
  state.last = null;
};

/**
 * Decide whether a message carrying `_rseq` should be accepted by
 * the frontend. Mirrors the shipped inline block (useTranslationSocket.ts
 * check `if (last !== null && raw._rseq <= last) return;`): any
 * `_rseq` lower than or equal to the state's `last` value is treated
 * as a duplicate; any strictly greater `_rseq` advances `last`.
 *
 * A message whose `_rseq` is not a number is NOT this function's
 * concern — the hook checks `typeof raw._rseq === 'number'` first
 * and never calls this on non-numeric values. The function still
 * tolerates non-numeric input by accepting it, so a future caller
 * that drops that guard does not accidentally invert the semantics.
 *
 * Returns true if the message should be accepted (and advances
 * `last`); false if it should be dropped.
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
