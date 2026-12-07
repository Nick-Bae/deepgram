"""Hybrid Deepgram + Gemini handoff regression.

Drives the real publication path (`HybridSession.publish_english`) and
the real Gemini suppression pipeline through the critical sequence:

    prepared A → spontaneous B → prepared C

A's reviewed English must broadcast early (from Deepgram's matcher)
and survive a pause. Gemini output arriving late for A (its paired
Korean snapshot is A-identifying) must not reappear as a second
caption. B's opening and a short continuation must reach the
listener. C's reviewed English must display when Deepgram recognizes
its opening. A control run with the matcher disabled verifies that
Gemini English publishes unconditionally when no manuscript is linked.

NO real Deepgram, NO real Gemini, NO Firestore. The Deepgram leg is
exercised by calling its matcher-advance helpers directly; the Gemini
leg goes through `GeminiPMMPipeline(advance_matcher=False)` + a
minimal publisher that replicates the hybrid endpoint's gates.
"""
from __future__ import annotations

import asyncio
import time
import unittest
from typing import Any

from app.gemini_pmm import GeminiPMMPipeline
from app.hybrid_deepgram_gemini import (
    HybridSession,
    apply_deepgram_commit,
    apply_deepgram_interim,
)
from app.sermon_review.room_state import ProgressiveMatcherRoomState


SEGMENTS: list[dict[str, Any]] = [
    {
        "segmentId": "A001",
        "order": 1,
        "original": "성도 여러분, 추수 감사주일이 되면 우리는 자연스럽게 지나온 한 해를 돌아봅니다.",
        "reviewedTranslation": "Brothers and sisters, when Thanksgiving Sunday comes, we naturally look back over the past year.",
        "status": "Reviewed",
    },
    {
        "segmentId": "A002",
        "order": 2,
        "original": "올해는 무엇이 감사했나 생각해 보면 기다리던 소식을 듣고 반가웠던 날도 떠오릅니다.",
        "reviewedTranslation": "When we think about what we were grateful for this year, we remember the day we heard the news we had been waiting for.",
        "status": "Reviewed",
    },
    {
        "segmentId": "A003",
        "order": 3,
        "original": "그래서 오늘은 창세기 17장 1절을 함께 읽기 원합니다.",
        "reviewedTranslation": "So today I want us to read Genesis chapter 17 verse 1 together.",
        "status": "Reviewed",
    },
]


def _build_hybrid(enabled: bool = True) -> tuple[HybridSession, list[dict], list[dict]]:
    host_msgs: list[dict] = []
    room_msgs: list[dict] = []

    async def _host(msg: dict) -> None:
        host_msgs.append(msg)

    async def _room(msg: dict) -> None:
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
    )
    return session, host_msgs, room_msgs


def _build_gemini_leg(session: HybridSession) -> GeminiPMMPipeline:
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
    )


async def _gemini_publish(
    session: HybridSession,
    pipeline: GeminiPMMPipeline,
    text: str,
    *,
    partial: bool,
    src_text: str,
) -> bool:
    """Mirror of `_broadcast_gemini_english` from the hybrid handler,
    minus the reviewed-text Firestore lookup (test runs without the
    store). Runs the SAME suppression gates against the same shared
    matcher + recent-confirmed list."""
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
    )
    if (
        published
        and not partial
        and session.pmm_room_state.enabled
    ):
        pipeline.note_gemini_final_broadcast(src_text, text)
    return published


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) \
        if asyncio.get_event_loop_policy().get_event_loop().is_running() is False \
        else asyncio.run(coro)


def _async_test(coro_func):
    def wrapper(self):
        asyncio.run(coro_func(self))
    return wrapper


