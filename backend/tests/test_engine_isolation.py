"""Provider-isolation tests for the three translation engines — STATIC evidence.

Operator rule (2026-11-25): Selecting Gemini must not also start Deepgram or
invoke ChatGPT translation. Selecting Deepgram must not open a Gemini Live
session or invoke the Gemini API. Any fallback between providers must be
explicit (operator-initiated), not silent.

What this file is (and is not):

- This is a **static** check. It walks the AST of each WebSocket handler's
  function body and asserts the handler does not reference the other
  provider's module-level symbols, and that `app.gemini_live` does not
  import OpenAI or Deepgram SDKs at module scope.
- Static evidence is complementary to, not a substitute for, runtime
  behavior. See `test_engine_isolation_runtime.py` for a mocked-runtime
  check that exercises the Gemini dispatch callbacks with tripwires on
  `openai.AsyncOpenAI` and `websockets.connect` and asserts the tripwires
  never fire under the exercised events.
- Neither this file nor the runtime companion makes network calls,
  consumes paid API quota, or requires credentials.
"""

from __future__ import annotations

import ast
import pathlib
import unittest
from typing import Iterable


REPO_BACKEND = pathlib.Path(__file__).resolve().parent.parent
MAIN_PY = REPO_BACKEND / "app" / "main.py"
GEMINI_LIVE_PY = REPO_BACKEND / "app" / "gemini_live.py"


# Forbidden symbols for each engine's handler body. A handler must not
# reference any symbol from the other engines' providers.
#
# Gemini handler must not reach OpenAI translation symbols. Note: OpenAI
# Realtime Translate is a SEPARATE engine with its own handler; shared OpenAI
# SDK symbols that are used ONLY by the OpenAI-Realtime handler would still
# appear in main.py globally. The check here is scoped to the Gemini
# handler's body only.
FORBIDDEN_IN_GEMINI_HANDLER: frozenset[str] = frozenset(
    {
        # Names (ast.Name.id)
        "_translate_text_guarded",
        "_openai_chat_options",
        "AsyncOpenAI",
        "translate_chunks",
        # Deepgram-specific client / handler symbols — Gemini handler must
        # not reach Deepgram's session objects.
        "DeepgramClient",
        "LiveTranscriptionEvents",
        "LiveOptions",
        "_stt_idle_watchdog",
    }
)

# Deepgram handler must not reach Gemini Live Translate symbols.
FORBIDDEN_IN_DEEPGRAM_HANDLER: frozenset[str] = frozenset(
    {
        "GeminiLiveSession",
        "GeminiHandlerBuffers",
        "GeminiReplacementError",
        "gemini_websocket_url",
        "gemini_audio_message",
        "gemini_setup_message",
        "gemini_target_language_code",
        "gemini_api_key",
        "parse_gemini_server_content",
        "build_gemini_handler_callbacks",
        "run_gemini_recovery_dispatch",
        "GEMINI_LIVE_TRANSLATE_MODEL",
        "GEMINI_INPUT_SAMPLE_RATE",
        "GEMINI_OUTPUT_SAMPLE_RATE",
        "GEMINI_INPUT_CHUNK_BYTES",
        "Pcm16Downsampler48To16",
        "PcmChunkBuffer",
    }
)

# Attribute-access tokens that would indicate a cross-engine invocation even
# if the Name wasn't in the forbidden set above (e.g. via a module.attr path).
FORBIDDEN_IN_GEMINI_HANDLER_ATTR: frozenset[str] = frozenset(
    {
        # Any `.chat.completions.create` style call reaches OpenAI chat.
        "chat",  # scoped — flagged when combined with OpenAI module context
    }
)


def _handler_function(source_path: pathlib.Path, func_name: str) -> ast.AsyncFunctionDef:
    """Parse `source_path` and return the AsyncFunctionDef (or FunctionDef)
    named `func_name`. Raises LookupError if not found."""
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == func_name:
            return node
    raise LookupError(f"{func_name} not found in {source_path}")


