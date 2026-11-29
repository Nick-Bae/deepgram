import assert from "node:assert/strict";
import test from "node:test";
import {
  admitImmediateCaption,
  composeDisplayLines,
  isGeminiFinal,
  hasStrongSentenceEnding,
  joinCaptionContinuation,
  normalizeTranslationMessage,
  pendingPartialPrecedesFinal,
  sameGeminiCaption,
  type CaptionEntry,
  type LivePartialOverlay,
} from "./geminiImmediateCaptions.ts";

const entry = (id: number, seq: number, text: string): CaptionEntry => ({ id, seq, text, addedAt: 0 });

test("identifies Gemini finals without relying only on mode", () => {
  assert.equal(isGeminiFinal({ mode: "gemini_live_translate", partial: false }), true);
  assert.equal(isGeminiFinal({ mode: "reviewed", engine: "gemini-3.5-live-translate-preview", partial: false }), true);
  assert.equal(isGeminiFinal({ mode: "gemini_live_translate", partial: true }), false);
  assert.equal(isGeminiFinal({ mode: "live", engine: "gpt-4o", partial: false }), false);
});

test("admits all sentences atomically and retains four entries total", () => {
  const result = admitImmediateCaption(
    [entry(1, 1, "one"), entry(2, 2, "two")],
    [entry(3, 3, "three"), entry(4, 3, "four"), entry(5, 3, "five")],
    3,
    4,
  );
  assert.deepEqual(result.map((item) => item.text), ["two", "three", "four", "five"]);
});

test("same-sequence revision replaces only that sequence", () => {
  const result = admitImmediateCaption(
    [entry(1, 10, "before"), entry(2, 11, "old a"), entry(3, 11, "old b"), entry(4, 12, "after")],
    [entry(5, 11, "revised")],
    11,
    4,
  );
  assert.deepEqual(result.map((item) => [item.seq, item.text]), [
    [10, "before"], [11, "revised"], [12, "after"],
  ]);
});

test("different sequences are retained in order until normal four-line eviction", () => {
  let displayed: CaptionEntry[] = [];
  for (let seq = 1; seq <= 6; seq += 1) {
    displayed = admitImmediateCaption(displayed, [entry(seq, seq, `line ${seq}`)], seq, 4);
  }
  assert.deepEqual(displayed.map((item) => item.seq), [3, 4, 5, 6]);
});

test("new and legacy websocket shapes normalize to one caption identity", () => {
  const meta = { engine: "gemini-3.5-live-translate-preview", partial: true, seq: 7, rev: 2 };
  const modern = normalizeTranslationMessage({ mode: "realtime", text: "Growing", seq: 7, meta });
  const legacy = normalizeTranslationMessage({ type: "translation", payload: "Growing", meta });
  assert.deepEqual(modern, legacy);
});

test("final shape remains authoritative even when reviewed mode overrides Gemini mode", () => {
  const normalized = normalizeTranslationMessage({
    type: "translation",
    payload: "Authoritative",
    meta: { mode: "reviewed", engine: "gemini-3.5-live-translate-preview", partial: false, is_final: true, seq: 8 },
  });
  assert.ok(normalized);
  assert.equal(isGeminiFinal(normalized.meta), true);
});

test("matching final invalidates its scheduled partial, including an older epoch", () => {
  assert.equal(pendingPartialPrecedesFinal({ seq: 9, previewEpoch: 2 }, { seq: 9, previewEpoch: 2 }), true);
  assert.equal(pendingPartialPrecedesFinal({ seq: 9, previewEpoch: 1 }, { seq: 9, previewEpoch: 2 }), true);
  assert.equal(pendingPartialPrecedesFinal({ seq: 9, previewEpoch: 3 }, { seq: 9, previewEpoch: 2 }), false);
});

test("authoritative final supersedes an older preview but not a newer one", () => {
  assert.equal(pendingPartialPrecedesFinal({ seq: 9, previewEpoch: 1 }, { seq: 9, previewEpoch: 2 }), true);
  assert.equal(pendingPartialPrecedesFinal({ seq: 8, previewEpoch: 99 }, { seq: 9, previewEpoch: 2 }), true);
  assert.equal(pendingPartialPrecedesFinal({ seq: 10, previewEpoch: 0 }, { seq: 9, previewEpoch: 2 }), false);
});

test("stale clear identity cannot match a newer preview using the same sequence", () => {
  assert.equal(sameGeminiCaption({ seq: 10, previewEpoch: 4 }, { seq: 10, previewEpoch: 4 }), true);
  assert.equal(sameGeminiCaption({ seq: 10, previewEpoch: 5 }, { seq: 10, previewEpoch: 4 }), false);
});

