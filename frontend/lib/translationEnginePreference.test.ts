import assert from "node:assert/strict";
import test from "node:test";

import {
  DEFAULT_TRANSLATION_ENGINE,
  TRANSLATION_ENGINE_STORAGE_KEY,
  isTranslationEngine,
  loadStoredEngine,
  resolveInitialEngine,
  storeEngine,
  type EnginePreferenceStorage,
} from "./translationEnginePreference.ts";

function makeMemoryStorage(initial: Record<string, string> = {}): EnginePreferenceStorage & {
  readonly data: Record<string, string>;
} {
  const data: Record<string, string> = { ...initial };
  return {
    data,
    getItem(key: string) {
      return Object.prototype.hasOwnProperty.call(data, key) ? data[key] : null;
    },
    setItem(key: string, value: string) {
      data[key] = value;
    },
  };
}

test("default engine is Gemini Live Translate (operator rule 2026-11-25)", () => {
  assert.equal(DEFAULT_TRANSLATION_ENGINE, "gemini-live-translate");
});

test("isTranslationEngine accepts all three preserved engines", () => {
  assert.equal(isTranslationEngine("deepgram"), true);
  assert.equal(isTranslationEngine("openai-realtime-translate"), true);
  assert.equal(isTranslationEngine("gemini-live-translate"), true);
});

test("isTranslationEngine rejects unknown or non-string values", () => {
  assert.equal(isTranslationEngine("anthropic"), false);
  assert.equal(isTranslationEngine(""), false);
  assert.equal(isTranslationEngine(null), false);
  assert.equal(isTranslationEngine(undefined), false);
  assert.equal(isTranslationEngine(42), false);
  assert.equal(isTranslationEngine({}), false);
});

test("resolveInitialEngine returns Gemini when storage is empty", () => {
  const storage = makeMemoryStorage();
  assert.equal(resolveInitialEngine(storage), "gemini-live-translate");
});

test("resolveInitialEngine returns Gemini when storage is unavailable", () => {
  assert.equal(resolveInitialEngine(null), "gemini-live-translate");
  assert.equal(resolveInitialEngine(undefined), "gemini-live-translate");
});

test("resolveInitialEngine honors a previously stored Deepgram selection", () => {
  const storage = makeMemoryStorage({
    [TRANSLATION_ENGINE_STORAGE_KEY]: "deepgram",
  });
  assert.equal(resolveInitialEngine(storage), "deepgram");
});

test("resolveInitialEngine honors a previously stored OpenAI Realtime selection", () => {
  const storage = makeMemoryStorage({
    [TRANSLATION_ENGINE_STORAGE_KEY]: "openai-realtime-translate",
  });
  assert.equal(resolveInitialEngine(storage), "openai-realtime-translate");
});

test("resolveInitialEngine falls back to default (not silently to another provider) when stored value is corrupted", () => {
  const storage = makeMemoryStorage({
    [TRANSLATION_ENGINE_STORAGE_KEY]: "anthropic-claude", // not a valid engine
  });
  assert.equal(resolveInitialEngine(storage), "gemini-live-translate");
});

test("resolveInitialEngine falls back to default when storage throws on read", () => {
  const throwingStorage: EnginePreferenceStorage = {
    getItem() {
      throw new Error("storage disabled");
    },
    setItem() {
      /* unused */
    },
  };
  assert.equal(resolveInitialEngine(throwingStorage), "gemini-live-translate");
});

test("storeEngine persists each of the three valid engines", () => {
  const storage = makeMemoryStorage();
  storeEngine(storage, "deepgram");
  assert.equal(storage.data[TRANSLATION_ENGINE_STORAGE_KEY], "deepgram");
  storeEngine(storage, "openai-realtime-translate");
  assert.equal(storage.data[TRANSLATION_ENGINE_STORAGE_KEY], "openai-realtime-translate");
  storeEngine(storage, "gemini-live-translate");
  assert.equal(storage.data[TRANSLATION_ENGINE_STORAGE_KEY], "gemini-live-translate");
});

test("storeEngine refuses to persist an unknown engine value", () => {
  const storage = makeMemoryStorage({
    [TRANSLATION_ENGINE_STORAGE_KEY]: "deepgram",
  });
  // @ts-expect-error — intentionally passing an invalid engine
  storeEngine(storage, "anthropic");
  assert.equal(storage.data[TRANSLATION_ENGINE_STORAGE_KEY], "deepgram");
});