def _collect_name_tokens(func: ast.AST) -> set[str]:
    """Return every identifier referenced as an ast.Name (any context) inside
    `func`, including identifiers in nested function defs."""
    out: set[str] = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Name):
            out.add(node.id)
    return out


def _collect_attribute_tokens(func: ast.AST) -> set[str]:
    """Return every `.attr` token referenced inside `func`."""
    out: set[str] = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Attribute):
            out.add(node.attr)
    return out


def _collect_top_level_imports(source_path: pathlib.Path) -> set[str]:
    """Return every module name imported at module scope of `source_path`.

    Includes `from X.Y import Z` as `X.Y` and `import X.Y as Q` as `X.Y`.
    Does not return names imported inside functions.
    """
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules.add(node.module)
    return modules


def _any_token_starts_with(tokens: Iterable[str], prefixes: Iterable[str]) -> list[str]:
    hits: list[str] = []
    prefix_list = list(prefixes)
    for tok in tokens:
        for prefix in prefix_list:
            if tok == prefix or tok.startswith(prefix + "."):
                hits.append(tok)
                break
    return hits


class TestGeminiModuleIsolation(unittest.TestCase):
    """`backend/app/gemini_live.py` must be self-contained with respect to
    the other translation providers."""

    def test_gemini_module_has_no_openai_import(self) -> None:
        modules = _collect_top_level_imports(GEMINI_LIVE_PY)
        openai_imports = _any_token_starts_with(modules, ["openai"])
        self.assertEqual(
            openai_imports,
            [],
            "gemini_live.py must not import `openai` at module scope; the "
            "Gemini Live Translate path generates English directly from the "
            "Gemini model and must not invoke OpenAI translation.",
        )

    def test_gemini_module_has_no_deepgram_import(self) -> None:
        modules = _collect_top_level_imports(GEMINI_LIVE_PY)
        deepgram_imports = _any_token_starts_with(modules, ["deepgram"])
        self.assertEqual(
            deepgram_imports,
            [],
            "gemini_live.py must not import `deepgram` at module scope.",
        )

    def test_gemini_module_imports_are_std_only(self) -> None:
        """Positive check: the Gemini client module imports only stdlib +
        urllib. Protects against accidentally bringing in a translation SDK
        or STT SDK through the backdoor of a new import."""
        modules = _collect_top_level_imports(GEMINI_LIVE_PY)
        allowed = {
            "__future__",
            "asyncio",
            "base64",
            "datetime",  # stdlib — _utc_iso() for observability markers
            "json",
            "os",
            "re",  # stdlib regex — used by english_ends_on_sentence_boundary
            "dataclasses",
            "typing",
            "urllib.parse",
            "uuid",  # stdlib — opaque session_id for observability markers
        }
        unexpected = modules - allowed
        self.assertEqual(
            unexpected,
            set(),
            f"gemini_live.py imports an unexpected module: {sorted(unexpected)}. "
            "If this is intentional, update the allow-list and confirm the new "
            "import does not pull in a translation or STT SDK.",
        )


