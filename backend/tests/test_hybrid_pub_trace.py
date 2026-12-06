"""Trace-coverage tests for the hybrid publication tracer.

Exercises the REAL hybrid callbacks (not stubs) and asserts that the
opt-in `HybridPubTracer` captures the three cases the operator asked
for before the next manual run:

  1. A Deepgram-driven reviewed PREVIEW publish.
  2. A Gemini continuation suppressed by the recent-confirmed gate.
  3. An admitted off-script Gemini caption (no manuscript match).

The test re-uses the same `_make_hybrid_session` / `_make_gemini_leg`
/ `_gemini_publish` helpers that the handoff test uses, so the path
exercised here matches production as closely as a unit test can.
"""
from __future__ import annotations

import asyncio
import unittest
from typing import Any

from app.gemini_pmm import GeminiPMMPipeline
from app.hybrid_deepgram_gemini import (
    HybridSession,
    apply_deepgram_commit,
    apply_deepgram_interim,
)
from app.hybrid_pub_trace import HybridPubTracer, MemorySink
from app.sermon_review.room_state import ProgressiveMatcherRoomState


# A single-segment manuscript that forces a reviewed preview / confirm
# at the first well-matched Korean interim.
SEGMENTS: list[dict[str, Any]] = [
    {
        "segmentId": "A001",
        "order": 1,
        "original": "성도 여러분, 추수 감사주일이 되면 우리는 자연스럽게 지나온 한 해를 돌아봅니다.",
        "reviewedTranslation": "Brothers and sisters, when Thanksgiving Sunday comes, we naturally look back over the past year.",
        "status": "Reviewed",
    },
]


def _make_session(
    enabled: bool, tracer: HybridPubTracer
) -> tuple[HybridSession, list[dict], list[dict]]:
    host_msgs: list[dict] = []
    room_msgs: list[dict] = []

    async def _host(msg: dict) -> None:
        host_msgs.append(msg)

    async def _room(msg: dict) -> Any:
        room_msgs.append(msg)

    pmm = ProgressiveMatcherRoomState(
        enabled=enabled,
        org_id="org",
        room_id="room",
        service_key="svc",
        sermon_id="sermon",
        segments=SEGMENTS if enabled else [],
    )
    session = HybridSession(
        org_id="org",
        room_id="room",
        service_key="svc",
        church_slug="ch",
        src_lang_full="ko-KR",
        tgt_lang_full="en-US",
        pmm_room_state=pmm,
        send_to_producer=_host,
        broadcast_to_room=_room,
        pub_tracer=tracer,
    )
    return session, host_msgs, room_msgs


def _make_gemini_leg(session: HybridSession, tracer: HybridPubTracer) -> GeminiPMMPipeline:
    async def _host(_msg: dict) -> None:
        pass

    async def _room(_msg: dict) -> None:
        pass

    return GeminiPMMPipeline(
        pmm_room_state=session.pmm_room_state,
        src_lang_full=session.src_lang_full,
        tgt_lang_full=session.tgt_lang_full,
        org_id=session.org_id,
        room_id=session.room_id,
        service_key=session.service_key,
        church_slug=session.church_slug,
        engine_name="gemini-2.5-flash-preview-native-audio-dialog",
        provider="google",
        send_to_producer=_host,
        broadcast_to_room=_room,
        next_seq=lambda: session.seq + 1,
        advance_matcher=False,
        recent_confirmed_ko=session.recent_confirmed_ko,
        pub_tracer=tracer,
    )


async def _gemini_publish(
    session: HybridSession,
    pipeline: GeminiPMMPipeline,
    text: str,
    *,
    partial: bool,
    src_text: str,
) -> bool:
    """Mirror of the hybrid handler's `_broadcast_gemini_english`:
    runs the real suppression gates on the pipeline, then publishes
    via `HybridSession.publish_english` with `provider="gemini"`.
    """
    if session.pmm_room_state.enabled:
        if partial:
            if pipeline.should_suppress_partial_broadcast(src_text):
                pipeline.maybe_remember_suppressed_broadcast(
                    text, src_text, is_final=False
                )
                return False
        else:
            if pipeline.should_suppress_gemini_final(src_text):
                pipeline.maybe_remember_suppressed_broadcast(
                    text, src_text, is_final=True
                )
                return False
    published = await session.publish_english(
        text,
        partial=partial,
        src_text=src_text,
        mode="gemini_live_translate",
        meta_extra={"provider": "google"},
        provider="gemini",
    )
    if published and not partial and session.pmm_room_state.enabled:
        pipeline.note_gemini_final_broadcast(src_text, text)
    return published


def _async_test(coro_func):
    def wrapper(self):
        asyncio.run(coro_func(self))

    return wrapper


