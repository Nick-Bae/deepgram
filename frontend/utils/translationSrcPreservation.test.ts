import assert from "node:assert/strict";
import test from "node:test";

import {
  resolveSrcPreserving,
  type SrcEvent,
} from "./translationSrcPreservation.ts";

function ev(partial: Partial<SrcEvent>): SrcEvent {
  return {
    gen: 1,
    seq: 1,
    srcText: undefined,
    srcLang: undefined,
    ...partial,
  };
}

test("non-empty incoming src always wins (authoritative update)", () => {
  const prev = ev({ gen: 1, seq: 10, srcText: "오래된", srcLang: "ko" });
  const out = resolveSrcPreserving({
    prev,
    gen: 1,
    seq: 10,
    incomingSrcText: "최신",
    incomingSrcLang: "ko",
  });
  assert.equal(out.srcText, "최신");
  assert.equal(out.srcLang, "ko");
});

test("same-seq duplicate without source does NOT erase a known source", () => {
  // Shape 3 (new) delivers srcText. Shape 1 (legacy) follows for the
  // same seq with meta.source_text missing. The legacy must not
  // clobber srcText — else TranslationBox falls back to
  // clauseRef/lastInterimRef and fabricates a pairing.
  const prev = ev({ gen: 1, seq: 42, srcText: "하나님은", srcLang: "ko" });
  const out = resolveSrcPreserving({
    prev,
    gen: 1,
    seq: 42,
    incomingSrcText: undefined,
    incomingSrcLang: undefined,
  });
  assert.equal(out.srcText, "하나님은");
  assert.equal(out.srcLang, "ko");
});

test("same-seq duplicate with EMPTY string src preserves prior", () => {
  const prev = ev({ gen: 1, seq: 7, srcText: "말씀", srcLang: "ko" });
  const out = resolveSrcPreserving({
    prev,
    gen: 1,
    seq: 7,
    incomingSrcText: "",
    incomingSrcLang: "ko",
  });
  // Empty string is treated as "known empty" by the backend, but at
  // the preservation layer we only preserve when src is EMPTY or
  // MISSING on this duplicate — otherwise the backend's "known empty"
  // for a NEW event would wrongly inherit prior src. The caller is
  // responsible for distinguishing "new event with known-empty src"
  // from "same event with missing src" via (gen, seq).
  assert.equal(out.srcText, "말씀");
});

test("new seq cannot inherit prior seq's source", () => {
  const prev = ev({ gen: 1, seq: 42, srcText: "이전 문장", srcLang: "ko" });
  const out = resolveSrcPreserving({
    prev,
    gen: 1,
    seq: 43,
    incomingSrcText: undefined,
    incomingSrcLang: undefined,
  });
  assert.equal(out.srcText, undefined);
  assert.equal(out.srcLang, undefined);
});

test("cross-session (different gen) never inherits even for same seq", () => {
  // Backend's per-session seq counter restarts at 1 on reconnect.
  // The new session's seq=1 is a DIFFERENT event.
  const prev = ev({ gen: 1, seq: 1, srcText: "이전 세션 문장", srcLang: "ko" });
  const out = resolveSrcPreserving({
    prev,
    gen: 2, // new session
    seq: 1,
    incomingSrcText: undefined,
    incomingSrcLang: undefined,
  });
  assert.equal(out.srcText, undefined);
});

test("seq=0 is not an identity — never inherits", () => {
  // Initial React state has seq=0. A real event with seq=0 would be
  // a backend bug; we don't want initial state to bleed into any
  // follow-up event.
  const prev = ev({ gen: 1, seq: 0, srcText: "초기 상태", srcLang: "ko" });
  const out = resolveSrcPreserving({
    prev,
    gen: 1,
    seq: 0,
    incomingSrcText: undefined,
    incomingSrcLang: undefined,
  });
  assert.equal(out.srcText, undefined);
});

test("null prev — no inheritance possible", () => {
  const out = resolveSrcPreserving({
    prev: null,
    gen: 1,
    seq: 5,
    incomingSrcText: undefined,
    incomingSrcLang: undefined,
  });
  assert.equal(out.srcText, undefined);
  assert.equal(out.srcLang, undefined);
});

test("unknown-source event (no src on any shape) is reported as unknown — never silently filled", () => {
  // The whole point of the preservation layer is to make "unknown"
  // observable: if no shape ever carried src for this (gen, seq),
  // the resolved srcText stays undefined. TranslationBox then
  // chooses whether to show "(no source)" or blank, but it does NOT
  // get a fabricated pairing from this helper.
  const prev = ev({ gen: 1, seq: 100, srcText: undefined, srcLang: undefined });
  const out = resolveSrcPreserving({
    prev,
    gen: 1,
    seq: 100,
    incomingSrcText: undefined,
    incomingSrcLang: undefined,
  });
  assert.equal(out.srcText, undefined);
});

test("late partial for a finalized seq cannot overwrite known src with empty", () => {
  // Finalized at seq=5 with src "A". A late partial (same seq,
  // arriving after the final) with missing src must not erase.
  const prev = ev({ gen: 1, seq: 5, srcText: "A", srcLang: "ko" });
  const out = resolveSrcPreserving({
    prev,
    gen: 1,
    seq: 5,
    incomingSrcText: undefined,
    incomingSrcLang: undefined,
  });
  assert.equal(out.srcText, "A");
});

test("srcLang inherits only on same-event; mismatched events get undefined", () => {
  const prev = ev({ gen: 1, seq: 9, srcText: "본문", srcLang: "ko" });
  // Same event (missing lang) — inherit.
  assert.equal(
    resolveSrcPreserving({
      prev,
      gen: 1,
      seq: 9,
      incomingSrcText: "본문",
      incomingSrcLang: undefined,
    }).srcLang,
    "ko",
  );
  // Different event — no inherit.
  assert.equal(
    resolveSrcPreserving({
      prev,
      gen: 1,
      seq: 10,
      incomingSrcText: "다음",
      incomingSrcLang: undefined,
    }).srcLang,
    undefined,
  );
});
