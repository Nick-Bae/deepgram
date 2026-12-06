// utils/useSubtitleSocket.ts
import { useEffect, useMemo, useRef, useState } from "react";
import { appendStreamContextToUrl, resolveStreamContext, type StreamContext } from "./streamContext";
import { API_URL, enforceSecureProtocol } from "./urls";
import { isTerminalRoomClose } from "../lib/wsCloseClassify";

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

function isInterim(m: any): m is InterimKR { return m && m.type === "interim_kr" && typeof m.text === "string"; }
function isFinalKR(m: any): m is FinalKR   { return m && m.type === "final_kr"  && typeof m.text === "string"; }
function isFastFinal(m: any): m is FastFinal { return m && m.type === "fast_final" && typeof m.en === "string"; }
function isTranslation(m: any): m is Translation { return m && m.type === "translation"; }
function isDisplayConfig(m: any): m is DisplayConfig { return m && m.type === "display_config"; }
function isTranslatedAudio(m: any): m is TranslatedAudio {
  return m && m.type === "translated_audio" && typeof m.data === "string";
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

import { isReviewedDualEmissionTwin } from "./reviewedDualEmission";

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
  type DisplayEntry = { id: number; seq: number | null; text: string; addedAt: number };
  const enQueueRef = useRef<DisplayEntry[]>([]);
  const enDisplayRef = useRef<DisplayEntry[]>([]);
  const nextSlotAtRef = useRef(0);
  const timerRef = useRef<number | null>(null);
  const idCounterRef = useRef(0);
  const lastEnArrivalRef = useRef<number | null>(null);
  const avgEnIntervalRef = useRef<number | null>(null);
  const displaySpeedRef = useRef(1);
  const highestFinalSeqRef = useRef(0);
  const recentEnTextRef = useRef<Map<string, number>>(new Map());
  // Reviewed-preview dual-emission dedup. The hybrid backend's
  // publish_english emits every reviewed caption twice (new-shape +
  // legacy-shape) and both pass isReviewedMeta on arrival. Without
  // this map the listener would append two identical rows (or
  // replace once and append once). Keyed by publication seq →
  // (normalized text, seenAt). A later segment that genuinely
  // repeats the same text has a DIFFERENT seq and passes.
  const recentReviewedBySeqRef = useRef<Map<number, { text: string; seenAt: number }>>(new Map());

  // Reviewed preview state (Progressive Manuscript Matcher priority lane)
  const previewShownAtRef = useRef<number | null>(null);
  const previewLineIdRef = useRef<number | null>(null);
  const previewUtteranceIdRef = useRef<string | null>(null);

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
        setEnLines(enDisplayRef.current.map((e) => e.text));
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
    if (normalized) recentEnTextRef.current.set(normalized, now);
    setEnLines(enDisplayRef.current.map((e) => e.text));

    const dwell = computeLingerMs(entry.text);
    nextSlotAtRef.current = now + dwell;
    scheduleDrain();
  }

  function enqueueEnglish(seq: number | null, lines: string[]) {
    if (!lines.length) return;
    const now = Date.now();
    for (const [text, seenAt] of recentEnTextRef.current) {
      if (now - seenAt > EN_DUPLICATE_SUPPRESS_MS) recentEnTextRef.current.delete(text);
    }
    const filteredLines = lines.filter((line) => {
      const normalized = normalizeDisplayText(line);
      if (!normalized) return false;
      const recentlyShownAt = recentEnTextRef.current.get(normalized);
      if (recentlyShownAt && now - recentlyShownAt < EN_DUPLICATE_SUPPRESS_MS) return false;
      const queued = enQueueRef.current.some((entry) => normalizeDisplayText(entry.text) === normalized);
      if (queued) return false;
      const displayed = enDisplayRef.current.some((entry) => normalizeDisplayText(entry.text) === normalized);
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

  function showReviewedPreview(text: string, utteranceId: string | null | undefined, receivedAt: number) {
    if (!text) return;
    const now = Date.now();
    const entry: DisplayEntry = { id: idCounterRef.current++, seq: null, text, addedAt: now };
    enDisplayRef.current = enDisplayRef.current.concat(entry).slice(-maxLines);
    const normalized = normalizeDisplayText(text);
    if (normalized) recentEnTextRef.current.set(normalized, now);
    setEnLines(enDisplayRef.current.map((e) => e.text));
    setEnFinal(text);
    previewLineIdRef.current = entry.id;
    previewShownAtRef.current = now;
    previewUtteranceIdRef.current = utteranceId ?? null;
    postPipelineTrace(utteranceId, receivedAt, Date.now());
  }

  function replaceReviewedPreview(text: string, utteranceId: string | null | undefined, receivedAt: number) {
    const shownAt = previewShownAtRef.current;
    const now = Date.now();
    // Dwell floor: server-side state machine already enforces this, but
    // clock drift or reordered messages could slip through — belt-and-suspenders.
    if (shownAt !== null && now - shownAt < REVIEWED_MIN_DWELL_MS) return;
    const id = previewLineIdRef.current;
    if (id == null) {
      // No preview on screen — treat as a fresh preview.
      showReviewedPreview(text, utteranceId, receivedAt);
      return;
    }
    const idx = enDisplayRef.current.findIndex((e) => e.id === id);
    if (idx === -1) {
      showReviewedPreview(text, utteranceId, receivedAt);
      return;
    }
    const replacement: DisplayEntry = { id: idCounterRef.current++, seq: null, text, addedAt: now };
    enDisplayRef.current = enDisplayRef.current
      .slice(0, idx)
      .concat(replacement)
      .concat(enDisplayRef.current.slice(idx + 1));
    const normalized = normalizeDisplayText(text);
    if (normalized) recentEnTextRef.current.set(normalized, now);
    setEnLines(enDisplayRef.current.map((e) => e.text));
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

            if (isTranslation(msg)) {
              const receivedAt = Date.now();

              // Progressive Manuscript Matcher — priority lane.
              // Reviewed-mode messages have no `seq` and would otherwise be
              // dropped by the guard below. Render them immediately, bypassing
              // the live-translation pacing queue.
              if (isReviewedMeta(msg.meta)) {
                if (track !== "en" && track !== "both") return;
                const utteranceId = typeof msg.meta.utterance_id === "string" ? msg.meta.utterance_id : null;
                const text =
                  (typeof msg.payload === "string" && msg.payload) ||
                  (typeof msg.text === "string" && msg.text) ||
                  "";
                // Dual-emission dedup: the hybrid publisher sends new-
                // shape AND legacy-shape for each publication. Both
                // carry the same meta.seq. Skip the twin.
                const metaSeqRaw = (msg.meta as { seq?: unknown }).seq;
                const seq = typeof metaSeqRaw === "number" ? metaSeqRaw : null;
                const normalized = normalizeDisplayText(text);
                if (
                  isReviewedDualEmissionTwin(
                    recentReviewedBySeqRef.current,
                    seq,
                    normalized,
                    receivedAt,
                    EN_DUPLICATE_SUPPRESS_MS,
                  )
                ) {
                  return;
                }
                if (msg.meta.kind === "preview") {
                  showReviewedPreview(text.trim(), utteranceId, receivedAt);
                } else if (msg.meta.kind === "preview_replace") {
                  replaceReviewedPreview(text.trim(), utteranceId, receivedAt);
                } else if (msg.meta.kind === "preview_clear") {
                  clearReviewedPreview(utteranceId, receivedAt);
                }
                return;
              }

              const seq =
                typeof msg.meta?.seq === "number"
                  ? msg.meta.seq
                  : typeof (msg.meta as any)?.segment_id === "number"
                  ? Number((msg.meta as any).segment_id)
                  : null;
              if (msg.meta?.partial || seq === null) {
                return; // ignore previews lacking a final sequence id
              }
              if (seq < highestFinalSeqRef.current) {
                return; // discard a translation that completed after a newer segment
              }
              if (seq > highestFinalSeqRef.current) {
                highestFinalSeqRef.current = seq;
              }
              const text =
                (typeof msg.payload === "string" && msg.payload) ||
                (typeof msg.meta?.translated === "string" && msg.meta.translated) ||
                "";
              const t = text.trim();
              if (!t) return;
              // Live translation arrived — drop any lingering reviewed preview
              // so pacing shows only the authoritative live text (unconfirmed-
              // commit path). If text matches the preview, dedup below skips it.
              if (previewLineIdRef.current != null) clearPreviewFromDisplay();
              // Backend hint: server-side TTS audio is on its way for this line.
              // Listener page uses this to hold off SpeechSynthesis so we don't
              // double-play the sentence.
              if (msg.meta && (msg.meta as any).expect_server_audio === true) {
                try { onServerAudioExpectedRef.current?.(t, seq); } catch { /* ignore */ }
              }
              setEnFinal(t);
              if (track === "en" || track === "both") enqueueEnglish(seq, splitSentences(t));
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