class TestHybridPubTrace(unittest.TestCase):
    """The tracer must capture all three decision classes."""

    @_async_test
    async def test_captures_all_three_cases(self):
        sink = MemorySink()
        tracer = HybridPubTracer("test-session", sink)

        session, _host, _room = _make_session(enabled=True, tracer=tracer)
        gemini = _make_gemini_leg(session, tracer)

        # --- Case 1: Deepgram-driven reviewed PREVIEW publish --------
        # Feed the matcher a Korean interim that matches A001's opening
        # well. apply_deepgram_interim drives the real PMM state
        # machine; a well-matched opening fires ShowPreview →
        # _dispatch_matcher_action → session.publish_english
        # (mode="reviewed", meta_extra={"kind": "preview"}).
        await apply_deepgram_interim(
            session,
            korean_text="성도 여러분 추수 감사주일이 되면 우리는 자연스럽게 지나온 한 해를 돌아봅니다",
        )
        # And then commit so the segment is marked confirmed and lands
        # in recent_confirmed_ko for case 2.
        await apply_deepgram_commit(
            session,
            korean_text="성도 여러분 추수 감사주일이 되면 우리는 자연스럽게 지나온 한 해를 돌아봅니다",
        )

        # --- Case 2: Gemini continuation suppressed ------------------
        # Gemini then emits a tail of the just-confirmed Korean. The
        # continuation gate (`_continuation_of_recent_confirmed`) must
        # fire and suppress the broadcast; the suppress trace must
        # carry `continuation_of_recent_confirmed:*` as reason.
        await _gemini_publish(
            session,
            gemini,
            text="we naturally look back over the past year.",
            partial=False,
            src_text="자연스럽게 지나온 한 해를 돌아봅니다",
        )

        # --- Case 3: admitted off-script Gemini caption --------------
        # A fresh Korean utterance that is NOT in the manuscript and
        # NOT a tail of anything in recent_confirmed_ko. The gate must
        # let it through and publish_english must admit it, mode=
        # gemini_live_translate.
        await _gemini_publish(
            session,
            gemini,
            text="And by the way, the kids are great.",
            partial=False,
            src_text="그리고 아이들은 정말 잘 지내고 있습니다.",
        )

        events = sink.events()

        # Case 1: Deepgram reviewed PREVIEW publish present.
        previews = [
            e
            for e in events
            if e["provider"] == "deepgram"
            and e["action"] == "publish"
            and e["kind"] == "preview"
        ]
        self.assertTrue(
            previews,
            f"no deepgram reviewed PREVIEW publish traced; events={events}",
        )
        p = previews[0]
        self.assertEqual(p["seg_id"], "A001")
        self.assertIn("Brothers and sisters", p["english"])
        self.assertIsInstance(p["seq"], int)
        self.assertEqual(p.get("dests"), ["host", "room"])
        self.assertEqual(p["session_id"], "test-session")

        # Case 2: Gemini continuation suppressed.
        suppressions = [
            e
            for e in events
            if e["provider"] == "gemini"
            and e["action"] == "suppress"
            and e["reason"].startswith("continuation_of_recent_confirmed:")
        ]
        self.assertTrue(
            suppressions,
            f"no gemini continuation-gate suppression traced; events={events}",
        )
        s = suppressions[0]
        self.assertIn("한 해를 돌아봅니다", s["korean"])
        self.assertIsNone(s["seq"])  # no seq when suppressed
        self.assertNotIn("dests", s)  # no destinations when suppressed

        # Case 3: admitted off-script Gemini caption.
        admitted = [
            e
            for e in events
            if e["provider"] == "gemini"
            and e["action"] == "publish"
            and "kids are great" in e["english"]
        ]
        self.assertTrue(
            admitted,
            f"no admitted off-script Gemini caption traced; events={events}",
        )
        a = admitted[0]
        self.assertEqual(a["kind"], "final")
        self.assertEqual(a.get("dests"), ["host", "room"])
        self.assertIsInstance(a["seq"], int)
        # The Gemini-admitted caption carries no seg_id (off-script).
        self.assertIsNone(a["seg_id"])

    @_async_test
    async def test_tracer_disabled_is_noop(self):
        """Default (no env, NullSink) must not add any events or raise."""
        tracer = HybridPubTracer.from_env()
        self.assertFalse(tracer.enabled)

        session, _h, _r = _make_session(enabled=True, tracer=tracer)
        gemini = _make_gemini_leg(session, tracer)

        await apply_deepgram_interim(
            session,
            korean_text="성도 여러분 추수 감사주일이 되면",
        )
        await _gemini_publish(
            session,
            gemini,
            text="Brothers and sisters.",
            partial=False,
            src_text="성도 여러분.",
        )
        # NullSink has no events() method surface we care about —
        # just confirm no attribute errors fired during the full
        # decision path above.


if __name__ == "__main__":
    unittest.main()
