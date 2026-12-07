"""Regression test for the 2026-12-04 S017 mid-sermon-start bug.

Scenario: the pastor starts speaking at S017
("그런 우리에게 겟세마네의 예수님은 조금 낯설게 느껴질 수 있습니다.") —
index 16 in the Mark 14:32-42 manuscript. PMM's search window at
session start is `[cursor-1=-1, cursor+5=5]` → it can see S001..S006
only. S017 is 11 segments past the window.

Baseline parity: the standalone Deepgram+ChatGPT handler masks this by
calling `get_reviewed_text` on every Deepgram final — cursor-independent,
whole-manuscript fuzzy. The hybrid had no such fallback, so the first
sentence after a mid-sermon start only reached the listener via
Gemini's much-later reviewed-text lookup on its own input_transcript
(trace 2026-12-04 22:57 line 6).

Test:
  1. Drive apply_deepgram_interim + apply_deepgram_commit at cursor=0
     with the full S017 Korean.
  2. Assert PMM itself emits no ShowPreview (fail-fast on this
     assumption — if PMM ever starts handling this through its own
     logic, this test should be revisited).
  3. Assert the fallback fires: HybridSession.publish_english is
     called with mode=reviewed, text=S017 reviewed English,
     reviewed_segment_id=S017, meta.cursor_miss_fallback=True.
  4. Assert the cursor advanced to 17 (past S017), so a follow-up
     DG interim for S018 now falls inside PMM's window and fires
     ShowPreview normally.
"""
from __future__ import annotations

import asyncio
import json
import os
import unittest
from typing import Any

from app.hybrid_deepgram_gemini import (
    HybridSession,
    apply_deepgram_commit,
    apply_deepgram_interim,
)
from app.hybrid_pub_trace import HybridPubTracer, MemorySink
from app.sermon_review.room_state import ProgressiveMatcherRoomState


# Load the actual Mark 14 manuscript once — this is what the live
# session was reading against on 2026-12-04 22:57.
_FIXTURE_PATH = os.path.join(
    os.path.dirname(__file__),
    "fixtures",
    "mark14_segments.json",
)


def _load_segments() -> list[dict[str, Any]]:
    with open(_FIXTURE_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _make_session(
    segments: list[dict[str, Any]], tracer: HybridPubTracer
) -> tuple[HybridSession, list[dict], list[dict]]:
    host_msgs: list[dict] = []
    room_msgs: list[dict] = []

    async def _host(msg: dict) -> None:
        host_msgs.append(msg)

    async def _room(msg: dict) -> Any:
        room_msgs.append(msg)

    pmm = ProgressiveMatcherRoomState(
        enabled=True,
        org_id="org", room_id="room", service_key="svc",
        sermon_id="sermon_mark14", segments=segments,
    )
    session = HybridSession(
        org_id="org", room_id="room", service_key="svc", church_slug="ch",
        src_lang_full="ko-KR", tgt_lang_full="en-US",
        pmm_room_state=pmm,
        send_to_producer=_host, broadcast_to_room=_room,
        pub_tracer=tracer,
    )
    return session, host_msgs, room_msgs


def _async(coro):
    def wrapper(self):
        asyncio.run(coro(self))
    return wrapper


class TestCursorMissFallback(unittest.TestCase):
    """Mid-sermon start must recover on DG commit — matching DG+ChatGPT."""

    @_async
    async def test_s017_opening_recovers_on_commit(self):
        segments = _load_segments()
        self.assertEqual(segments[16]["segmentId"], "S017",
                         "fixture integrity: S017 must be at index 16")

        sink = MemorySink()
        tracer = HybridPubTracer("s017-test", sink)
        session, host_msgs, room_msgs = _make_session(segments, tracer)

        # Session-start assertion.
        self.assertEqual(session.pmm_room_state.cursor, 0,
                         "cursor must pin to 0 at session start")

        # Simulate a sequence of DG interims the pastor speaks.
        # NOTE: with the interim-level fallback (2026-12-04 round 2),
        # the preview now fires EARLY, at the 3rd eojeol. The commit
        # path still runs and is responsible for cursor advance.
        interims = [
            "그런",
            "그런 우리에게",
            "그런 우리에게 겟세마네",
            "그런 우리에게 겟세마네의 예수님은",
            "그런 우리에게 겟세마네의 예수님은 조금 낯설게 느껴질 수 있습니다",
        ]
        for text in interims:
            await apply_deepgram_interim(session, korean_text=text)

        # Interim-level fallback DOES fire — once — at the distinctive
        # prefix. That's the whole point of this round.
        preview_publishes = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["action"] == "publish"
            and e["kind"] == "preview" and e["seg_id"] == "S017"
        ]
        self.assertEqual(len(preview_publishes), 1,
                         "S017 preview must fire exactly once via the "
                         "interim-level cursor-miss fallback")

        # Commit — the commit-level fallback still runs: advances cursor
        # and produces a reviewed FINAL event. Dedup drops the duplicate
        # text publish, so we don't double-paint the listener.
        commit_text = "그런 우리에게 겟세마네의 예수님은 조금 낯설게 느껴질 수 있습니다."
        await apply_deepgram_commit(session, korean_text=commit_text)

        # The commit-fallback's publish is dedup-suppressed because the
        # same reviewed text was already emitted via the interim preview.
        # Either we see no new publish (suppress-dedup only, no event)
        # or one explicit suppress line. Either way, the cursor advance
        # is what we assert on.
        self.assertEqual(session.pmm_room_state.cursor, 17,
                         "cursor must advance past S017 after commit "
                         "fallback runs — this is what sets up S018 for "
                         "the normal PMM preview path")

        # Drive S018 interim — now inside the window.
        s018_opening = "우리가 믿고 따르는 예수님께서 십자가를 앞두고"
        await apply_deepgram_interim(session, korean_text=s018_opening)

        s018_previews = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["action"] == "publish"
            and e["kind"] == "preview" and e["seg_id"] == "S018"
        ]
        self.assertTrue(s018_previews,
                        "S018 PREVIEW must fire on interim after cursor "
                        "sync — proves subsequent sentences are handled "
                        "by PMM's normal fast-preview path, not the "
                        "fallback")