test("storeEngine does not throw when storage is unavailable", () => {
  storeEngine(null, "deepgram");
  storeEngine(undefined, "deepgram");
});

test("storeEngine tolerates storage write errors without crashing", () => {
  const throwingStorage: EnginePreferenceStorage = {
    getItem() {
      return null;
    },
    setItem() {
      throw new Error("quota exceeded");
    },
  };
  // Must not throw and must not silently redirect anywhere.
  storeEngine(throwingStorage, "gemini-live-translate");
});

test("loadStoredEngine returns null (not a different provider) when value is corrupted", () => {
  const storage = makeMemoryStorage({
    [TRANSLATION_ENGINE_STORAGE_KEY]: "not-an-engine",
  });
  assert.equal(loadStoredEngine(storage), null);
});

test("round-trip: operator stores Deepgram → next session resolves to Deepgram (manual rollback preserved)", () => {
  const storage = makeMemoryStorage();
  // Simulate operator starting on Gemini (default)
  assert.equal(resolveInitialEngine(storage), "gemini-live-translate");
  // Operator manually switches to Deepgram + GPT
  storeEngine(storage, "deepgram");
  // Next page load must honor the manual selection
  assert.equal(resolveInitialEngine(storage), "deepgram");
  // Operator can switch back to Gemini
  storeEngine(storage, "gemini-live-translate");
  assert.equal(resolveInitialEngine(storage), "gemini-live-translate");
});

test("SSR + hydration pattern: server renders default; client effect reads saved Deepgram", () => {
  // Simulates the host page's initialization flow for the case where the
  // operator previously stored "deepgram" and the page is next rendered
  // via Next.js SSR or hydration.
  //
  // Step 1 — SSR render (no window): must return the SSR-safe default so
  // server and client's FIRST render produce the same HTML (no hydration
  // mismatch warning).
  const ssrStorage = null; // typeof window === "undefined"
  const ssrInitial = loadStoredEngine(ssrStorage);
  assert.equal(
    ssrInitial,
    null,
    "SSR must not read localStorage; loadStoredEngine(null) must return null.",
  );
  // Host page's initial useState value is DEFAULT_TRANSLATION_ENGINE — i.e.
  // the component renders "gemini-live-translate" on both server and client
  // during hydration, regardless of what is stored.
  const hydrationInitial = DEFAULT_TRANSLATION_ENGINE;
  assert.equal(hydrationInitial, "gemini-live-translate");

  // Step 2 — client post-mount effect (window now defined). Reads the
  // saved Deepgram preference and calls setState with it.
  const clientStorage = makeMemoryStorage({
    [TRANSLATION_ENGINE_STORAGE_KEY]: "deepgram",
  });
  const synced = loadStoredEngine(clientStorage);
  assert.equal(
    synced,
    "deepgram",
    "After hydration, the client effect must read the stored Deepgram preference.",
  );
  // The host component will setTranslationEngine("deepgram") in this case,
  // triggering a re-render with the saved selection. The saved selection
  // is NOT applied during the SSR/hydration render, so there is no
  // hydration mismatch.
});

test("SSR + hydration: no saved preference → stays on Gemini default without applying a different engine", () => {
  // With no prior selection, the post-mount effect reads null and leaves
  // state at the default. The operator must not be silently re-routed to
  // a different provider by this flow.
  const emptyStorage = makeMemoryStorage();
  const synced = loadStoredEngine(emptyStorage);
  assert.equal(synced, null);
  // Host page state remains at DEFAULT_TRANSLATION_ENGINE.
  assert.equal(DEFAULT_TRANSLATION_ENGINE, "gemini-live-translate");
});

test("SSR + hydration: corrupted localStorage value → stays on Gemini default (no silent switch)", () => {
  // If localStorage contains an unknown value (user intervention, old UI
  // state, etc.), the client effect must not accept it as an engine and
  // must not silently redirect to a different provider.
  const corruptStorage = makeMemoryStorage({
    [TRANSLATION_ENGINE_STORAGE_KEY]: "anthropic-claude",
  });
  const synced = loadStoredEngine(corruptStorage);
  assert.equal(
    synced,
    null,
    "Corrupted localStorage value must be rejected by loadStoredEngine; the host page keeps the default.",
  );
});
