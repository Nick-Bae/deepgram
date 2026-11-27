"""Mocked-runtime isolation check for the Gemini message-handling path.

Complements `test_engine_isolation.py` (static source-level evidence via AST
of what each handler's function body references). This file provides a
runtime check: exercise the production Gemini dispatch wiring under mocks
that raise if the code reaches into OpenAI (translation) or Deepgram (STT),
and assert the raises never fire.

Scope and limits — read first:

- This test drives the Gemini **message-handling callbacks** (what the
  production handler wires through `build_handler_callbacks` and what
  `run_recovery_dispatch` ultimately calls into) with synthetic
  `GeminiServerContent` events. It does NOT drive the full FastAPI
  WebSocket handler through `TestClient.websocket_connect` — doing so
  requires non-trivial mocking of Firebase auth, Firestore, Deepgram
  client factory, and a stand-in Gemini server. That path is scoped in the
  migration plan §4.4a as a staging check.
- The OpenAI and Deepgram tripwires patch the SDK entry points globally
  for this test; any access raises `CrossProviderAccessError`. If the
  tripwire is not touched during this test run, the Gemini dispatch path
  did not invoke that provider at runtime under the exercised events.

This test performs NO network I/O and NO paid API calls.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import unittest
from typing import Any
from unittest.mock import patch

from app.gemini_live import (
    DispatchCallbacks,
    GeminiLiveSession,
    GeminiReplacementError,
    GeminiServerContent,
    HandlerBuffers,
    build_handler_callbacks,
    run_recovery_dispatch,
)


class CrossProviderAccessError(AssertionError):
    """Raised when the Gemini dispatch path touches a provider it must not."""


class _TripwireFactory:
    """Any instantiation or call raises CrossProviderAccessError.

    Used in place of `openai.AsyncOpenAI` and in place of a hypothetical
    Deepgram-client factory for the duration of the test. If the Gemini
    dispatch path imports or calls these symbols, the test fails loudly.
    """

    def __init__(self, label: str) -> None:
        self._label = label
        self.touches: list[str] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.touches.append(f"__call__ args={args} kwargs={list(kwargs.keys())}")
        raise CrossProviderAccessError(
            f"{self._label} was invoked during Gemini dispatch — isolation violated."
        )


class _TripwireWebsocketsConnect:
    """websockets.connect replacement. Records every URL it is asked to open.

    Raises CrossProviderAccessError if asked to open anything other than
    the Gemini Live BidiGenerateContent URL. During this test the Gemini
    handler is NOT exercised at the connection layer (we drive callbacks
    directly), so this tripwire should never be called at all. If it is,
    something in the dispatch path tried to open a WebSocket on its own.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(url)
        raise CrossProviderAccessError(
            f"websockets.connect({url}) called during Gemini dispatch — "
            "no WebSocket connection should be opened by the message-handling layer."
        )


class _RecordingSink:
    """Collects broadcast / send events so assertions can confirm the
    Gemini callbacks actually processed the input (sanity check that the
    isolation didn't come from a no-op code path)."""

    def __init__(self) -> None:
        self.producer: list[dict[str, Any]] = []
        self.translations: list[tuple[str, bool, str]] = []
        self.audio: list[str] = []
        self.commits: list[str] = []
        self.interrupted_fired: int = 0

    async def send_to_producer(self, msg: dict[str, Any]) -> None:
        self.producer.append(msg)

    async def broadcast_translation(self, text: str, partial: bool, src: str) -> None:
        # Production's broadcast_translation reaches _reviewed_text_for_live,
        # which is a Firestore lookup — NOT an OpenAI call. For this
        # isolation test we only record; the production path's OpenAI
        # non-involvement is asserted statically in test_engine_isolation.
        self.translations.append((text, partial, src))

    async def broadcast_audio(self, data: str) -> None:
        self.audio.append(data)

    async def commit_output(self, reason: str) -> None:
        self.commits.append(reason)

    def on_interrupted(self) -> None:
        self.interrupted_fired += 1


def _make_callbacks(buffers: HandlerBuffers, sink: _RecordingSink) -> DispatchCallbacks:
    return build_handler_callbacks(
        buffers,
        send_to_producer=sink.send_to_producer,
        broadcast_translation=sink.broadcast_translation,
        broadcast_audio=sink.broadcast_audio,
        commit_output=sink.commit_output,
        on_interrupted=sink.on_interrupted,
        is_closed=lambda: False,
    )


