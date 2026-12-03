// S6 — text-level hook wiring regression. Analogous to
// hookWiring.test.ts (F2-v6 wiring): reads the listener hook's
// source and asserts the S6 code paths are actually wired in. A
// future edit that accidentally reintroduces the pre-S6 inline
// `_rseq`-only dedup would make these assertions fire.
//
// Deterministic, no React, no WebSocket mock.

import { test, describe } from "node:test";
import assert from "node:assert";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const __dirname = dirname(fileURLToPath(import.meta.url));
const LISTENER_HOOK = resolve(__dirname, "../utils/useTranslationSocket.ts");

describe("useTranslationSocket — S6 wiring", () => {
  const src = readFileSync(LISTENER_HOOK, "utf8");

  test("imports the S6 helpers from the pure module", () => {
    assert.match(src, /from\s+["']\.\/fanoutSeqDedup["']/,
      "hook must import from the extracted pure module");
    assert.match(src, /\bclassifyRid\b/,
      "hook must call classifyRid in the onmessage path");
    assert.match(src, /\bcreateRidDedup\b/,
      "hook must construct a RidDedupState");
    assert.match(src, /\bresetRidDedup\b/,
      "hook must reset the rid set on reconnect (onopen)");
  });

  test("still imports and uses the legacy _rseq helpers (fallback path)", () => {
    assert.match(src, /\bshouldAcceptFanoutMessage\b/,
      "legacy _rseq fallback must remain for mixed-revision backward compat");
    assert.match(src, /\bresetFanoutSeqState\b/,
      "legacy _rseq state must still be reset on reconnect");
  });

  test("the inline pre-S6 _rseq dedup block is gone", () => {
    // The old shape was `if (last !== null && raw._rseq <= last)`
    // with a direct read of `fanoutSeqRef.current` as a `number | null`.
    // The hook must now go through `classifyRid` / `shouldAcceptFanoutMessage`
    // instead. Catch an accidental revert of just that block.
    const bannedInline =
      /fanoutSeqRef\.current\s*=\s*raw\._rseq/;
    assert.doesNotMatch(src, bannedInline,
      "detected a direct re-assignment of fanoutSeqRef.current — " +
      "that bypasses the pure dedup module and reintroduces the pre-S6 bug");
  });

  test("the onopen reset covers BOTH dedup tiers", () => {
    // Both reset calls must sit in the onopen path.
    const idx = src.indexOf("seqRef.current = 0;");
    assert.ok(idx > 0, "onopen seqRef reset marker missing");
    const window = src.slice(idx, idx + 2000);
    assert.match(window, /resetFanoutSeqState\(fanoutSeqRef\.current\)/,
      "onopen must reset fanoutSeqRef");
    assert.match(window, /resetRidDedup\(fanoutRidRef\.current\)/,
      "onopen must reset fanoutRidRef");
  });

  test("onmessage prefers _rid before falling back to _rseq", () => {
    // classifyRid must be called BEFORE shouldAcceptFanoutMessage.
    const idxRid = src.indexOf("classifyRid(fanoutRidRef.current");
    const idxSeq = src.indexOf("shouldAcceptFanoutMessage(fanoutSeqRef.current");
    assert.ok(idxRid > 0, "classifyRid call missing in onmessage");
    assert.ok(idxSeq > 0, "shouldAcceptFanoutMessage call missing in onmessage");
    assert.ok(idxRid < idxSeq,
      "classifyRid must run BEFORE the legacy fallback");
  });

  test("hook has NOT regressed other refs (seqRef, sessionGenRef, etc.)", () => {
    // S6 must not touch unrelated state. These are the session/
    // lifecycle markers that remain their own layer's responsibility.
    assert.match(src, /seqRef\.current\s*=\s*0/,
      "seqRef reset preserved");
    assert.match(src, /fanoutRidRef\b/,
      "fanoutRidRef present");
    // No new global state leaks.
    assert.doesNotMatch(src, /globalThis\.__fanout/,
      "no global state introduced by S6");
  });
});