class TestGeminiHandlerIsolation(unittest.TestCase):
    """The /ws/stt/gemini-live-translate handler body must not reference any
    OpenAI-chat or Deepgram-STT symbol. If this test fails, selecting Gemini
    could invoke another provider — violating the operator's isolation rule.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.handler = _handler_function(MAIN_PY, "ws_stt_gemini_live_translate")
        cls.names = _collect_name_tokens(cls.handler)
        cls.attrs = _collect_attribute_tokens(cls.handler)

    def test_gemini_handler_does_not_reference_openai_translation_symbols(self) -> None:
        intersect = self.names & FORBIDDEN_IN_GEMINI_HANDLER
        self.assertEqual(
            intersect,
            set(),
            f"Gemini handler body references forbidden symbol(s): {sorted(intersect)}. "
            "Selecting Gemini must not invoke OpenAI translation or Deepgram STT. "
            "If a legitimate cross-reference is needed, revisit the engine-isolation "
            "contract with the operator before adding it.",
        )

    def test_gemini_handler_does_not_reference_openai_chat_attribute(self) -> None:
        # OpenAI's chat-completions path surfaces as `.chat.completions.create`
        # or `client.chat` chains. Flag any `.chat` attribute access in the
        # Gemini handler body — there is no legitimate reason for one.
        self.assertNotIn(
            "chat",
            self.attrs,
            "Gemini handler body contains a `.chat` attribute access, which "
            "would indicate an OpenAI chat-completions call path. The Gemini "
            "handler must not invoke OpenAI chat completions.",
        )

    def _handler_string_constants(self) -> set[str]:
        """Return every string literal (ast.Constant of type str) appearing
        inside the Gemini handler body. Quote style is irrelevant."""
        out: set[str] = set()
        for node in ast.walk(self.handler):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                out.add(node.value)
        return out

    def _handler_call_args_of(self, func_name: str) -> list[tuple[ast.Call, list[ast.expr]]]:
        """Return `(call_node, args_list)` for every call to `func_name` in the handler."""
        hits: list[tuple[ast.Call, list[ast.expr]]] = []
        for node in ast.walk(self.handler):
            if isinstance(node, ast.Call):
                fn = node.func
                if isinstance(fn, ast.Name) and fn.id == func_name:
                    hits.append((node, list(node.args)))
                elif isinstance(fn, ast.Attribute) and fn.attr == func_name:
                    hits.append((node, list(node.args)))
        return hits

    def test_gemini_handler_registers_only_gemini_latency_probe_label(self) -> None:
        # Catches a copy-paste regression where the Gemini handler
        # instantiates a Deepgram- or OpenAI-labeled LatencyProbe.
        probe_calls = self._handler_call_args_of("LatencyProbe")
        self.assertTrue(
            probe_calls,
            "Gemini handler must instantiate a LatencyProbe (no Probe found).",
        )
        labels: list[str] = []
        for _, args in probe_calls:
            if args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
                labels.append(args[0].value)
        self.assertEqual(
            labels,
            ["gemini-live-translate"],
            f"Gemini handler must label its LatencyProbe as "
            f"'gemini-live-translate' (found: {labels}).",
        )

    def test_gemini_handler_mode_label_is_gemini_live_translate(self) -> None:
        constants = self._handler_string_constants()
        # The outgoing message meta must identify this path as gemini_live_translate.
        self.assertIn(
            "gemini_live_translate",
            constants,
            "Gemini handler must emit 'gemini_live_translate' as its mode label.",
        )
        # And the provider is Google (not openai / deepgram) for non-reviewed broadcasts.
        self.assertIn(
            "google",
            constants,
            "Gemini handler must identify provider as 'google'.",
        )
        self.assertNotIn(
            "openai",
            constants,
            "Gemini handler must not emit 'openai' as a provider value.",
        )
        # The string literal "deepgram" (the engine identifier) must not
        # appear as a message value from the Gemini handler. It may appear
        # inside the handler PATH string "/ws/stt/gemini-live-translate"
        # (contained-in check below) — that is allowed.
        pure_deepgram = "deepgram" in constants
        self.assertFalse(
            pure_deepgram,
            "Gemini handler body contains the standalone string 'deepgram'.",
        )


class TestDeepgramHandlerIsolation(unittest.TestCase):
    """The /ws/stt/deepgram handler body must not reference any Gemini Live
    Translate symbol. If this test fails, selecting Deepgram could open a
    Gemini session or invoke the Gemini API.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.handler = _handler_function(MAIN_PY, "ws_stt_deepgram")
        cls.names = _collect_name_tokens(cls.handler)
        cls.attrs = _collect_attribute_tokens(cls.handler)

    def test_deepgram_handler_does_not_reference_gemini_symbols(self) -> None:
        intersect = self.names & FORBIDDEN_IN_DEEPGRAM_HANDLER
        self.assertEqual(
            intersect,
            set(),
            f"Deepgram handler body references forbidden Gemini symbol(s): "
            f"{sorted(intersect)}. Selecting Deepgram must not open a Gemini "
            "session or invoke the Gemini API.",
        )

    def test_deepgram_handler_does_not_contain_gemini_url(self) -> None:
        dg_source = ast.unparse(self.handler)
        self.assertNotIn(
            "generativelanguage.googleapis.com",
            dg_source,
            "Deepgram handler body must not contain a Google Live API URL.",
        )
        self.assertNotIn(
            "gemini-live-translate",
            dg_source,
            "Deepgram handler body must not reference the Gemini engine identifier.",
        )

    def test_deepgram_handler_mode_label_is_not_gemini(self) -> None:
        dg_source = ast.unparse(self.handler)
        self.assertNotIn(
            "gemini_live_translate",
            dg_source,
            "Deepgram handler must not emit the Gemini live-translate mode.",
        )