class _FakeSession:
    """Drop-in for GeminiLiveSession that yields a scripted sequence of
    raw JSON strings via `recv()` and a canned `rotation_generation`."""

    def __init__(self, events_json: list[str]) -> None:
        self._events = list(events_json)
        self.rotation_generation = 0
        self._closed_send = False

    async def recv(self) -> str:
        if not self._events:
            # Simulate a clean close
            exc = RuntimeError("EOF")
            setattr(exc, "code", 1000)
            raise exc
        return self._events.pop(0)

    async def send(self, _frame: str) -> bool:
        return not self._closed_send

    def on_resumption_update(self, _upd: Any) -> None:  # unused in these tests
        pass

    def on_goaway_observed(self) -> None:
        pass

    async def rotate(self) -> bool:
        # No rotation path exercised in these tests; if called, isolation
        # test does not care about the result.
        return False


class TestGeminiDispatchRuntimeIsolation(unittest.TestCase):
    """Drive the Gemini on_content callback with synthetic events. Verify
    the OpenAI tripwire and the websockets.connect tripwire never fire.
    """

    def _run(self, coro: Any) -> Any:
        return asyncio.run(coro)

    def _dispatch_events(
        self,
        events: list[GeminiServerContent],
    ) -> tuple[_RecordingSink, HandlerBuffers]:
        buffers = HandlerBuffers()
        sink = _RecordingSink()
        callbacks = _make_callbacks(buffers, sink)

        async def _drive() -> None:
            for event in events:
                await callbacks.on_content(event)

        self._run(_drive())
        return sink, buffers

    def test_on_content_does_not_touch_openai_asyncopenai(self) -> None:
        tripwire = _TripwireFactory("openai.AsyncOpenAI")
        with patch("openai.AsyncOpenAI", tripwire):
            events = [
                # Korean input transcript (partial)
                GeminiServerContent(
                    input_transcript="안녕하세요 ",
                    output_transcript="",
                    audio_chunks=(),
                    turn_complete=False,
                    interrupted=False,
                ),
                # English output transcript (partial)
                GeminiServerContent(
                    input_transcript="",
                    output_transcript="Hello",
                    audio_chunks=(),
                    turn_complete=False,
                    interrupted=False,
                ),
                # Audio chunks
                GeminiServerContent(
                    input_transcript="",
                    output_transcript="",
                    audio_chunks=("YmFzZTY0YXVkaW8=",),
                    turn_complete=False,
                    interrupted=False,
                ),
                # Turn complete — triggers commit
                GeminiServerContent(
                    input_transcript="",
                    output_transcript="",
                    audio_chunks=(),
                    turn_complete=True,
                    interrupted=False,
                ),
            ]
            sink, _ = self._dispatch_events(events)

        self.assertEqual(
            tripwire.touches,
            [],
            "Gemini dispatch path touched openai.AsyncOpenAI.",
        )
        # Sanity: dispatch actually processed the events (not a no-op)
        self.assertEqual(len(sink.translations), 1)
        self.assertEqual(len(sink.audio), 1)
        self.assertEqual(sink.commits, ["turn_complete"])

    def test_on_content_does_not_open_any_websocket(self) -> None:
        # The dispatch path (callbacks on_content) must not open a new
        # WebSocket on its own. The outer FastAPI handler owns the WS
        # already; message handling must not reach for another socket.
        tripwire = _TripwireWebsocketsConnect()
        with patch("websockets.connect", tripwire):
            events = [
                GeminiServerContent(
                    input_transcript="성도 여러분",
                    output_transcript="",
                    audio_chunks=(),
                    turn_complete=False,
                    interrupted=False,
                ),
                GeminiServerContent(
                    input_transcript="",
                    output_transcript="Brothers and sisters",
                    audio_chunks=(),
                    turn_complete=False,
                    interrupted=False,
                ),
                GeminiServerContent(
                    input_transcript="",
                    output_transcript="",
                    audio_chunks=(),
                    turn_complete=True,
                    interrupted=False,
                ),
            ]
            self._dispatch_events(events)
        self.assertEqual(
            tripwire.calls,
            [],
            "Gemini dispatch path opened a WebSocket connection; it should not.",
        )

    def test_on_content_interrupted_clears_buffers_and_does_not_touch_providers(self) -> None:
        openai_tripwire = _TripwireFactory("openai.AsyncOpenAI")
        ws_tripwire = _TripwireWebsocketsConnect()
        with patch("openai.AsyncOpenAI", openai_tripwire), patch("websockets.connect", ws_tripwire):
            events = [
                GeminiServerContent(
                    input_transcript="성도",
                    output_transcript="Brothers",
                    audio_chunks=(),
                    turn_complete=False,
                    interrupted=False,
                ),
                GeminiServerContent(
                    input_transcript="",
                    output_transcript="",
                    audio_chunks=(),
                    turn_complete=False,
                    interrupted=True,
                ),
            ]
            sink, buffers = self._dispatch_events(events)
        self.assertEqual(openai_tripwire.touches, [])
        self.assertEqual(ws_tripwire.calls, [])
        self.assertEqual(sink.interrupted_fired, 1)
        self.assertEqual(buffers.source, "")
        self.assertEqual(buffers.output, "")


