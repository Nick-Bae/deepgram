"""Regression test for the hybrid STT handler's audio heartbeat.

Exercises the REAL production handler (`app.main.ws_stt_hybrid_deepgram_gemini`)
with a controlled clock. The three non-hybrid STT handlers
(standalone Deepgram, OpenAI Realtime, standalone Gemini Live) each
call `multichurch_store.touch_audio` every ~20 wall-clock seconds
from inside their PCM-receive branch. The hybrid handler shipped
without that call, and the room sweeper (`_room_sweeper_loop` →
`multichurch_store.stale_live_rooms`) reads `lastAudioAt` to decide
`idle_timeout`, so every hybrid session was ending at
`startedAt + ROOM_IDLE_TIMEOUT_SEC` even while audio flowed.

This file is designed to FAIL against unmodified `origin/main` and
PASS with the heartbeat added.

Scope — read first:

- The test calls `ws_stt_hybrid_deepgram_gemini(websocket)` directly
  with a `_FakeFastAPIWS` that implements the Starlette WebSocket API
  surface the handler uses. Nothing in the handler's body is copied
  into this test — the fix point is the only thing being measured.
- External dependencies (Deepgram upstream, Gemini Live upstream,
  Firebase auth, host token, PMM state, connection manager) are
  replaced with minimal stubs or in-process fakes. No network I/O.
- A single controlled clock drives both `time.time()` (consulted by
  the handler's cadence check) and `multichurch_store._utcnow()`
  (consulted by `touch_audio` and `stale_live_rooms`).
- The multichurch_store used is the real `InMemoryMultiChurchStore`
  singleton, selected by setting `MULTICHURCH_STORE_BACKEND=memory`
  before `app.main` is imported.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time as _real_time
import types
import unittest
from datetime import datetime, timezone, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

# Prevent heavy optional imports from pulling in Google Cloud TTS SDKs
# during module load (same pattern as test_stt_idle_timeout.py).
sys.modules.setdefault(
    "app.services.google_tts", types.SimpleNamespace(synthesize_async=None)
)
sys.modules.setdefault(
    "app.services.gemini_flash_tts", types.SimpleNamespace(synthesize_async=None)
)
# The hybrid handler does not touch xlsx. Short-circuit the xlsx
# modules so `app.sermon_review.__init__` can import even when the
# local venv has a broken `openpyxl` install (e.g. NumPy 2.x incompat
# on `numpy.short`). ONLY install the stubs when the real import
# fails — otherwise a session that runs this file alongside
# `test_sermon_review_xlsx.py` would poison those tests with stubs
# that lack real xlsx functionality.
try:
    import openpyxl as _real_openpyxl  # noqa: F401
    # openpyxl loads; let the real `app.sermon_review.*` modules be used.
except Exception:
    _xlsx_export_stub = types.ModuleType("app.sermon_review.xlsx_export")
    _xlsx_export_stub.build_xlsx = lambda *_a, **_kw: b""  # type: ignore[attr-defined]
    sys.modules.setdefault("app.sermon_review.xlsx_export", _xlsx_export_stub)

    _xlsx_import_stub = types.ModuleType("app.sermon_review.xlsx_import")
    class _ImportReadError(Exception):
        pass
    _xlsx_import_stub.ImportReadError = _ImportReadError  # type: ignore[attr-defined]
    _xlsx_import_stub.read_workbook = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    sys.modules.setdefault("app.sermon_review.xlsx_import", _xlsx_import_stub)

# Force the in-memory store before main.py imports multichurch_store.
os.environ["MULTICHURCH_STORE_BACKEND"] = "memory"
# The hybrid handler early-exits with code 1011 if HYBRID_ENGINE_ENABLED
# is false at module-load time; the value is read into a module-level
# constant, so we also patch the constant in each test below.
os.environ["HYBRID_ENGINE_ENABLED"] = "1"

from app import main as main_module  # noqa: E402  (import after env setup)
from app.services import multichurch_store as store_mod  # noqa: E402
from app.sermon_review.room_state import ProgressiveMatcherRoomState  # noqa: E402
from starlette.websockets import WebSocketState  # noqa: E402


ORG_ID = "testorg"
ROOM_ID = "room_heartbeat_test"
SERVICE_KEY = "sun-11am"


# --- Fakes -----------------------------------------------------------

class _FakeFastAPIWS:
    """Minimum FastAPI/Starlette WebSocket stand-in for the handler.

    The handler reads from:
        .query_params, .headers
        .application_state, .client_state
        await accept(subprotocol=...)
        await receive() -> {"type": "websocket.receive", "bytes": ...}
                           or {"type": "websocket.disconnect"}
        await send_json(msg), await send(msg) (not used by this path)
        await close(code=..., reason=...)
    """

    def __init__(self, query: dict[str, str], headers: dict[str, str] | None = None):
        self.query_params = query
        self.headers = headers or {}
        self.application_state = WebSocketState.CONNECTING
        self.client_state = WebSocketState.CONNECTING
        self._rx: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.tx_json: list[dict[str, Any]] = []
        self.closed = False
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self._accept_subproto: str | None = None

    async def accept(self, subprotocol: str | None = None) -> None:
        self.application_state = WebSocketState.CONNECTED
        self.client_state = WebSocketState.CONNECTED
        self._accept_subproto = subprotocol

    async def receive(self) -> dict[str, Any]:
        return await self._rx.get()

    async def send_json(self, msg: dict[str, Any]) -> None:
        self.tx_json.append(msg)

    async def send(self, msg: Any) -> None:
        # Not used by hybrid consumer path; kept defensively.
        pass

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code
        self.close_reason = reason
        self.application_state = WebSocketState.DISCONNECTED
        self.client_state = WebSocketState.DISCONNECTED

    # Test driver helpers --------------------------------------------
    async def push_pcm(self, data: bytes) -> None:
        await self._rx.put({"type": "websocket.receive", "bytes": data})

    async def push_text(self, text: str) -> None:
        await self._rx.put({"type": "websocket.receive", "text": text})

    async def push_disconnect(self, code: int = 1000, reason: str = "") -> None:
        await self._rx.put({"type": "websocket.disconnect", "code": code, "reason": reason})


class _FakeDG:
    """Stays open and never produces frames. Accepts any send/close."""

    def __init__(self) -> None:
        self.closed_event = asyncio.Event()
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self._hybrid_first_frames: list[str] = []

    def __aiter__(self) -> "_FakeDG":
        return self

    async def __anext__(self) -> str:
        await self.closed_event.wait()
        raise StopAsyncIteration

    async def send(self, _b: bytes) -> None:
        return None

    async def close(self) -> None:
        self.closed_event.set()


class _FakeGeminiSession:
    """Stand-in for `main.GeminiLiveSession`. open/send/close no-ops."""

    def __init__(self, *_a: Any, **_kw: Any) -> None:
        self.closed = False

    async def open(self) -> None:
        return None

    async def send(self, _frame: Any) -> bool:
        return True

    async def close(self) -> None:
        self.closed = True


async def _never_returns(_session: Any, _callbacks: Any) -> None:
    """Replacement for `run_gemini_recovery_dispatch`. Exits only on cancel."""
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        return


class _FakeHybridPubTracer:
    enabled = False

    def emit(self, *_a: Any, **_kw: Any) -> None:
        return None


class _FakeManager:
    """Replacement for `main.manager`. Captures broadcasts, no-ops auth/host."""

    def __init__(self) -> None:
        self.broadcasts: list[tuple[str, str, dict[str, Any]]] = []

    def register_host_shutdown_callback(self, _ws: Any, _cb: Any) -> None:
        return None

    def unregister_host_shutdown_callback(self, _ws: Any) -> None:
        return None

    async def register_host(self, _ws: Any, _org_id: str, _room_id: str) -> None:
        return None

    def note_host_disconnected(self, _ws: Any) -> None:
        return None

    async def broadcast_room(self, org_id: str, room_id: str, msg: dict[str, Any]) -> None:
        self.broadcasts.append((org_id, room_id, msg))


# --- Controlled clock ------------------------------------------------

class _Clock:
    """Single source of simulated wall-clock time for the test.

    Backs both `time.time()` (consulted by the hybrid handler's cadence
    check) and `multichurch_store._utcnow()` (consulted by
    `touch_audio` and `stale_live_rooms`).
    """

    def __init__(self, start_epoch: float) -> None:
        self._now = start_epoch

    def time(self) -> float:
        return self._now

    def utcnow(self) -> datetime:
        return datetime.fromtimestamp(self._now, tz=timezone.utc)

    def advance(self, seconds: float) -> None:
        self._now += seconds


# --- Store seeding ---------------------------------------------------

def _seed_room_live(clock: _Clock) -> None:
    """Install a live room record into the in-memory store at clock time."""
    now = clock.utcnow()
    store = store_mod.multichurch_store
    # The real InMemoryMultiChurchStore uses instance dicts. Reset entries
    # for our test tuple (do not touch unrelated state).
    store._orgs[ORG_ID] = {
        "id": ORG_ID,
        "slug": "test-church",
        "name": "Test Church",
        "plan": "starter",
        "billing": {"planKey": "starter"},
        "status": "active",
    }
    store._services[(ORG_ID, SERVICE_KEY)] = {
        "orgId": ORG_ID,
        "serviceKey": SERVICE_KEY,
        "activeRoomId": ROOM_ID,
        "lastRoomId": ROOM_ID,
        "updatedAt": now,
    }
    store._rooms[(ORG_ID, ROOM_ID)] = {
        "serviceKey": SERVICE_KEY,
        "status": "live",
        "startedAt": now,
        "endedAt": None,
        "hostUid": "test-host",
        "lastAudioAt": now,
        "lastUsageTickAt": now,
        "billingPeriodKey": "202612",
        "listenerCountPeak": 0,
        "endReason": None,
        "languagePair": {"source": "ko", "target": "en"},
    }


def _cleanup_room() -> None:
    store = store_mod.multichurch_store
    store._rooms.pop((ORG_ID, ROOM_ID), None)
    store._services.pop((ORG_ID, SERVICE_KEY), None)
    store._orgs.pop(ORG_ID, None)


# --- Test harness ----------------------------------------------------

async def _run_handler_with_audio(
    *,
    duration_simulated_sec: float,
    tick_simulated_sec: float = 0.02,  # 20 ms frames
    stop_audio_at_sec: float | None = None,
    send_stop_frame: bool = False,
    on_start: Any = None,
    after_run: Any = None,  # async fn(ws, mgr, clock) — called while patches are still active
) -> tuple[_FakeFastAPIWS, _FakeManager, _Clock, asyncio.Task[Any]]:
    """Drive `ws_stt_hybrid_deepgram_gemini` for `duration_simulated_sec`
    of fake wall-clock.

    Returns the websocket fake, the manager fake, the clock, and the
    handler task (already cancelled/awaited on exit).
    """
    clock = _Clock(start_epoch=1_797_000_000.0)
    _seed_room_live(clock)

    ws = _FakeFastAPIWS(
        query={
            "source": "ko",
            "target": "en",
            "orgId": ORG_ID,
            "roomId": ROOM_ID,
            "serviceKey": SERVICE_KEY,
            "churchSlug": "test-church",
        }
    )
    fake_manager = _FakeManager()

    # Return disabled PMM state (no sermon linked).
    disabled_pmm_state = ProgressiveMatcherRoomState(
        enabled=False,
        org_id=ORG_ID,
        room_id=ROOM_ID,
        service_key=SERVICE_KEY,
        sermon_id=None,
        segments=[],
    )

    patches = [
        patch.object(main_module, "HYBRID_ENGINE_ENABLED", True),
        patch.object(main_module, "connect_to_deepgram",
                     AsyncMock(return_value=_FakeDG())),
        patch.object(main_module, "gemini_api_key",
                     return_value="fake-api-key"),
        patch.object(main_module, "GeminiLiveSession", _FakeGeminiSession),
        patch.object(main_module, "run_gemini_recovery_dispatch",
                     _never_returns),
        patch.object(main_module, "pmm_build_room_state",
                     return_value=disabled_pmm_state),
        patch.object(main_module, "manager", fake_manager),
        patch.object(main_module, "extract_ws_bearer",
                     AsyncMock(return_value=(None, False))),
        patch.object(main_module, "extract_ws_host_token_sync",
                     return_value=("host-token-ok", False)),
        patch.object(main_module, "_can_host", return_value=True),
        # The pub tracer is loaded by import-from-env inside the handler;
        # neutralize via the class's factory.
        patch("app.hybrid_pub_trace.HybridPubTracer.from_env",
              return_value=_FakeHybridPubTracer()),
        # Clock: patch time.time at the module level and the store's _utcnow.
        patch.object(main_module.time, "time", clock.time),
        patch.object(store_mod, "_utcnow", clock.utcnow),
    ]
    for p in patches:
        p.start()

    try:
        handler_task = asyncio.create_task(
            main_module.ws_stt_hybrid_deepgram_gemini(ws)
        )
        # Yield so the handler reaches its receive loop before we push.
        for _ in range(5):
            await asyncio.sleep(0)

        if on_start is not None:
            await on_start(ws, clock)

        # Drive simulated audio at `tick_simulated_sec` per frame.
        # Each real-asyncio tick takes microseconds, so 45 min of
        # simulated audio runs in a few real seconds.
        pcm_frame = b"\x00" * 1920  # 20 ms of 48 kHz mono s16le
        elapsed = 0.0
        while elapsed < duration_simulated_sec:
            if stop_audio_at_sec is not None and elapsed >= stop_audio_at_sec:
                break
            await ws.push_pcm(pcm_frame)
            # Let the handler consume the frame and run the cadence check.
            for _ in range(2):
                await asyncio.sleep(0)
            clock.advance(tick_simulated_sec)
            elapsed += tick_simulated_sec

        # If asked, continue advancing clock without pushing audio to
        # simulate "operator stopped speaking".
        if stop_audio_at_sec is not None and elapsed >= stop_audio_at_sec:
            remaining = duration_simulated_sec - elapsed
            if remaining > 0:
                clock.advance(remaining)
                for _ in range(2):
                    await asyncio.sleep(0)

        if send_stop_frame:
            await ws.push_text('{"type": "stop"}')
            for _ in range(10):
                await asyncio.sleep(0)

        # Tear down the handler.
        if not handler_task.done():
            # Queue a disconnect so the consumer loop exits cleanly first.
            await ws.push_disconnect()
            try:
                await asyncio.wait_for(handler_task, timeout=5.0)
            except asyncio.TimeoutError:
                handler_task.cancel()
                try:
                    await handler_task
                except (asyncio.CancelledError, Exception):
                    pass

        # Give the executor one more pass to flush any trailing
        # touch_audio writes before assertions run.
        for _ in range(10):
            await asyncio.sleep(0)

        if after_run is not None:
            await after_run(ws, fake_manager, clock)
    finally:
        for p in patches:
            try:
                p.stop()
            except Exception:
                pass

    return ws, fake_manager, clock, handler_task


# --- Tests -----------------------------------------------------------

class HybridAudioHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    """Behavioral regression for the hybrid STT handler heartbeat."""

    async def asyncSetUp(self) -> None:
        _cleanup_room()

    async def asyncTearDown(self) -> None:
        _cleanup_room()

    async def test_heartbeat_advances_last_audio_over_45_minutes(self) -> None:
        """Under 45 minutes of continuous PCM, `touch_audio` must be
        called at least `(45*60)/20 - 1` = 134 times, and the final
        `lastAudioAt` must be within one cadence window of `now`."""
        touch_calls: list[datetime] = []
        orig_touch_audio = store_mod.multichurch_store.touch_audio

        def _recording_touch(org_id: str, room_id: str) -> None:
            touch_calls.append(store_mod._utcnow())
            orig_touch_audio(org_id, room_id)

        with patch.object(
            store_mod.multichurch_store, "touch_audio", _recording_touch
        ):
            ws, _mgr, clock, _task = await _run_handler_with_audio(
                duration_simulated_sec=45 * 60.0,
            )

        # Heartbeat cadence: one call every ~20 s of simulated wall
        # clock. 45 minutes = 2700 s → expected ≥ floor(2700 / 20) - 1.
        self.assertGreaterEqual(
            len(touch_calls),
            134,
            f"heartbeat under-fired: {len(touch_calls)} calls "
            f"in 45 min simulated audio (expected ≥ 134)",
        )
        # Cadence: consecutive calls approximately 20 s apart. The
        # handler schedules `touch_audio` via `run_in_executor` (fire-
        # and-forget), so the recorded timestamp lags the handler's
        # `time.time()` read by one or two frame ticks. Allow 1 s of
        # slack in either direction; the upper bound rules out any
        # path where the cadence silently stretches to ~40 s.
        gaps = [
            (b - a).total_seconds()
            for a, b in zip(touch_calls, touch_calls[1:])
        ]
        if gaps:
            self.assertGreaterEqual(min(gaps), 19.0,
                f"a heartbeat fired far too early (gap={min(gaps)}s)")
            self.assertLess(max(gaps), 22.0,
                f"a heartbeat fired late (gap={max(gaps)}s)")

        # Final lastAudioAt is within one cadence window of simulated now.
        room = store_mod.multichurch_store._rooms[(ORG_ID, ROOM_ID)]
        age = (clock.utcnow() - room["lastAudioAt"]).total_seconds()
        self.assertLess(
            age, 25.0,
            f"lastAudioAt is stale: {age}s behind simulated now",
        )

    async def test_sweeper_does_not_mark_active_room_idle(self) -> None:
        """With the heartbeat firing, the REAL idle-detection function
        (`stale_live_rooms`) must not return the room. The check uses
        the production idle threshold (900 s) regardless of what a
        local `.env` ROOM_IDLE_TIMEOUT_SEC override says — we are
        verifying the handler's behavior against prod-shape config."""
        prod_idle = 900
        prod_max_duration = 10800

        async def _check(_ws: Any, _mgr: _FakeManager, _clock: _Clock) -> None:
            stale = store_mod.multichurch_store.stale_live_rooms(
                idle_seconds=prod_idle,
                max_duration_seconds=prod_max_duration,
            )
            hits = [r for r in stale
                    if r["orgId"] == ORG_ID and r["roomId"] == ROOM_ID]
            self.assertEqual(
                hits, [],
                f"stale_live_rooms flagged an active hybrid room: {hits}",
            )

        await _run_handler_with_audio(
            duration_simulated_sec=45 * 60.0,
            after_run=_check,
        )

    async def test_idle_cleanup_still_works_after_audio_stops(self) -> None:
        """When PCM stops, `stale_live_rooms` must classify the room
        idle after the idle threshold passes. Verifies the fix does
        NOT suppress legitimate abandoned-room cleanup."""
        prod_idle = 900
        prod_max_duration = 10800

        async def _check(_ws: Any, _mgr: _FakeManager, _clock: _Clock) -> None:
            stale = store_mod.multichurch_store.stale_live_rooms(
                idle_seconds=prod_idle,
                max_duration_seconds=prod_max_duration,
            )
            hits = [
                r for r in stale
                if r["orgId"] == ORG_ID and r["roomId"] == ROOM_ID
                and r["reason"] == "idle_timeout"
            ]
            self.assertEqual(
                len(hits), 1,
                f"stale_live_rooms failed to classify abandoned room as idle: "
                f"got={stale}",
            )

        # 5 min of audio, then stop. Continue advancing clock past the
        # idle threshold so `stale_live_rooms` can classify it.
        await _run_handler_with_audio(
            duration_simulated_sec=5 * 60.0 + prod_idle + 60.0,
            stop_audio_at_sec=5 * 60.0,
            after_run=_check,
        )

    async def test_stop_frame_exits_handler_cleanly(self) -> None:
        """Client-sent `{"type": "stop"}` after some audio should exit
        the handler without an exception or leftover task."""
        _ws, _mgr, _clock, handler_task = await _run_handler_with_audio(
            duration_simulated_sec=60.0,
            send_stop_frame=True,
        )
        # Handler_task should be done. Allow the harness's teardown
        # disconnect path to have completed it too; either is fine.
        self.assertTrue(
            handler_task.done(),
            "handler did not exit on client stop frame",
        )
        exc = handler_task.exception()
        if exc is not None and not isinstance(exc, asyncio.CancelledError):
            raise exc  # type: ignore[misc]

    async def test_reconnect_reticks_heartbeat_on_fresh_run(self) -> None:
        """A fresh handler invocation on the same room (reconnect) must
        start ticking the heartbeat from scratch."""
        touch_calls: list[datetime] = []
        orig_touch_audio = store_mod.multichurch_store.touch_audio

        def _recording_touch(org_id: str, room_id: str) -> None:
            touch_calls.append(store_mod._utcnow())
            orig_touch_audio(org_id, room_id)

        with patch.object(
            store_mod.multichurch_store, "touch_audio", _recording_touch
        ):
            await _run_handler_with_audio(duration_simulated_sec=90.0)
            first_run_calls = len(touch_calls)
            self.assertGreaterEqual(first_run_calls, 4,
                f"first run should tick ≥4 times in 90s; got {first_run_calls}")

            # Simulate reconnect: fresh handler, same room.
            await _run_handler_with_audio(duration_simulated_sec=90.0)
            second_run_calls = len(touch_calls) - first_run_calls
            self.assertGreaterEqual(second_run_calls, 4,
                f"reconnect should tick ≥4 times in 90s; got {second_run_calls}")


if __name__ == "__main__":
    unittest.main()
