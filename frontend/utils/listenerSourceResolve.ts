// frontend/utils/listenerSourceResolve.ts
//
// Resolve the Korean source label the viewer sees paired with a
// finalized English translation. Core rule: an EXPLICITLY empty
// src from the backend is "known empty" (the backend determined
// no pairing could be established) and MUST NOT be silently
// replaced with the producer-side local Korean (clauseRef /
// lastInterimRef). That silent replacement is how the "it, the…"
// final ended up visibly captioned with Korean 기다리던 소식을 듣고
// on 2026-11-26 even though those two texts do not correspond.
//
// Only when the backend never sent a src field at all (older
// legacy shapes) do we fall back to the local producer state —
// that is a defensive display, not a pairing claim.
//
// Reference: the Google Live API explicitly states input and
// output transcription are independent streams with no ordering
// guarantee (https://ai.google.dev/api/live). Our backend emits
// src="" for commits where the known-pair snapshot was empty at
// the moment English output began. That is honest; the viewer
// should see it.

export type ResolveInput = {
  // What the backend put in meta.source_text / src.text for this
  // final. `undefined` means "field missing"; "" means "known
  // empty". The two are DISTINCT by design.
  incomingSrcText: string | undefined;
  // Producer-side local Korean the host has been typing/speaking
  // most recently. Only usable as a DEFENSIVE display when the
  // backend did not provide any src information. Never a pairing
  // claim.
  localClauseKo: string;
  localInterimKo: string;
};

export type ResolveResult = {
  // The string to display under the English final. Empty string
  // means "do not claim a Korean pair". Callers should clear any
  // previously-displayed source when this is "".
  displaySrc: string;
  // True when the backend explicitly said "no known pair". The
  // caller should prefer clearing the display over leaving stale
  // text visible.
  isKnownUnknown: boolean;
  // True when the displayed source came from the backend. False
  // when it is a defensive display from local producer state.
  isBackendProvided: boolean;
};

export function resolveListenerDisplaySrc(
  input: ResolveInput,
): ResolveResult {
  const { incomingSrcText, localClauseKo, localInterimKo } = input;
  const backendProvided = typeof incomingSrcText === "string";
  if (backendProvided) {
    const trimmed = (incomingSrcText as string).trim();
    return {
      displaySrc: trimmed,
      isKnownUnknown: trimmed.length === 0,
      isBackendProvided: true,
    };
  }
  // Legacy / older shapes that didn't carry src at all.
  const fallback = (localClauseKo || "").trim() || (localInterimKo || "").trim();
  return {
    displaySrc: fallback,
    isKnownUnknown: false,
    isBackendProvided: false,
  };
}
