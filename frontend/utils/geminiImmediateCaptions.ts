export type CaptionEntry = {
  id: number;
  seq: number | null;
  text: string;
  addedAt: number;
};

export type GeminiCaptionIdentity = { seq: number; previewEpoch: number };

export function sameGeminiCaption(
  left: GeminiCaptionIdentity | null | undefined,
  right: GeminiCaptionIdentity | null | undefined,
): boolean {
  return !!left && !!right && left.seq === right.seq && left.previewEpoch === right.previewEpoch;
}

export function pendingPartialPrecedesFinal(
  pending: GeminiCaptionIdentity | null | undefined,
  finalIdentity: GeminiCaptionIdentity,
): boolean {
  return !!pending && (
    pending.seq < finalIdentity.seq ||
    (pending.seq === finalIdentity.seq && pending.previewEpoch <= finalIdentity.previewEpoch)
  );
}

export function hasStrongSentenceEnding(text: string): boolean {
  return /[.!?。？！][\s"'’”)]*$/.test(text.trim());
}

/**
 * True when this reviewed-preview delivery is the dual-emission twin
 * of one already displayed: publish_english emits every publication
 * twice (new-shape + legacy-shape). The listener normalizes both and
 * both pass isReviewedMeta, so showReviewedPreview would land twice
 * without this check. Both shapes carry the same meta.seq — a
 * seq-aware identity, not a text one, so a later segment that
 * legitimately repeats the same sentence (different seq) passes.
 */
export function isReviewedPreviewDualEmission(
  normalizedText: string | null | undefined,
  seq: number | null,
  lastSeen: { seenAt: number; seq: number | null } | undefined,
  now: number,
  windowMs: number,
): boolean {
  if (!normalizedText) return false;
  if (seq === null) return false;
  if (!lastSeen) return false;
  if (now - lastSeen.seenAt >= windowMs) return false;
  return lastSeen.seq === seq;
}

export type LivePartialOverlay = {
  seq: number;
  prefixSeq: number | null;
  text: string;
};

/** Build the visible caption lines from completed display entries,
 * optionally overlaying a live Gemini partial as the current (last)
 * row. Mirrors useSubtitleSocket.syncEnglishLines exactly so the
 * composition rule can be covered by pure tests. */
export function composeDisplayLines(
  displayEntries: readonly CaptionEntry[],
  livePartial: LivePartialOverlay | null,
  maxLines: number,
): string[] {
  if (!livePartial) {
    return displayEntries.slice(-maxLines).map((e) => e.text);
  }
  const completedCapacity = Math.max(0, maxLines - 1);
  const completedEntries = livePartial.prefixSeq === null
    ? displayEntries
    : displayEntries.filter((e) => e.seq !== livePartial.prefixSeq);
  const completed = completedCapacity > 0
    ? completedEntries.slice(-completedCapacity).map((e) => e.text)
    : [];
  return completed.concat(livePartial.text);
}

export function joinCaptionContinuation(prefix: string, incoming: string): string {
  const left = prefix.trim();
  const right = incoming.trim();
  if (!left) return right;
  if (!right) return left;
  const normalizedLeft = left.toLocaleLowerCase();
  const normalizedRight = right.toLocaleLowerCase();
  if (normalizedRight.startsWith(normalizedLeft)) return right;
  if (normalizedLeft.endsWith(normalizedRight)) return left;
  return `${left} ${right}`;
}

export type TranslationMeta = {
  engine?: unknown;
  mode?: unknown;
  partial?: unknown;
  is_final?: unknown;
};

export function isGeminiTranslation(meta: TranslationMeta | null | undefined): boolean {
  return !!meta && (meta.mode === "gemini_live_translate" ||
    (typeof meta.engine === "string" && meta.engine.startsWith("gemini-") && meta.engine.includes("live-translate")));
}

export function isGeminiFinal(meta: TranslationMeta | null | undefined): boolean {
  if (!meta || meta.partial === true || meta.is_final === false) return false;
  return isGeminiTranslation(meta);
}

export type NormalizedTranslation = {
  text: string;
  seq: number | null;
  meta: TranslationMeta & Record<string, unknown>;
};

/** Normalize the room broadcast's new (`mode` + `text`) and legacy
 * (`type: translation` + `payload`) shapes into one identity-bearing event. */
export function normalizeTranslationMessage(message: unknown): NormalizedTranslation | null {
  if (!message || typeof message !== "object") return null;
  const value = message as Record<string, unknown>;
  const isLegacy = value.type === "translation";
  const isNew = typeof value.mode === "string" && typeof value.text === "string";
  if (!isLegacy && !isNew) return null;
  const rawMeta = value.meta && typeof value.meta === "object"
    ? value.meta as Record<string, unknown>
    : {};
  const seq = typeof rawMeta.seq === "number"
    ? rawMeta.seq
    : typeof rawMeta.segment_id === "number"
      ? rawMeta.segment_id
      : typeof value.seq === "number"
        ? value.seq
        : null;
  const text = isLegacy
    ? (typeof value.payload === "string" ? value.payload : typeof value.text === "string" ? value.text : "")
    : String(value.text ?? "");
  return {
    text,
    seq,
    meta: {
      ...rawMeta,
      partial: typeof rawMeta.partial === "boolean" ? rawMeta.partial : value.mode === "realtime",
      is_final: typeof rawMeta.is_final === "boolean" ? rawMeta.is_final : value.mode === "live",
    },
  };
}

/**
 * Atomically admit every sentence from one accepted Gemini final.
 * Only the same sequence may be replaced; a different sequence is never
 * discarded to catch up. The returned list already observes maxLines.
 */
export function admitImmediateCaption(
  displayed: readonly CaptionEntry[],
  incoming: readonly CaptionEntry[],
  seq: number,
  maxLines: number,
): CaptionEntry[] {
  const first = displayed.findIndex((entry) => entry.seq === seq);
  if (first === -1) {
    return displayed.concat(incoming).slice(-maxLines);
  }

  let last = first + 1;
  while (last < displayed.length && displayed[last].seq === seq) last += 1;
  return displayed.slice(0, first).concat(incoming, displayed.slice(last)).slice(-maxLines);
}
