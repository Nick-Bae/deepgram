import assert from "node:assert/strict";
import test from "node:test";

import {
  resolveListenerDisplaySrc,
  type ResolveInput,
} from "./listenerSourceResolve.ts";

function build(args: Partial<ResolveInput>): ResolveInput {
  return {
    incomingSrcText: undefined,
    localClauseKo: "",
    localInterimKo: "",
    ...args,
  };
}

// ---------------------------------------------------------------------------
// Regression: the EXACT event order observed in the 2026-11-26 Gemini Live
// replay at seq 6. The final English "for? When I think about it, the"
// arrived with an empty backend snapshot (Gemini streamed English for the
// prior Korean sentence while the host's current Korean partial was
// `기다리던 소식을 듣고`). The old `committedSrc || clauseRef ||
// interimRef` fallback captioned the dangling English with the unrelated
// current Korean. The fix: an EXPLICITLY empty backend src is "known
// unknown" and never substituted.
// ---------------------------------------------------------------------------

test("observed seq-6 order: empty backend src with clauseRef holding unrelated Korean → display stays empty", () => {
  const r = resolveListenerDisplaySrc(
    build({
      incomingSrcText: "", // backend's honest-unknown signal
      localClauseKo: "기다리던 소식을 듣고",
      localInterimKo: "기다리던 소식을 듣고",
    }),
  );
  assert.equal(r.displaySrc, "", "unrelated clauseRef must not be substituted");
  assert.equal(r.isKnownUnknown, true);
  assert.equal(r.isBackendProvided, true);
});

test("observed seq-7 order: same pattern, different Korean in clauseRef", () => {
  // Seq 7 en 'news I was waiting' finalized with backend snapshot empty
  // while the host had moved on to '반가웠던'. Same guarantee.
  const r = resolveListenerDisplaySrc(
    build({
      incomingSrcText: "",
      localClauseKo: "반가웠던",
      localInterimKo: "반가웠던",
    }),
  );
  assert.equal(r.displaySrc, "");
  assert.equal(r.isKnownUnknown, true);
});

// ---------------------------------------------------------------------------
// Intentional repetition — the "pastor says the same sentence twice" case.
// Backend provides a non-empty src both times; viewer keeps seeing the
// Korean text paired with the English. The helper passes it through.
// ---------------------------------------------------------------------------

test("intentional repetition: non-empty backend src is displayed as-is", () => {
  const korean = "오늘은 감사의 날입니다.";
  const r = resolveListenerDisplaySrc(
    build({
      incomingSrcText: korean,
      localClauseKo: korean,
      localInterimKo: korean,
    }),
  );
  assert.equal(r.displaySrc, korean);
  assert.equal(r.isKnownUnknown, false);
  assert.equal(r.isBackendProvided, true);
});

test("intentional repetition on a trimmed string: whitespace-only trims to empty is NOT known-unknown? we treat it as empty", () => {
  // A backend src of "   " trims to "" — we still treat it as the
  // backend having provided a src. Rationale: the backend's own
  // emission is explicit; if it put whitespace, that is what it saw.
  const r = resolveListenerDisplaySrc(
    build({
      incomingSrcText: "   ",
      localClauseKo: "something",
      localInterimKo: "something",
    }),
  );
  assert.equal(r.displaySrc, "");
  assert.equal(r.isKnownUnknown, true);
  assert.equal(r.isBackendProvided, true);
});

// ---------------------------------------------------------------------------
// Off-script speech — backend translates an utterance that is NOT in the
// prepared sermon. Backend still sends the Korean it heard as src. The
// helper passes it through (same as intentional repetition).
// ---------------------------------------------------------------------------

test("off-script speech: backend src is the pastor's Korean → displayed as-is", () => {
  const r = resolveListenerDisplaySrc(
    build({
      incomingSrcText: "오늘 저녁에 피자 두 판 주문했습니다",
      localClauseKo: "오늘 저녁에 피자 두 판 주문했습니다",
      localInterimKo: "",
    }),
  );
  assert.equal(r.displaySrc, "오늘 저녁에 피자 두 판 주문했습니다");
  assert.equal(r.isKnownUnknown, false);
  assert.equal(r.isBackendProvided, true);
});

// ---------------------------------------------------------------------------
// Legacy shape — older backends that did not emit a src field at all.
// Defensive display from local producer state is still allowed (we have
// nothing better to show), but it is clearly marked as not-backend-provided.
// ---------------------------------------------------------------------------

test("legacy shape (no src field): falls back to clauseRef, marked as not-backend-provided", () => {
  const r = resolveListenerDisplaySrc(
    build({
      incomingSrcText: undefined,
      localClauseKo: "오늘 말씀을 보시겠습니다",
      localInterimKo: "",
    }),
  );
  assert.equal(r.displaySrc, "오늘 말씀을 보시겠습니다");
  assert.equal(r.isKnownUnknown, false);
  assert.equal(r.isBackendProvided, false);
});

test("legacy shape (no src field), clauseRef empty, interimRef has text → uses interimRef", () => {
  const r = resolveListenerDisplaySrc(
    build({
      incomingSrcText: undefined,
      localClauseKo: "",
      localInterimKo: "오늘 말씀을",
    }),
  );
  assert.equal(r.displaySrc, "오늘 말씀을");
  assert.equal(r.isBackendProvided, false);
});

test("legacy shape (no src field), nothing local either → empty display, not known-unknown", () => {
  const r = resolveListenerDisplaySrc(
    build({
      incomingSrcText: undefined,
      localClauseKo: "",
      localInterimKo: "",
    }),
  );
  assert.equal(r.displaySrc, "");
  assert.equal(r.isKnownUnknown, false);
  assert.equal(r.isBackendProvided, false);
});

// ---------------------------------------------------------------------------
// Boundary: whitespace in incoming is trimmed before comparing.
// ---------------------------------------------------------------------------

test("incoming src with surrounding whitespace trims but is still backend-provided", () => {
  const r = resolveListenerDisplaySrc(
    build({
      incomingSrcText: "  오늘 말씀을 보시겠습니다  ",
      localClauseKo: "something else",
      localInterimKo: "",
    }),
  );
  assert.equal(r.displaySrc, "오늘 말씀을 보시겠습니다");
  assert.equal(r.isKnownUnknown, false);
  assert.equal(r.isBackendProvided, true);
});