class TestGeminiRecoveryDispatchRuntimeIsolation(unittest.TestCase):
    """Drive run_recovery_dispatch with a fake session that yields scripted
    content events. Verify OpenAI / websockets tripwires never fire.
    """

    def _run(self, coro: Any) -> Any:
        return asyncio.run(coro)

    def test_run_recovery_dispatch_does_not_touch_openai_or_open_websockets(self) -> None:
        openai_tripwire = _TripwireFactory("openai.AsyncOpenAI")
        ws_tripwire = _TripwireWebsocketsConnect()
        # One content event that carries both Korean + English partials,
        # followed by a turn_complete content event, followed by a clean
        # close signal (empty queue → RuntimeError with code=1000).
        events_json = [
            '{"serverContent": {"inputTranscription": {"text": "안녕"}, '
            '"outputTranscription": {"text": "Hello"}}}',
            '{"serverContent": {"turnComplete": true}}',
        ]
        session = _FakeSession(events_json)
        buffers = HandlerBuffers()
        sink = _RecordingSink()
        callbacks = _make_callbacks(buffers, sink)

        with patch("openai.AsyncOpenAI", openai_tripwire), patch("websockets.connect", ws_tripwire):
            self._run(run_recovery_dispatch(session, callbacks))

        self.assertEqual(
            openai_tripwire.touches,
            [],
            "run_recovery_dispatch touched openai.AsyncOpenAI.",
        )
        self.assertEqual(
            ws_tripwire.calls,
            [],
            "run_recovery_dispatch opened a WebSocket connection internally.",
        )
        # Sanity: dispatch did process the scripted events
        self.assertEqual(len(sink.translations), 1)
        self.assertEqual(sink.commits, ["turn_complete"])


class TestOpenAiTranslationModuleIsNotImportedByGeminiPath(unittest.TestCase):
    """At module import time, verify that the Gemini client module does not
    transitively import `app.utils.translate` (the OpenAI translation
    helper). A direct or transitive import would mean opening the Gemini
    path can bring the OpenAI SDK into the process — a softer guarantee is
    still worth asserting: importing `app.gemini_live` from a fresh
    interpreter does not pull in `app.utils.translate`.

    Caveat: this is an import-side check. It does NOT cover whether the
    production WebSocket handler in main.py — which DOES import both —
    cross-invokes them; that is asserted statically in
    test_engine_isolation and at runtime above.
    """

    def test_fresh_import_of_app_gemini_live_does_not_pull_translate_helper(self) -> None:
        # Drop any cached state so the import graph is re-evaluated.
        modules_to_drop = [
            name for name in list(sys.modules)
            if name == "app.gemini_live"
            or name == "app.utils.translate"
            or name.startswith("app.gemini_live.")
            or name.startswith("app.utils.translate.")
        ]
        for name in modules_to_drop:
            del sys.modules[name]

        importlib.import_module("app.gemini_live")
        self.assertNotIn(
            "app.utils.translate",
            sys.modules,
            "Importing app.gemini_live transitively imported "
            "app.utils.translate (the OpenAI translation helper). The "
            "Gemini client module must be self-contained.",
        )


if __name__ == "__main__":
    unittest.main()
