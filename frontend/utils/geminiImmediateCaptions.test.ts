import assert from "node:assert/strict";
import test from "node:test";
import {
  admitImmediateCaption,
  composeDisplayLines,
  isGeminiFinal,
  isReviewedPreviewDualEmission,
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

// Regression: D008 history-duplicate 2026-11-28 verify run. The
// reviewed preview arrives as a single full-text entry; the reviewed
// final arrives with the SAME text, then splitSentences expands it
// into one row per sentence. Without in-place preview removal, the
// listener's visible rows contain BOTH the preview's full-text row
// AND the final's per-sentence rows, duplicating the last sentence.
// The fix removes the preview entry whose normalized text matches
// the final's text, then enqueueEnglish adds the split sentences
// into the freed slot. The next three tests model the state at the
// composeDisplayLines boundary across the four phases of the fix.
const S008_FULL =
  "Why tell them this before they even set foot in the land? Why not wait until they'd brought in their first harvest?";
const S008_SENT1 = "Why tell them this before they even set foot in the land?";
const S008_SENT2 = "Why not wait until they'd brought in their first harvest?";

test("reviewed preview alone: single full-text row, no duplicate", () => {
  const entries: CaptionEntry[] = [entry(1, null as unknown as number, S008_FULL)];
  const lines = composeDisplayLines(entries, null, 4);
  assert.deepEqual(lines, [S008_FULL]);
});

test("reviewed final without preview removal: full-text + split rows produces duplicate (pins the pre-fix state)", () => {
  // Models what composeDisplayLines produces when the preview row is
  // still present AND the split-sentence entries have been enqueued.
  const entries: CaptionEntry[] = [
    entry(1, null as unknown as number, S008_FULL),     // leftover preview row
    entry(2, 2001, S008_SENT1),                         // final split sentence 1
    entry(3, 2001, S008_SENT2),                         // final split sentence 2
  ];
  const lines = composeDisplayLines(entries, null, 4);
  // Last sentence appears twice: once as the trailing clause of the
  // preview row and once on its own.
  const last_sentence_as_own_row = lines.filter((l) => l === S008_SENT2).length;
  const preview_rows_ending_with_last_sentence =
    lines.filter((l) => l.endsWith(S008_SENT2) && l !== S008_SENT2).length;
  assert.equal(last_sentence_as_own_row, 1);
  assert.equal(preview_rows_ending_with_last_sentence, 1);
});

test("reviewed final with preview-row removal (post-fix): each S008 sentence appears exactly once", () => {
  // After the dedup fix, when the reviewed final matches the preview
  // text, the preview entry is removed from enDisplayRef before the
  // split sentences are enqueued. Resulting entries are only the
  // per-sentence rows.
  const entries: CaptionEntry[] = [
    entry(2, 2001, S008_SENT1),
    entry(3, 2001, S008_SENT2),
  ];
  const lines = composeDisplayLines(entries, null, 4);
  assert.deepEqual(lines, [S008_SENT1, S008_SENT2]);
  assert.equal(lines.filter((l) => l === S008_SENT1).length, 1);
  assert.equal(lines.filter((l) => l === S008_SENT2).length, 1);
  assert.equal(lines.filter((l) => l.endsWith(S008_SENT2) && l !== S008_SENT2).length, 0);
});

test("cross-segment intentional repetition: S009 unique sentence still displays after S008 rows", () => {
  // S009 happens to repeat S008's second sentence verbatim, then
  // continues with an original sentence. With seq-aware dedup, the
  // repeated-sentence entry is kept as its own S009 occurrence AND
  // the unique S009 sentence displays.
  const entries: CaptionEntry[] = [
    entry(2, 2001, S008_SENT1),
    entry(3, 2001, S008_SENT2),
    entry(5, 2003, S008_SENT2),                  // S009's occurrence
    entry(6, 2003, "Keep that question in mind."),
  ];
  const lines = composeDisplayLines(entries, null, 4);
  assert.equal(lines.length, 4);
  assert.equal(lines[lines.length - 1], "Keep that question in mind.");
  // The repeated sentence appears twice in history (once per owning
  // segment). Compose just renders; the ownership distinction lives
  // on CaptionEntry.seq.
  assert.equal(lines.filter((l) => l === S008_SENT2).length, 2);
  assert.equal(entries.filter((e) => e.text === S008_SENT2)[0].seq, 2001);
  assert.equal(entries.filter((e) => e.text === S008_SENT2)[1].seq, 2003);
});

// Regression: seq-aware dedup in enqueueEnglish and
// admitGeminiFinalImmediately. Models the filter predicates as pure
// comparisons over (normalized text, seq) tuples so the rule can be
// covered by unit tests without mounting the hook.
function wouldSuppress(
  displayed: readonly CaptionEntry[],
  incomingSeq: number | null,
  incomingText: string,
): boolean {
  const n = incomingText.trim().toLocaleLowerCase();
  return displayed.some(
    (e) => e.text.trim().toLocaleLowerCase() === n && e.seq === incomingSeq,
  );
}

test("seq-aware dedup: duplicate delivery of the same final (new + legacy shape) is suppressed", () => {
  const displayed: CaptionEntry[] = [entry(2, 2001, S008_SENT2)];
  // Second copy arrives with same seq and same text — must be suppressed.
  assert.equal(wouldSuppress(displayed, 2001, S008_SENT2), true);
});

test("seq-aware dedup: cross-segment textual repetition (different seq, same text) passes", () => {
  const displayed: CaptionEntry[] = [entry(2, 2001, S008_SENT2)];
  // S009 reviewed final seq=2003 with the same wording must NOT be suppressed.
  assert.equal(wouldSuppress(displayed, 2003, S008_SENT2), false);
});

test("seq-aware dedup: a truly new sentence (no prior entry at any seq) passes", () => {
  const displayed: CaptionEntry[] = [entry(2, 2001, S008_SENT2)];
  assert.equal(wouldSuppress(displayed, 2003, "Keep that question in mind."), false);
});

test("dual-emission dedup: identical reviewed preview with same seq arriving back-to-back is caught", () => {
  const now = 1000;
  // First delivery: no prior entry → no suppression.
  assert.equal(
    isReviewedPreviewDualEmission("as the boat filled with water", 5, undefined, now, 45000),
    false,
  );
  // Second delivery (legacy shape of the same publish) 2ms later → suppressed.
  assert.equal(
    isReviewedPreviewDualEmission(
      "as the boat filled with water", 5,
      { seenAt: now, seq: 5 },
      now + 2, 45000,
    ),
    true,
  );
});

test("dual-emission dedup: same text in a later segment (different seq) is NOT suppressed", () => {
  const now = 2000;
  // Pastor genuinely repeats the sentence later; new seq.
  assert.equal(
    isReviewedPreviewDualEmission(
      "do you remember the storm", 12,
      { seenAt: now - 1000, seq: 4 },
      now, 45000,
    ),
    false,
  );
});

test("dual-emission dedup: outside the window, same seq is NOT suppressed", () => {
  const now = 100000;
  // seenAt is 50s ago — past 45s window.
  assert.equal(
    isReviewedPreviewDualEmission(
      "yet jesus was asleep in the boat", 7,
      { seenAt: now - 50000, seq: 7 },
      now, 45000,
    ),
    false,
  );
});

test("dual-emission dedup: seq=null (no identity available) never suppresses", () => {
  const now = 3000;
  assert.equal(
    isReviewedPreviewDualEmission(
      "when they woke him", null,
      { seenAt: now, seq: null },
      now, 45000,
    ),
    false,
  );
});

test("dual-emission dedup: empty/null text never suppresses", () => {
  const now = 4000;
  assert.equal(
    isReviewedPreviewDualEmission("", 5, { seenAt: now, seq: 5 }, now, 45000),
    false,
  );
});