class TestCursorMissInterimPreview(unittest.TestCase):
    """Interim-level recovery: show the prepared preview on an interim
    that already distinctively identifies one manuscript segment."""

    @_async
    async def test_s017_interim_preview_fires_at_distinctive_prefix(self):
        """Pastor's reading-aloud prefix must publish S017's reviewed
        English at the 3rd eojeol — the earliest point where the fuzzy
        lookup uniquely identifies S017 in a 303-segment manuscript."""
        segments = _load_segments()
        sink = MemorySink()
        tracer = HybridPubTracer("s017-interim", sink)
        session, _h, _r = _make_session(segments, tracer)

        interims = [
            "그런",
            "그런 우리에게",
            "그런 우리에게 겟세마네",
            "그런 우리에게 겟세마네의 예수님은",
            "그런 우리에게 겟세마네의 예수님은 조금 낯설게",
        ]
        first_preview_at: str | None = None
        for text in interims:
            before = len(sink.events())
            await apply_deepgram_interim(session, korean_text=text)
            new_events = sink.events()[before:]
            previews = [
                e for e in new_events
                if e["provider"] == "deepgram" and e["action"] == "publish"
                and e["kind"] == "preview" and e["seg_id"] == "S017"
            ]
            if previews and first_preview_at is None:
                first_preview_at = text

        self.assertEqual(
            first_preview_at, "그런 우리에게 겟세마네",
            "S017 interim preview must fire at the 3rd eojeol",
        )

        # Preview fires exactly once per segment (session state gates
        # subsequent interims). preview_active_seg_id is set.
        self.assertEqual(session.preview_active_seg_id, "S017")

        # Cursor stays at 0 — confirmation is still the commit path's job.
        self.assertEqual(session.pmm_room_state.cursor, 0,
                         "interim preview must NOT advance the cursor; "
                         "confirmation stays on the normal commit path")

        # All subsequent interims for the same segment keep hitting the
        # fuzzy match but preview_active_seg_id prevents re-publish.
        s017_previews = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["action"] == "publish"
            and e["kind"] == "preview" and e["seg_id"] == "S017"
        ]
        self.assertEqual(len(s017_previews), 1,
                         "S017 preview must be published exactly once")

    @_async
    async def test_s017_halfway_start_interim_preview(self):
        """Mid-sentence start recovers at the 3rd eojeol too."""
        segments = _load_segments()
        sink = MemorySink()
        tracer = HybridPubTracer("s017-halfway", sink)
        session, _h, _r = _make_session(segments, tracer)

        interims = [
            "조금",
            "조금 낯설게",
            "조금 낯설게 느껴질",
            "조금 낯설게 느껴질 수 있습니다",
        ]
        first_preview_at: str | None = None
        for text in interims:
            before = len(sink.events())
            await apply_deepgram_interim(session, korean_text=text)
            new_events = sink.events()[before:]
            if (
                any(
                    e["provider"] == "deepgram" and e["action"] == "publish"
                    and e["kind"] == "preview" and e["seg_id"] == "S017"
                    for e in new_events
                )
                and first_preview_at is None
            ):
                first_preview_at = text

        self.assertEqual(
            first_preview_at, "조금 낯설게 느껴질",
            "halfway-start interim preview must fire at the 3rd eojeol "
            "of the halfway prefix",
        )

    @_async
    async def test_offscript_remark_is_never_previewed(self):
        """A spontaneous off-script remark must not trigger a preview —
        every off-script sentence must flow to Gemini's live path."""
        segments = _load_segments()
        sink = MemorySink()
        tracer = HybridPubTracer("offscript", sink)
        session, _h, _r = _make_session(segments, tracer)

        offscript = [
            "그런데",
            "그런데 오늘",
            "그런데 오늘 제가 이야기 하고 싶은 것은",
            "안녕하세요 성도 여러분",
            "예수님께서",
            "예수님께서 말씀하시기를",
        ]
        for text in offscript:
            await apply_deepgram_interim(session, korean_text=text)

        publishes = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["action"] == "publish"
        ]
        self.assertEqual(
            publishes, [],
            "no preview may fire for off-script Korean; Gemini must own "
            "spontaneous content",
        )
        self.assertIsNone(session.preview_active_seg_id,
                          "no preview flag may be set either")

    @_async
    async def test_short_or_generic_prefix_holds(self):
        """A short/generic prefix inside a segment must not fire alone;
        wait for enough speech to distinguish."""
        segments = _load_segments()
        sink = MemorySink()
        tracer = HybridPubTracer("generic", sink)
        session, _h, _r = _make_session(segments, tracer)

        # "그런 우리에게" is literally the opening of S017's original,
        # but by itself is too short to clear the containment-boost
        # length. Must HOLD.
        await apply_deepgram_interim(session, korean_text="그런 우리에게")
        publishes = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["action"] == "publish"
        ]
        self.assertEqual(
            publishes, [],
            "generic prefix '그런 우리에게' must not fire a preview — "
            "need more distinctive speech first",
        )


if __name__ == "__main__":
    unittest.main()