class TestEngineRoutesPreserved(unittest.TestCase):
    """Preservation requirement (operator 2026-11-25): keep Deepgram and
    OpenAI-Realtime routes available so the operator can select them
    manually. If this test fails, a route was removed — regression against
    the preservation requirement.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.source = MAIN_PY.read_text(encoding="utf-8")

    def test_deepgram_route_is_preserved(self) -> None:
        self.assertIn(
            '@app.websocket("/ws/stt/deepgram")',
            self.source,
            "/ws/stt/deepgram route must remain registered.",
        )

    def test_openai_realtime_translate_route_is_preserved(self) -> None:
        self.assertIn(
            '@app.websocket("/ws/stt/openai-realtime-translate")',
            self.source,
            "/ws/stt/openai-realtime-translate route must remain registered.",
        )

    def test_gemini_live_translate_route_is_registered(self) -> None:
        self.assertIn(
            '@app.websocket("/ws/stt/gemini-live-translate")',
            self.source,
            "/ws/stt/gemini-live-translate route must be registered as the new default path.",
        )


class TestSermonReviewSharedForAllEngines(unittest.TestCase):
    """Reviewed-sermon matching must apply to every engine. If this test
    fails, prepared-text matching is not wired for one of the engines and
    the operator-preserved behavior is broken.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.source = MAIN_PY.read_text(encoding="utf-8")

    def _handler_calls_reviewed(self, handler_name: str) -> bool:
        handler = _handler_function(MAIN_PY, handler_name)
        names = _collect_name_tokens(handler)
        return "_reviewed_text_for_live" in names

    def test_gemini_handler_consults_reviewed_sermon(self) -> None:
        self.assertTrue(
            self._handler_calls_reviewed("ws_stt_gemini_live_translate"),
            "Gemini handler must consult `_reviewed_text_for_live`.",
        )

    def test_deepgram_handler_consults_reviewed_sermon(self) -> None:
        # The Deepgram handler reaches reviewed-text matching via the
        # existing `_translate_text_guarded` path; here we only confirm the
        # reviewed-text seam is addressable from that handler.
        handler = _handler_function(MAIN_PY, "ws_stt_deepgram")
        names = _collect_name_tokens(handler)
        self.assertTrue(
            "_reviewed_text_for_live" in names or "_translate_text_guarded" in names,
            "Deepgram handler must reach reviewed-text matching either "
            "directly (`_reviewed_text_for_live`) or via the translation "
            "wrapper (`_translate_text_guarded`).",
        )

    def test_openai_realtime_handler_consults_reviewed_sermon(self) -> None:
        self.assertTrue(
            self._handler_calls_reviewed("ws_stt_openai_realtime_translate"),
            "OpenAI Realtime handler must consult `_reviewed_text_for_live`.",
        )


if __name__ == "__main__":
    unittest.main()
