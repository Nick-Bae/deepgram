import type { TranslationEngine } from "../components/TranslationBox";

/**
 * Operator rule: Gemini Live Translate is the default engine for new sessions.
 * Deepgram + GPT and OpenAI Realtime Translate remain manually selectable;
 * the selector always offers all three options. No silent fallback.
 */
export const DEFAULT_TRANSLATION_ENGINE: TranslationEngine = "gemini-live-translate";

export const TRANSLATION_ENGINE_STORAGE_KEY = "wt.translationEngine";

const VALID_ENGINES: ReadonlySet<TranslationEngine> = new Set<TranslationEngine>([
  "deepgram",
  "openai-realtime-translate",
  "gemini-live-translate",
  "deepgram-plus-gemini",
]);

export function isTranslationEngine(value: unknown): value is TranslationEngine {
  return typeof value === "string" && VALID_ENGINES.has(value as TranslationEngine);
}

/**
 * Minimal Storage shape — a subset of window.localStorage that supports the
 * operations we actually use. Accepting this instead of localStorage directly
 * keeps the utility testable in a Node environment that has no DOM.
 */
export interface EnginePreferenceStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export function loadStoredEngine(
  storage: EnginePreferenceStorage | null | undefined,
): TranslationEngine | null {
  if (!storage) return null;
  let raw: string | null = null;
  try {
    raw = storage.getItem(TRANSLATION_ENGINE_STORAGE_KEY);
  } catch {
    return null;
  }
  if (!isTranslationEngine(raw)) return null;
  return raw;
}

export function storeEngine(
  storage: EnginePreferenceStorage | null | undefined,
  engine: TranslationEngine,
): void {
  if (!storage) return;
  if (!isTranslationEngine(engine)) return;
  try {
    storage.setItem(TRANSLATION_ENGINE_STORAGE_KEY, engine);
  } catch {
    // storage may be unavailable (quota / disabled); the UI must not crash
    // and must not silently redirect to a different engine as a result.
  }
}

/**
 * Determines the engine the host console should start in.
 *
 * Preference order:
 *   1. A valid value previously stored by the operator (localStorage).
 *   2. The DEFAULT_TRANSLATION_ENGINE (Gemini Live Translate).
 *
 * This function never falls back silently to a different provider. The
 * default ("gemini-live-translate") is applied only when no valid stored
 * value exists.
 */
export function resolveInitialEngine(
  storage: EnginePreferenceStorage | null | undefined,
  defaultEngine: TranslationEngine = DEFAULT_TRANSLATION_ENGINE,
): TranslationEngine {
  const stored = loadStoredEngine(storage);
  if (stored !== null) return stored;
  return defaultEngine;
}
