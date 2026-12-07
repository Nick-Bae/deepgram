"""Deterministic test for the hybrid Deepgram reader.

Confirms that the dg-leg reader survives real-shape Deepgram frames
(SpeechStarted, empty Results, Korean Results) and delivers the Korean
text to the matcher without closing the socket.

Reproduces the 2026-12-04 failure where `channel` is a list `[0, 1]`
for VAD frames (SpeechStarted/UtteranceEnd), which blew up
`_extract_deepgram_transcript`'s `.get()` call and made the dg-leg
appear to be an "upstream_closed" event.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from app.hybrid_deepgram_gemini import HybridSession, run_deepgram_leg


class FakeDGSocket:
    """Minimal async-iterable stand-in for a Deepgram WS.

    Yields pre-scripted frames, then stays open (simulates an idle live
    connection). The test drives it by cancelling the consumer after
    frames are drained.
    """

    def __init__(self, frames: list[dict[str, Any]]) -> None:
        self._frames = [json.dumps(f) for f in frames]
        self._i = 0
        self._still_open = asyncio.Event()
        self.close_code = None
        self.close_reason = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._i < len(self._frames):
            frame = self._frames[self._i]
            self._i += 1
            return frame
        # Stay open indefinitely — simulates DG waiting for more audio.
        await self._still_open.wait()
        raise StopAsyncIteration


def _make_session() -> HybridSession:
    async def _noop_send(_m: dict[str, Any]) -> bool:
        return True

    async def _noop_broadcast(_m: dict[str, Any]) -> Any:
        return None

    from app.sermon_review.room_state import ProgressiveMatcherRoomState

    pmm = ProgressiveMatcherRoomState(
        enabled=False,
        org_id="org",
        room_id="room",
        service_key="svc",
        sermon_id=None,
        segments=[],
    )
    return HybridSession(
        org_id="org",
        room_id="room",
        service_key="svc",
        church_slug="ch",
        src_lang_full="ko-KR",
        tgt_lang_full="en-US",
        pmm_room_state=pmm,
        send_to_producer=_noop_send,
        broadcast_to_room=_noop_broadcast,
    )


@pytest.mark.asyncio
async def test_speech_started_then_korean_results_delivers_text():
    """Reproduces user's earlier capture: SpeechStarted frame arrives
    first (channel is a LIST [0,1]), then real Korean interim Results.
    Reader must survive SpeechStarted and deliver the Korean text."""
    delivered: list[str] = []

    async def capture(payload: dict[str, Any]) -> bool:
        if payload.get("type") == "stt.partial":
            delivered.append(payload.get("text", ""))
        return True

    session = _make_session()
    session.send_to_producer = capture  # type: ignore[assignment]

    socket = FakeDGSocket(
        [
            {"type": "SpeechStarted", "channel": [0, 1], "timestamp": 0.44},
            {
                "type": "Results",
                "channel": {
                    "alternatives": [
                        {"transcript": "안녕하세요", "confidence": 0.95, "words": []}
                    ]
                },
                "is_final": False,
                "speech_final": False,
            },
        ]
    )

    task = asyncio.create_task(run_deepgram_leg(session, socket))
    await asyncio.sleep(0.1)  # let the reader drain scripted frames
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert "안녕하세요" in delivered, (
        f"reader did not deliver Korean interim after SpeechStarted; "
        f"delivered={delivered}"
    )


@pytest.mark.asyncio
async def test_two_empty_results_then_speech_started_then_korean():
    """Reproduces user's 3-frame capture: empty Results x2, then
    SpeechStarted, then (added) a Korean Results. Reader must not die
    on the SpeechStarted frame — it must deliver the Korean text.
    """
    delivered: list[str] = []

    async def capture(payload: dict[str, Any]) -> bool:
        if payload.get("type") == "stt.partial":
            delivered.append(payload.get("text", ""))
        return True

    session = _make_session()
    session.send_to_producer = capture  # type: ignore[assignment]

    empty_result = {
        "type": "Results",
        "channel": {
            "alternatives": [
                {"transcript": "", "confidence": 0.0, "words": []}
            ]
        },
        "is_final": False,
        "speech_final": False,
    }
    socket = FakeDGSocket(
        [
            empty_result,
            empty_result,
            {"type": "SpeechStarted", "channel": [0, 1], "timestamp": 2.54},
            {
                "type": "Results",
                "channel": {
                    "alternatives": [
                        {"transcript": "주님의 은혜", "confidence": 0.9, "words": []}
                    ]
                },
                "is_final": False,
                "speech_final": False,
            },
        ]
    )

    task = asyncio.create_task(run_deepgram_leg(session, socket))
    await asyncio.sleep(0.1)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert "주님의 은혜" in delivered, (
        f"reader did not deliver Korean interim after SpeechStarted + "
        f"empty Results; delivered={delivered}"
    )


@pytest.mark.asyncio
async def test_utterance_end_also_survives():
    """UtteranceEnd has the same list-valued `channel` shape as
    SpeechStarted. Guard against the same crash pattern.
    """
    delivered: list[str] = []

    async def capture(payload: dict[str, Any]) -> bool:
        if payload.get("type") == "stt.partial":
            delivered.append(payload.get("text", ""))
        return True

    session = _make_session()
    session.send_to_producer = capture  # type: ignore[assignment]

    socket = FakeDGSocket(
        [
            {"type": "UtteranceEnd", "channel": [0, 1], "last_word_end": 1.2},
            {
                "type": "Results",
                "channel": {
                    "alternatives": [
                        {"transcript": "하나님", "confidence": 0.9, "words": []}
                    ]
                },
                "is_final": False,
                "speech_final": False,
            },
        ]
    )

    task = asyncio.create_task(run_deepgram_leg(session, socket))
    await asyncio.sleep(0.1)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert "하나님" in delivered, (
        f"reader died on UtteranceEnd; delivered={delivered}"
    )