test("incomplete finalized fragment joins the next streaming segment", () => {
  assert.equal(hasStrongSentenceEnding("My life"), false);
  assert.equal(hasStrongSentenceEnding("My life."), true);
  assert.equal(
    joinCaptionContinuation("My life", "will be more stable, and I'll help then, I think."),
    "My life will be more stable, and I'll help then, I think.",
  );
  assert.equal(
    joinCaptionContinuation("My life", "My life will be more stable."),
    "My life will be more stable.",
  );
});

// Regression: D008 2026-11-28 capture. A live Gemini partial that was
// already displayed as the current row (or still waiting on its
// throttle timer) MUST NOT reappear on top of a reviewed preview the
// listener has just accepted. Covers two cases from the capture:
//   (a) partial already visible when the reviewed preview arrives
//   (b) partial still waiting on its throttle timer
// The fix displaces the live-gemini-partial overlay before
// syncEnglishLines, so composeDisplayLines runs with livePartial=null
// and the reviewed preview becomes the current row.
test("reviewed preview with no live partial: current row is the reviewed text", () => {
  const displayEntries: CaptionEntry[] = [
    entry(1, 42, "Yet Moses was already speaking to them."),
    entry(2, null as unknown as number,
      "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?"),
  ];
  const lines = composeDisplayLines(displayEntries, null, 3);
  assert.equal(lines[lines.length - 1],
    "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?");
  assert.equal(lines.length, 2);
  assert.equal(lines[0], "Yet Moses was already speaking to them.");
});

test("reviewed preview WITH stale live partial still set: overlay reproduces the D008 bug", () => {
  const displayEntries: CaptionEntry[] = [
    entry(1, 42, "Yet Moses was already speaking to them."),
    // Reviewed preview is appended to history by showReviewedPreview.
    entry(2, null as unknown as number,
      "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?"),
  ];
  const livePartial: LivePartialOverlay = {
    seq: 43,
    prefixSeq: null,
    text: "Why did Moses say to",
  };
  const lines = composeDisplayLines(displayEntries, livePartial, 3);
  // Pre-fix behaviour: the live partial OVERLAYS the reviewed preview
  // as the current row. This test pins the composition rule so the
  // fix (displace live partial BEFORE calling composeDisplayLines)
  // can be verified in the companion test above.
  assert.equal(lines[lines.length - 1], "Why did Moses say to");
});

test("reviewed preview displaces live partial: post-fix composition shows the preview even after a late throttle-timer fire", () => {
  // The throttle timer in useSubtitleSocket.ts fires
  // applyPendingGeminiPartial(generation), which no-ops when the
  // generation is bumped by cancelPendingGeminiPartial(). After the
  // fix, showReviewedPreview calls that cancel path, so even a
  // partial that was queued just before the preview arrived cannot
  // reinstate geminiPreviewRef later. Model the final state after
  // the reviewed preview + the cancelled timer: livePartial is null,
  // display has the reviewed entry as its tail.
  const displayEntries: CaptionEntry[] = [
    entry(1, 42, "Yet Moses was already speaking to them."),
    entry(2, null as unknown as number,
      "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?"),
  ];
  const lines = composeDisplayLines(displayEntries, null, 4);
  assert.deepEqual(lines, [
    "Yet Moses was already speaking to them.",
    "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?",
  ]);
});

test("reviewed preview preserves earlier completed captions in the history", () => {
  const displayEntries: CaptionEntry[] = [
    entry(1, 40, "Brothers and sisters, on Thanksgiving Sunday we look back."),
    entry(2, 41, "Their first harvest was still a long way off."),
    entry(3, 42, "Yet Moses was already speaking to them."),
    entry(4, null as unknown as number,
      "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?"),
  ];
  const lines = composeDisplayLines(displayEntries, null, 4);
  assert.equal(lines.length, 4);
  assert.equal(lines[0], "Brothers and sisters, on Thanksgiving Sunday we look back.");
  assert.equal(lines[1], "Their first harvest was still a long way off.");
  assert.equal(lines[2], "Yet Moses was already speaking to them.");
  assert.equal(lines[3],
    "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?");
});

test("off-script live caption after a reviewed segment still displays through the overlay path", () => {
  // Post-reviewed-final the pipeline returns to Gemini's live
  // path. A fresh Gemini partial sets geminiPreviewRef; the
  // composition rule overlays it as the current row.
  const displayEntries: CaptionEntry[] = [
    entry(1, 42, "Keep that question in mind as you listen to how Moses begins."),
  ];
  const livePartial: LivePartialOverlay = {
    seq: 43,
    prefixSeq: null,
    text: "Verse 2, let's look at that first.",
  };
  const lines = composeDisplayLines(displayEntries, livePartial, 3);
  assert.equal(lines[lines.length - 1], "Verse 2, let's look at that first.");
  assert.equal(lines[0], "Keep that question in mind as you listen to how Moses begins.");
});
