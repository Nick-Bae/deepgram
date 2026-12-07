// utils/useSubtitleSocket.ts
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { appendStreamContextToUrl, resolveStreamContext, type StreamContext } from "./streamContext";
import { API_URL, enforceSecureProtocol } from "./urls";
import { isTerminalRoomClose } from "../lib/wsCloseClassify";
import {
  admitImmediateCaption,
  composeDisplayLines,
  isGeminiFinal,
  isGeminiTranslation,
  isReviewedPreviewDualEmission,
  hasStrongSentenceEnding,
  joinCaptionContinuation,
  normalizeTranslationMessage,
  pendingPartialPrecedesFinal,
  type CaptionEntry,
} from "./geminiImmediateCaptions";

type InterimKR = { type: "interim_kr"; text: string };
type FinalKR   = { type: "final_kr";  text: string };
type FastFinal = { type: "fast_final"; en: string; from?: string };
type ReviewedMeta = {
  mode: "reviewed";
  kind: "preview" | "preview_replace" | "preview_clear";
  utterance_id?: string | null;
  seg_id?: string | number | null;
  from_seg_id?: string | number | null;
};
type Translation = {
  type: "translation";
  payload?: string;
  text?: string;
  lang?: string;
  meta?: {
    translated?: string;
    partial?: boolean;
    seq?: number;
    mode?: string;
    kind?: string;
    utterance_id?: string | null;
    seg_id?: string | number | null;
    from_seg_id?: string | number | null;
    [key: string]: unknown;
  };
};

// Progressive Manuscript Matcher — client priority lane.
// Reviewed captions bypass the live-translation pacing queue so pastors
// see prepared English while the sentence is still being spoken. The
// dwell floor matches the server-side state machine so a preview cannot
// flicker off/replace itself before the audience has time to read it.
const REVIEWED_MIN_DWELL_MS = 1200;

function isReviewedMeta(meta: Translation["meta"]): meta is ReviewedMeta {
  return !!meta && meta.mode === "reviewed" &&
    (meta.kind === "preview" || meta.kind === "preview_replace" || meta.kind === "preview_clear");
}
type DisplayConfig = { type: "display_config"; speed?: number; speedFactor?: number };
type TranslatedAudio = { type: "translated_audio"; data: string; sampleRate?: number; provider?: string };
type GeminiPreviewClear = { type: "gemini_preview_clear"; seq?: number; previewEpoch?: number; roomId?: string };

function isInterim(m: any): m is InterimKR { return m && m.type === "interim_kr" && typeof m.text === "string"; }
function isFinalKR(m: any): m is FinalKR   { return m && m.type === "final_kr"  && typeof m.text === "string"; }
function isFastFinal(m: any): m is FastFinal { return m && m.type === "fast_final" && typeof m.en === "string"; }
function isDisplayConfig(m: any): m is DisplayConfig { return m && m.type === "display_config"; }
function isTranslatedAudio(m: any): m is TranslatedAudio {
  return m && m.type === "translated_audio" && typeof m.data === "string";
}
function isGeminiPreviewClear(m: any): m is GeminiPreviewClear {
  return m && m.type === "gemini_preview_clear";
}

type Options = {
  maxLines?: number;           // how many lines to keep on screen
  track?: "en" | "kr" | "both" // which language(s) to keep as lines
  enabled?: boolean;
  onTranslatedAudio?: (data: string, sampleRate: number, provider?: string) => void;
  // Fired when a final translation message carries `meta.expect_server_audio: true`.
  // Listener page uses this to defer browser SpeechSynthesis until the matching
  // `translated_audio` (Google TTS) message arrives.
  onServerAudioExpected?: (text: string, seq: number | null) => void;
};

const VIEWER_STALE_SOCKET_MS = 90000;
const VIEWER_STALE_SOCKET_CHECK_MS = 15000;
const EN_DUPLICATE_SUPPRESS_MS = 45000;
// Build-time feature switch. A frontend rebuild is required when this changes.
const GEMINI_IMMEDIATE_FINALS = process.env.NEXT_PUBLIC_GEMINI_IMMEDIATE_FINALS === "1";
const VIEWER_LATENCY_TRACE = process.env.NEXT_PUBLIC_VIEWER_LATENCY_TRACE === "1";
const GEMINI_STREAMING_VIEWER = process.env.NEXT_PUBLIC_GEMINI_STREAMING_VIEWER !== "0";
const GEMINI_PARTIAL_THROTTLE_MS = 120;

function normalizeDisplayText(text: string) {
  return text
    .trim()
    .replace(/\s+/g, " ")
    .toLowerCase();
}

