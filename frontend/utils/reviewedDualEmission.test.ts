import test from "node:test";
import assert from "node:assert/strict";
import { isReviewedDualEmissionTwin } from "./reviewedDualEmission.ts";

type Seen = Map<number, { text: string; seenAt: number }>;

const WINDOW_MS = 45_000;

test("first (seq, text) is not a twin and is recorded", () => {
  const seen: Seen = new Map();
  const result = isReviewedDualEmissionTwin(seen, 42, "hello world", 1000, WINDOW_MS);
  assert.equal(result, false);
  assert.equal(seen.size, 1);
  const entry = seen.get(42);
  assert.ok(entry);
  assert.equal(entry.text, "hello world");
  assert.equal(entry.seenAt, 1000);
});

test("same (seq, text) within window is a twin and is skipped", () => {
  const seen: Seen = new Map();
  isReviewedDualEmissionTwin(seen, 42, "hello world", 1000, WINDOW_MS);
  const result = isReviewedDualEmissionTwin(seen, 42, "hello world", 1050, WINDOW_MS);
  assert.equal(result, true);
});

test("same text with different seq passes (cross-segment repeat allowed)", () => {
  const seen: Seen = new Map();
  isReviewedDualEmissionTwin(seen, 42, "amen", 1000, WINDOW_MS);
  const result = isReviewedDualEmissionTwin(seen, 43, "amen", 1500, WINDOW_MS);
  assert.equal(result, false);
});

test("different text with same seq passes (seq reused across publishes is impossible but doesn't false-positive)", () => {
  const seen: Seen = new Map();
  isReviewedDualEmissionTwin(seen, 42, "first text", 1000, WINDOW_MS);
  const result = isReviewedDualEmissionTwin(seen, 42, "different text", 1050, WINDOW_MS);
  assert.equal(result, false);
});

test("same (seq, text) outside window is not a twin", () => {
  const seen: Seen = new Map();
  isReviewedDualEmissionTwin(seen, 42, "hello", 1000, WINDOW_MS);
  const result = isReviewedDualEmissionTwin(seen, 42, "hello", 1000 + WINDOW_MS + 1, WINDOW_MS);
  assert.equal(result, false);
});

test("seq=null never suppresses", () => {
  const seen: Seen = new Map();
  const result = isReviewedDualEmissionTwin(seen, null, "hello", 1000, WINDOW_MS);
  assert.equal(result, false);
  // null-seq entries must not populate the map (there's no key to look up).
  assert.equal(seen.size, 0);
});

test("empty text never suppresses", () => {
  const seen: Seen = new Map();
  const result = isReviewedDualEmissionTwin(seen, 42, "", 1000, WINDOW_MS);
  assert.equal(result, false);
});

test("stale entries are reaped when a fresh event arrives", () => {
  const seen: Seen = new Map();
  isReviewedDualEmissionTwin(seen, 1, "old", 100, WINDOW_MS);
  isReviewedDualEmissionTwin(seen, 2, "also old", 500, WINDOW_MS);
  assert.equal(seen.size, 2);
  // Jump far past the window + record a new event; prior two must be gone.
  // seenAt(1)=100 and seenAt(2)=500 → need now > 500 + WINDOW_MS to reap both.
  isReviewedDualEmissionTwin(seen, 3, "new", 500 + WINDOW_MS + 100, WINDOW_MS);
  assert.ok(!seen.has(1));
  assert.ok(!seen.has(2));
  assert.ok(seen.has(3));
});

test("twin at window edge: still within-window is still a twin", () => {
  const seen: Seen = new Map();
  isReviewedDualEmissionTwin(seen, 42, "edge", 1000, WINDOW_MS);
  // seenAt=1000, now=1000+WINDOW_MS-1 → still inside; suppress.
  const result = isReviewedDualEmissionTwin(seen, 42, "edge", 1000 + WINDOW_MS - 1, WINDOW_MS);
  assert.equal(result, true);
});

test("hybrid-like sequence: 3 publishes, each with new+legacy twin, yields 3 passes 3 skips", () => {
  const seen: Seen = new Map();
  let now = 1000;
  const texts = ["S020 text", "S021 text", "S022 text"];
  const seqs = [101, 102, 103];
  let passed = 0;
  let suppressed = 0;
  for (let i = 0; i < 3; i++) {
    // new-shape
    if (isReviewedDualEmissionTwin(seen, seqs[i], texts[i], now, WINDOW_MS)) suppressed++; else passed++;
    now += 5;
    // legacy-shape twin, same seq+text
    if (isReviewedDualEmissionTwin(seen, seqs[i], texts[i], now, WINDOW_MS)) suppressed++; else passed++;
    now += 2000; // next publish ~2s later
  }
  assert.equal(passed, 3);
  assert.equal(suppressed, 3);
});
