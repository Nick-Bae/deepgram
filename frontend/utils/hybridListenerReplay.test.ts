// Generated replay: drives the pure listener dedup helper
// (`isReviewedDualEmissionTwin`) with the exact message shapes the
// hybrid backend's `HybridSession.publish_english` emits
// (backend/app/hybrid_deepgram_gemini.py). Both new-shape and
// legacy-shape carry the same `meta.seq`; both pass `isReviewedMeta`;
// the dedup must let the first through and suppress the second so
// the listener renders one visible row per publication.
//
// Not a browser replay — a GENERATED fixture, labeled as such.
// The real-browser replay harness
// (`backend/scripts/replay_listener_from_capture.mjs`) still requires
// a listener.jsonl capture; this test covers the dedup contract
// without the Chromium dependency.

import test from "node:test";
import assert from "node:assert/strict";
import { isReviewedDualEmissionTwin } from "./reviewedDualEmission.ts";

type Seen = Map<number, { text: string; seenAt: number }>;
const WINDOW_MS = 45_000;

type HybridMessage = {
  shape: "new" | "legacy";
  seq: number;
  text: string;
  mode: "preview" | "live";
  isGeminiOffScript?: boolean;
};

// Shape of a single hybrid publication → the backend emits exactly
// these two messages for every publish_english call.
function publication(seq: number, text: string, mode: "preview" | "live", isGeminiOffScript = false): HybridMessage[] {
  return [
    { shape: "new", seq, text, mode, isGeminiOffScript },
    { shape: "legacy", seq, text, mode, isGeminiOffScript },
  ];
}

// Drives the same dedup predicate `useSubtitleSocket` calls inline
// and counts how many messages would actually be rendered.
function driveListener(messages: HybridMessage[]): { rendered: HybridMessage[]; suppressed: HybridMessage[] } {
  const seen: Seen = new Map();
  const rendered: HybridMessage[] = [];
  const suppressed: HybridMessage[] = [];
  let now = 1000;
  for (const m of messages) {
    const twin = isReviewedDualEmissionTwin(seen, m.seq, m.text, now, WINDOW_MS);
    if (twin) suppressed.push(m);
    else rendered.push(m);
    now += 3; // ~3ms between new and legacy emissions
  }
  return { rendered, suppressed };
}

test("replay: one reviewed preview publish yields one rendered row", () => {
  const messages = publication(101, "Brothers and sisters, when Thanksgiving Sunday comes, we naturally look back.", "preview");
  const { rendered, suppressed } = driveListener(messages);
  assert.equal(rendered.length, 1);
  assert.equal(suppressed.length, 1);
  assert.equal(rendered[0].shape, "new");
  assert.equal(suppressed[0].shape, "legacy");
});

test("replay: prepared-A preview, then off-script-B Gemini final — one row per publication, in order", () => {
  const messages = [
    // Prepared A: reviewed-preview dual emission
    ...publication(101, "Today's text is Mark 14.", "preview"),
    // Off-script B: Gemini final, dual emission (same dedup applies)
    ...publication(102, "That reminds me of a time at camp last summer.", "live", true),
    // Prepared C: next reviewed preview
    ...publication(103, "And we gather here to hear the Word.", "preview"),
  ];
  const { rendered, suppressed } = driveListener(messages);
  assert.equal(rendered.length, 3, "three publications → three rendered rows");
  assert.equal(suppressed.length, 3, "three legacy-shape twins → three suppressed");
  assert.deepEqual(
    rendered.map((m) => ({ seq: m.seq, shape: m.shape, text: m.text.slice(0, 30), isGeminiOffScript: !!m.isGeminiOffScript })),
    [
      { seq: 101, shape: "new", text: "Today's text is Mark 14.", isGeminiOffScript: false },
      { seq: 102, shape: "new", text: "That reminds me of a time at c", isGeminiOffScript: true },
      { seq: 103, shape: "new", text: "And we gather here to hear the", isGeminiOffScript: false },
    ],
  );
});

test("replay: two different segments with the same English text still each render (seq differs)", () => {
  // Same reviewed English appears in two different segments — e.g. "Amen." repeats.
  const messages = [
    ...publication(201, "Amen.", "live"),
    ...publication(202, "Amen.", "live"),
  ];
  const { rendered, suppressed } = driveListener(messages);
  assert.equal(rendered.length, 2, "both legitimate repeats render");
  assert.equal(suppressed.length, 2, "only the dual-emission twins are suppressed");
});

test("replay: a 9-publication worship-service-like sequence renders exactly 9 rows", () => {
  const messages: HybridMessage[] = [];
  for (let i = 0; i < 9; i++) {
    messages.push(...publication(300 + i, `Reviewed caption ${i}.`, "preview"));
  }
  const { rendered } = driveListener(messages);
  assert.equal(rendered.length, 9, "9 publishes → 9 rows, not 18");
});