class TestHybridHandoff(unittest.TestCase):
    @_async_test
    async def test_prepared_A_then_spontaneous_B_then_prepared_C(self):
        session, host_msgs, room_msgs = _build_hybrid(enabled=True)
        gemini = _build_gemini_leg(session)

        # --- Phase 1: Deepgram sees A's opening Korean → matcher
        # should preview A, reviewed A broadcasts.
        for prefix in (
            "성도 여러분,",
            "성도 여러분, 추수 감사",
            "성도 여러분, 추수 감사주일이 되면",
            "성도 여러분, 추수 감사주일이 되면 우리는 자연스럽게",
        ):
            await apply_deepgram_interim(session, korean_text=prefix)

        # A's reviewed English must have reached the listener.
        reviewed_a = [
            m
            for m in room_msgs
            if m.get("mode") == "live"
            and (m.get("meta") or {}).get("mode") == "reviewed"
            and "Thanksgiving Sunday" in (m.get("text") or "")
        ]
        self.assertTrue(
            reviewed_a,
            msg=f"A's reviewed English was not broadcast. room_msgs={room_msgs!r}",
        )
        first_a_seq = reviewed_a[0]["seq"]
        reviewed_a_text = reviewed_a[0]["text"]

        # --- Phase 2: Deepgram sees the full A sentence → commit
        # confirms A, cursor advances, A's Korean lands in the
        # shared recent_confirmed_ko list.
        await apply_deepgram_commit(
            session,
            korean_text="성도 여러분, 추수 감사주일이 되면 우리는 자연스럽게 지나온 한 해를 돌아봅니다.",
        )
        self.assertGreaterEqual(
            session.pmm_room_state.cursor,
            1,
            msg="cursor should have advanced past A001",
        )
        self.assertTrue(
            any("돌아봅니다" in ko for _, ko in session.recent_confirmed_ko),
            msg="A's Korean should be in recent_confirmed_ko",
        )

        # --- Phase 3: Gemini delivers LATE English for A's tail.
        # Its paired Korean snapshot (`source_at_first_output`) is
        # A-identifying. The continuation gate must drop it.
        gemini_late_a = await _gemini_publish(
            session,
            gemini,
            "we naturally look back over the past year",
            partial=False,
            src_text="우리는 자연스럽게 지나온 한 해를 돌아봅니다.",
        )
        self.assertFalse(
            gemini_late_a,
            msg="late Gemini final for A should be suppressed by continuation gate",
        )

        # A's reviewed English must not re-appear after the pause.
        # Each publish_english call emits one new-shape + one legacy
        # message with the same seq, so dedup by seq before counting.
        a_seqs = {
            (m.get("meta") or {}).get("seq")
            for m in room_msgs
            if (m.get("meta") or {}).get("reviewed_segment_id") == "A001"
        }
        a_seqs.discard(None)
        self.assertEqual(
            len(a_seqs),
            1,
            msg=f"reviewed A should be published under exactly one seq; got {a_seqs!r}",
        )

        # --- Phase 4: Speaker goes off script. Gemini delivers B's
        # partial then final. Deepgram's matcher never previews
        # because the Korean isn't close to any segment; the gates
        # must allow B's English through.
        gemini_b_partial = await _gemini_publish(
            session,
            gemini,
            "There is something I want to say briefly today —",
            partial=True,
            src_text="오늘 한 가지 짧게 말씀드리고 싶은 것이 있는데",
        )
        self.assertTrue(gemini_b_partial, msg="B's live partial should publish")

        gemini_b_final = await _gemini_publish(
            session,
            gemini,
            "There is something I want to say briefly today about our mission trip.",
            partial=False,
            src_text="오늘 한 가지 짧게 말씀드리고 싶은 것이 있는데 선교 여행에 관한 것입니다.",
        )
        self.assertTrue(gemini_b_final, msg="B's live final should publish")

        # --- Phase 5: Speaker returns to the manuscript with C.
        # Deepgram interims must again trigger a reviewed preview.
        for prefix in (
            "그래서 오늘은",
            "그래서 오늘은 창세기",
            "그래서 오늘은 창세기 17장",
            "그래서 오늘은 창세기 17장 1절을 함께",
        ):
            await apply_deepgram_interim(session, korean_text=prefix)

        reviewed_c = [
            m
            for m in room_msgs
            if (m.get("meta") or {}).get("reviewed_segment_id") == "A003"
        ]
        self.assertTrue(
            reviewed_c,
            msg=f"C's reviewed English should broadcast. room_msgs={[(m.get('text',''),m.get('meta',{}).get('reviewed_segment_id')) for m in room_msgs]!r}",
        )

        # Monotonic seq across the whole run — the SINGLE publication
        # function must be the only source of sequence numbers.
        seqs = [m["seq"] for m in room_msgs if "seq" in m]
        self.assertEqual(
            seqs,
            sorted(seqs),
            msg="all room broadcasts must share one monotonically increasing seq",
        )
        self.assertGreater(seqs[-1], first_a_seq)

        # A's reviewed text should never appear verbatim after the
        # live-tail suppression event.
        later_bodies = [m.get("text", "") for m in room_msgs[len(reviewed_a):]]
        self.assertFalse(
            any(reviewed_a_text == body for body in later_bodies),
            msg="A's reviewed English must not re-broadcast after pause",
        )

    @_async_test
    async def test_control_no_linked_manuscript_publishes_all_gemini(self):
        """Control: when the service has no linked sermon the matcher
        is disabled. Gemini English must publish unconditionally."""
        session, _host, room_msgs = _build_hybrid(enabled=False)
        gemini = _build_gemini_leg(session)

        # Even a Korean source that would match a sermon segment if
        # the matcher were on must be published — nothing to compare
        # against.
        ok_partial = await _gemini_publish(
            session,
            gemini,
            "Brothers and sisters,",
            partial=True,
            src_text="성도 여러분,",
        )
        self.assertTrue(ok_partial)

        ok_final = await _gemini_publish(
            session,
            gemini,
            "Brothers and sisters, welcome to the service.",
            partial=False,
            src_text="성도 여러분, 예배에 오신 것을 환영합니다.",
        )
        self.assertTrue(ok_final)

        # Both broadcasts reached the room with a Gemini mode.
        gemini_room = [
            m for m in room_msgs
            if (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertGreaterEqual(len(gemini_room), 2)


class TestSharedPublishDedup(unittest.TestCase):
    @_async_test
    async def test_same_reviewed_text_is_published_once(self):
        session, _host, room_msgs = _build_hybrid(enabled=True)
        # Force two attempts to publish the same reviewed text —
        # simulates DG matcher preview followed by a race with the
        # Gemini leg's own reviewed-text lookup resolving to the same
        # English.
        pub1 = await session.publish_english(
            "I am God Almighty.",
            partial=False,
            src_text="나는 전능한 하나님이다",
            mode="reviewed",
            reviewed_segment_id="SX",
        )
        pub2 = await session.publish_english(
            "I am God Almighty.",
            partial=False,
            src_text="나는 전능한 하나님이다",
            mode="reviewed",
            reviewed_segment_id="SX",
        )
        self.assertTrue(pub1)
        self.assertFalse(pub2)

        reviewed = [
            m for m in room_msgs
            if (m.get("meta") or {}).get("mode") == "reviewed"
            and "Almighty" in (m.get("text") or "")
        ]
        self.assertEqual(len(reviewed), 1)


if __name__ == "__main__":
    unittest.main()
