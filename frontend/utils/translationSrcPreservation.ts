// frontend/utils/translationSrcPreservation.ts
//
// Pure helpers for preserving a known source-pairing across
// duplicate / follow-up broadcasts of the same translation event.
//
// Why this exists
// ---------------
// The backend emits every translation twice: once in the new shape
// (`{ mode, text, src: {...}, ... }`) and once in the legacy shape
// (`{ type: "translation", payload, meta: {...} }`). Historically the
// legacy shape omitted `meta.source_text`; the second-arriving
// clobber would erase whatever source the first message had, letting
// TranslationBox fall back to the current Korean partial as a
// fabricated pairing. Even with the backend now carrying source on
// both shapes, we keep this defense so a future regression can't
// quietly reintroduce the bug.
//
// Identity key is `(gen, seq)`. `seq` alone is not an identity key:
// the backend resets its counter on WS reconnect, so two sessions
// can both have `seq=1` with unrelated content. We track a local
// `gen` (session generation) that increments on every socket open
// and refuse to inherit state across a gen change.

export type SrcEvent = {
  gen: number;
  seq: number;
  srcText?: string;
  srcLang?: string;
};

export type ResolveSrcInput<T extends SrcEvent | null> = {
  prev: T;
  gen: number;
  seq: number;
  incomingSrcText: string | undefined;
  incomingSrcLang?: string | undefined;
};

export type ResolvedSrc = {
  srcText: string | undefined;
  srcLang: string | undefined;
};

/**
 * Decide what `srcText` / `srcLang` an incoming event should expose,
 * preserving a prior non-empty value when THIS event matches the
 * prior event's `(gen, seq)` and the incoming src is absent/empty.
 *
 * Rules:
 *   1. Non-empty incoming srcText always wins (authoritative update).
 *   2. Missing or empty incoming srcText preserves the prior value
 *      only when `(gen, seq)` match the prior event — i.e., this is
 *      a known duplicate/follow-up of the same event WITHIN the same
 *      session.
 *   3. Cross-session (different `gen`) never inherits. A reconnected
 *      session's seq=1 is a DIFFERENT event from the previous
 *      session's seq=1 even though the numeric seq matches.
 *   4. seq=0 is treated as "no identity yet"; initial state's
 *      seq=0 never acts as prior.
 */
export function resolveSrcPreserving<T extends SrcEvent | null>(
  args: ResolveSrcInput<T>,
): ResolvedSrc {
  const { prev, gen, seq, incomingSrcText, incomingSrcLang } = args;
  const sameEvent =
    prev !== null &&
    typeof prev === "object" &&
    prev.gen === gen &&
    prev.seq === seq &&
    seq !== 0;
  const incomingHasText =
    typeof incomingSrcText === "string" && incomingSrcText.length > 0;
  // srcText: non-empty incoming wins. Missing or empty incoming
  // preserves prior ONLY on same-event.
  const srcText = incomingHasText
    ? incomingSrcText
    : sameEvent
    ? prev!.srcText
    : incomingSrcText;
  // srcLang: incoming wins when set. Missing incoming preserves
  // prior ONLY on same-event (so a refreshed srcText on the same
  // event still carries its language).
  const srcLang = incomingSrcLang ?? (sameEvent ? prev!.srcLang : undefined);
  return { srcText, srcLang };
}