export function useSubtitleSocket(explicitUrl?: string, opts: Options = {}) {
  const maxLines = Math.max(1, opts.maxLines ?? 3);
  const track = opts.track ?? "en";
  const enabled = opts.enabled ?? true;
  const onTranslatedAudioRef = useRef(opts.onTranslatedAudio);
  const onServerAudioExpectedRef = useRef(opts.onServerAudioExpected);
  const streamContext = useMemo(() => resolveStreamContext(explicitUrl), [explicitUrl]);

  const [connected, setConnected] = useState(false);
  // True once the server closes with room_ended — the page uses this to
  // switch to a terminal display without waiting on the next /resolve poll.
  const [terminated, setTerminated] = useState(false);
  // The specific room ID the terminated socket was attached to. Set in the
  // WS `onclose` handler using a value captured from the effect's closure at
  // connect time. Callers must use this — not `resolveData.activeRoomId` —
  // to attribute the terminal event to the correct room, because /resolve
  // may already have moved to a NEW room by the time onclose fires.
  const [terminatedRoomId, setTerminatedRoomId] = useState<string | null>(null);

  // live preview (KR interim)
  const [krInterim, setKrInterim] = useState("");

  // latest single finals (if you still want them)
  const [krFinal, setKrFinal] = useState("");
  const [enFinal, setEnFinal] = useState("");

  // NEW: rolling lines
  const [krLines, setKrLines] = useState<string[]>([]);
  const [enLines, setEnLines] = useState<string[]>([]);

  // throttle interim
  const rafId = useRef(0);
  const pendingInterim = useRef<string | null>(null);

  const wsRef = useRef<WebSocket | null>(null);
  const backoff = useRef(0);
  const stopFlag = useRef(false);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const staleSocketTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const lastSocketMessageAtRef = useRef(0);
  const contextRef = useRef<StreamContext>({});

  useEffect(() => {
    onTranslatedAudioRef.current = opts.onTranslatedAudio;
  }, [opts.onTranslatedAudio]);
  useEffect(() => {
    onServerAudioExpectedRef.current = opts.onServerAudioExpected;
  }, [opts.onServerAudioExpected]);

  // Resolve viewing WS URL (append role=viewer)
  const resolvedUrl = useMemo(() => {
    if (!enabled) return "";
    if (explicitUrl) return appendStreamContextToUrl(explicitUrl, streamContext, { role: "viewer" });

    const env = process.env.NEXT_PUBLIC_WS_URL;
    if (env && /^wss?:\/\//i.test(env)) return appendStreamContextToUrl(enforceSecureProtocol(env), streamContext, { role: "viewer" });

    if (typeof window !== "undefined") {
      const { protocol, host } = window.location;
      const wsProto = protocol === "https:" ? "wss:" : "ws:";
      return appendStreamContextToUrl(`${wsProto}//${host}/ws/translate`, streamContext, { role: "viewer" });
    }
    return "";
  }, [enabled, explicitUrl, streamContext]);

  function splitSentences(text: string): string[] {
    const normalized = text.replace(/\r/g, "").trim();
    if (!normalized) return [];
    const sentenceSplit = normalized
      .split(/(?<=[.!?。？！])\s+(?=[A-Z가-힣0-9])/u)
      .map((s) => s.trim())
      .filter(Boolean);
    if (sentenceSplit.length > 1) return sentenceSplit;
    const newlineSplit = normalized.split(/\n+/).map((s) => s.trim()).filter(Boolean);
    if (newlineSplit.length > 1) return newlineSplit;
    return [normalized];
  }

  // --- English display pacing state ---
  type DisplayEntry = CaptionEntry;
  const enQueueRef = useRef<DisplayEntry[]>([]);
  const enDisplayRef = useRef<DisplayEntry[]>([]);
  const nextSlotAtRef = useRef(0);
  const timerRef = useRef<number | null>(null);
  const idCounterRef = useRef(0);
  const lastEnArrivalRef = useRef<number | null>(null);
  const avgEnIntervalRef = useRef<number | null>(null);
  const displaySpeedRef = useRef(1);
  const highestFinalSeqRef = useRef(0);
  // Normalized-text → { seenAt, seq } map used to dedup repeat
  // broadcasts within EN_DUPLICATE_SUPPRESS_MS. Pairing the timestamp
  // with the owning seq preserves duplicate-delivery protection for
  // two shapes of the same final (same seq + same text) while
  // allowing the pastor to legitimately repeat a sentence in a later
  // segment (different seq + same text).
  const recentEnTextRef = useRef<Map<string, { seenAt: number; seq: number | null }>>(new Map());
  const pendingDomTraceRef = useRef<Map<number, {
    receivedAt: number;
    revision: number;
    expected: string[];
    queueDepth: number;
    hidden: boolean;
  }>>(new Map());
  type GeminiPreview = {
    seq: number;
    revision: number;
    previewEpoch: number;
    text: string;
    prefixSeq: number | null;
    prefixText: string;
  };
  const geminiPreviewRef = useRef<GeminiPreview | null>(null);
  const pendingGeminiPartialRef = useRef<GeminiPreview | null>(null);
  const geminiPartialTimerRef = useRef<number | null>(null);
  const geminiPartialGenerationRef = useRef(0);
  const geminiFinalContinuationRef = useRef<Map<number, { prefixSeq: number; prefixText: string }>>(new Map());

  // Reviewed preview state (Progressive Manuscript Matcher priority lane)
  const previewShownAtRef = useRef<number | null>(null);
  const previewLineIdRef = useRef<number | null>(null);
  const previewUtteranceIdRef = useRef<string | null>(null);

  function syncEnglishLines() {
    setEnLines(composeDisplayLines(enDisplayRef.current, geminiPreviewRef.current, maxLines));
  }

  function pushLine(setter: React.Dispatch<React.SetStateAction<string[]>>, text: string) {
    setter((prev) => prev.concat(text).slice(-maxLines));
  }

  function updateEnglishPace(now: number) {
    const last = lastEnArrivalRef.current;
    lastEnArrivalRef.current = now;
    if (!last) return;
    const interval = Math.max(120, Math.min(4000, now - last));
    if (avgEnIntervalRef.current == null) {
      avgEnIntervalRef.current = interval;
    } else {
      avgEnIntervalRef.current = avgEnIntervalRef.current * 0.8 + interval * 0.2;
    }
  }

  function computeLingerMs(text: string) {
    const len = text.length;
    const base = 650;            // fast mode friendly base
    const perChar = 40;          // scale with length so long sentences stay longer
    const paceMs = avgEnIntervalRef.current ?? 1200;
    const fastMs = 700;
    const slowMs = 1700;
    const t = Math.min(1, Math.max(0, (paceMs - fastMs) / (slowMs - fastMs)));
    const factor = 0.7 + t * 0.45; // 0.7..1.15
    const speed = Math.max(0.6, Math.min(1.6, displaySpeedRef.current || 1));
    const minMs = 700 * speed;
    const maxMs = 3200 * speed;
    const dwell = (base + len * perChar) * factor * speed;
    return Math.max(minMs, Math.min(maxMs, dwell));
  }

  function scheduleDrain() {
    if (timerRef.current !== null) return;
    const delay = Math.max(0, nextSlotAtRef.current - Date.now());
    timerRef.current = window.setTimeout(drainQueue, delay);
  }

  function replaceSeq(seq: number | null, entries: DisplayEntry[]): boolean {
    // Try replacing in the pending queue first (latest block with this seq).
    for (let i = enQueueRef.current.length - 1; i >= 0; i--) {
      if (enQueueRef.current[i].seq === seq) {
        let start = i;
        while (start > 0 && enQueueRef.current[start - 1].seq === seq) start--;
        enQueueRef.current.splice(start, enQueueRef.current.length - start, ...entries);
        return true;
      }
      if (enQueueRef.current[i].seq !== seq) break;
    }

    // Otherwise, replace the tail block already on screen.
    for (let i = enDisplayRef.current.length - 1; i >= 0; i--) {
      if (enDisplayRef.current[i].seq === seq) {
        let start = i;
        while (start > 0 && enDisplayRef.current[start - 1].seq === seq) start--;
        let end = i + 1;
        while (end < enDisplayRef.current.length && enDisplayRef.current[end].seq === seq) end++;
        const preservedAddedAt = enDisplayRef.current[start]?.addedAt ?? Date.now();
        const stamped = entries.map((e) => ({ ...e, addedAt: preservedAddedAt }));
        enDisplayRef.current.splice(start, end - start, ...stamped);
        enDisplayRef.current = enDisplayRef.current.slice(-maxLines);
        syncEnglishLines();
        return true;
      }
      if (enDisplayRef.current[i].seq !== seq) break;
    }
    return false;
  }

  function drainQueue() {
    timerRef.current = null;
    const now = Date.now();
    if (now < nextSlotAtRef.current - 5) {
      scheduleDrain();
      return;
    }
    const next = enQueueRef.current.shift();
    if (!next) return;

    const entry = { ...next, addedAt: now };
    enDisplayRef.current = enDisplayRef.current.concat(entry).slice(-maxLines);
    const normalized = normalizeDisplayText(entry.text);
    if (normalized) recentEnTextRef.current.set(normalized, { seenAt: now, seq: entry.seq });
    syncEnglishLines();

    const dwell = computeLingerMs(entry.text);
    nextSlotAtRef.current = now + dwell;
    scheduleDrain();
  }

  function enqueueEnglish(seq: number | null, lines: string[]) {
    if (!lines.length) return;
    const now = Date.now();
    for (const [text, meta] of recentEnTextRef.current) {
      if (now - meta.seenAt > EN_DUPLICATE_SUPPRESS_MS) recentEnTextRef.current.delete(text);
    }
    const filteredLines = lines.filter((line) => {
      const normalized = normalizeDisplayText(line);
      if (!normalized) return false;
      // Seq-aware dedup: suppress only when the SAME seq has already
      // been seen with this text (duplicate delivery — e.g. the backend
      // emits both the new-shape and legacy-shape copy of a reviewed
      // final). A different seq with the same text is the pastor
      // legitimately repeating the sentence in a later segment and
      // must pass. Preview entries carry seq=null and are handled by
      // the in-place preview-replacement path above, so the null
      // vs. null case never reaches here under current flows.
      const recentlyShown = recentEnTextRef.current.get(normalized);
      if (recentlyShown && now - recentlyShown.seenAt < EN_DUPLICATE_SUPPRESS_MS
          && recentlyShown.seq === seq) return false;
      const queued = enQueueRef.current.some((entry) =>
        normalizeDisplayText(entry.text) === normalized && entry.seq === seq);
      if (queued) return false;
      const displayed = enDisplayRef.current.some((entry) =>
        normalizeDisplayText(entry.text) === normalized && entry.seq === seq);
      return !displayed;
    });
    if (!filteredLines.length) return;
    updateEnglishPace(now);
    const entries = filteredLines.map((text) => ({
      id: idCounterRef.current++,
      seq,
      text,
      addedAt: 0,
    }));

    if (replaceSeq(seq, entries)) {
      // Updated content for the same segment; no need to change pacing.
      return;
    }

    enQueueRef.current.push(...entries);
    scheduleDrain();
  }

  function cancelPendingGeminiPartial() {
    geminiPartialGenerationRef.current += 1;
    pendingGeminiPartialRef.current = null;
    if (geminiPartialTimerRef.current !== null) {
      clearTimeout(geminiPartialTimerRef.current);
      geminiPartialTimerRef.current = null;
    }
  }

  function applyPendingGeminiPartial(generation: number) {
    if (generation !== geminiPartialGenerationRef.current) return;
    geminiPartialTimerRef.current = null;
    const pending = pendingGeminiPartialRef.current;
    pendingGeminiPartialRef.current = null;
    if (!pending || pending.seq <= highestFinalSeqRef.current) return;
    const current = geminiPreviewRef.current;
    if (current && pending.seq < current.seq) return;
    geminiPreviewRef.current = pending;
    syncEnglishLines();
  }

  function scheduleGeminiPartial(seq: number, revision: number, previewEpoch: number, text: string) {
    const current = geminiPreviewRef.current;
    if (seq <= highestFinalSeqRef.current || (current && seq < current.seq)) return;
    let prefixSeq: number | null = current?.seq === seq ? current.prefixSeq : null;
    let prefixText = current?.seq === seq ? current.prefixText : "";
    if (prefixSeq === null) {
      const previous = enDisplayRef.current[enDisplayRef.current.length - 1];
      if (previous && previous.seq !== null && previous.seq < seq && !hasStrongSentenceEnding(previous.text)) {
        prefixSeq = previous.seq;
        prefixText = previous.text;
      }
    }
    pendingGeminiPartialRef.current = {
      seq,
      revision,
      previewEpoch,
      prefixSeq,
      prefixText,
      text: joinCaptionContinuation(prefixText, text),
    };
    if (geminiPartialTimerRef.current !== null) return;
    const generation = geminiPartialGenerationRef.current;
    geminiPartialTimerRef.current = window.setTimeout(
      () => applyPendingGeminiPartial(generation),
      GEMINI_PARTIAL_THROTTLE_MS,
    );
  }

  function clearGeminiPreview(seq?: number, previewEpoch?: number) {
    const current = geminiPreviewRef.current;
    const pending = pendingGeminiPartialRef.current;
    if (typeof seq === "number") {
      if ((!current || current.seq !== seq) && (!pending || pending.seq !== seq)) return;
      if (current && current.seq > seq) return;
    }
    if (typeof previewEpoch === "number") {
      const matchesCurrent = current?.previewEpoch === previewEpoch;
      const matchesPending = pending?.previewEpoch === previewEpoch;
      if (!matchesCurrent && !matchesPending) return;
    }
    cancelPendingGeminiPartial();
    if (!current ||
      (typeof seq === "number" && current.seq !== seq) ||
      (typeof previewEpoch === "number" && current.previewEpoch !== previewEpoch)) return;
    geminiPreviewRef.current = null;
    geminiFinalContinuationRef.current.clear();
    syncEnglishLines();
  }

  function admitGeminiFinalImmediately(
    seq: number,
    revision: number,
    lines: string[],
    receivedAt: number,
    authoritativePromotion = false,
  ) {
    if (!lines.length) return;
    const now = Date.now();
    const queueDepthAtReceipt = enQueueRef.current.length;
    for (const [text, meta] of recentEnTextRef.current) {
      if (now - meta.seenAt > EN_DUPLICATE_SUPPRESS_MS) recentEnTextRef.current.delete(text);
    }
    const filteredLines = lines.filter((line) => {
      const normalized = normalizeDisplayText(line);
      if (!normalized) return false;
      // A matching streaming preview is already accepted content. Its final
      // must be promoted even when identical wording appeared in an older
      // sequence during the legacy 45-second text-dedup window.
      if (authoritativePromotion) return true;
      // Preserve the existing text-based duplicate policy. Same-sequence
      // revisions are allowed through so they can replace their own entries.
      if (enDisplayRef.current.some((entry) => entry.seq === seq)) return true;
      // Seq-aware dedup (same rationale as enqueueEnglish above):
      // suppress only when the SAME seq already carries this text.
      // Cross-segment textual repetition is intentional and passes.
      const recentlyShown = recentEnTextRef.current.get(normalized);
      if (recentlyShown && now - recentlyShown.seenAt < EN_DUPLICATE_SUPPRESS_MS
          && recentlyShown.seq === seq) return false;
      const queued = enQueueRef.current.some((entry) =>
        normalizeDisplayText(entry.text) === normalized && entry.seq === seq);
      if (queued) return false;
      return !enDisplayRef.current.some((entry) =>
        normalizeDisplayText(entry.text) === normalized && entry.seq === seq);
    });
    if (!filteredLines.length) {
      if (VIEWER_LATENCY_TRACE) console.info("[VIEWER_LATENCY] final_rejected", {
        roomId: contextRef.current.roomId ?? null, seq, revision, reason: "duplicate_text",
      });
      return;
    }

    const entries = filteredLines.map((text) => ({
      id: idCounterRef.current++, seq, text, addedAt: now,
    }));
    // An engine transition can leave older paced entries queued on the same
    // viewer socket. Admit those first (in their existing order) so making the
    // Gemini final immediate cannot reorder it ahead of accepted older text.
    let nextDisplay = enDisplayRef.current;
    while (enQueueRef.current.length > 0) {
      const pendingSeq = enQueueRef.current[0].seq;
      const pending: DisplayEntry[] = [];
      while (enQueueRef.current[0]?.seq === pendingSeq) {
        pending.push({ ...enQueueRef.current.shift()!, addedAt: now });
      }
      if (pendingSeq !== null) {
        nextDisplay = admitImmediateCaption(nextDisplay, pending, pendingSeq, maxLines);
      } else {
        nextDisplay = nextDisplay.concat(pending).slice(-maxLines);
      }
    }
    enDisplayRef.current = admitImmediateCaption(nextDisplay, entries, seq, maxLines);
    for (const entry of entries) {
      const normalized = normalizeDisplayText(entry.text);
      if (normalized) recentEnTextRef.current.set(normalized, { seenAt: now, seq: entry.seq });
    }
    // A prior caption can leave an empty-queue dwell timer behind. It must
    // not gate this final or wake later and mutate the immediate-only state.
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
      nextSlotAtRef.current = 0;
    }
    pendingDomTraceRef.current.set(seq, {
      receivedAt,
      revision,
      expected: entries.map((entry) => normalizeDisplayText(entry.text)),
      queueDepth: queueDepthAtReceipt,
      hidden: typeof document !== "undefined" && document.visibilityState !== "visible",
    });
    syncEnglishLines();
  }

  // useLayoutEffect runs after React has committed this component's DOM
  // mutations. The duration is browser-local receipt-to-DOM commit, not a
  // physical screen-paint measurement.
  useLayoutEffect(() => {
    if (!VIEWER_LATENCY_TRACE || pendingDomTraceRef.current.size === 0) return;
    const visible = new Set(enLines.map(normalizeDisplayText));
    const committedAt = performance.now();
    for (const [seq, sample] of pendingDomTraceRef.current) {
      const committedCount = sample.expected.filter((text) => visible.has(text)).length;
      console.info("[VIEWER_LATENCY] caption_dom_committed", {
        roomId: contextRef.current.roomId ?? null,
        seq,
        revision: sample.revision,
        receiptToDomMs: Number((committedAt - sample.receivedAt).toFixed(2)),
        expectedEntries: sample.expected.length,
        committedEntries: committedCount,
        queueDepthAtReceipt: sample.queueDepth,
        hidden: sample.hidden,
      });
      pendingDomTraceRef.current.delete(seq);
    }
  }, [enLines]);

  function postPipelineTrace(utteranceId: string | null | undefined, receivedAt: number, renderedAt: number) {
    if (!utteranceId) return;
    try {
      fetch(`${API_URL}/api/pipeline_trace`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ utteranceId, receivedAt, renderedAt }),
        keepalive: true,
      }).catch(() => { /* fire-and-forget */ });
    } catch { /* fire-and-forget */ }
  }

  function clearPreviewFromDisplay() {
    // Deliberately NOT removing the DOM line. An earlier iteration did:
    // preview_clear → wipe display slot → ~1s later the commit-time reviewed
    // lookup or the live-GPT translation broadcast arrived → new line shown
    // via the pacing queue → visible "appear → blank → same text re-appears"
    // flicker. Keeping the line makes preview_clear a state-only reset:
    // - If the follow-up broadcast has the SAME text as the preview, the
    //   dedup check in enqueueEnglish (via enDisplayRef.some) suppresses
    //   it — preview stays put, no duplicate line.
    // - If the follow-up has DIFFERENT text (true deviation / live path
    //   producing a fresh GPT translation), it renders next to the preview
    //   and the maxLines slice rolls the stale preview off naturally.
    // Design doc allows "dim last caption" as an alternative to clear; this
    // is closer to that behavior without adding a dim styling code path.
    previewLineIdRef.current = null;
    previewShownAtRef.current = null;
    previewUtteranceIdRef.current = null;
  }

  // Reviewed captions take ownership of the current row. The Gemini
  // live-partial pipeline — a timer-paced overlay that
  // syncEnglishLines appends over `enDisplayRef` whenever
  // `geminiPreviewRef.current` is set — must be torn down so the just-
  // added reviewed entry isn't immediately overlaid by a stale live
  // partial. Covers both the "already visible" and "still waiting on
  // the throttle timer" cases: `cancelPendingGeminiPartial()` bumps
  // the generation (any pending `applyPendingGeminiPartial` becomes a
  // no-op) and nulls `pendingGeminiPartialRef`; nulling
  // `geminiPreviewRef` removes the currently-overlaid partial.
  // History entries (prior finals) in `enDisplayRef` are preserved.
  function displaceLiveGeminiPartialForReviewed() {
    cancelPendingGeminiPartial();
    geminiPreviewRef.current = null;
  }

  function showReviewedPreview(
    text: string,
    utteranceId: string | null | undefined,
    receivedAt: number,
    seq: number | null = null,
  ) {
    if (!text) return;
    const now = Date.now();
    const normalized = normalizeDisplayText(text);
    if (isReviewedPreviewDualEmission(
      normalized, seq,
      recentEnTextRef.current.get(normalized),
      now, EN_DUPLICATE_SUPPRESS_MS,
    )) return;
    const entry: DisplayEntry = { id: idCounterRef.current++, seq: null, text, addedAt: now };
    enDisplayRef.current = enDisplayRef.current.concat(entry).slice(-maxLines);
    if (normalized) recentEnTextRef.current.set(normalized, { seenAt: now, seq });
    displaceLiveGeminiPartialForReviewed();
    syncEnglishLines();
    setEnFinal(text);
    previewLineIdRef.current = entry.id;
    previewShownAtRef.current = now;
    previewUtteranceIdRef.current = utteranceId ?? null;
    postPipelineTrace(utteranceId, receivedAt, Date.now());
  }

  function replaceReviewedPreview(
    text: string,
    utteranceId: string | null | undefined,
    receivedAt: number,
    seq: number | null = null,
  ) {
    const shownAt = previewShownAtRef.current;
    const now = Date.now();
    // Dwell floor: server-side state machine already enforces this, but
    // clock drift or reordered messages could slip through — belt-and-suspenders.
    if (shownAt !== null && now - shownAt < REVIEWED_MIN_DWELL_MS) return;
    const id = previewLineIdRef.current;
    if (id == null) {
      // No preview on screen — treat as a fresh preview.
      showReviewedPreview(text, utteranceId, receivedAt, seq);
      return;
    }
    const idx = enDisplayRef.current.findIndex((e) => e.id === id);
    if (idx === -1) {
      showReviewedPreview(text, utteranceId, receivedAt, seq);
      return;
    }
    const normalized = normalizeDisplayText(text);
    if (isReviewedPreviewDualEmission(
      normalized, seq,
      recentEnTextRef.current.get(normalized),
      now, EN_DUPLICATE_SUPPRESS_MS,
    )) return;
    const replacement: DisplayEntry = { id: idCounterRef.current++, seq: null, text, addedAt: now };
    enDisplayRef.current = enDisplayRef.current
      .slice(0, idx)
      .concat(replacement)
      .concat(enDisplayRef.current.slice(idx + 1));
    if (normalized) recentEnTextRef.current.set(normalized, { seenAt: now, seq });
    displaceLiveGeminiPartialForReviewed();
    syncEnglishLines();
    setEnFinal(text);
    previewLineIdRef.current = replacement.id;
    previewShownAtRef.current = now;
    previewUtteranceIdRef.current = utteranceId ?? null;
    postPipelineTrace(utteranceId, receivedAt, Date.now());
  }

  function clearReviewedPreview(utteranceId: string | null | undefined, receivedAt: number) {
    const shownAt = previewShownAtRef.current;
    const now = Date.now();
    if (shownAt !== null && now - shownAt < REVIEWED_MIN_DWELL_MS) return;
    clearPreviewFromDisplay();
    postPipelineTrace(utteranceId, receivedAt, Date.now());
  }

  useEffect(() => {
    contextRef.current = streamContext;
    if (!enabled || !resolvedUrl) return;
    stopFlag.current = false;
    // A prior mount may have terminated on room_ended for a different room.
    // Reset here so a new URL (e.g. next service) can connect again.
    setTerminated(false);
    setTerminatedRoomId(null);
    // Local disposed flag captured by every onclose/onmessage created in this
    // effect run. When the effect re-runs (URL change) or unmounts, we set
    // it true — any pending onclose from the old socket short-circuits so
    // it can't stomp state that belongs to the new room.
    let disposedThisRun = false;
    // Snapshot the room ID this effect run is opening a WS against. Captured
    // into the `onclose` closures below so the terminal event carries the
    // correct room ID even if /resolve later transitions to a new room and
    // this run's closures fire late.
    const effectRoomId: string | null = streamContext.roomId ?? null;
    enQueueRef.current = [];
    enDisplayRef.current = [];
    nextSlotAtRef.current = 0;
    lastEnArrivalRef.current = null;
    avgEnIntervalRef.current = null;
    displaySpeedRef.current = 1;
    highestFinalSeqRef.current = 0;
    recentEnTextRef.current = new Map();
    pendingDomTraceRef.current.clear();
    cancelPendingGeminiPartial();
    geminiPreviewRef.current = null;
    geminiFinalContinuationRef.current.clear();
    previewShownAtRef.current = null;
    previewLineIdRef.current = null;
    previewUtteranceIdRef.current = null;
    lastSocketMessageAtRef.current = Date.now();
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    if (staleSocketTimerRef.current !== null) {
      clearInterval(staleSocketTimerRef.current);
      staleSocketTimerRef.current = null;
    }
    setEnLines([]);
    setKrLines([]);

    function scheduleReconnect() {
      if (stopFlag.current) return;
      backoff.current = Math.min(backoff.current * 2 || 800, 8000);
      const jitter = 0.5 + Math.random() * 0.5;
      if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = setTimeout(connect, Math.round(backoff.current * jitter));
    }

    function connect() {
      if (stopFlag.current) return;
      try {
        const ws = new WebSocket(resolvedUrl);
        wsRef.current = ws;

        ws.onopen = () => {
          lastSocketMessageAtRef.current = Date.now();
          setConnected(true);
          backoff.current = 0;
          // Backend assigns seq starting at 0 for every new host session
          // (main.py resets it at connection time). Without this reset, a
          // stale highestFinalSeqRef from an earlier session silently
          // discards every message from the new session — display freezes
          // while backend/TTS keep working. Reset on every (re)connect so
          // the out-of-order filter tracks only the current session.
          highestFinalSeqRef.current = 0;
          if (reconnectTimerRef.current) {
            clearTimeout(reconnectTimerRef.current);
            reconnectTimerRef.current = null;
          }
          try {
            const joinPayload: Record<string, string> = { type: "consumer_join" };
            const ctx = contextRef.current;
            if (ctx.orgId) joinPayload.orgId = ctx.orgId;
            if (ctx.roomId) joinPayload.roomId = ctx.roomId;
            if (ctx.serviceKey) {
              joinPayload.serviceKey = ctx.serviceKey;
              joinPayload.service_key = ctx.serviceKey;
            }
            if (ctx.churchSlug) joinPayload.churchSlug = ctx.churchSlug;
            joinPayload.role = "listener";
            ws.send(JSON.stringify(joinPayload));
          } catch {}
        };
        ws.onclose = (event) => {
          // Stale onclose from a previous effect run (URL change): don't
          // write state that belongs to the new room.
          if (disposedThisRun) return;
          setConnected(false);
          wsRef.current = null;
          // Terminal close: the server has ended the room. Do not reconnect —
          // otherwise a forgotten viewer page would immediately establish a
          // fresh socket, and every close_room_listeners round would re-open
          // the exact leak we set out to fix. Uvicorn's 1012 SIGTERM close
          // must NOT reach this branch — it falls through to reconnect via
          // isTerminalRoomClose's classification.
          if (isTerminalRoomClose({ code: event.code, reason: event.reason })) {
            stopFlag.current = true;
            setTerminated(true);
            // `effectRoomId` was captured from streamContext at the moment
            // THIS ws was opened. Even if the parent has since moved to a
            // new room, this event correctly identifies the room the old
            // socket belonged to.
            setTerminatedRoomId(effectRoomId);
            if (reconnectTimerRef.current) {
              clearTimeout(reconnectTimerRef.current);
              reconnectTimerRef.current = null;
            }
            return;
          }
          scheduleReconnect();
        };
        ws.onerror = () => { /* close will follow */ };

        ws.onmessage = (e) => {
          lastSocketMessageAtRef.current = Date.now();
          try {
            const raw = typeof e.data === "string" ? e.data : new TextDecoder().decode(e.data);
            const msg: unknown = JSON.parse(raw);

            if (isInterim(msg)) {
              const txt = msg.text || "";
              pendingInterim.current = txt;
              if (!rafId.current) {
                rafId.current = requestAnimationFrame(() => {
                  rafId.current = 0;
                  setKrInterim(pendingInterim.current || "");
                  pendingInterim.current = null;
                });
              }
              return;
            }

            if (isFinalKR(msg)) {
              const t = (msg.text || "").trim();
              setKrFinal(t);
              setKrInterim("");
              if (track === "kr" || track === "both") pushLine(setKrLines, t);
              return;
            }

            if (isGeminiPreviewClear(msg)) {
              if (GEMINI_STREAMING_VIEWER) clearGeminiPreview(msg.seq, msg.previewEpoch);
              return;
            }

            const translation = normalizeTranslationMessage(msg);
            if (translation) {
              const receivedAt = Date.now();
              const receivedAtPerf = performance.now();

              // Progressive Manuscript Matcher — priority lane.
              // Reviewed-mode messages have no `seq` and would otherwise be
              // dropped by the guard below. Render them immediately, bypassing
              // the live-translation pacing queue.
              if (isReviewedMeta(translation.meta as Translation["meta"])) {
                if (track !== "en" && track !== "both") return;
                const reviewedMeta = translation.meta as ReviewedMeta;
                const utteranceId = typeof reviewedMeta.utterance_id === "string" ? reviewedMeta.utterance_id : null;
                if (reviewedMeta.kind === "preview") {
                  showReviewedPreview(translation.text.trim(), utteranceId, receivedAt, translation.seq);
                } else if (reviewedMeta.kind === "preview_replace") {
                  replaceReviewedPreview(translation.text.trim(), utteranceId, receivedAt, translation.seq);
                } else if (reviewedMeta.kind === "preview_clear") {
                  clearReviewedPreview(utteranceId, receivedAt);
                }
                return;
              }

              const seq = translation.seq;
              const meta = translation.meta;
              const t = translation.text.trim();
              const revision = typeof meta.rev === "number" ? meta.rev : 0;
              const previewEpoch = typeof meta.preview_epoch === "number" ? meta.preview_epoch : 0;
              if (meta.partial === true) {
                if (GEMINI_STREAMING_VIEWER && isGeminiTranslation(meta) && seq !== null && t) {
                  scheduleGeminiPartial(seq, revision, previewEpoch, t);
                }
                return;
              }
              if (seq === null) {
                if (VIEWER_LATENCY_TRACE && isGeminiFinal(meta)) {
                  console.info("[VIEWER_LATENCY] final_rejected", {
                    roomId: contextRef.current.roomId ?? null,
                    seq,
                    reason: "missing_sequence",
                  });
                }
                return;
              }
              if (seq < highestFinalSeqRef.current) {
                if (VIEWER_LATENCY_TRACE && isGeminiFinal(meta)) {
                  console.info("[VIEWER_LATENCY] final_rejected", {
                    roomId: contextRef.current.roomId ?? null,
                    seq,
                    highestFinalSeq: highestFinalSeqRef.current,
                    reason: "stale_sequence",
                  });
                }
                return; // discard a translation that completed after a newer segment
              }
              const matchingPreview = GEMINI_STREAMING_VIEWER && isGeminiFinal(meta) &&
                ((geminiPreviewRef.current?.seq === seq && geminiPreviewRef.current.previewEpoch <= previewEpoch) ||
                  (pendingGeminiPartialRef.current?.seq === seq && pendingGeminiPartialRef.current.previewEpoch <= previewEpoch));
              const continuationPreview = [geminiPreviewRef.current, pendingGeminiPartialRef.current]
                .find((preview) => preview?.seq === seq && preview.previewEpoch <= previewEpoch && preview.prefixSeq !== null);
              if (continuationPreview?.prefixSeq !== null && continuationPreview?.prefixSeq !== undefined) {
                geminiFinalContinuationRef.current.set(seq, {
                  prefixSeq: continuationPreview.prefixSeq,
                  prefixText: continuationPreview.prefixText,
                });
              }
              const continuation = geminiFinalContinuationRef.current.get(seq);
              const displayText = continuation
                ? joinCaptionContinuation(continuation.prefixText, t)
                : t;
              if (continuation) {
                enDisplayRef.current = enDisplayRef.current.filter((entry) => entry.seq !== continuation.prefixSeq);
              }
              const sameSeqAlreadyFinal = enDisplayRef.current.some((entry) => entry.seq === seq);
              const pendingPartial = pendingGeminiPartialRef.current;
              if (isGeminiFinal(meta) && pendingPartialPrecedesFinal(pendingPartial, { seq, previewEpoch })) {
                cancelPendingGeminiPartial();
              }
              // A final supersedes a preview from the same/older caption
              // identity. Preserve only a genuinely newer preview, which can
              // arrive before an out-of-order older final.
              if (pendingPartialPrecedesFinal(geminiPreviewRef.current, { seq, previewEpoch })) {
                geminiPreviewRef.current = null;
              }
              if (seq > highestFinalSeqRef.current) {
                highestFinalSeqRef.current = seq;
              }
              if (!t) return;
              // Reviewed final whose text matches the preview entry
              // currently on screen: splitSentences (below) will enqueue
              // one row per sentence, but the preview is a single
              // full-text row. Dedup by normalized text (used by
              // enqueueEnglish) can't catch this because the preview
              // string is longer than either individual sentence —
              // nothing is byte-equal. Remove the preview entry in place
              // so the final's split-sentence rows take its slot. Narrow
              // guard: must be a reviewed final, must still have a
              // preview on screen, and the texts must match normalized.
              // Non-reviewed live finals fall through to the existing
              // keep-preview-row + text-dedup path (per the
              // clearPreviewFromDisplay comment).
              const isReviewedFinal =
                (meta as { mode?: unknown }).mode === "reviewed" &&
                (meta as { is_final?: unknown }).is_final === true;
              if (isReviewedFinal && previewLineIdRef.current != null) {
                const previewId = previewLineIdRef.current;
                const previewEntry = enDisplayRef.current.find((e) => e.id === previewId);
                if (previewEntry) {
                  const normPrev = normalizeDisplayText(previewEntry.text);
                  const normFinal = normalizeDisplayText(displayText);
                  if (normPrev && normPrev === normFinal) {
                    enDisplayRef.current = enDisplayRef.current.filter((e) => e.id !== previewId);
                    recentEnTextRef.current.delete(normPrev);
                    syncEnglishLines();
                  }
                }
              }
              // Live translation arrived — drop any lingering reviewed preview
              // so pacing shows only the authoritative live text (unconfirmed-
              // commit path). If text matches the preview, dedup below skips it.
              if (previewLineIdRef.current != null) clearPreviewFromDisplay();
              // Backend hint: server-side TTS audio is on its way for this line.
              // Listener page uses this to hold off SpeechSynthesis so we don't
              // double-play the sentence.
              if (meta.expect_server_audio === true) {
                try { onServerAudioExpectedRef.current?.(t, seq); } catch { /* ignore */ }
              }
              setEnFinal(displayText);
              if (track === "en" || track === "both") {
                const lines = splitSentences(displayText);
                // Streaming promotion is always immediate. The general
                // immediate-finals switch is intentionally not required.
                const immediate = isGeminiFinal(meta) && (
                  matchingPreview || sameSeqAlreadyFinal || GEMINI_IMMEDIATE_FINALS
                );
                if (VIEWER_LATENCY_TRACE && isGeminiFinal(meta)) {
                  console.info("[VIEWER_LATENCY] final_received", {
                    roomId: contextRef.current.roomId ?? null,
                    seq,
                    revision,
                    immediate,
                    queueDepth: enQueueRef.current.length,
                    residualDwellMs: Math.max(0, nextSlotAtRef.current - Date.now()),
                    hidden: document.visibilityState !== "visible",
                  });
                }
                if (immediate) {
                  admitGeminiFinalImmediately(
                    seq,
                    revision,
                    lines,
                    receivedAtPerf,
                    matchingPreview,
                  );
                } else {
                  if (VIEWER_LATENCY_TRACE && isGeminiFinal(meta)) {
                    pendingDomTraceRef.current.set(seq, {
                      receivedAt: receivedAtPerf,
                      revision,
                      expected: lines.map(normalizeDisplayText),
                      queueDepth: enQueueRef.current.length,
                      hidden: document.visibilityState !== "visible",
                    });
                  }
                  enqueueEnglish(seq, lines);
                }
              }
              return;
            }

            if (isDisplayConfig(msg)) {
              const raw = typeof msg.speed === "number" ? msg.speed : msg.speedFactor;
              const next = typeof raw === "number" && Number.isFinite(raw) ? raw : 1;
              displaySpeedRef.current = Math.max(0.6, Math.min(1.6, next));
              return;
            }

            if (isTranslatedAudio(msg)) {
              onTranslatedAudioRef.current?.(
                msg.data,
                typeof msg.sampleRate === "number" ? msg.sampleRate : 24000,
                msg.provider,
              );
              return;
            }

            if (isFastFinal(msg)) {
              // Skip fast_final previews on the public display to avoid showing drafts
              return;
            }
          } catch { /* ignore non-JSON */ }
        };
      } catch {
        scheduleReconnect();
      }
    }

    staleSocketTimerRef.current = setInterval(() => {
      const ws = wsRef.current;
      if (stopFlag.current || !ws || ws.readyState !== WebSocket.OPEN) return;
      const idleMs = Date.now() - lastSocketMessageAtRef.current;
      if (idleMs < VIEWER_STALE_SOCKET_MS) return;
      console.warn("[VIEWER][WS][stale-reconnect]", { idleMs });
      try { ws.close(4000, "stale_viewer_socket"); } catch {}
    }, VIEWER_STALE_SOCKET_CHECK_MS);

    connect();
    return () => {
      disposedThisRun = true;
      stopFlag.current = true;
      setConnected(false);
      if (reconnectTimerRef.current) {
        clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
      if (rafId.current) cancelAnimationFrame(rafId.current);
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
      cancelPendingGeminiPartial();
      geminiPreviewRef.current = null;
      geminiFinalContinuationRef.current.clear();
      if (staleSocketTimerRef.current !== null) {
        clearInterval(staleSocketTimerRef.current);
        staleSocketTimerRef.current = null;
      }
      try { wsRef.current?.close(); } catch {}
      wsRef.current = null;
    };
  }, [enabled, resolvedUrl, streamContext, track, maxLines]);

  return {
    connected,
    terminated,
    terminatedRoomId,
    // live preview
    krInterim,
    // latest final (single)
    krFinal,
    enFinal,
    // rolling lines for multi-line display
    krLines,
    enLines,
  };
}
