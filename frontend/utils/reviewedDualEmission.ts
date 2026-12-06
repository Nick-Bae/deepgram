/**
 * Hybrid dual-emission dedup predicate (pure for testability).
 *
 * The hybrid backend's `publish_english` emits every reviewed caption
 * twice (new-shape with `mode: "live"` + legacy-shape with
 * `type: "translation"`) — both pass `isReviewedMeta` and would land
 * as two visible rows without a guard. Returns `true` and MUTATES the
 * map iff the incoming `(seq, text)` is an exact twin of a prior entry
 * within `windowMs`; a later publication with the same text but a
 * DIFFERENT seq passes. On miss, records the current entry so the
 * second emission is caught.
 */
export function isReviewedDualEmissionTwin(
  seen: Map<number, { text: string; seenAt: number }>,
  seq: number | null,
  normalizedText: string,
  now: number,
  windowMs: number,
): boolean {
  // Reap stale entries to bound map growth.
  for (const [k, v] of seen) {
    if (now - v.seenAt > windowMs) seen.delete(k);
  }
  if (seq === null || !normalizedText) return false;
  const prior = seen.get(seq);
  if (prior && prior.text === normalizedText && now - prior.seenAt < windowMs) {
    return true;
  }
  seen.set(seq, { text: normalizedText, seenAt: now });
  return false;
}
