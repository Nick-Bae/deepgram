import assert from "node:assert/strict";
import test from "node:test";
import {
  admitImmediateCaption,
  isGeminiFinal,
  hasStrongSentenceEnding,
  joinCaptionContinuation,
  normalizeTranslationMessage,
  pendingPartialPrecedesFinal,
  sameGeminiCaption,
  type CaptionEntry,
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
