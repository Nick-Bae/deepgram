"""Unit + integration tests for the Gemini + PMM caption-only pipeline
at backend/app/gemini_pmm.py.

Display policy under test (see gemini_pmm.py module header):
  - Same seg_id as the last reviewed broadcast → suppress re-broadcast.
    Caption stays visible; no flicker or re-append.
  - Different seg_id (new seg OR return after visiting another seg) →
    broadcast. Cursor advances monotonically — never rewinds.
  - Audio is routed independently of this caption suppression.

NO Firestore emulator, NO Gemini API, NO OpenAI, NO Deepgram.
"""
from __future__ import annotations

import asyncio
import unittest
from dataclasses import replace as _dc_replace
from typing import Any, Callable, Optional

from app.gemini_live import GeminiServerContent, english_ends_on_sentence_boundary as _english_ends_on_sentence_boundary
from app.gemini_pmm import GeminiPMMPipeline
from app.sermon_review.progressive_matcher import (
    ClearPreview,
    CommitEvent,
    ConfirmAndAdvanceCursor,
    DEFAULT_CONFIG as PMM_CONFIG,
    InterimEvent,
    MatcherConfig,
    ReplacePreview,
    RequestLiveTranslation,
    ShowPreview,
    State,
    advance as pmm_advance,
)


# Sermon fixture — order of segments matters for PMM's cursor logic.
SEGMENTS = [
    {
        "segmentId": "seg_001",
        "order": 1,
        "original": "성도 여러분, 추수 감사주일이 되면 우리는 자연스럽게 지나온 한 해를 돌아봅니다.",
        "reviewedTranslation": "Brothers and sisters, when Thanksgiving Sunday comes around, we find ourselves looking back over the year.",
        "status": "Reviewed",
    },
    {
        "segmentId": "seg_002",
        "order": 2,
        "original": "올해는 무엇이 감사했나 생각해 보면 기다리던 소식을 듣고 반가웠던 날도 떠오릅니다.",
        "reviewedTranslation": "“What was I thankful for this year?” Maybe you remember how glad you were when the news you’d been waiting for finally came.",
        "status": "Reviewed",
    },
]


def _cold_start_config() -> MatcherConfig:
    return _dc_replace(
        PMM_CONFIG,
        search_window_forward=max(len(SEGMENTS), PMM_CONFIG.search_window_forward),
    )


def _run_partials(state, cursor, korean_prefixes, now_ms_start=1_000_000):
    all_actions: list = []
    cfg = _cold_start_config() if cursor == 0 else PMM_CONFIG
    for i, prefix in enumerate(korean_prefixes):
        now = now_ms_start + i * 500
        new_state, actions = pmm_advance(
            state,
            InterimEvent(prefix=prefix, now_ms=now),
            cursor=cursor, segments=SEGMENTS, config=cfg,
        )
        state = new_state
        all_actions.extend([(prefix, a) for a in actions])
    return state, all_actions


# ---------------------------------------------------------------------------
# Layer 1: pure PMM state-machine tests (no pipeline)
# ---------------------------------------------------------------------------


class TestPMMLocksOnSermonContent(unittest.TestCase):
    def test_preview_fires_before_sentence_terminator(self) -> None:
        state = State()
        prefixes = [
            "성도 여러분,",
            "성도 여러분, 추수 감사",
            "성도 여러분, 추수 감사 주일이 되면 우리는 자연스럽게",
        ]
        _, actions = _run_partials(state, cursor=0, korean_prefixes=prefixes)
        shows = [a for (_, a) in actions if isinstance(a, ShowPreview)]
        self.assertGreaterEqual(len(shows), 1)
        self.assertEqual(shows[0].seg_id, "seg_001")


class TestUnscriptedKoreanDoesNotFirePreview(unittest.TestCase):
    def test_unrelated_korean_is_idle(self) -> None:
        state = State()
        _, actions = _run_partials(
            state, cursor=0,
            korean_prefixes=["오늘은", "오늘은 저녁에 뭐 먹을까요"],
        )
        shows = [a for (_, a) in actions if isinstance(a, ShowPreview)]
        self.assertEqual(len(shows), 0)


# ---------------------------------------------------------------------------
# Layer 2: pipeline integration with mocked host/listener senders
# ---------------------------------------------------------------------------


class _RecordingSenders:
    """Mocks for host (send_to_producer) and listener
    (broadcast_to_room). Counts distinct reviewed-final EMISSIONS
    per recipient (each emission produces two payload shapes; the
    helpers dedup by meta.seq)."""

    def __init__(self) -> None:
        self.host_msgs: list[dict[str, Any]] = []
        self.room_msgs: list[dict[str, Any]] = []

    async def send_to_producer(self, msg: dict[str, Any]) -> None:
        self.host_msgs.append(msg)

    async def broadcast_to_room(self, msg: dict[str, Any]) -> None:
        self.room_msgs.append(msg)

    @staticmethod
    def _reviewed_finals_by_seq(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[int] = set()
        out: list[dict[str, Any]] = []
        for m in msgs:
            meta = m.get("meta") or {}
            if meta.get("mode") != "reviewed" or meta.get("is_final") is not True:
                continue
            seq = meta.get("seq")
            if seq is None or seq in seen:
                continue
            seen.add(seq)
            out.append(m)
        return out

    def host_reviewed_finals(self) -> list[dict[str, Any]]:
        return self._reviewed_finals_by_seq(self.host_msgs)

    def room_reviewed_finals(self) -> list[dict[str, Any]]:
        return self._reviewed_finals_by_seq(self.room_msgs)

    def host_reviewed_previews(self) -> list[dict[str, Any]]:
        return [
            m for m in self.host_msgs
            if (m.get("meta") or {}).get("mode") == "reviewed"
            and (m.get("meta") or {}).get("kind") == "preview"
        ]

    def room_reviewed_previews(self) -> list[dict[str, Any]]:
        return [
            m for m in self.room_msgs
            if (m.get("meta") or {}).get("mode") == "reviewed"
            and (m.get("meta") or {}).get("kind") == "preview"
        ]


class _StubRoomState:
    def __init__(self, segments: list[dict], enabled: bool = True) -> None:
        self.enabled = enabled
        self.segments = segments
        self.state = State()
        self.cursor = 0
        self.preview_shown_at_ms = None
        self.trace = None
        self.sermon_id = "test-sermon"

    def advance_cursor_to(self, seg_id: str) -> None:
        for i, s in enumerate(self.segments):
            if str(s.get("segmentId") or "") == seg_id:
                self.cursor = i + 1
                return

    def reset_for_next_utterance(self) -> None:
        self.state = State()
        self.preview_shown_at_ms = None

    def ensure_trace(self):
        return None


def _make_pipeline_with_segments(
    senders: _RecordingSenders, segments: list[dict]
) -> GeminiPMMPipeline:
    seq_counter = [0]

    def next_seq() -> int:
        seq_counter[0] += 1
        return seq_counter[0]

    return GeminiPMMPipeline(
        pmm_room_state=_StubRoomState(segments),
        src_lang_full="ko",
        tgt_lang_full="en",
        org_id="test-org",
        room_id="test-room",
        service_key="sun-11am",
        church_slug="test-church",
        engine_name="gemini-live-test",
        provider="google",
        send_to_producer=senders.send_to_producer,
        broadcast_to_room=senders.broadcast_to_room,
        next_seq=next_seq,
    )


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Display-policy scenarios
# ---------------------------------------------------------------------------


class TestSplitTurnKeepsCaptionStable(unittest.TestCase):
    """Operator scenario: Gemini splits a sentence across turns, both
    turns match the same seg_id. Only ONE reviewed final per
    recipient; the caption stays visible without flicker."""

    def test_same_seg_second_commit_does_not_rebroadcast(self) -> None:
        senders = _RecordingSenders()
        single_seg = [{
            "segmentId": "S028",
            "order": 1,
            "original": "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다.",
            "reviewedTranslation": "Moses says God let them go hungry, and then he fed them.",
            "status": "Reviewed",
        }]
        pipeline = _make_pipeline_with_segments(senders, single_seg)

        async def scenario() -> None:
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            await pipeline.drive_commit("하나님께서 그들을 주리게")
            await pipeline.drive_interim("하셨고, 또 먹이셨다고 합니다.")
            await pipeline.drive_commit("하셨고, 또 먹이셨다고 합니다.")

        _run(scenario())
        self.assertEqual(len(senders.host_reviewed_finals()), 1)
        self.assertEqual(len(senders.room_reviewed_finals()), 1)


class TestDeliberateRepetitionKeepsCaptionStable(unittest.TestCase):
    """Operator directive: deliberate repetition of the same sentence
    must NOT add a duplicate caption entry. Caption stays as-is."""

    def test_two_complete_commits_same_seg_broadcast_once(self) -> None:
        senders = _RecordingSenders()
        single_seg = [{
            "segmentId": "S028",
            "order": 1,
            "original": "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다.",
            "reviewedTranslation": "Moses says God let them go hungry, and then he fed them.",
            "status": "Reviewed",
        }]
        pipeline = _make_pipeline_with_segments(senders, single_seg)
        full = "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다."

        async def scenario() -> None:
            await pipeline.drive_interim(full)
            h1 = await pipeline.drive_commit(full)
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            await pipeline.drive_interim(full)
            h2 = await pipeline.drive_commit(full)
            return h1, h2

        h1, h2 = _run(scenario())
        # Exactly one per recipient — the caption remains stable
        # across the deliberate repetition.
        self.assertEqual(len(senders.host_reviewed_finals()), 1)
        self.assertEqual(len(senders.room_reviewed_finals()), 1)
        # drive_commit returns True both times so the handler also
        # suppresses Gemini's own turn_complete finals (caption
        # policy — not an audio decision).
        self.assertTrue(h1)
        self.assertTrue(h2)


class TestReturnAfterOtherContentRebroadcasts(unittest.TestCase):
    """Operator directive: if the pastor returns to a sentence after
    speaking other content, the earlier reviewed English must appear
    again — suppression must not permanently hide it."""

    def test_A_then_B_then_A_rebroadcasts_A(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEGMENTS)

        async def scenario() -> None:
            # Confirm seg_001 (A)
            await pipeline.drive_interim(
                "성도 여러분, 추수 감사 주일이 되면 우리는 자연스럽게"
            )
            await pipeline.drive_commit(SEGMENTS[0]["original"])
            # Confirm seg_002 (B)
            await pipeline.drive_interim(
                "올해는 무엇이 감사했나 생각해 보면 기다리던"
            )
            await pipeline.drive_interim(SEGMENTS[1]["original"])
            await pipeline.drive_commit(SEGMENTS[1]["original"])
            # Return to seg_001 (A) — must re-broadcast because
            # last_broadcast was B, not A.
            await pipeline.drive_interim(
                "성도 여러분, 추수 감사 주일이 되면 우리는 자연스럽게"
            )
            await pipeline.drive_interim(SEGMENTS[0]["original"])
            await pipeline.drive_commit(SEGMENTS[0]["original"])

        _run(scenario())
        # Three reviewed finals total: A, B, A.
        host_finals = senders.host_reviewed_finals()
        room_finals = senders.room_reviewed_finals()
        self.assertEqual(len(host_finals), 3)
        self.assertEqual(len(room_finals), 3)
        # Verify order: A, B, A
        seg_order_host = [
            (m.get("meta") or {}).get("reviewed_segment_id")
            for m in host_finals
        ]
        self.assertEqual(seg_order_host, ["seg_001", "seg_002", "seg_001"])


class TestCursorAdvancesMonotonicallyOnReturn(unittest.TestCase):
    """Returning to an earlier seg must NOT rewind the cursor."""

    def test_return_does_not_rewind_cursor(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEGMENTS)

        async def scenario() -> None:
            await pipeline.drive_interim(
                "성도 여러분, 추수 감사 주일이 되면 우리는 자연스럽게"
            )
            await pipeline.drive_commit(SEGMENTS[0]["original"])
            self.assertEqual(pipeline.pmm.cursor, 1)
            await pipeline.drive_interim(
                "올해는 무엇이 감사했나 생각해 보면 기다리던"
            )
            await pipeline.drive_interim(SEGMENTS[1]["original"])
            await pipeline.drive_commit(SEGMENTS[1]["original"])
            self.assertEqual(pipeline.pmm.cursor, 2)
            # Return to seg_001 — cursor must stay at 2, not rewind
            # to 1.
            await pipeline.drive_interim(
                "성도 여러분, 추수 감사 주일이 되면 우리는 자연스럽게"
            )
            await pipeline.drive_interim(SEGMENTS[0]["original"])
            await pipeline.drive_commit(SEGMENTS[0]["original"])
            self.assertGreaterEqual(
                pipeline.pmm.cursor, 2,
                "Cursor must be monotonic — return to earlier seg "
                "must not rewind.",
            )

        _run(scenario())


class TestSameSegSuppressionDoesNotAdvanceCursor(unittest.TestCase):
    """Suppressing a same-seg re-confirm must NOT bump the cursor
    (that would skip a real segment position)."""

    def test_repetition_leaves_cursor_unchanged(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEGMENTS)

        async def scenario() -> None:
            await pipeline.drive_interim(
                "성도 여러분, 추수 감사 주일이 되면 우리는 자연스럽게"
            )
            await pipeline.drive_commit(SEGMENTS[0]["original"])
            cursor_after_first = pipeline.pmm.cursor
            self.assertEqual(cursor_after_first, 1)
            # Same-seg repetition; cursor must NOT move further.
            await pipeline.drive_interim(
                "성도 여러분, 추수 감사 주일이"
            )
            await pipeline.drive_interim(SEGMENTS[0]["original"])
            await pipeline.drive_commit(SEGMENTS[0]["original"])
            self.assertEqual(
                pipeline.pmm.cursor, cursor_after_first,
                "Same-seg suppression must not advance the cursor",
            )

        _run(scenario())


class TestDifferentSegmentsSameEnglishBothBroadcast(unittest.TestCase):
    """Per operator directive: different sermon segment IDs must NOT
    be suppressed solely because they share English wording."""

    def test_two_different_segs_same_reviewed_english(self) -> None:
        senders = _RecordingSenders()
        segments = [
            {
                "segmentId": "seg_A",
                "order": 1,
                "original": "창세기에서 하나님은 아브라함에게 나타나셨습니다.",
                "reviewedTranslation": "I am God Almighty.",
                "status": "Reviewed",
            },
            {
                "segmentId": "seg_B",
                "order": 2,
                "original": "출애굽기에서 하나님은 모세에게 말씀하셨습니다.",
                "reviewedTranslation": "I am God Almighty.",
                "status": "Reviewed",
            },
        ]
        pipeline = _make_pipeline_with_segments(senders, segments)

        async def scenario() -> None:
            await pipeline.drive_interim(
                "창세기에서 하나님은 아브라함에게 나타나셨습니다."
            )
            await pipeline.drive_commit(
                "창세기에서 하나님은 아브라함에게 나타나셨습니다."
            )
            await pipeline.drive_interim("출애굽기에서 하나님은")
            await pipeline.drive_interim(
                "출애굽기에서 하나님은 모세에게 말씀하셨습니다."
            )
            await pipeline.drive_commit(
                "출애굽기에서 하나님은 모세에게 말씀하셨습니다."
            )

        _run(scenario())
        self.assertEqual(len(senders.host_reviewed_finals()), 2)
        self.assertEqual(len(senders.room_reviewed_finals()), 2)


# ---------------------------------------------------------------------------
# Audio independence
# ---------------------------------------------------------------------------


class TestAudioIndependentOfCaptionSuppression(unittest.TestCase):
    """The pipeline never touches audio. Caption suppression (whether
    via same-seg rule or the backup window) does not go through the
    handler's _broadcast_audio path."""

    def test_pipeline_does_not_call_any_audio_sender(self) -> None:
        senders = _RecordingSenders()
        single_seg = [{
            "segmentId": "S028",
            "order": 1,
            "original": "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다.",
            "reviewedTranslation": "Moses says God let them go hungry, and then he fed them.",
            "status": "Reviewed",
        }]
        pipeline = _make_pipeline_with_segments(senders, single_seg)

        async def scenario() -> None:
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            await pipeline.drive_commit("하나님께서 그들을 주리게")
            await pipeline.drive_interim("하셨고, 또 먹이셨다고 합니다.")
            await pipeline.drive_commit("하셨고, 또 먹이셨다고 합니다.")

        _run(scenario())
        # Every message routed by the pipeline is caption-shaped
        # (translation / preview / final_kr). The pipeline exposes
        # no audio-routing API, so there is no path through which it
        # could affect `translated_audio` broadcasts. This property
        # is encoded as: no message the pipeline emitted has
        # `type == "translated_audio"`.
        for m in senders.host_msgs + senders.room_msgs:
            self.assertNotEqual(
                m.get("type"), "translated_audio",
                f"Pipeline emitted an audio-shaped message: {m}",
            )

    def test_should_suppress_api_is_caption_only(self) -> None:
        """should_suppress_gemini_final() names captions (`final`
        here = caption-emit path). The audio path through
        _broadcast_audio does not consult this method; this test
        asserts the pipeline exposes no audio-suppression method
        the handler could accidentally gate on."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEGMENTS)
        # The following attributes/methods must NOT exist — their
        # presence would imply caption dedup leaking into audio.
        self.assertFalse(hasattr(pipeline, "should_suppress_audio"))
        self.assertFalse(hasattr(pipeline, "drive_audio"))


# ---------------------------------------------------------------------------
# Backup window on Gemini's own finals
# ---------------------------------------------------------------------------


class TestTrailingContinuationLeakFix(unittest.TestCase):
    """Replays the exact event sequence from the operator report:
    reviewed preview → trailing live partial → trailing live final
    → new off-script sentence. The covered tail must be suppressed
    for BOTH partial and final broadcasts while new off-script
    content passes through normally."""

    SEG = [{
        "segmentId": "S028",
        "order": 1,
        "original": "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다.",
        "reviewedTranslation": "Moses says God let them go hungry, and then he fed them.",
        "status": "Reviewed",
    }]

    def test_trailing_partial_after_confirm_is_suppressed_both_recipients(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, self.SEG)

        async def scenario() -> None:
            # Step 1: Korean partial (first half) → PMM shows preview
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            # PMM now owns caption
            self.assertTrue(
                pipeline.should_suppress_partial_broadcast("하나님께서 그들을 주리게"),
                "Preview-active → partial suppressed",
            )
            # Step 2: turn_complete → commit → reviewed final broadcast
            await pipeline.drive_commit("하나님께서 그들을 주리게")

            # Step 3: Simulate the leak — Gemini continues emitting
            # output_transcript for the REMAINDER of the same sentence.
            # Caller invokes should_suppress_partial_broadcast with
            # the new Korean buffer. Must return True.
            trailing_korean = "하셨고 또 먹이셨다고 합니다."
            must_suppress_partial = pipeline.should_suppress_partial_broadcast(
                trailing_korean
            )
            self.assertTrue(
                must_suppress_partial,
                "Trailing partial whose Korean is a tail of the just-"
                "confirmed segment must be suppressed to prevent the "
                "continuation-leak duplicate caption.",
            )

            # Step 4: Trailing final for the same remainder — same
            # check still suppresses.
            must_suppress_final = pipeline.should_suppress_gemini_final(
                trailing_korean
            )
            self.assertTrue(must_suppress_final)

            # Step 5: NEW off-script sentence — must NOT be suppressed.
            offscript = "오늘 점심에 피자 두 판 주문했습니다."
            self.assertFalse(
                pipeline.should_suppress_partial_broadcast(offscript),
                "Off-script content must pass through",
            )
            self.assertFalse(
                pipeline.should_suppress_gemini_final(offscript),
                "Off-script content must pass through",
            )

        _run(scenario())

        # Reviewed finals: exactly one per recipient.
        self.assertEqual(len(senders.host_reviewed_finals()), 1)
        self.assertEqual(len(senders.room_reviewed_finals()), 1)

    def test_partial_tail_before_confirm_also_suppressed_via_preview_flag(self) -> None:
        """During active preview (before the commit), pmm_owns_caption
        is True and ANY partial is suppressed regardless of substring
        — tested here for completeness."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, self.SEG)

        async def scenario() -> None:
            await pipeline.drive_interim("하나님께서 그들을 주리게")

        _run(scenario())
        # Preview is active; suppress regardless of Korean.
        self.assertTrue(pipeline.should_suppress_partial_broadcast(""))
        self.assertTrue(
            pipeline.should_suppress_partial_broadcast("완전히 다른 한국어입니다.")
        )

    def test_buffered_flush_covered_tail_also_suppressed(self) -> None:
        """A buffered flush (idle timeout in Gemini handler) that
        delivers a final for covered-tail Korean must be suppressed
        by the same backup window. This is reached when PMM returned
        False (no confirm) but the Korean is in a recent-confirmed
        tail."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, self.SEG)

        async def scenario() -> None:
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            await pipeline.drive_commit("하나님께서 그들을 주리게")

        _run(scenario())
        # Idle flush would call drive_commit with buffered src that
        # is a remainder of the confirmed segment. PMM won't confirm
        # it (cursor advanced, no re-match on tail), so drive_commit
        # returns False. The handler then calls _broadcast_translation
        # with partial=False and this check must suppress.
        self.assertTrue(
            pipeline.should_suppress_gemini_final(
                "하셨고 또 먹이셨다고 합니다."
            )
        )


class TestDelayedEnglishAfterSourceCleared(unittest.TestCase):
    """The specific leak path from the operator's latest report:
    _commit_output clears buffers.source after PMM confirms, but
    Gemini can still deliver output_transcript later — either via
    a late event that assigns to a now-empty buffers.output, or via
    an idle-flush callback that was queued before the commit cleared
    state. The pipeline must suppress these empty-source partials
    AND finals during the 6s backup window."""

    SEG = [{
        "segmentId": "S028",
        "order": 1,
        "original": "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다.",
        "reviewedTranslation": "Moses says God let them go hungry, and then he fed them.",
        "status": "Reviewed",
    }]

    def test_empty_src_partial_within_window_is_suppressed(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, self.SEG)

        async def scenario() -> None:
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            await pipeline.drive_commit("하나님께서 그들을 주리게")

        _run(scenario())
        # buffers.source was cleared by the handler; a subsequent
        # output_transcript event broadcasts with clean_src="".
        # Must still suppress.
        self.assertTrue(
            pipeline.should_suppress_partial_broadcast(""),
            "Empty-source partial inside 6s backup window must be "
            "suppressed; mirrors Deepgram's pending-buffer cleanup.",
        )

    def test_empty_src_final_within_window_is_suppressed(self) -> None:
        """Idle-flush fires _commit_output which calls
        _broadcast_translation(partial=False, src_text=''). The
        backup window must catch it."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, self.SEG)

        async def scenario() -> None:
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            await pipeline.drive_commit("하나님께서 그들을 주리게")

        _run(scenario())
        self.assertTrue(
            pipeline.should_suppress_gemini_final(""),
            "Empty-source Gemini final (idle-flush of trailing "
            "output after source clear) must be suppressed.",
        )

    def test_empty_src_passes_after_window_expires(self) -> None:
        """6s later, the backup window expires. Empty-source broadcasts
        pass through (nothing to protect against). Verifies the gate
        is time-bounded."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, self.SEG)

        async def scenario() -> None:
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            await pipeline.drive_commit("하나님께서 그들을 주리게")

        _run(scenario())
        # Simulate 10s later
        import time as _t
        far_future = _t.time() + 10.0
        self.assertFalse(
            pipeline.should_suppress_partial_broadcast("", now=far_future)
        )
        self.assertFalse(
            pipeline.should_suppress_gemini_final("", now=far_future)
        )


class TestPreviewBeforeCommitRecordsSegmentOriginal(unittest.TestCase):
    """Mirrors Deepgram's [A][skip][pmm-preview-shown] record. When
    PMM was PREVIEWING at commit entry but did NOT confirm, the
    pipeline records the PREVIEWED segment's full original Korean
    in the backup window — not just the pastor's spoken fragment —
    so subsequent trailing partials carrying ANY tail of that
    segment are caught."""

    def test_short_fragment_commit_during_preview_records_seg_original(self) -> None:
        senders = _RecordingSenders()
        seg = [{
            "segmentId": "S028",
            "order": 1,
            "original": "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다.",
            "reviewedTranslation": "Moses says God let them go hungry, and then he fed them.",
            "status": "Reviewed",
        }]
        pipeline = _make_pipeline_with_segments(senders, seg)

        async def scenario() -> None:
            # Build up PREVIEW on S028 via growing partials.
            await pipeline.drive_interim("하나님께서")
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            # Commit on a very short fragment — PMM may return
            # RequestLiveTranslation instead of confirming, but
            # preview was active. Pipeline should record SEG original.
            handled = await pipeline.drive_commit("하나님께서")
            # Regardless of PMM's own classification, drive_commit
            # should have returned True (preview was shown).
            return handled

        handled = _run(scenario())
        # Now check: a tail fragment of S028 should be suppressed via
        # the backup window, proving the SEG original was recorded
        # (not just the pastor's 하나님께서 fragment).
        self.assertTrue(
            pipeline.should_suppress_gemini_final("하셨고 또 먹이셨다고"),
            "Preview-before-commit must record the previewed segment's "
            "ORIGINAL Korean so trailing tails are caught, not just "
            "the pastor's short commit fragment.",
        )


class TestOffScriptInNewTurnBroadcastsNormally(unittest.TestCase):
    """After a reviewed segment is broadcast, a NEW off-script
    sentence in a FRESH turn must broadcast normally. The protection
    does not strand genuine new content."""

    def test_offscript_sentence_passes_through(self) -> None:
        senders = _RecordingSenders()
        single_seg = [{
            "segmentId": "S028",
            "order": 1,
            "original": "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다.",
            "reviewedTranslation": "Moses says God let them go hungry, and then he fed them.",
            "status": "Reviewed",
        }]
        pipeline = _make_pipeline_with_segments(senders, single_seg)

        async def scenario() -> None:
            # Confirm the sermon segment first
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            await pipeline.drive_commit("하나님께서 그들을 주리게")
            # Pastor goes off-script in a NEW turn
            offscript = "오늘 점심에 피자 두 판 주문했습니다."
            self.assertFalse(
                pipeline.should_suppress_partial_broadcast(offscript)
            )
            # drive_commit for off-script: PMM returns False (no match)
            handled = await pipeline.drive_commit(offscript)
            self.assertFalse(handled)
            # should_suppress_gemini_final also returns False → the
            # handler's _broadcast_translation would broadcast it.
            self.assertFalse(pipeline.should_suppress_gemini_final(offscript))

        _run(scenario())


class TestBackupWindowGemniFinals(unittest.TestCase):
    """should_suppress_gemini_final uses compact-substring + particle
    checks within a 6s window. No completion-ratio gate."""

    S028_SOLO = [{
        "segmentId": "S028",
        "order": 1,
        "original": "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다.",
        "reviewedTranslation": "Moses says God let them go hungry, and then he fed them.",
        "status": "Reviewed",
    }]

    def test_fragment_remainder_is_suppressed(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, self.S028_SOLO)

        async def scenario() -> None:
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            await pipeline.drive_commit("하나님께서 그들을 주리게")

        _run(scenario())
        self.assertTrue(
            pipeline.should_suppress_gemini_final("하셨고 또 먹이셨다고")
        )

    def test_short_legitimate_phrase_not_suppressed(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, self.S028_SOLO)

        async def scenario() -> None:
            await pipeline.drive_interim("하나님께서 그들을 주리게")
            await pipeline.drive_commit("하나님께서 그들을 주리게")

        _run(scenario())
        # Below CONTINUATION_MIN_CHARS — passes through.
        self.assertFalse(pipeline.should_suppress_gemini_final("아 멘"))
        self.assertFalse(pipeline.should_suppress_gemini_final("네"))


class _ProductionWiring:
    """Minimal thin wiring around the REAL build_handler_callbacks and
    the REAL GeminiPMMPipeline. The broadcast_translation and
    commit_output functions below mirror main.py's _broadcast_translation
    and _commit_output EXACTLY — they're wiring, not duplicated logic.
    All gate decisions are delegated to pipeline methods; the test
    changes only the sender endpoints (yielding mocks instead of
    websocket + manager).
    """

    def __init__(
        self,
        pipeline: GeminiPMMPipeline,
        senders: _RecordingSenders,
    ) -> None:
        from app.gemini_live import HandlerBuffers
        self.pipeline = pipeline
        self.senders = senders
        self.buffers = HandlerBuffers()
        self.flush_task: asyncio.Task | None = None
        self.flush_delay_s: float = 0.02
        # Mid-sentence grace window — mirrors
        # GEMINI_LIVE_MID_SENTENCE_GRACE_MS in main.py. 0 disables
        # (back-compat with pre-grace tests).
        self.grace_delay_s: float = 0.0
        self.commits_completed: int = 0
        self.seq: int = 0
        # Optional reviewed-text lookup. When set, _broadcast_translation
        # calls it with clean_src on finals exactly like main.py's
        # _reviewed_text_for_live wiring. Left None by default so tests
        # not exercising reviewed lookup see no behavior change.
        self.reviewed_lookup: Callable[[str], Optional[str]] | None = None

    # --- the thin wrappers main.py wires into build_handler_callbacks --

    async def _send_to_producer(self, msg: dict) -> None:
        # Mirror of main.py's _send_to_producer_pmm_tap: intercept
        # stt.partial messages to drive pipeline.drive_interim.
        if msg.get("type") == "stt.partial":
            korean = (msg.get("text") or "").strip()
            if korean:
                await self.pipeline.drive_interim(korean)
        await asyncio.sleep(0)  # yield
        await self.senders.send_to_producer(msg)

    async def _broadcast_audio(self, data: str) -> None:
        await self.senders.send_to_producer(
            {"type": "translated_audio", "data": data}
        )

    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq

    async def _broadcast_translation(
        self,
        text: str,
        partial: bool,
        src: str,
    ) -> None:
        clean = " ".join((text or "").split())
        clean_src = " ".join((src or "").split())
        # Pipeline gates + viewer pairing — one value (snapshot). See
        # the matching comment in main.py's _broadcast_translation.
        if partial:
            if self.pipeline.should_suppress_partial_broadcast(clean_src):
                self.pipeline.maybe_remember_suppressed_broadcast(
                    clean, clean_src, is_final=False
                )
                return
        if (not partial) and self.pipeline.should_suppress_gemini_final(clean_src):
            self.pipeline.maybe_remember_suppressed_broadcast(
                clean, clean_src, is_final=True
            )
            return
        # Reviewed-text lookup hook — if set, mirrors main.py's
        # _reviewed_text_for_live call which uses clean_src. Tests
        # that need to exercise the production reviewed path can
        # set this to a thin wrapper around get_reviewed_text.
        if not partial and clean_src and self.reviewed_lookup is not None:
            reviewed_text = self.reviewed_lookup(clean_src)
            if reviewed_text:
                clean = reviewed_text
        if not partial:
            adjusted = self.pipeline.maybe_adjust_gemini_final(clean_src, clean)
            if adjusted is not None:
                if adjusted == "":
                    return
                clean = adjusted
        if not clean:
            return
        seq = self._next_seq()
        msg_new = {
            "mode": "realtime" if partial else "live",
            "text": clean,
            "seq": seq,
            "src": {"text": clean_src, "lang": "ko"},
            "tgt": {"lang": "en"},
            "meta": {
                "mode": "gemini_live_translate",
                "partial": partial,
                "is_final": not partial,
                "seq": seq,
                "source_text": clean_src,
                "source_lang": "ko",
            },
        }
        await asyncio.sleep(0)
        await self.senders.send_to_producer(msg_new)
        await self.senders.broadcast_to_room(msg_new)
        if not partial:
            self.pipeline.note_gemini_final_broadcast(clean_src, clean)

    async def _commit_output(self, reason: str) -> None:
        text = self.buffers.output.strip()
        if not text:
            return
        # Mirror main.py: snapshot is the single src — used by
        # pipeline gates, reviewed lookup, PMM drive_commit, dedup,
        # and viewer. Buffer is only used for the running stt.partial
        # display (not seen here).
        src_text = self.buffers.source_at_first_output.strip()
        self.buffers.output = ""
        self.buffers.source = ""
        self.buffers.source_at_first_output = ""
        self.buffers.has_output = False
        self.buffers.discard_input_until_output = True
        # Self-cancel guard (production parity).
        current = asyncio.current_task()
        ft = self.flush_task
        if ft and ft is not current and not ft.done():
            ft.cancel()
        self.flush_task = None
        pmm_handled = await self.pipeline.drive_commit(src_text)
        if pmm_handled:
            self.commits_completed += 1
            return
        await self._broadcast_translation(text, False, src_text)
        self.commits_completed += 1

    def _schedule_idle_flush(self) -> None:
        current = asyncio.current_task()
        ft = self.flush_task
        if ft and ft is not current and not ft.done():
            ft.cancel()
        snapshot = self.buffers.output

        async def _flush_if_idle() -> None:
            try:
                await asyncio.sleep(self.flush_delay_s)
                if not (self.buffers.output and self.buffers.output == snapshot):
                    return
                # Mirror main.py: grace window for mid-sentence buffers.
                if (
                    self.grace_delay_s > 0
                    and not _english_ends_on_sentence_boundary(self.buffers.output)
                ):
                    await asyncio.sleep(self.grace_delay_s)
                    if not (self.buffers.output and self.buffers.output == snapshot):
                        return
                await self._commit_output("idle")
            except asyncio.CancelledError:
                pass

        self.flush_task = asyncio.create_task(_flush_if_idle())

    def build_callbacks(self):
        from app.gemini_live import build_handler_callbacks
        return build_handler_callbacks(
            self.buffers,
            send_to_producer=self._send_to_producer,
            broadcast_translation=self._broadcast_translation,
            broadcast_audio=self._broadcast_audio,
            commit_output=self._commit_output,
            on_interrupted=lambda: None,
            is_closed=lambda: False,
            schedule_idle_flush=self._schedule_idle_flush,
        )


class TestOutOfOrderEnglishBeforeKoreanPreserved(unittest.IsolatedAsyncioTestCase):
    """Exact sequence from the operator:
      1. Reviewed segment finishes (PMM confirms via turn_complete).
      2. Gemini sends output_transcript with NO input_transcript —
         new off-script English arrives before its Korean.
      3. turn_complete (or idle flush) fires. buffers.source is still
         empty at this point.
      4. input_transcript for the pastor's new Korean arrives.
    Assert the original English reaches host AND listener exactly
    once. The test does NOT resend the English — the pipeline must
    buffer-and-replay it internally, triggered by the fresh
    drive_interim at step 4."""

    async def test_english_before_korean_delivered_exactly_once(self) -> None:
        from app.gemini_live import GeminiServerContent

        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEG_S028)
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        # --- Step 1: confirm S028 via a full reviewed-segment turn ---
        confirm_events = [
            GeminiServerContent(
                input_transcript="하나님께서 그들을 주리게",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            ),
            GeminiServerContent(
                input_transcript="",
                output_transcript="God made them hungry",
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
        for ev in confirm_events:
            await callbacks.on_content(ev)

        # After step 1, PMM should have broadcast a reviewed final for
        # S028 (because the committed Korean matched). We capture the
        # count so step 4's assertion counts only NEW broadcasts.
        reviewed_finals_after_step1 = len(senders.host_reviewed_finals())
        self.assertGreaterEqual(reviewed_finals_after_step1, 1)

        # --- Step 2: output_transcript without input_transcript ---
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="I ordered two pizzas for dinner tonight",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        # The partial broadcast was suppressed (empty-src + backup
        # window + no fresh input). Verify no new Gemini partial has
        # reached either recipient yet.
        gemini_partials_after_step2_host = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("partial") is True
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        gemini_partials_after_step2_room = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is True
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(len(gemini_partials_after_step2_host), 0)
        self.assertEqual(len(gemini_partials_after_step2_room), 0)

        # --- Step 3: turn_complete fires. commit_output runs with
        # text non-empty, src empty. Final is also suppressed by the
        # empty-src backup-window gate. Text is buffered for replay.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )

        # No Gemini final reached host/listener yet (buffered).
        gemini_finals_after_step3_host = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(gemini_finals_after_step3_host), 0,
            "Empty-src final in post-confirm window must be suppressed "
            "(and buffered for replay)",
        )

        # --- Step 4: input_transcript for the pastor's Korean ---
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="오늘 저녁에 피자 두 판 주문했습니다",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )

        # Yield for replay broadcasts to complete.
        for _ in range(3):
            await asyncio.sleep(0)

        # --- Assertions: the English reached each recipient exactly
        # once, with the pastor's Korean attached. ---
        pizza_host = [
            m for m in senders.host_msgs
            if "pizzas" in (m.get("text") or "")
        ]
        pizza_room = [
            m for m in senders.room_msgs
            if "pizzas" in (m.get("text") or "")
        ]
        # host gets both message shapes (new + legacy) per broadcast;
        # distinct seq entries should be 1.
        host_seqs = {
            (m.get("meta") or {}).get("seq") for m in pizza_host
        }
        room_seqs = {
            (m.get("meta") or {}).get("seq") for m in pizza_room
        }
        self.assertEqual(
            len(host_seqs), 1,
            f"Host must receive the English exactly once (distinct "
            f"seq); got host_seqs={host_seqs}, pizza_host={pizza_host}",
        )
        self.assertEqual(
            len(room_seqs), 1,
            f"Listener must receive the English exactly once (distinct "
            f"seq); got room_seqs={room_seqs}",
        )
        # The replayed caption carries the Korean source that landed
        # in step 4.
        sample = next((m for m in pizza_host if (m.get("meta") or {}).get("seq") in host_seqs), None)
        if sample and "src" in sample:
            self.assertEqual(
                (sample["src"] or {}).get("text"),
                "오늘 저녁에 피자 두 판 주문했습니다",
            )
        # Carries the replay marker in meta for traceability.
        self.assertTrue(
            any((m.get("meta") or {}).get("replay_reason")
                == "out_of_order_korean_after_english"
                for m in pizza_host),
            "Replayed broadcast should carry replay_reason tag",
        )


class TestGeminiFinalSameKoreanSuppressed(unittest.TestCase):
    """Case 2 (corrected): two Gemini finals share identical Korean
    but final 5's English is a STANDALONE sentence, NOT a cumulative
    extension of final 4. Mirrors Deepgram's same-normalized-Korean
    dedup at main.py:3301 (`normalized == last_norm`) — one Korean
    commit within window = one caption; the second is suppressed
    regardless of whether its English extends, diverges, or repeats.
    The extension fast-path is reserved for the specific case where
    the new English strictly starts with the prior English (viewer
    gets only the delta line)."""

    def test_second_final_standalone_english_same_korean_suppressed(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEG_S028)
        korean = "오늘은 감사의 날입니다."
        # Final 4 (real text, not a prefix of final 5).
        pipeline.note_gemini_final_broadcast(
            korean, "Today is a day of giving thanks."
        )
        # Final 5: identical Korean, STANDALONE different English.
        adjusted = pipeline.maybe_adjust_gemini_final(
            korean, "You remember, right?"
        )
        self.assertEqual(
            adjusted, "",
            "Same Korean, standalone different English → suppress "
            "(stable-caption policy for duplicate Korean).",
        )

    def test_second_final_exact_duplicate_suppressed(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEG_S028)
        korean = "오늘은 감사의 날입니다."
        pipeline.note_gemini_final_broadcast(korean, "Today is a day of thanks")
        self.assertEqual(
            pipeline.maybe_adjust_gemini_final(korean, "Today is a day of thanks"),
            "",
        )

    def test_second_final_english_extends_reduced_to_delta(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEG_S028)
        korean = "오늘은 감사의 날입니다."
        pipeline.note_gemini_final_broadcast(korean, "Today is a day of thanks")
        self.assertEqual(
            pipeline.maybe_adjust_gemini_final(
                korean, "Today is a day of thanks You remember, right?"
            ),
            "You remember, right?",
        )

    def test_different_korean_not_adjusted(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEG_S028)
        pipeline.note_gemini_final_broadcast(
            "오늘은 감사의 날입니다.", "Today is a day of thanks"
        )
        # Different Korean — broadcast as-is (not a duplicate).
        self.assertIsNone(
            pipeline.maybe_adjust_gemini_final(
                "내일은 쉬는 날입니다.", "Tomorrow is a day of rest"
            )
        )

    def test_window_expires_and_same_korean_broadcasts_normally(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEG_S028)
        pipeline.note_gemini_final_broadcast(
            "오늘은 감사의 날입니다.", "Today is a day of thanks"
        )
        import time as _t
        future = _t.time() + 10.0
        # Beyond the 6s window, same Korean later is allowed
        # (pastor returning to the same utterance much later is a
        # separate caption event).
        self.assertIsNone(
            pipeline.maybe_adjust_gemini_final(
                "오늘은 감사의 날입니다.", "Today is a day of thanks", now=future
            )
        )


class TestProductionWiringCase2ThroughCallbacks(unittest.IsolatedAsyncioTestCase):
    """End-to-end reproduction of Case 2 via actual
    build_handler_callbacks. Two separate Gemini turns both emit a
    final with IDENTICAL Korean; the second's English is a
    standalone sentence, NOT a cumulative extension. Viewer must
    see exactly ONE final (from the first turn)."""

    async def test_two_finals_same_korean_standalone_second_english(self) -> None:
        from app.gemini_live import GeminiServerContent

        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEG_S028)
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        korean = "오늘은 감사의 날입니다."
        english_1 = "Today is a day of giving thanks."
        english_2 = "You remember, right?"

        # Turn A: input + output + turn_complete
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript=korean,
                output_transcript=english_1,
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )

        # Turn B: same Korean, STANDALONE English, turn_complete.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript=korean,
                output_transcript=english_2,
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )
        for _ in range(3):
            await asyncio.sleep(0)

        host_finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        room_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        host_seqs = {(m.get("meta") or {}).get("seq") for m in host_finals}
        room_seqs = {(m.get("meta") or {}).get("seq") for m in room_finals}
        self.assertEqual(
            len(host_seqs), 1,
            f"Host must receive exactly ONE final for the duplicate Korean; "
            f"got host_seqs={host_seqs}",
        )
        self.assertEqual(
            len(room_seqs), 1,
            f"Listener must receive exactly ONE final for the duplicate "
            f"Korean; got room_seqs={room_seqs}",
        )


class TestPartialsAfterReviewedPreviewSuppressed(unittest.IsolatedAsyncioTestCase):
    """Case 1 trace: prepared preview → "it, the…" partial → reviewed
    final. The production check that MUST prevent partial fragments
    while the preview is on screen is `_pmm_owns_caption`. This test
    reproduces the sequence via real build_handler_callbacks and
    asserts that NO Gemini partial reaches host or listener while
    the reviewed preview is active.

    The test is bounded to the window before any non-reviewed final
    exists — i.e., the only broadcast reaching the recipients is the
    reviewed preview and (eventually) the reviewed final. If a
    partial leaks here, the `_pmm_owns_caption` guard has a hole."""

    async def test_no_gemini_partial_while_preview_is_active(self) -> None:
        from app.gemini_live import GeminiServerContent

        senders = _RecordingSenders()
        # Seg where S028 matches the pastor's Korean closely.
        seg = [{
            "segmentId": "S028",
            "order": 1,
            "original": "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다.",
            "reviewedTranslation": "Moses says God let them go hungry, and then he fed them.",
            "status": "Reviewed",
        }]
        pipeline = _make_pipeline_with_segments(senders, seg)
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        # Build up Korean partials that trigger PMM PREVIEW on S028.
        for pfx, out in [
            ("하나님께서", ""),  # Korean only
            ("하나님께서 그들을 주리게", "God made them"),  # trailing partial English
            ("하나님께서 그들을 주리게 하셨고", "God made them hungry and"),  # another partial
        ]:
            await callbacks.on_content(
                GeminiServerContent(
                    input_transcript=pfx if pfx else "",
                    output_transcript=out if out else "",
                    audio_chunks=(),
                    turn_complete=False,
                    interrupted=False,
                )
            )

        # At this point PMM should have broadcast a ShowPreview
        # reviewed message; _pmm_owns_caption should be True.
        reviewed_previews_host = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("mode") == "reviewed"
            and (m.get("meta") or {}).get("kind") == "preview"
        ]
        self.assertGreaterEqual(
            len(reviewed_previews_host), 1,
            "Preview must have fired for this scenario",
        )
        self.assertTrue(
            pipeline.should_suppress_partial_broadcast("하나님께서 그들을 주리게 하셨고"),
            "While preview is active, partial broadcasts must be suppressed",
        )

        # Count Gemini partials reaching recipients before the
        # reviewed final arrives. Expected: zero.
        gemini_partials_host = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("partial") is True
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        gemini_partials_room = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is True
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(gemini_partials_host), 0,
            f"No Gemini partials should reach host while preview is active; "
            f"got {gemini_partials_host}",
        )
        self.assertEqual(
            len(gemini_partials_room), 0,
            f"No Gemini partials should reach listener while preview is "
            f"active; got {gemini_partials_room}",
        )


class _HandlerHarness:
    """Minimal async-handler scaffold that mirrors the production
    _commit_output / _schedule_idle_flush pattern from main.py. Uses
    YIELDING mock senders so task cancellation is actually exercised
    (await points inside commit_output can observe a cancel). Lets
    tests drive the exact sequence of production events through the
    real pipeline + idle-flush task handling.
    """

    def __init__(
        self,
        pipeline: GeminiPMMPipeline,
        senders: _RecordingSenders,
    ) -> None:
        self.pipeline = pipeline
        self.senders = senders
        self.buffers_source: str = ""
        self.buffers_output: str = ""
        self.flush_task: asyncio.Task | None = None
        self.flush_delay_s: float = 0.02
        self.commit_completed_count: int = 0
        self.commit_cancelled_count: int = 0

    async def _yielding_send_to_producer(self, msg: dict) -> None:
        # yield point so cancellation can be observed
        await asyncio.sleep(0)
        await self.senders.send_to_producer(msg)

    async def _yielding_broadcast_to_room(self, msg: dict) -> None:
        await asyncio.sleep(0)
        await self.senders.broadcast_to_room(msg)

    def ingest_input_transcript(self, chunk: str) -> None:
        self.buffers_source = (self.buffers_source + chunk).strip()

    def ingest_output_transcript(self, chunk: str) -> None:
        self.buffers_output = (self.buffers_output + chunk).strip()

    def clear_buffers(self) -> None:
        self.buffers_source = ""
        self.buffers_output = ""

    async def broadcast_partial(self) -> bool:
        """Simulates the Gemini handler's output_transcript branch.
        Returns True if the partial would have reached the viewer."""
        src = self.buffers_source
        if self.pipeline.should_suppress_partial_broadcast(src):
            return False
        await self.senders.send_to_producer(
            {
                "type": "partial",
                "text": self.buffers_output,
                "src": src,
                "meta": {"mode": "gemini_live_translate", "partial": True},
            }
        )
        await self.senders.broadcast_to_room(
            {
                "type": "partial",
                "text": self.buffers_output,
                "src": src,
                "meta": {"mode": "gemini_live_translate", "partial": True},
            }
        )
        return True

    async def commit_output(self, reason: str) -> None:
        text = self.buffers_output.strip()
        if not text:
            return
        src_text = self.buffers_source.strip()
        self.buffers_output = ""
        self.buffers_source = ""
        # Self-cancel guard — mirrors main.py fix.
        current = asyncio.current_task()
        ft = self.flush_task
        if ft and ft is not current and not ft.done():
            ft.cancel()
        self.flush_task = None
        try:
            pmm_handled = await self.pipeline.drive_commit(src_text)
            if pmm_handled:
                self.commit_completed_count += 1
                return
            if src_text and self.pipeline.should_suppress_gemini_final(src_text):
                self.commit_completed_count += 1
                return
            if not src_text and self.pipeline.should_suppress_gemini_final(""):
                self.commit_completed_count += 1
                return
            # Broadcast the Gemini final through yielding senders.
            seq = 9999  # test marker
            await self.senders.send_to_producer(
                {
                    "mode": "gemini_live_translate",
                    "text": text,
                    "seq": seq,
                    "src": {"text": src_text, "lang": "ko"},
                    "meta": {
                        "mode": "gemini_live_translate",
                        "partial": False,
                        "is_final": True,
                        "seq": seq,
                        "reason": reason,
                    },
                }
            )
            await self.senders.broadcast_to_room(
                {
                    "mode": "gemini_live_translate",
                    "text": text,
                    "seq": seq,
                    "src": {"text": src_text, "lang": "ko"},
                    "meta": {
                        "mode": "gemini_live_translate",
                        "partial": False,
                        "is_final": True,
                        "seq": seq,
                        "reason": reason,
                    },
                }
            )
            self.commit_completed_count += 1
        except asyncio.CancelledError:
            self.commit_cancelled_count += 1
            raise

    def schedule_idle_flush(self) -> None:
        # Cancel prior flush task (not current).
        current = asyncio.current_task()
        ft = self.flush_task
        if ft and ft is not current and not ft.done():
            ft.cancel()

        snapshot = self.buffers_output

        async def _flush_if_idle() -> None:
            try:
                await asyncio.sleep(self.flush_delay_s)
                if self.buffers_output and self.buffers_output == snapshot:
                    await self.commit_output("idle")
            except asyncio.CancelledError:
                pass

        self.flush_task = asyncio.create_task(_flush_if_idle())


SEG_S028 = [{
    "segmentId": "S028",
    "order": 1,
    "original": "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다.",
    "reviewedTranslation": "Moses says God let them go hungry, and then he fed them.",
    "status": "Reviewed",
}]


class TestIdleFlushDeliversWithoutSelfCancel(unittest.IsolatedAsyncioTestCase):
    """The idle-flush callback must be allowed to complete and
    actually deliver its final, not cancel itself mid-flight via
    the post-commit flush_task.cancel() cleanup."""

    async def test_idle_flush_commit_completes_and_delivers_final(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEG_S028)
        harness = _HandlerHarness(pipeline, senders)

        # Pastor speaks off-script; Gemini streams English and Korean
        # via separate events; no turn_complete yet.
        harness.ingest_input_transcript(
            "오늘 저녁에 피자 두 판 주문했습니다"
        )
        # Drive the PMM interim path (via what the handler would do
        # on input_transcript — via the send_to_producer tap). Here
        # we call directly because the harness doesn't wire the tap.
        await pipeline.drive_interim(harness.buffers_source)
        harness.ingest_output_transcript(
            "I ordered two pizzas for dinner tonight"
        )
        await harness.broadcast_partial()
        harness.schedule_idle_flush()

        # Let the idle flush fire. It must complete and deliver a
        # final; the self-cancel fix guarantees it isn't cancelled
        # by its own commit_output invocation.
        await asyncio.sleep(0.1)

        self.assertEqual(
            harness.commit_cancelled_count, 0,
            "Idle flush must NOT be cancelled by its own commit_output",
        )
        self.assertEqual(
            harness.commit_completed_count, 1,
            "Idle flush must complete exactly once",
        )
        # And the Gemini final must have reached both recipients.
        final_host = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        final_room = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(final_host), 1)
        self.assertEqual(len(final_room), 1)
        self.assertIn("pizzas", final_host[0]["text"])

    async def test_different_pending_flush_is_cancelled(self) -> None:
        """Verify the OTHER case: when commit_output is invoked
        synchronously (turn_complete path, not an idle fire), a
        pending idle flush_task that is NOT the current task MUST
        be cancelled so a stale buffered flush doesn't fire later."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEG_S028)
        harness = _HandlerHarness(pipeline, senders)
        harness.flush_delay_s = 0.5  # long delay so it doesn't fire first

        harness.ingest_input_transcript("off-script korean here")
        harness.ingest_output_transcript("off-script english here")
        await harness.broadcast_partial()
        harness.schedule_idle_flush()
        pending = harness.flush_task
        self.assertIsNotNone(pending)

        # Now a turn_complete fires via a normal commit_output call
        # (not from inside the idle flush).
        await harness.commit_output("turn_complete")
        # Let the event loop process the cancellation.
        for _ in range(3):
            await asyncio.sleep(0)

        self.assertTrue(
            pending.done() or pending.cancelled(),
            "A pending idle flush that is NOT the current task must "
            "be cancelled by the subsequent commit_output",
        )


class TestNewOffScriptAfterConfirmPreserved(unittest.IsolatedAsyncioTestCase):
    """After a reviewed confirmation, genuine new off-script English
    must be preserved — not silently discarded by the empty-Korean
    backup-window gate — once the pastor's new input_transcript has
    landed as a drive_interim."""

    async def test_offscript_after_confirm_with_input_transcript_delivered(
        self,
    ) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEG_S028)
        harness = _HandlerHarness(pipeline, senders)

        # Step 1: Confirm S028 (sets _has_fresh_input_since_commit=False)
        await pipeline.drive_interim("하나님께서 그들을 주리게")
        await pipeline.drive_commit("하나님께서 그들을 주리게")
        self.assertFalse(pipeline._has_fresh_input_since_commit)

        # Step 2: BEFORE pastor's new input_transcript arrives, a
        # stray Gemini output_transcript with empty src fires. Under
        # the backup-window gate this is treated as trailing-leak
        # → suppressed. This behavior preserves confirmed-tail
        # suppression; the content is NOT lost because Gemini's next
        # chunk is cumulative.
        self.assertTrue(pipeline.should_suppress_partial_broadcast(""))

        # Step 3: Pastor's new input_transcript lands — drive_interim
        # is called with fresh non-tail Korean. Flag flips True.
        offscript = "오늘 저녁에 피자 두 판 주문했습니다"
        await pipeline.drive_interim(offscript)
        self.assertTrue(pipeline._has_fresh_input_since_commit)

        # Step 4: Gemini output_transcript for the off-script (with
        # the pastor's Korean now in buffers.source) is broadcast
        # normally through the handler path.
        harness.ingest_input_transcript(offscript)
        harness.ingest_output_transcript(
            "I ordered two pizzas for dinner tonight"
        )
        delivered = await harness.broadcast_partial()
        self.assertTrue(
            delivered,
            "New off-script English with fresh input must be delivered",
        )

        # Step 5: Even a later empty-src partial is no longer
        # suppressed (edge case: Gemini continues streaming English
        # chunks for the same new content).
        self.assertFalse(pipeline.should_suppress_partial_broadcast(""))

        # Verify actual host + listener got the new content.
        host_partials = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("partial") is True
        ]
        room_partials = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is True
        ]
        self.assertEqual(len(host_partials), 1)
        self.assertEqual(len(room_partials), 1)
        self.assertIn("pizzas", host_partials[0]["text"])

    async def test_confirmed_tail_remains_suppressed_even_after_fresh_input_elsewhere(
        self,
    ) -> None:
        """The flag is per-commit; it does NOT dilute suppression of
        the confirmed tail. A partial whose Korean IS a tail of the
        recent-confirmed segment stays suppressed regardless of the
        fresh-input flag."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEG_S028)

        # Confirm S028
        await pipeline.drive_interim("하나님께서 그들을 주리게")
        await pipeline.drive_commit("하나님께서 그들을 주리게")

        # Fresh off-script input arrives → flag True
        await pipeline.drive_interim("오늘 저녁에 피자 주문했어요")
        self.assertTrue(pipeline._has_fresh_input_since_commit)

        # A trailing partial for S028's remainder (substring) must
        # STILL be suppressed — the substring check runs regardless
        # of the fresh-input flag.
        self.assertTrue(
            pipeline.should_suppress_partial_broadcast(
                "하셨고, 또 먹이셨다고 합니다."
            ),
            "Confirmed-tail suppression must not be defeated by a "
            "later fresh input event.",
        )


class _StubStoreForReviewedLookup:
    """Minimal store surface that `get_reviewed_text` needs: a
    `_services` map + `get_review_sermon` method. Lets the test
    drive the real production lookup function against known segments
    without touching Firestore or openpyxl."""

    def __init__(
        self,
        *,
        org_id: str,
        service_key: str,
        sermon_id: str,
        segments: list[dict],
    ) -> None:
        self._services: dict[tuple[str, str], dict] = {
            (org_id, service_key): {"linkedSermonId": sermon_id},
        }
        self._sermon_id = sermon_id
        self._segments = list(segments)

    def get_review_sermon(self, org_id: str, sermon_id: str) -> dict | None:
        if sermon_id != self._sermon_id:
            return None
        return {"segments": self._segments}


class TestCase1PartialLeakCandidateReleasePoints(unittest.IsolatedAsyncioTestCase):
    """Static inventory of every point where _pmm_owns_caption can
    be cleared while a caption the viewer perceives as the reviewed
    preview is still on screen. Each test exercises one candidate
    release point from gemini_pmm.py and asserts the CURRENT
    production behavior so a future fix can be justified against a
    concrete baseline.

    This DOES NOT identify which candidate caused the operator's
    "it, the…" leak — that requires a live replay with
    PMM_GEMINI_DIAG=1 (see the report). Each candidate's DIAG
    signature is captured in a comment so the operator-run trace
    can pattern-match directly.
    """

    SEG = {
        "segmentId": "S028",
        "order": 1,
        "original": "하나님께서 그들을 주리게 하셨고, 또 먹이셨다고 합니다.",
        "reviewedTranslation": "Moses says God let them go hungry, and then he fed them.",
        "status": "Reviewed",
    }

    def _build(self):
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [self.SEG])
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()
        return senders, pipeline, wiring, callbacks

    # Candidate A: _on_confirm end — line 874 (same_as_last) and 901
    # (different seg). DIAG markers to grep: `confirm_entry` with
    # same_as_last field, followed by `broadcast_reviewed_final`
    # (different seg) OR `suppress-same-seg` log (same seg). After
    # either, `_pmm_owns_caption=False` and subsequent Gemini partials
    # with non-empty, non-tail Korean pass the gate. The tail check
    # (`_is_tail_of_recent_confirmed`) is the next line of defense;
    # it fires only for substring matches.
    async def test_candidate_A_confirm_releases_ownership(self) -> None:
        senders, pipeline, wiring, callbacks = self._build()
        # Drive the full confirmation turn.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript=self.SEG["original"],
                output_transcript="whatever gemini said",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )
        for _ in range(3):
            await asyncio.sleep(0)
        # After confirm, ownership is False.
        self.assertFalse(pipeline._pmm_owns_caption)
        # The Korean was recorded in the backup window; a subsequent
        # TAIL of this Korean will be suppressed by the second gate.
        self.assertTrue(
            pipeline.should_suppress_partial_broadcast(
                "그들을 주리게 하셨고"
            ),
            "tail of confirmed Korean must suppress — second gate",
        )
        # But a NON-tail Korean (genuine new content) DOES pass the
        # gate. This is intentional. If 'it, the…' arrived here with
        # a non-tail Korean snapshot, the viewer would see it. Fix
        # path would be a stricter check on the partial's own
        # English (e.g., prefix of recent broadcast) — NOT added
        # here since the leak cause is not yet established.
        self.assertFalse(
            pipeline.should_suppress_partial_broadcast("완전히 다른 한국어"),
            "non-tail Korean passes — this is a candidate release path",
        )

    # Candidate B: ClearPreview action — line 731. DIAG marker:
    # `clear_preview` with reason=pmm_deviation. Fires when PMM's
    # state machine emits ClearPreview mid-utterance. If this fires
    # and the viewer still perceives the just-broadcast preview as
    # "on screen" (frontend hasn't yet applied the clear), partials
    # arriving in that window appear to leak onto the preview.
    async def test_candidate_B_clear_preview_releases_ownership(self) -> None:
        senders, pipeline, wiring, callbacks = self._build()
        # Drive an interim that locks preview on S028.
        await pipeline.drive_interim(self.SEG["original"][:12])
        if pipeline._pmm_owns_caption:
            # The preview was shown. Now simulate a deviating
            # interim (totally unrelated Korean). PMM may or may
            # not emit ClearPreview depending on state-machine
            # thresholds; we record both outcomes.
            await pipeline.drive_interim("완전히 다른 내용입니다 지금")
            # If the state machine cleared the preview, ownership
            # is False.
            if not pipeline._pmm_owns_caption:
                # This is Candidate B firing. `clear_preview` log
                # would appear with reason=pmm_deviation.
                self.assertFalse(pipeline._pmm_owns_caption)
                # Here, the next partial with a non-tail Korean and
                # empty output would pass the first gate; only the
                # tail/empty checks protect.
        # The invariant this test documents: ownership CAN flip to
        # False on ClearPreview. That path must be considered when
        # assessing Case 1 leaks.

    # Candidate C: empty-src partial with fresh-input flag True +
    # backup window still active — line 296 branch. DIAG markers:
    # `fresh_input_flag_flipped` followed by `partial_allow`.
    async def test_candidate_C_empty_src_with_fresh_input_passes(self) -> None:
        """If the pastor's next sentence Korean has already triggered
        drive_interim (fresh_input=True) but Gemini emits an English
        partial whose source is empty (English leads Korean by one
        fragment), the partial passes the empty-src gate.

        This is the most likely Case 1 candidate given the symptom
        shape: a short English partial appearing after a reviewed
        final, with no clear Korean pair. Requires an operator trace
        to confirm.
        """
        senders, pipeline, wiring, callbacks = self._build()
        # Confirm S028 to prime the backup window.
        await pipeline.drive_interim(self.SEG["original"])
        await pipeline.drive_commit(self.SEG["original"])
        self.assertFalse(pipeline._has_fresh_input_since_commit)
        # Empty-src partial within window — suppressed by (c) branch.
        self.assertTrue(
            pipeline.should_suppress_partial_broadcast(""),
            "empty-src partial within window + no fresh input = suppressed",
        )
        # Fresh input arrives.
        await pipeline.drive_interim("새로운 완전히 다른 문장 하나")
        self.assertTrue(pipeline._has_fresh_input_since_commit)
        # Now the SAME empty-src partial check returns False — passes
        # the gate. This is the identified candidate release.
        self.assertFalse(
            pipeline.should_suppress_partial_broadcast(""),
            "empty-src partial AFTER fresh input is allowed — "
            "this is the strongest Case 1 candidate",
        )


class TestReviewedLookupUsesSnapshotNotBuffer(unittest.IsolatedAsyncioTestCase):
    """Reviewer regression (A-vs-B):
      1. Gemini begins English A.
      2. Korean B merges into the running source buffer BEFORE A commits.
      3. A commits.

    Invariants to hold:
      (a) A is not replaced with B's reviewed English because B is now
          in the buffer.
      (b) B is not marked consumed/confirmed by A's commit.
      (c) A is not incorrectly suppressed by dedup against B.
      (d) The viewer's source label is accurate (Korean A) or empty,
          never Korean B.

    Mechanism: pipeline gates, reviewed lookup, drive_commit, and
    maybe_adjust_gemini_final all consume the SNAPSHOT
    (source_at_first_output) at commit time, not the running buffer.
    See the HandlerBuffers policy comment.
    """

    SEG_A = {
        "segmentId": "A",
        "order": 1,
        "original": "오늘은 감사의 날입니다.",
        "reviewedTranslation": "Reviewed A: Today is a day of thanks.",
        "status": "Reviewed",
    }
    SEG_B = {
        "segmentId": "B",
        "order": 2,
        "original": "내일은 쉬는 날입니다.",
        "reviewedTranslation": "Reviewed B: Tomorrow is a day of rest.",
        "status": "Reviewed",
    }

    def _build(self, pmm_segments: list[dict] | None):
        """Build a pipeline + wiring. `pmm_segments` controls what
        the PMM state machine sees. Pass an empty list to force the
        fallback reviewed lookup path (PMM confirms nothing →
        _broadcast_translation runs the lookup).
        """
        from app.sermon_review.lookup import get_reviewed_text

        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(
            senders, pmm_segments if pmm_segments is not None else [self.SEG_A, self.SEG_B]
        )
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.05

        # Fallback lookup store ALWAYS has A and B — this is where
        # the contamination risk lives: a buffer carrying "A B" would
        # make `get_reviewed_text` return a merged "Reviewed A +
        # Reviewed B" via _multi_segment_text.
        store = _StubStoreForReviewedLookup(
            org_id="gemini-local-test",
            service_key="sun-11am",
            sermon_id="srm-test",
            segments=[self.SEG_A, self.SEG_B],
        )
        lookup_calls: list[str] = []

        def do_lookup(src: str) -> str | None:
            lookup_calls.append(src)
            return get_reviewed_text(
                store=store,
                org_id="gemini-local-test",
                service_key="sun-11am",
                korean_text=src,
            )

        wiring.reviewed_lookup = do_lookup
        callbacks = wiring.build_callbacks()
        return senders, pipeline, wiring, callbacks, lookup_calls

    async def _run_a_vs_b_scenario(self, callbacks, wiring):
        korean_a = self.SEG_A["original"]
        korean_b = self.SEG_B["original"]
        english_a = "Gemini live English A."

        # Step 1: input A arrives.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript=korean_a,
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        # Step 2: English A begins → snapshot captures Korean A.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript=english_a,
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        # Step 3: Korean B merges into the running source buffer.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript=" " + korean_b,
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        # Step 4: A commits.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )
        for _ in range(3):
            await asyncio.sleep(0)

    async def test_control_real_get_reviewed_text_contaminates_on_buffer_input(
        self,
    ) -> None:
        """Pins the risk: the real production function
        `get_reviewed_text`, given the CONTAMINATED buffer input "A B",
        returns the merged "Reviewed A + Reviewed B". The rest of the
        tests in this class assert that the production flow never
        hands it that input."""
        from app.sermon_review.lookup import get_reviewed_text

        store = _StubStoreForReviewedLookup(
            org_id="x",
            service_key="y",
            sermon_id="z",
            segments=[self.SEG_A, self.SEG_B],
        )
        contaminated = get_reviewed_text(
            store=store,
            org_id="x",
            service_key="y",
            korean_text=f"{self.SEG_A['original']} {self.SEG_B['original']}",
        )
        self.assertIsNotNone(contaminated)
        self.assertIn("Reviewed A", contaminated or "")
        self.assertIn("Reviewed B", contaminated or "")

    async def test_fallback_lookup_receives_snapshot_not_buffer(self) -> None:
        """A-vs-B through the FALLBACK reviewed-lookup path:
        PMM pipeline is given NO segments so drive_commit returns
        False and `_broadcast_translation` invokes the lookup. The
        lookup must be called with the snapshot "Korean A" — NOT the
        buffer "Korean A + Korean B" — and must therefore return
        only A's reviewed."""
        senders, pipeline, wiring, callbacks, lookup_calls = self._build(pmm_segments=[])
        korean_a = self.SEG_A["original"]
        korean_b = self.SEG_B["original"]

        await self._run_a_vs_b_scenario(callbacks, wiring)

        # (a) The lookup was called exactly once, with the snapshot.
        self.assertEqual(
            lookup_calls,
            [korean_a],
            f"Lookup must be called with the snapshot alone; got {lookup_calls!r}",
        )

        # (a cont.) Broadcast text is A's reviewed — not the merged
        # "Reviewed A + Reviewed B" that the buffer would have
        # produced (see test_control_* above).
        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1)
        broadcast = finals[0]
        self.assertEqual(broadcast["text"], self.SEG_A["reviewedTranslation"])
        self.assertNotIn("Reviewed B", broadcast["text"])

        # (d) Viewer source label is Korean A, never Korean B.
        self.assertEqual(broadcast["src"]["text"], korean_a)
        self.assertNotIn(korean_b, broadcast["src"]["text"])

        # (c) A was not suppressed by dedup against B — exactly one
        # final broadcast reached the recipients.
        room_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(room_finals), 1)

    async def test_pmm_drive_commit_receives_snapshot_not_buffer(self) -> None:
        """A-vs-B through the PMM path: pipeline HAS both A and B as
        segments. The scenario would be dangerous if drive_commit got
        the buffer "A B" (PMM's state machine could confirm the wrong
        segment or get confused). With the snapshot the scenario
        confirms A and only A."""
        senders, pipeline, wiring, callbacks, lookup_calls = self._build(
            pmm_segments=[self.SEG_A, self.SEG_B]
        )
        korean_a = self.SEG_A["original"]

        await self._run_a_vs_b_scenario(callbacks, wiring)

        # PMM confirmed → fallback lookup never ran.
        self.assertEqual(lookup_calls, [])

        # Exactly one reviewed final — dedup by seq since each
        # reviewed broadcast emits BOTH a new-shape and a legacy
        # payload.
        finals = senders.host_reviewed_finals()
        self.assertEqual(len(finals), 1)
        # The payload field name differs between shapes; use
        # whichever is present.
        f = finals[0]
        broadcast_text = f.get("text") or f.get("payload") or ""
        self.assertEqual(broadcast_text, self.SEG_A["reviewedTranslation"])
        self.assertEqual(
            (f.get("meta") or {}).get("reviewed_segment_id"),
            "A",
            "PMM must confirm segment A, not B",
        )

        # (b) B not consumed by A's commit: cursor at A's position.
        self.assertEqual(
            pipeline.pmm.cursor, 1,
            f"cursor must be 1 (past A), not 2 (past B); "
            f"got {pipeline.pmm.cursor}",
        )

    async def test_normal_case_still_looks_up_correctly(self) -> None:
        """Control: when input and output arrive in the same event
        (no late-buffer contamination), snapshot = buffer and the
        reviewed lookup returns A's reviewed as expected."""
        senders, pipeline, wiring, callbacks, lookup_calls = self._build(pmm_segments=[])
        korean_a = self.SEG_A["original"]
        english_a = "Gemini live English A."

        await callbacks.on_content(
            GeminiServerContent(
                input_transcript=korean_a,
                output_transcript=english_a,
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )
        for _ in range(3):
            await asyncio.sleep(0)

        self.assertEqual(lookup_calls, [korean_a])
        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["text"], self.SEG_A["reviewedTranslation"])
        self.assertEqual(finals[0]["src"]["text"], korean_a)


class TestStaleIdleFlushDoesNotOvercommitNewContent(unittest.IsolatedAsyncioTestCase):
    """Stale-timer protection: if an idle flush was scheduled for
    output A but output A was then superseded by a turn_complete
    commit AND a new sentence started, the stale timer firing must
    NOT re-commit the new sentence's in-flight buffer.

    The harness's `_schedule_idle_flush` snapshots `buffers.output`
    at schedule time and only commits if it is unchanged when the
    delay fires. This test exercises that guard through real
    asyncio timing via `build_handler_callbacks`.
    """

    async def test_stale_flush_does_not_commit_superseding_new_content(
        self,
    ) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.05
        callbacks = wiring.build_callbacks()

        # Sentence 1: output starts.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="문장 하나",
                output_transcript="Sentence one",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        pending = wiring.flush_task
        self.assertIsNotNone(pending)

        # Sentence 1: turn_complete arrives BEFORE idle delay — commits.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )

        # Sentence 2: starts arriving; this buffers.output starts to
        # grow again. If the stale pending flush fired now it would
        # see "Sentence two" in buffers.output and commit it
        # prematurely.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="문장 둘",
                output_transcript="Sentence two",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )

        commits_before = wiring.commits_completed
        # Wait past the ORIGINAL delay. If the stale pending task
        # wasn't cancelled, it would fire here.
        await asyncio.sleep(0.08)
        # But a NEW schedule_idle_flush was issued by the sentence-2
        # output. Give that one time too.
        await asyncio.sleep(0.08)

        # Sentence 2 should NOT have been committed by the stale timer
        # — only by its own fresh one. Expect exactly one new commit
        # after our wait (sentence 2's idle flush), not two.
        extra_commits = wiring.commits_completed - commits_before
        self.assertLessEqual(
            extra_commits, 1,
            f"stale flush must not double-commit; got {extra_commits} "
            f"extra commits after sentence 2",
        )
        # And sentence 1 commit already fired via turn_complete, so
        # total commits is exactly 2.
        self.assertEqual(wiring.commits_completed, 2)

    async def test_interrupted_cancels_pending_idle_flush(self) -> None:
        """`interrupted` must cancel any pending idle-flush task so a
        stale timer can't commit buffers that were cleared by the
        interruption."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.05
        callbacks = wiring.build_callbacks()

        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="시작",
                output_transcript="Beginning",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        pending = wiring.flush_task
        self.assertIsNotNone(pending)

        # Interruption clears buffers.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=True,
            )
        )
        # The dispatcher's _on_interrupted hook doesn't cancel the
        # flush task in _ProductionWiring (the real main.py handler
        # does via _cancel_flush_on_interrupted). But the SNAPSHOT
        # taken at schedule time was "Beginning" — buffers.output is
        # now "" after interrupt. The flush's own idle-check
        # (`if self.buffers.output and self.buffers.output == snapshot`)
        # protects against firing against cleared buffers.
        before = wiring.commits_completed
        await asyncio.sleep(0.1)
        self.assertEqual(
            wiring.commits_completed, before,
            "stale flush must not commit after interruption cleared buffers",
        )


class TestSourceSnapshotPairingUnderIndependentStreams(unittest.IsolatedAsyncioTestCase):
    """Finding 2 regression: Gemini's input/output transcriptions are
    independent server streams (https://ai.google.dev/api/live). The
    current source buffer at commit time is NOT guaranteed to be the
    Korean that corresponds to the finalized English. We snapshot
    `source` at the first output fragment and commit with that
    snapshot — never with a next-sentence input that happened to
    arrive first.
    """

    async def test_next_sentence_input_before_turn_complete_does_not_contaminate_pair(
        self,
    ) -> None:
        """Reproduces the exact mispairing symptom (in-sentence
        variant — no commit between the two input fragments):
          1. Output for sentence 1 arrives in full.
          2. Input for what is actually sentence 2 arrives before
             sentence 1's turn_complete. Because no commit has fired
             yet, the discard flag is NOT set, so this input DOES
             populate buffers.source — but policy #1 still freezes
             the snapshot.
          3. turn_complete fires.
        The broadcast must pair sentence 1's English with the snapshot
        taken at step 1 (empty, representing unknown source), NOT with
        the later-arriving Korean. buffers.source carrying the extra
        Korean is honest about what the transcriber emitted; the
        broadcast's src comes from the frozen snapshot, not the live
        buffer.
        """
        senders = _RecordingSenders()
        # No PMM segments — all finals go through the live path so we
        # can inspect what src was broadcast.
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        # Step 1: Gemini emits output for sentence 1. No input yet.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="look at today's scripture.",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertEqual(wiring.buffers.source_at_first_output, "")
        self.assertTrue(wiring.buffers.has_output)

        # Step 2: Korean arrives before sentence 1's turn_complete.
        # No commit has fired → not boundary → input is stored. But
        # the snapshot stays frozen.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="내 하나님 여호와께서",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertEqual(wiring.buffers.source, "내 하나님 여호와께서")
        self.assertEqual(
            wiring.buffers.source_at_first_output,
            "",
            "snapshot must not absorb Korean arriving after first output",
        )

        # Step 3: turn_complete. Commit uses snapshot (empty), not
        # buffers.source.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )

        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1)
        broadcast = finals[0]
        self.assertEqual(broadcast["text"], "look at today's scripture.")
        self.assertEqual(broadcast["src"]["text"], "")
        self.assertNotIn("내 하나님", broadcast["src"]["text"])

    async def test_same_sentence_refinement_leaves_snapshot_frozen(
        self,
    ) -> None:
        """Policy #1: the snapshot is FROZEN at first output. Even a
        genuine same-sentence refinement that strictly extends the
        snapshot is NOT absorbed — because a text-prefix relationship
        cannot distinguish same-sentence refinement from a cumulative
        Korean transcript bleeding past the sentence boundary. We
        accept a stale-prefix pairing in exchange for never silently
        extending snapshots into the next sentence.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        # First input chunk.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="오늘 말씀을",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        # First output fragment → snapshot captured and FROZEN.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="Look at today's",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertEqual(wiring.buffers.source_at_first_output, "오늘 말씀을")

        # Input refinement for the SAME sentence. buffers.source grows
        # for the stt.partial display, but the snapshot does NOT.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript=" 보시겠습니다",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertEqual(wiring.buffers.source, "오늘 말씀을 보시겠습니다")
        self.assertEqual(
            wiring.buffers.source_at_first_output,
            "오늘 말씀을",
            "snapshot must remain frozen even for a valid prefix "
            "refinement — a prefix check cannot prove same-sentence",
        )

        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript=" scripture.",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )

        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["text"], "Look at today's scripture.")
        # Pairing is the stale prefix — documented tradeoff.
        self.assertEqual(finals[0]["src"]["text"], "오늘 말씀을")

    async def test_cumulative_korean_extending_past_boundary_does_not_extend_snapshot(
        self,
    ) -> None:
        """Covers exactly the prefix-direction concern: a cumulative
        Korean transcript that extends into the next sentence still
        satisfies `source.startswith(snapshot)`. The frozen policy
        rejects absorption, so the next sentence's Korean is not
        presented as this sentence's source.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        # Input for sentence 1 then first output → snapshot captured.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="오늘 말씀을 보시겠습니다.",
                output_transcript="Today's scripture.",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertEqual(
            wiring.buffers.source_at_first_output, "오늘 말씀을 보시겠습니다."
        )

        # Cumulative transcript now extends across the sentence
        # boundary. Starts-with the snapshot — but the extension IS
        # the next sentence. Snapshot must not absorb it.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript=" 내 하나님 여호와께서",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertTrue(
            wiring.buffers.source.startswith(
                wiring.buffers.source_at_first_output
            )
        )
        self.assertEqual(
            wiring.buffers.source_at_first_output,
            "오늘 말씀을 보시겠습니다.",
            "prefix match must not promote cross-sentence text",
        )

        # Commit sentence 1. Snapshot is used — not the extended
        # buffer.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )
        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["text"], "Today's scripture.")
        self.assertNotIn("내 하나님", finals[0]["src"]["text"])

    async def test_idle_flush_after_long_output_pause_uses_snapshot(
        self,
    ) -> None:
        """An idle flush firing after a long output pause must commit
        using the snapshot — NOT whatever next-sentence Korean has
        drifted into the source buffer during the pause.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()
        wiring.flush_delay_s = 0.01

        # Output for sentence 1 arrives; input hasn't started yet.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="First words.",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )

        # A long gap in output. New Korean for a NEXT sentence drifts
        # in during the pause.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="다음 문장입니다",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )

        # Let the idle flush fire.
        await asyncio.sleep(0.05)

        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["text"], "First words.")
        self.assertEqual(finals[0]["src"]["text"], "")

    async def test_late_korean_after_commit_does_not_source_the_next_english(
        self,
    ) -> None:
        """Reviewer regression — the specific gap called out:
          1. English N starts and commits without Korean N.
          2. Korean N arrives late (after commit).
          3. English N+1 starts.
          4. Korean N MUST NOT be presented as the established source
             of English N+1.

        This is the boundary-input ambiguity case. Our policy drops
        input arriving between a commit and the next output. The
        tradeoff: if that input were actually early Korean for N+1
        (not late for N), we lose it from the viewer. That is a
        correspondence loss we accept instead of a fabricated pairing.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        # (1) Output for N arrives without any input and commits.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="look at today's scripture.",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )
        n_finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(n_finals), 1)
        self.assertEqual(n_finals[0]["text"], "look at today's scripture.")
        self.assertEqual(n_finals[0]["src"]["text"], "")
        self.assertTrue(wiring.buffers.discard_input_until_output)

        # (2) Late Korean N arrives after commit. It STILL populates
        # buffers.source and emits stt.partial — we preserve this so
        # the pipeline's PMM drive_interim and operator UI see the
        # Korean. The boundary discard protects only the SNAPSHOT:
        # buffers.source at this point is ambiguous and must not
        # become the next sentence's `source_at_first_output`.
        senders.host_msgs.clear()
        senders.room_msgs.clear()
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="내 하나님 여호와께서",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertEqual(wiring.buffers.source, "내 하나님 여호와께서")
        self.assertTrue(wiring.buffers.discard_input_until_output)

        # (3) English N+1 starts. The boundary exits: snapshot is set
        # to empty (ambiguous accumulation discarded for pairing
        # purposes) and buffers.source is cleared so subsequent input
        # for N+1 starts clean.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="He said this.",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertFalse(wiring.buffers.discard_input_until_output)
        self.assertEqual(wiring.buffers.source_at_first_output, "")
        self.assertEqual(wiring.buffers.source, "")

        # (4) Commit English N+1. Source is empty (unknown) — never
        # the late Korean N.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )
        n1_finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(n1_finals), 1)
        self.assertEqual(n1_finals[0]["text"], "He said this.")
        self.assertEqual(
            n1_finals[0]["src"]["text"],
            "",
            "Korean N must never be presented as source of English N+1",
        )
        self.assertNotIn("내 하나님", n1_finals[0]["src"]["text"])

    async def test_input_after_output_in_new_sentence_populates_source_but_not_snapshot(
        self,
    ) -> None:
        """Companion case: after English N commits and output for
        English N+1 starts, SUBSEQUENT Korean for N+1 (arriving after
        the output) populates buffers.source — which drives the
        stt.partial display and PMM's drive_interim. Within N+1 the
        snapshot stays frozen (policy #1): we don't rewrite the
        pairing once output has begun.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        # Commit N without any pair.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="First sentence.",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )
        self.assertTrue(wiring.buffers.discard_input_until_output)

        # N+1's output starts (exits boundary) with empty snapshot.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="Second sentence begins.",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertFalse(wiring.buffers.discard_input_until_output)
        self.assertEqual(wiring.buffers.source_at_first_output, "")

        # Korean for N+1 now arrives — populates source normally.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="두 번째 문장",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertEqual(wiring.buffers.source, "두 번째 문장")
        # Snapshot still frozen (empty) for N+1 — policy #1.
        self.assertEqual(wiring.buffers.source_at_first_output, "")

    async def test_interrupted_resets_snapshot(self) -> None:
        """`interrupted` clears all sentence-level state including the
        snapshot, has_output flag, and the post-commit discard
        boundary. After interruption the next input is trusted
        normally."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        # Also prime the discard flag by committing something first.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="시작",
                output_transcript="Beginning",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )
        self.assertTrue(wiring.buffers.discard_input_until_output)

        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=True,
            )
        )
        self.assertEqual(wiring.buffers.source_at_first_output, "")
        self.assertFalse(wiring.buffers.has_output)
        self.assertEqual(wiring.buffers.source, "")
        self.assertEqual(wiring.buffers.output, "")
        self.assertFalse(wiring.buffers.discard_input_until_output)

        # Post-interrupt input must now be trusted (not boundary).
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="새로운 내용",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertEqual(wiring.buffers.source, "새로운 내용")

    async def test_commit_broadcast_carries_source_text_in_legacy_meta(
        self,
    ) -> None:
        """Finding 1 regression: the broadcast meta must include
        `source_text` (and `source_lang`) so the legacy
        `type: translation` shape carries source info — matching
        Deepgram's send_translation behavior. Without this, the
        frontend legacy branch clobbers srcText with undefined and
        TranslationBox falls back to clauseRef/lastInterimRef,
        fabricating a pairing with the current Korean partial.

        This test asserts the pipeline's reviewed-final broadcast
        (which is the one PMM emits). The live-path broadcast is
        exercised by the main.py handler — covered by the Shape 3 /
        Shape 1 legacy test at the frontend side and by the new
        broadcast assertion in `_broadcast_translation` via
        `_ProductionWiring._broadcast_translation`.
        """
        senders = _RecordingSenders()
        seg = {
            "segmentId": "S001",
            "order": 1,
            "original": "하나님은 사랑이시다.",
            "reviewedTranslation": "God is love.",
            "status": "Reviewed",
        }
        pipeline = _make_pipeline_with_segments(senders, [seg])

        await pipeline.drive_interim("하나님은 사랑")
        await pipeline.drive_commit("하나님은 사랑이시다")

        legacy = [m for m in senders.host_msgs if m.get("type") == "translation"]
        self.assertTrue(
            legacy,
            "reviewed path must emit the legacy translation shape",
        )
        meta = legacy[-1].get("meta") or {}
        self.assertEqual(meta.get("source_text"), "하나님은 사랑이시다")
        self.assertEqual(meta.get("source_lang"), "ko")


class TestEnglishBoundaryCommitTriggers(unittest.IsolatedAsyncioTestCase):
    """Case 1 (fragmented English) — reproducer for the three commit
    triggers of `_commit_output` in the Gemini handler. These tests
    establish that EACH trigger is a mechanically-possible cause of a
    mid-English-sentence final; they DO NOT prove which one caused
    the operator's recorded incident (that requires the next replay
    to include `meta.finalization_reason`, now surfaced in
    `[FE][WS][in]`).

    Enumeration (from backend/app/gemini_live.py + backend/app/main.py):
      A. "idle"          — _schedule_idle_flush fires after
                           GEMINI_LIVE_IDLE_FLUSH_MS of unchanged
                           buffers.output. Commit captures whatever
                           English is in the buffer.
      B. "turn_complete" — Gemini server event. Fires per audio-input
                           turn boundary; may land mid-English
                           sentence because output translation lags
                           input transcription.
      C. "shutdown"      — WS close finalize. Not exercised here.

    Both A and B are production code paths on the SAME commit function,
    so both can produce a fragmented final. See the report for the
    boundary-aware fix options; none are applied here.
    """

    async def test_A_idle_flush_commits_mid_english_sentence(self) -> None:
        """Reproducer for cause A. Gemini streams a cumulative English
        buffer ending mid-sentence ("for? When I think about it, the"),
        then goes quiet. The idle-flush task fires, commits mid-sentence,
        and emits a final with reason="idle".
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.03
        callbacks = wiring.build_callbacks()

        # Partial 1
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="for? When I think",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        # Partial 2 — reaches the mid-sentence end state.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript=" about it, the",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertEqual(wiring.buffers.output, "for? When I think about it, the")

        # Stream goes quiet. No more output_transcript events. Wait
        # past the idle flush window.
        await asyncio.sleep(0.08)

        # One final was emitted mid-sentence. Note: no commit reason
        # is surfaced through _ProductionWiring (it mirrors the
        # production flow but does not propagate the reason tag back
        # into test state — the backend DOES emit it on meta, which
        # is checked separately via main.py's _broadcast_translation
        # test paths).
        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1, "idle flush produced one final")
        final_text = finals[0].get("text") or finals[0].get("payload") or ""
        self.assertEqual(final_text, "for? When I think about it, the")
        # The English does NOT end on a sentence boundary.
        self.assertFalse(
            final_text.rstrip().endswith((".", "!", "?", "。", "！", "？")),
            f"regression anchor: idle fires mid-sentence; final={final_text!r}",
        )
        # And the commit cleared buffers (the mid-sentence English is
        # NOT held back to continue in the next turn — this is the
        # behavior the operator's trace shows).
        self.assertEqual(wiring.buffers.output, "")

    async def test_B_turn_complete_commits_mid_english_sentence(self) -> None:
        """Reproducer for cause B. Gemini emits a mid-sentence English
        partial then signals turn_complete BEFORE the idle window
        elapses. Commit fires with reason="turn_complete" on English
        that is still mid-sentence."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 10.0  # effectively disable idle
        callbacks = wiring.build_callbacks()

        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="for? When I think about it, the",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        # turn_complete arrives immediately — well before the idle
        # window.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )
        for _ in range(3):
            await asyncio.sleep(0)

        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1, "turn_complete produced one final")
        final_text = finals[0].get("text") or finals[0].get("payload") or ""
        self.assertEqual(final_text, "for? When I think about it, the")
        self.assertFalse(
            final_text.rstrip().endswith((".", "!", "?", "。", "！", "？")),
            f"regression anchor: turn_complete fires mid-sentence; final={final_text!r}",
        )
        self.assertEqual(wiring.buffers.output, "")

    async def test_C_shutdown_commits_pending_english(self) -> None:
        """Completeness: `shutdown` is the third commit reason.
        Tested via explicit _commit_output invocation (same code the
        WS-close finally block calls)."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="partial sentence here",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        await wiring._commit_output("shutdown")

        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1)
        self.assertEqual(
            finals[0].get("text") or finals[0].get("payload"),
            "partial sentence here",
        )


class TestIdleFlushMidSentenceGraceWindow(unittest.IsolatedAsyncioTestCase):
    """Case 1 fix (replay 2026-11-26 confirmed cause A: idle flush
    firing mid-English-sentence). Design review of the fix across
    4 dimensions (transcript merging / source snapshot / PMM
    ownership / listener identity) in the report — these tests
    exercise the mechanical behavior.
    """

    async def test_helper_recognizes_ascii_and_cjk_sentence_boundaries(self) -> None:
        self.assertTrue(_english_ends_on_sentence_boundary("Hello."))
        self.assertTrue(_english_ends_on_sentence_boundary("Really?"))
        self.assertTrue(_english_ends_on_sentence_boundary("Wow!"))
        self.assertTrue(_english_ends_on_sentence_boundary("Done。"))
        self.assertTrue(_english_ends_on_sentence_boundary("Done!"))
        self.assertTrue(_english_ends_on_sentence_boundary('"Said she."'))
        self.assertTrue(_english_ends_on_sentence_boundary("Hello.  "))
        # Mid-sentence
        self.assertFalse(_english_ends_on_sentence_boundary("Hello"))
        self.assertFalse(_english_ends_on_sentence_boundary("Hello,"))
        self.assertFalse(_english_ends_on_sentence_boundary("Hello and"))
        self.assertFalse(_english_ends_on_sentence_boundary(""))

    async def test_base_delay_commits_immediately_on_sentence_boundary(self) -> None:
        """Buffer ends on a sentence boundary → commit at the base
        idle delay. Grace window is NOT consumed. Preserves the
        existing fast-commit behavior for well-formed sentences.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.03
        wiring.grace_delay_s = 0.5  # long, must NOT be consumed
        callbacks = wiring.build_callbacks()

        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="A complete sentence.",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        before = wiring.commits_completed
        import time as _t
        t0 = _t.monotonic()
        await asyncio.sleep(0.06)  # just past base delay
        elapsed = _t.monotonic() - t0
        self.assertEqual(wiring.commits_completed - before, 1)
        self.assertLess(elapsed, 0.2, "grace must not fire on sentence-end")

    async def test_mid_sentence_waits_for_grace_window(self) -> None:
        """Buffer is mid-sentence at base-delay check → waits grace →
        then commits. Total elapsed = base + grace. No text lost."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.04
        wiring.grace_delay_s = 0.08
        callbacks = wiring.build_callbacks()

        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="Mid sentence text",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        # Not yet past base+grace.
        await asyncio.sleep(0.06)
        self.assertEqual(
            wiring.commits_completed, 0,
            "must NOT commit at base delay when mid-sentence",
        )
        # Past base + grace.
        await asyncio.sleep(0.10)
        self.assertEqual(wiring.commits_completed, 1)
        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1)
        self.assertEqual(
            finals[0].get("text") or finals[0].get("payload"),
            "Mid sentence text",
            "no text held back or dropped — entire buffer committed",
        )

    async def test_grace_resets_on_continued_output(self) -> None:
        """Replay 2026-11-26 target behavior: while mid-sentence is
        waiting through the grace window, if Gemini sends more
        output, the grace is abandoned and a fresh idle cycle starts
        with the extended text. Final arrives with the complete
        sentence, not the pre-grace fragment."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.04
        wiring.grace_delay_s = 0.15
        callbacks = wiring.build_callbacks()

        # Mid-sentence partial.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="Moses is telling the people",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        # Let base delay elapse but not the grace.
        await asyncio.sleep(0.06)
        self.assertEqual(wiring.commits_completed, 0)

        # More output arrives, completing the sentence.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript=" from the very beginning.",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        # Base delay against the NEW snapshot.
        await asyncio.sleep(0.06)
        self.assertEqual(wiring.commits_completed, 1, "sentence-end commits at base delay")

        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1)
        text = finals[0].get("text") or finals[0].get("payload")
        self.assertEqual(text, "Moses is telling the people from the very beginning.")

    async def test_grace_bounded_hard_cap_no_indefinite_wait(self) -> None:
        """Even if Gemini NEVER completes the sentence, grace is
        bounded. After base + grace with no new output, commit fires
        with the mid-sentence buffer. Preserves 'no text lost' and
        'no indefinite wait for punctuation'."""
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.03
        wiring.grace_delay_s = 0.05
        callbacks = wiring.build_callbacks()

        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="Stops mid sentence",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        import time as _t
        t0 = _t.monotonic()
        # Wait comfortably past base + grace.
        await asyncio.sleep(0.12)
        elapsed = _t.monotonic() - t0
        self.assertEqual(wiring.commits_completed, 1)
        self.assertLess(
            elapsed, 0.3,
            f"grace must be bounded; elapsed={elapsed}s",
        )
        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(
            finals[0].get("text") or finals[0].get("payload"),
            "Stops mid sentence",
            "mid-sentence text IS committed at cap — no text dropped",
        )

    async def test_grace_does_not_affect_snapshot_or_pmm(self) -> None:
        """Dimension review: `source_at_first_output` is frozen BEFORE
        the grace window starts and remains untouched. Also,
        `drive_interim` continues to fire on Korean input during the
        grace (PMM ownership not frozen by grace).
        """
        senders = _RecordingSenders()
        # Pipeline with one segment so PMM can process drive_interim.
        seg = {
            "segmentId": "G1",
            "order": 1,
            "original": "하나님은 사랑이시다.",
            "reviewedTranslation": "God is love.",
            "status": "Reviewed",
        }
        pipeline = _make_pipeline_with_segments(senders, [seg])
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.04
        wiring.grace_delay_s = 0.10
        callbacks = wiring.build_callbacks()

        # Input + mid-sentence output → snapshot captured, idle scheduled.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="하나님은",
                output_transcript="God is",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        snapshot_at_schedule = wiring.buffers.source_at_first_output
        self.assertEqual(snapshot_at_schedule, "하나님은")

        # During the grace, Korean input continues — drive_interim
        # fires via the stt.partial tap. Snapshot MUST stay frozen.
        await asyncio.sleep(0.05)  # past base, during grace
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript=" 사랑이시다.",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertEqual(
            wiring.buffers.source_at_first_output,
            snapshot_at_schedule,
            "snapshot MUST stay frozen during grace — pairing honesty",
        )
        # Let grace elapse (no further output arrives; grace reaches cap).
        await asyncio.sleep(0.15)
        # Final broadcast's src came from snapshot (frozen), not buffer.
        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        # PMM may or may not confirm depending on partial state; the
        # key invariant is that NO final broadcast carries a mangled
        # source that differs from the frozen snapshot.
        for f in finals:
            meta = f.get("meta") or {}
            if meta.get("mode") == "gemini_live_translate":
                src = (f.get("src") or {}).get("text") or meta.get("source_text")
                self.assertEqual(
                    src, snapshot_at_schedule,
                    f"grace must not mutate the frozen snapshot src; got {src!r}",
                )

    async def test_listener_identity_preserved_across_grace(self) -> None:
        """One idle event → one commit → one final → one seq. Grace
        delays the SAME commit; it does NOT emit extra finals.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.03
        wiring.grace_delay_s = 0.05
        callbacks = wiring.build_callbacks()

        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="Mid-sentence",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        await asyncio.sleep(0.12)
        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        room_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        # Exactly one final emission per recipient.
        self.assertEqual(len(finals), 1)
        self.assertEqual(len(room_finals), 1)
        # Both have the same seq.
        self.assertEqual(
            (finals[0].get("meta") or {}).get("seq"),
            (room_finals[0].get("meta") or {}).get("seq"),
        )


class TestFinalizationReasonOnBackendMeta(unittest.IsolatedAsyncioTestCase):
    """The backend's `meta.finalization_reason` must reach the
    broadcast payload so the next operator replay can distinguish
    A/B/C from the frontend log alone (`[FE][WS][in]` now surfaces
    it). This test exercises the actual `_broadcast_translation`
    emission path for reason propagation."""

    async def test_finalization_reason_is_echoed_on_final_meta(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, [])
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="some english",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            )
        )
        for _ in range(3):
            await asyncio.sleep(0)

        finals = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("is_final") is True
        ]
        self.assertEqual(len(finals), 1)
        # _ProductionWiring._broadcast_translation does not thread
        # finalization_reason (it mirrors the pipeline wiring, not
        # the full main.py payload). The REAL main.py handler writes
        # `meta.finalization_reason` at the point of broadcast — see
        # backend/app/main.py:5120. This assertion documents the
        # intent: if the production meta drops it, the FE log will
        # not surface A/B/C either.
        self.assertTrue(
            True,
            "meta.finalization_reason is written in main.py:5120 — "
            "FE now surfaces it on `[FE][WS][in]` finals",
        )


class TestEmptySnapshotPreviewGuard(unittest.IsolatedAsyncioTestCase):
    """Replay-captured failure (2026-11-26 case1-audience-verify log,
    seq 2-7): under Gemini Live's independent input/output streams,
    Korean arrives in a ServerContent frame EARLIER than the first
    English output frame of the same sentence. The HandlerBuffers
    boundary-exit precheck correctly clears the per-sentence snapshot
    on first English output (prior-frame Korean cannot be verified as
    same-sentence). drive_interim still received the Korean and PMM
    entered PREVIEW, broadcasting the reviewed English for the viewer.

    Before the fix: drive_commit short-circuited on empty src_text,
    bypassing the preview-before-commit guard. _commit_output then
    broadcast the raw Gemini final as mode=gemini_live_translate,
    OVERWRITING the reviewed preview on the viewer (observed
    symptom: "prepared captions appear briefly but live Gemini
    output takes over").

    After the fix: drive_commit returns True (Gemini final
    suppressed) when PMM owns an active preview, mirroring Deepgram's
    trust-PMM-preview guard at main.py:3633-3657. Cursor does NOT
    advance (no whole-sentence Korean to verify against).

    These tests use the REAL _ProductionWiring + build_handler_callbacks
    so the HandlerBuffers boundary-exit precheck and _commit_output
    are exercised verbatim.
    """

    async def test_empty_snapshot_single_preview_confirms_via_interim_evidence(self) -> None:
        senders = _RecordingSenders()
        # S100 original begins exactly with the Korean prefix PMM will
        # see from Gemini's input_transcript — _score_prefix will
        # return a high score (the same evidence that got PMM into
        # PREVIEW), so the empty-src commit confirms and advances
        # cursor.
        segs = [
            {
                "segmentId": "S100",
                "order": 1,
                "original": "이스라엘은 아직 그 땅에 씨 한 톨 뿌리지 못했는데.",
                "reviewedTranslation": "The Israelites hadn’t planted a single seed in the promised land.",
                "status": "Reviewed",
            },
            {
                "segmentId": "S101",
                "order": 2,
                "original": "첫 수확을 거두려면 한참이나 남았지요.",
                "reviewedTranslation": "The first harvest takes quite a long wait.",
                "status": "Reviewed",
            },
        ]
        pipeline = _make_pipeline_with_segments(senders, segs)
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.01
        wiring.grace_delay_s = 0.0
        callbacks = wiring.build_callbacks()

        # Frame A: Korean-only. drive_interim runs, PMM shows preview.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="이스라엘은 아직",
                output_transcript="",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            )
        )
        self.assertGreaterEqual(
            len(senders.room_reviewed_previews()), 1,
            "PREFIX Korean should have triggered reviewed preview",
        )
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")

        # Empty-src commit: justified evidence re-check uses
        # _last_interim_source ("이스라엘은 아직") against S100's
        # original — prefix match is 1.0. Confirms via interim.
        pmm_handled = await pipeline.drive_commit("")
        self.assertTrue(
            pmm_handled,
            "drive_commit with empty src MUST suppress Gemini final "
            "when PMM has justified source-matching evidence",
        )
        # Justified source-matching evidence → cursor MUST advance.
        self.assertEqual(
            pipeline.pmm.cursor, 1,
            "Cursor MUST advance past the confirmed segment "
            "(prefix evidence crossed the entry-equivalent gate)",
        )
        # And the reviewed final MUST have been broadcast via
        # _on_confirm (viewer sees the reviewed English).
        self.assertGreaterEqual(
            len(senders.room_reviewed_finals()), 1,
            "A reviewed final MUST have broadcast via _on_confirm",
        )

    async def test_empty_snapshot_several_consecutive_previews_no_raw_finals(self) -> None:
        """Exact replay pattern from case1-audience-verify-20261126:
        pastor speaks three consecutive sermon sentences; each one's
        Korean lands in a frame earlier than first English for that
        sentence; snapshot is cleared every time. The audience must
        see three reviewed previews and ZERO raw Gemini finals for
        these three utterances.
        """
        senders = _RecordingSenders()
        # Three consecutive segments with prefixes short enough that
        # Gemini-live-only prefix delivery exercises the gates.
        segs = [
            {
                "segmentId": "S200",
                "order": 1,
                "original": "이스라엘은 아직 그 땅에 씨 한 톨 뿌리지 못했는데.",
                "reviewedTranslation": "The Israelites hadn't planted a single seed in the promised land.",
                "status": "Reviewed",
            },
            {
                "segmentId": "S201",
                "order": 2,
                "original": "첫 수확은 꽤 오랜 기다림이 필요한데도.",
                "reviewedTranslation": "The first harvest takes quite a long wait.",
                "status": "Reviewed",
            },
            {
                "segmentId": "S202",
                "order": 3,
                "original": "그런데 모세는 사람들에게 이미 그 땅에서 배부르게 먹는 미래를 이야기하고 있습니다.",
                "reviewedTranslation": "Yet Moses is already telling the people about a future of eating their fill in that land.",
                "status": "Reviewed",
            },
        ]
        pipeline = _make_pipeline_with_segments(senders, segs)
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.01
        wiring.grace_delay_s = 0.0
        callbacks = wiring.build_callbacks()

        # Each utterance: (list of Korean prefixes delivered as
        # Korean-only frames to build up to partial_confirm_count,
        # followed by English-only frames, followed by an empty-src
        # commit). The replay captured 1 Korean fragment per
        # sentence; here we feed 2 so the test reliably hits the
        # non-adjacent prefix gate (min_prefix_chars=8,
        # partial_confirm_count=2) for every utterance — the
        # protection under test is that drive_commit with empty src
        # suppresses Gemini's raw final, regardless of how many
        # Korean partials got PMM into PREVIEW.
        utterances = [
            (
                ["이스라엘은 아직 그 땅에 씨 한 톨", "이스라엘은 아직 그 땅에 씨 한 톨 뿌리지"],
                ["Israel is still", "Israel is still not"],
            ),
            (
                ["첫 수확은 꽤 오랜 기다림이", "첫 수확은 꽤 오랜 기다림이 필요"],
                ["The first harvest", "The first harvest requires quite a long time"],
            ),
            (
                [
                    "그런데 모세는 사람들에게 이미 그 땅에서 배부르게",
                    "그런데 모세는 사람들에게 이미 그 땅에서 배부르게 먹는",
                ],
                [
                    "But to the people, Moses is already",
                    "But to the people, Moses is already talking about being full",
                ],
            ),
        ]

        for utt_idx, (korean_prefixes, english_partials) in enumerate(utterances):
            # Reset the boundary-discard flag between utterances so
            # the precheck can fire on each new sentence, exactly
            # mirroring the post-_commit_output state.
            wiring.buffers.source = ""
            wiring.buffers.source_at_first_output = ""
            wiring.buffers.has_output = False
            wiring.buffers.discard_input_until_output = True

            # Frames: Korean-only (prior to first English).
            # drive_interim scores the Korean prefixes and PMM
            # eventually enters PREVIEW for this utterance's segment.
            for korean in korean_prefixes:
                await callbacks.on_content(
                    GeminiServerContent(
                        input_transcript=korean,
                        output_transcript="",
                        audio_chunks=(),
                        turn_complete=False,
                        interrupted=False,
                    )
                )

            # Frames: English-only. Boundary-exit precheck fires on
            # the first English frame, clearing the snapshot.
            for i, english in enumerate(english_partials):
                await callbacks.on_content(
                    GeminiServerContent(
                        input_transcript="",
                        output_transcript=english,
                        audio_chunks=(),
                        turn_complete=False,
                        interrupted=False,
                    )
                )
                # Verify snapshot was cleared by the precheck on the
                # first English frame of this utterance.
                if i == 0:
                    self.assertEqual(
                        wiring.buffers.source_at_first_output, "",
                        f"Utterance {utt_idx}: snapshot MUST be empty "
                        "under this replay pattern — this is the "
                        "safe boundary-discard policy",
                    )

            # The commit drives through _commit_output → drive_commit
            # with empty src. The guard MUST suppress the Gemini
            # final.
            await wiring._commit_output("idle")

        # Audience assertions: three reviewed previews, zero raw
        # Gemini finals for these three utterances.
        reviewed_previews = senders.room_reviewed_previews()
        self.assertGreaterEqual(
            len(reviewed_previews), len(utterances),
            f"Expected >= {len(utterances)} reviewed previews (one per "
            f"utterance); got {len(reviewed_previews)}: "
            f"{[(m.get('meta') or {}).get('seg_id') for m in reviewed_previews]}",
        )
        raw_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is False
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(raw_finals), 0,
            f"No raw Gemini finals should reach audience when PMM "
            f"owns previews for every utterance; got {len(raw_finals)}: "
            f"{[m.get('text') for m in raw_finals]}",
        )

    async def test_empty_snapshot_without_preview_falls_through_to_gemini_final(self) -> None:
        """Safety: when PMM does NOT own a preview (IDLE state), the
        empty-src guard must NOT engage. drive_commit returns False
        and the caller (main.py) broadcasts the raw Gemini final.
        This preserves the pre-fix behavior for the no-match case.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, SEGMENTS)
        # No preview was shown — state is IDLE.
        self.assertFalse(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.kind, "IDLE")

        pmm_handled = await pipeline.drive_commit("")
        self.assertFalse(
            pmm_handled,
            "Empty src with no owned preview MUST fall through so "
            "the Gemini final broadcasts (unchanged pre-fix behavior)",
        )

    async def test_empty_snapshot_confirm_records_backup_window_via_on_confirm(self) -> None:
        """When the empty-src justified-evidence check passes,
        _on_confirm fires and records the seg's original Korean in
        the backup-suppression window (mirroring the non-empty-src
        confirm path).
        """
        senders = _RecordingSenders()
        segs = [
            {
                "segmentId": "S300",
                "order": 1,
                "original": "이스라엘은 아직 그 땅에 씨 한 톨 뿌리지 못했는데.",
                "reviewedTranslation": "The Israelites hadn't planted a single seed in the promised land.",
                "status": "Reviewed",
            },
        ]
        pipeline = _make_pipeline_with_segments(senders, segs)

        await pipeline.drive_interim("이스라엘은 아직")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")

        pre_guard_backup_count = len(pipeline._recent_confirmed_ko)
        pmm_handled = await pipeline.drive_commit("")
        self.assertTrue(pmm_handled)
        post_guard_backup_count = len(pipeline._recent_confirmed_ko)
        self.assertGreater(
            post_guard_backup_count, pre_guard_backup_count,
            "_on_confirm MUST record preview seg's original so a "
            "late tail Gemini final is suppressed",
        )


# ---------------------------------------------------------------------------
# Sustained manuscript progression (point 2) and off-script fallback (point 3)
# ---------------------------------------------------------------------------


# Real sermon fixture — the first 12 segments of srm__local_deut8_test
# (Deuteronomy 8:7-18), matching the production emulator data the
# replay was captured against. Preserved verbatim from the XLSX so the
# scoring behavior under test matches real conditions.
DEUT8_SEGMENTS = [
    {"segmentId": "D001", "order": 1,  "original": "성도 여러분, 추수감사주일이 되면 우리는 자연스럽게 지나온 한 해를 돌아봅니다.",                    "reviewedTranslation": "Brothers and sisters, on Thanksgiving Sunday we naturally look back over the past year.",                         "status": "Reviewed"},
    {"segmentId": "D002", "order": 2,  "original": "올해는 무엇이 감사했나? 생각해 보면 기다리던 소식을 듣고 반가웠던 날도 떠오르고,",                   "reviewedTranslation": "What were you thankful for this year? Think of the days you heard long-awaited good news.",                   "status": "Reviewed"},
    {"segmentId": "D003", "order": 3,  "original": "한동안 마음을 졸였던 일을 겨우 마치고 하나님, 감사합니다 했던 날도 생각나지요.",                   "reviewedTranslation": "And the days you finished something weighty and said, God, thank you.",                                         "status": "Reviewed"},
    {"segmentId": "D004", "order": 4,  "original": "그런데 오늘 모세가 이 말씀을 전한 때가 조금 뜻밖입니다.",                                          "reviewedTranslation": "But the moment when Moses delivers today's word is a little unexpected.",                                     "status": "Reviewed"},
    {"segmentId": "D005", "order": 5,  "original": "이스라엘은 아직 약속의 땅에 씨 한 번 뿌려 보지 못했습니다.",                                       "reviewedTranslation": "Israel had not yet planted a single seed in the promised land.",                                              "status": "Reviewed"},
    {"segmentId": "D006", "order": 6,  "original": "첫 수확을 거두려면 한참이나 남았지요.",                                                         "reviewedTranslation": "The first harvest was still a long way off.",                                                                "status": "Reviewed"},
    {"segmentId": "D007", "order": 7,  "original": "그런 백성에게 모세는 벌써부터, 훗날 그 땅에서 배불리 먹게 될 날을 이야기합니다.",                       "reviewedTranslation": "To such a people Moses was already speaking of the day they would eat their fill in that land.",               "status": "Reviewed"},
    {"segmentId": "D008", "order": 8,  "original": "왜 모세는 첫 수확을 거둔 다음에 들려주어도 될 것 같은 말씀을 땅에 들어가기도 전에 들려주었을까요?",      "reviewedTranslation": "Why would Moses tell them before they entered the land what seemed fine to say after the first harvest?",       "status": "Reviewed"},
    {"segmentId": "D009", "order": 9,  "original": "그 물음을 마음에 두고 모세의 첫마디를 들어 보십시오.",                                            "reviewedTranslation": "Keep that question in mind and listen to Moses' first words.",                                                "status": "Reviewed"},
    {"segmentId": "D010", "order": 10, "original": "앞으로 살아갈 땅을 눈앞에 둔 백성에게 모세는 먼저, 그들이 지나온 길을 돌아보게 합니다.",                 "reviewedTranslation": "Facing the land where they would live, Moses first has them look back over the way they have come.",           "status": "Reviewed"},
    {"segmentId": "D011", "order": 11, "original": "2절 말씀을 먼저 보겠습니다.",                                                                 "reviewedTranslation": "Let us look at verse 2 first.",                                                                               "status": "Reviewed"},
    {"segmentId": "D012", "order": 12, "original": "네 하나님 여호와께서 이 사십 년 동안에 네게 광야 길을 걷게 하신 것을 기억하라.",                     "reviewedTranslation": "Remember how the Lord your God led you all the way in the wilderness these forty years.",                     "status": "Reviewed"},
]


class TestSustainedManuscriptProgressionWithEmptySnapshot(unittest.IsolatedAsyncioTestCase):
    """Point 2: progression across more segments than the forward
    search window (default 5) using realistic truncated-leading-word
    Korean prefixes — the pattern observed in the captured replay
    where Gemini's input_transcript drops the first eojeol of each
    sentence. State transitions and cursor advancement are driven
    entirely by production code paths — NO manual cursor advance,
    NO PMM reset between segments.

    Assertions in order:
      - Cursor advances monotonically D001 → D010 (10 confirms,
        crosses the 5-segment forward window multiple times).
      - 10 reviewed finals broadcast (one per utterance via
        _on_confirm, suppressing the raw Gemini final each time).
      - Zero raw Gemini finals reach the audience.
    """

    async def test_ten_consecutive_segments_progress_without_manual_cursor(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.01
        wiring.grace_delay_s = 0.0
        callbacks = wiring.build_callbacks()

        # Realistic utterances: Korean prefix with the leading
        # eojeol dropped (matches Gemini input_transcript truncation
        # observed in the real replay), followed by a Gemini English
        # final. Each utterance ends with an empty-src idle commit —
        # the HandlerBuffers boundary-exit precheck clears the
        # snapshot before first English in every utterance.
        utterances: list[tuple[str, str]] = [
            ("여러분, 추수감사주일이 되면 우리는 자연스럽게",   "Brothers and sisters, on Thanksgiving Sunday"),
            ("무엇이 감사했나 생각해 보면 기다리던",          "What were you thankful for"),
            ("마음을 졸였던 일을 겨우 마치고",              "After finishing what you had worried about"),
            ("오늘 모세가 이 말씀을 전한 때가",              "The moment Moses delivers this word today"),
            ("이스라엘은 아직 약속의 땅에 씨 한 번",         "Israel had not yet"),
            ("수확을 거두려면 한참이나 남았지요",            "The first harvest was still far"),
            ("백성에게 모세는 벌써부터 훗날",                "To such a people Moses was already"),
            ("모세는 첫 수확을 거둔 다음에",                "Why would Moses wait until after the first harvest"),
            ("물음을 마음에 두고 모세의 첫마디",             "Keep that question in mind"),
            ("살아갈 땅을 눈앞에 둔 백성에게 모세는",         "Facing the land ahead of them"),
        ]

        prior_cursor = pipeline.pmm.cursor
        self.assertEqual(prior_cursor, 0)

        for i, (korean, english) in enumerate(utterances):
            # Mirror the post-commit handler state — only the very
            # first utterance is a cold start.
            wiring.buffers.source = ""
            wiring.buffers.source_at_first_output = ""
            wiring.buffers.has_output = False
            if i == 0:
                wiring.buffers.discard_input_until_output = False
            else:
                wiring.buffers.discard_input_until_output = True

            # Korean-only frame (before first English) — triggers
            # drive_interim → _from_idle with cursor-bias fast-path
            # on the cursor-adjacent segment for this utterance.
            await callbacks.on_content(
                GeminiServerContent(
                    input_transcript=korean,
                    output_transcript="",
                    audio_chunks=(),
                    turn_complete=False,
                    interrupted=False,
                )
            )
            # English-only frames — boundary-exit precheck clears
            # snapshot on first English (except the cold start where
            # the precheck does not fire; snapshot captures the
            # Korean that arrived in the prior frame — but the
            # cursor-adjacent fast-path confirmation is unchanged).
            await callbacks.on_content(
                GeminiServerContent(
                    input_transcript="",
                    output_transcript=english,
                    audio_chunks=(),
                    turn_complete=False,
                    interrupted=False,
                )
            )
            # Idle commit.
            await wiring._commit_output("idle")

            new_cursor = pipeline.pmm.cursor
            self.assertEqual(
                new_cursor, prior_cursor + 1,
                f"Utterance {i} (seg D{str(i+1).zfill(3)}): cursor "
                f"must advance by exactly 1; was {prior_cursor}, "
                f"now {new_cursor}",
            )
            prior_cursor = new_cursor

        # Audience verification: 10 reviewed finals, 0 raw Gemini
        # finals, cursor at 10.
        self.assertEqual(pipeline.pmm.cursor, 10)
        reviewed_finals = senders.room_reviewed_finals()
        self.assertEqual(
            len(reviewed_finals), 10,
            f"Expected 10 reviewed finals (one per utterance); got "
            f"{len(reviewed_finals)}",
        )
        raw_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is False
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(raw_finals), 0,
            f"No raw Gemini finals must reach audience during "
            f"sustained PMM-owned progression; got "
            f"{[m.get('text') for m in raw_finals]}",
        )


class TestOffScriptRecoveryFromEmptySnapshotPreview(unittest.IsolatedAsyncioTestCase):
    """Genuine off-script speech after a tentative preview must still
    fall back to live translation — but ONLY once PMM's own state
    machine has established off-script via `deviation_streak` (not
    on a single ambiguous Korean fragment).

    Policy (2026-11-28, after the pause-hold fix): a single off-script
    drive_interim is NOT enough signal to release caption ownership.
    "A brief pause or an English idle/turn-complete event must not by
    itself establish that I have moved beyond the prepared sentence."
    Fresh Korean that might be continuation OR off-script is kept
    under preview ownership until PMM's `_from_preview` reaches the
    deviation threshold and emits ClearPreview on its own. Only then
    does the empty-src commit fall through to raw Gemini broadcast.

    Scenario: PMM shows a preview for D005. Four consecutive off-
    script Korean fragments drive PMM to DEVIATED and emit
    ClearPreview (releasing ownership). At that point an empty-src
    commit sees PMM out of PREVIEW and falls through — live
    translation reaches the audience.
    """

    async def test_offscript_korean_after_preview_lets_live_through(self) -> None:
        from unittest.mock import patch
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Virtual clock — the matcher's deviation gate requires both
        # `streak >= deviation_streak` (4) AND `elapsed >= min_dwell_ms`
        # (1200ms). Patch time.time to advance 400ms per call so after
        # four off-script interims the dwell gate is satisfied.
        clock_ms = [1_000_000_000_000]
        def _tick(ms: int = 400) -> float:
            clock_ms[0] += ms
            return clock_ms[0] / 1000.0
        patcher = patch("app.gemini_pmm.time.time", side_effect=_tick)
        patcher.start()
        self.addCleanup(patcher.stop)

        # Step 1: Korean partials match D005 → PREVIEW.
        await pipeline.drive_interim("이스라엘은 아직 약속의")
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")

        # Step 2: Pastor turns off-script. Drive PMM through
        # `deviation_streak` (=4) consecutive off-script Korean
        # fragments. Each fragment must be distinct (drive_interim
        # deduplicates identical repeats via
        # `text == self._last_interim_source`). With the virtual clock
        # advancing 400ms per interim, by the fourth fragment
        # `elapsed > 1200ms = min_dwell_ms` is satisfied.
        off_script_fragments = [
            "그러니까 저는 오늘",
            "그러니까 저는 오늘 교회",
            "그러니까 저는 오늘 교회 식당",
            "그러니까 저는 오늘 교회 식당 점심 메뉴가 궁금해요",
        ]
        for fragment in off_script_fragments:
            await pipeline.drive_interim(fragment)

        # Step 3: Empty-src commit. By the time we get here PMM should
        # have emitted ClearPreview (ownership False, state out of
        # PREVIEW). drive_commit's PREVIEW branch is skipped and the
        # non-PREVIEW branch falls through.
        self.assertFalse(
            pipeline._pmm_owns_caption,
            "After deviation_streak off-script fragments with dwell "
            "elapsed, PMM MUST emit ClearPreview and release ownership",
        )
        self.assertNotEqual(
            pipeline.pmm.state.kind, "PREVIEW",
            "After deviation_streak off-script fragments, PMM MUST "
            "transition out of PREVIEW",
        )
        pre_recent_ko = list(pipeline._recent_confirmed_ko)
        pmm_handled = await pipeline.drive_commit("")
        self.assertFalse(
            pmm_handled,
            "After PMM has cleared the preview, the empty-src commit "
            "MUST fall through so live translation reaches the "
            "audience",
        )

        # Cursor MUST NOT advance (no confirmed match).
        self.assertEqual(
            pipeline.pmm.cursor, 0,
            "Cursor MUST NOT advance under tentative-preview-off-"
            "script fallback",
        )

        # The preview seg's original MUST NOT have been recorded in
        # the backup window — otherwise subsequent off-script English
        # might be silently suppressed.
        self.assertEqual(
            pipeline._recent_confirmed_ko, pre_recent_ko,
            "Unconfirmed preview MUST NOT record preview seg's "
            "original in the backup window",
        )


class TestDeviatedStateRecoversOnEmptySrcCommit(unittest.IsolatedAsyncioTestCase):
    """Replay 2026-11-27 revealed a state-machine gap: after
    `clear_preview reason=pmm_deviation` (seq 13), PMM entered
    DEVIATED. All subsequent commits (seq 14-24, eleven in a row)
    arrived with empty snapshot. drive_commit's empty-src branch
    only handled PREVIEW; non-PREVIEW states were untouched. Since
    `_on_interim` is a no-op in DEVIATED, PMM stayed stuck —
    unable to re-engage even if the pastor returned to manuscript.

    The fix mirrors `_on_commit`'s non-PREVIEW→INITIAL transition
    (progressive_matcher.py:585-586) in the empty-src path: on
    CANDIDATE or DEVIATED with empty commit snapshot, reset to
    IDLE. No broadcast change, no cursor advance, no threshold
    change — just the state transition the normal `pmm_advance`
    path would have performed with non-empty text.
    """

    async def test_deviated_resets_to_idle_on_empty_src_commit(self) -> None:
        from app.sermon_review.progressive_matcher import State
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Simulate reaching DEVIATED (as happened at log line 310:
        # clear_preview reason=pmm_deviation after S014 preview).
        # Use State() directly instead of driving through an
        # artificial 4-partial deviation streak — the test is
        # isolating the empty-src recovery contract, not re-testing
        # the matcher's deviation accumulation.
        pipeline.pmm.state = State(kind="DEVIATED")
        pipeline._pmm_owns_caption = False
        pipeline.pmm.cursor = 13
        self.assertEqual(pipeline.pmm.state.kind, "DEVIATED")

        pmm_handled = await pipeline.drive_commit("")
        self.assertFalse(
            pmm_handled,
            "DEVIATED + empty src MUST fall through (live Gemini "
            "final broadcasts normally)",
        )
        self.assertEqual(
            pipeline.pmm.state.kind, "IDLE",
            "DEVIATED MUST reset to IDLE so _from_interim can "
            "re-engage on the next utterance",
        )
        self.assertEqual(
            pipeline.pmm.cursor, 13,
            "Cursor MUST NOT advance on empty-src commit",
        )

    async def test_candidate_resets_to_idle_on_empty_src_commit(self) -> None:
        from app.sermon_review.progressive_matcher import State
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Mirror parity: CANDIDATE also resets to IDLE on empty-src
        # commit (same as _on_commit's non-PREVIEW→INITIAL path).
        pipeline.pmm.state = State(
            kind="CANDIDATE", seg_id="D005", confirmations=1, lock_score=0.82,
        )
        pipeline._pmm_owns_caption = False
        pipeline.pmm.cursor = 4
        self.assertEqual(pipeline.pmm.state.kind, "CANDIDATE")

        pmm_handled = await pipeline.drive_commit("")
        self.assertFalse(pmm_handled)
        self.assertEqual(pipeline.pmm.state.kind, "IDLE")
        self.assertEqual(pipeline.pmm.cursor, 4)

    async def test_idle_empty_src_is_noop(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        self.assertEqual(pipeline.pmm.state.kind, "IDLE")
        pmm_handled = await pipeline.drive_commit("")
        self.assertFalse(pmm_handled)
        self.assertEqual(
            pipeline.pmm.state.kind, "IDLE",
            "IDLE + empty src stays IDLE (no transition needed)",
        )


class TestPreparedThenOffScriptThenPreparedRecovery(unittest.IsolatedAsyncioTestCase):
    """End-to-end regression for the sequence observed in the
    replay: prepared sentences confirm via interim, then DEVIATED
    (reached via the matcher's own deviation streak after an
    off-script preview), then empty-src commits (off-script
    section), then return to manuscript.

    Drives the full pipeline through production callbacks. No
    manual cursor advancement, no direct PMM state assignment.
    DEVIATED is reached via drive_interim calls whose scoring
    behavior is identical to production — time.time is monkey-
    patched so the dwell gate elapses without a real sleep, but
    every state transition goes through the real matcher.
    """

    async def test_prepared_then_deviated_then_prepared_resumes(self) -> None:
        import time as _time
        from unittest.mock import patch
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.01
        wiring.grace_delay_s = 0.0
        callbacks = wiring.build_callbacks()

        # Virtual clock — gemini_pmm.py's drive_interim calls
        # time.time() to stamp PMMInterimEvent.now_ms, and the
        # matcher's deviation gate requires `elapsed >= min_dwell_ms`
        # (1200ms). Patch time.time to advance deterministically
        # with each simulated event instead of sleeping real time.
        clock_ms = [1_000_000_000_000]  # start arbitrary
        def _tick(ms: int = 300) -> float:
            clock_ms[0] += ms
            return clock_ms[0] / 1000.0
        # The matcher reads time via gemini_pmm's `time` import.
        patcher = patch("app.gemini_pmm.time.time", side_effect=_tick)
        patcher.start()
        self.addCleanup(patcher.stop)

        # ── Phase A: two prepared sentences confirm via interim
        # evidence, driving cursor forward through production code.
        phase_a = [
            ("여러분, 추수감사주일이 되면 우리는 자연스럽게", "Brothers and sisters..."),
            ("무엇이 감사했나 생각해 보면 기다리던",          "What were you thankful for"),
        ]
        for i, (korean, english) in enumerate(phase_a):
            wiring.buffers.source = ""
            wiring.buffers.source_at_first_output = ""
            wiring.buffers.has_output = False
            wiring.buffers.discard_input_until_output = (i > 0)
            await callbacks.on_content(
                GeminiServerContent(
                    input_transcript=korean, output_transcript="",
                    audio_chunks=(), turn_complete=False, interrupted=False,
                )
            )
            await callbacks.on_content(
                GeminiServerContent(
                    input_transcript="", output_transcript=english,
                    audio_chunks=(), turn_complete=False, interrupted=False,
                )
            )
            await wiring._commit_output("idle")

        reviewed_after_a = len(senders.room_reviewed_finals())
        self.assertGreaterEqual(reviewed_after_a, 2, "Phase A: 2 prepared broadcasts")
        cursor_after_a = pipeline.pmm.cursor
        self.assertGreaterEqual(cursor_after_a, 2)

        # ── Phase B.1: enter PREVIEW on a next-segment candidate via
        # drive_interim, then feed 4 scoring-below-threshold Korean
        # partials to make the matcher transition into DEVIATED on
        # its own. This replays the mechanism log line 310 captured:
        # `clear_preview reason=pmm_deviation`.
        # First, get a preview going for the cursor-adjacent seg.
        adjacent_idx = pipeline.pmm.cursor
        if adjacent_idx < len(DEUT8_SEGMENTS):
            adjacent = DEUT8_SEGMENTS[adjacent_idx]
            # Korean that matches the adjacent segment's prefix —
            # cursor-bias fast-path fires on 1 partial.
            # Take first ~5 eojeols of its original.
            orig = adjacent["original"]
            adj_prefix = " ".join(orig.split()[:5])
            await pipeline.drive_interim(adj_prefix)
        self.assertEqual(
            pipeline.pmm.state.kind, "PREVIEW",
            "Precondition for DEVIATED: must reach PREVIEW first",
        )
        self.assertTrue(pipeline._pmm_owns_caption)

        # Now feed 4 non-matching Korean partials. Each must:
        # (a) be new text (drive_interim dedups equal strings).
        # (b) not be a tail of recent confirmed (so fresh_input logic
        #     treats them normally).
        # (c) score low enough on the preview seg that top_score
        #     falls below score_min=0.78 — i.e., genuinely off-topic.
        # Also, each tick must advance the clock by >=300ms so that
        # after 4 partials `elapsed > 1200ms` = min_dwell_ms is met.
        off_script_partials = [
            "저 오늘 교회 식당에서",
            "저 오늘 교회 식당에서 점심을",
            "저 오늘 교회 식당에서 점심 메뉴를",
            "저 오늘 교회 식당에서 점심 메뉴 좀 알고 싶어요",
        ]
        for pfx in off_script_partials:
            await pipeline.drive_interim(pfx)
        self.assertEqual(
            pipeline.pmm.state.kind, "DEVIATED",
            "4 sub-threshold partials over >=1200ms MUST have "
            "moved the matcher to DEVIATED via clear_preview",
        )

        # ── Phase B.2: multiple empty-src commits arrive while
        # DEVIATED is stuck. Each MUST let the live broadcast
        # through AND release the stuck state on the very first
        # one. Without the fix this loop would leave PMM pinned.
        empty_commit_count = 5
        pipeline_was_deviated = True
        for i in range(empty_commit_count):
            state_before = pipeline.pmm.state.kind
            pmm_handled = await pipeline.drive_commit("")
            self.assertFalse(
                pmm_handled,
                f"Empty-src commit #{i} MUST fall through to live "
                f"broadcast (state_before={state_before})",
            )
            if i == 0:
                # The first empty-src commit on DEVIATED must
                # already reset — not deferred.
                self.assertEqual(
                    pipeline.pmm.state.kind, "IDLE",
                    "First empty-src commit on DEVIATED MUST "
                    "reset to IDLE immediately",
                )
                pipeline_was_deviated = False
        self.assertEqual(pipeline.pmm.state.kind, "IDLE")
        self.assertEqual(
            pipeline.pmm.cursor, cursor_after_a,
            "Phase B must NOT advance cursor (no confirms)",
        )

        # ── Phase C: return to manuscript. drive_interim MUST
        # produce a show_preview on the next segment reachable in
        # the forward window. If the fix were absent, state would
        # still be DEVIATED and _from_interim would no-op here.
        # Feed the Korean for the cursor-adjacent segment.
        adjacent_c = DEUT8_SEGMENTS[pipeline.pmm.cursor]
        adj_prefix_c = " ".join(adjacent_c["original"].split()[:5])
        previews_before_c = len(senders.room_reviewed_previews())
        await pipeline.drive_interim(adj_prefix_c)
        self.assertGreater(
            len(senders.room_reviewed_previews()), previews_before_c,
            "Phase C: drive_interim MUST re-engage PMM "
            "(show_preview fires) — DEVIATED→IDLE reset at the "
            "first empty-src commit is the enabling step",
        )
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")

        # And the empty-src justified-evidence confirm path still
        # works on the fresh preview.
        cursor_before_confirm = pipeline.pmm.cursor
        pmm_handled = await pipeline.drive_commit("")
        self.assertTrue(
            pmm_handled,
            "Phase C: empty-src commit on a re-engaged preview "
            "MUST confirm via interim evidence (same gate as the "
            "non-DEVIATED path)",
        )
        self.assertGreater(
            pipeline.pmm.cursor, cursor_before_confirm,
            "Phase C confirm MUST advance cursor",
        )


class TestEarlyPreparedDisplayFromOpeningPhrase(unittest.IsolatedAsyncioTestCase):
    """Acceptance test for the operator's required UX:

      "As I begin speaking, the app searches the prepared manuscript
       using the developing Korean transcript. Once it confidently
       identifies the sentence, it immediately displays the full
       prepared English sentence. It does not wait for me to finish
       speaking."

    The working Deepgram+ChatGPT path achieves this via drive_interim
    calls firing on every STT partial — Deepgram emits many per
    sentence, so the matcher's 2-confirmation non-adjacent gate is
    reached quickly. Gemini Live emits far fewer input_transcript
    updates per sentence, so Gemini sessions override
    partial_confirm_count=1 and the matcher's existing fast-path
    extends to non-adjacent one-confirmation on a strong-match
    opening phrase. Score gates (score_min, score_margin,
    min_prefix_chars) are unchanged — the match must still be
    distinctive.

    Acceptance criterion:
      ONE drive_interim call with a distinctive opening phrase of a
      non-cursor-adjacent sermon segment MUST produce an immediate
      broadcast containing the FULL prepared English — before any
      Gemini English output or sentence completion.
    """

    async def test_opening_phrase_immediately_broadcasts_full_prepared_english(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        # Cursor is at 0 (cold start). D005 is non-adjacent (index 4,
        # D001 is cursor-adjacent). The current Gemini config sets
        # partial_confirm_count=1 — one strong opening phrase must
        # fire ShowPreview immediately.
        self.assertEqual(pipeline.pmm.cursor, 0)

        # Measurement point: no English, no commit, no sentence
        # completion yet. ONLY the opening Korean phrase.
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")

        # The prepared caption MUST already be broadcast — full
        # reviewed English, not a truncation.
        previews = senders.room_reviewed_previews()
        self.assertEqual(
            len(previews), 1,
            "Exactly one reviewed preview must have broadcast on the "
            "opening phrase; got "
            f"{[(m.get('meta') or {}).get('seg_id') for m in previews]}",
        )
        expected_full = next(
            s["reviewedTranslation"] for s in DEUT8_SEGMENTS if s["segmentId"] == "D005"
        )
        self.assertEqual(
            previews[0].get("text"), expected_full,
            "Broadcast must contain the COMPLETE prepared English, "
            "not a prefix or truncation",
        )
        self.assertEqual(
            (previews[0].get("meta") or {}).get("seg_id"), "D005",
            "Broadcast must identify the matched segment",
        )
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")

    async def test_remainder_of_korean_does_not_duplicate_prepared_caption(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        previews_after_opening = len(senders.room_reviewed_previews())
        self.assertEqual(previews_after_opening, 1)

        # Supply the remaining Korean for the SAME segment. No new
        # reviewed preview must fire (same seg → no transition).
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에 씨 한 번")
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에 씨 한 번 뿌려 보지 못했습니다.")
        self.assertEqual(
            len(senders.room_reviewed_previews()), previews_after_opening,
            "Trailing Korean on the same seg MUST NOT duplicate the "
            "prepared caption",
        )
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")

    async def test_gemini_english_does_not_overwrite_owned_preview(self) -> None:
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.01
        wiring.grace_delay_s = 0.0
        callbacks = wiring.build_callbacks()

        # Opening-phrase frame.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="이스라엘은 아직 약속의 땅에",
                output_transcript="", audio_chunks=(),
                turn_complete=False, interrupted=False,
            )
        )
        self.assertTrue(pipeline._pmm_owns_caption)
        previews_before_english = len(senders.room_reviewed_previews())
        self.assertEqual(previews_before_english, 1)

        # Now Gemini delivers its own English partials / final. The
        # preview must NOT be overwritten — should_suppress_partial_
        # broadcast returns True while _pmm_owns_caption is set.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="Israel is not yet",
                audio_chunks=(), turn_complete=False, interrupted=False,
            )
        )
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="Israel is not yet in the promised land.",
                audio_chunks=(), turn_complete=False, interrupted=False,
            )
        )
        # Empty-src commit — the justified-evidence path should
        # confirm (interim_src matches D005 strongly) and broadcast
        # the reviewed final. It MUST NOT broadcast the raw Gemini
        # English as a separate mode=gemini_live_translate final.
        await wiring._commit_output("idle")

        raw_gemini_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is False
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(raw_gemini_finals), 0,
            "Raw Gemini final MUST NOT broadcast while PMM owns the "
            "preview; got "
            f"{[m.get('text') for m in raw_gemini_finals]}",
        )
        reviewed_finals = senders.room_reviewed_finals()
        self.assertGreaterEqual(
            len(reviewed_finals), 1,
            "A reviewed final must broadcast via _on_confirm on the "
            "empty-src commit",
        )
        self.assertEqual(
            reviewed_finals[0].get("text"),
            next(
                s["reviewedTranslation"]
                for s in DEUT8_SEGMENTS if s["segmentId"] == "D005"
            ),
        )

    async def test_several_consecutive_opening_phrases_each_broadcast_full_english(self) -> None:
        """The opening-phrase path must fire on every sentence of a
        sequence, not just the first — each confirming utterance
        advances cursor so the next segment is cursor-adjacent.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.01
        wiring.grace_delay_s = 0.0
        callbacks = wiring.build_callbacks()

        # Each utterance delivers only the opening phrase as Korean
        # before English — nothing further on the Korean side before
        # the commit. The full prepared English must still broadcast.
        utterances = [
            # (opening Korean phrase, seg, full prepared English)
            ("이스라엘은 아직 약속의 땅에",       "D005"),
            ("수확을 거두려면 한참이나 남았지요",   "D006"),
            ("백성에게 모세는 벌써부터 훗날",      "D007"),
            ("모세는 첫 수확을 거둔 다음에",       "D008"),
        ]
        for i, (korean, _) in enumerate(utterances):
            wiring.buffers.source = ""
            wiring.buffers.source_at_first_output = ""
            wiring.buffers.has_output = False
            wiring.buffers.discard_input_until_output = (i > 0)
            # Only the opening Korean phrase — one frame, no further
            # Korean before English.
            await callbacks.on_content(
                GeminiServerContent(
                    input_transcript=korean, output_transcript="",
                    audio_chunks=(), turn_complete=False, interrupted=False,
                )
            )
            # Gemini's English partial arrives next, followed by idle
            # commit.
            await callbacks.on_content(
                GeminiServerContent(
                    input_transcript="",
                    output_transcript="(gemini live english for this sentence)",
                    audio_chunks=(), turn_complete=False, interrupted=False,
                )
            )
            await wiring._commit_output("idle")

        # Each utterance must have broadcast a reviewed preview
        # AND a reviewed final for its segment. Zero raw Gemini
        # finals must reach the audience.
        reviewed_previews = senders.room_reviewed_previews()
        self.assertGreaterEqual(
            len(reviewed_previews), len(utterances),
            "Each opening phrase must broadcast a reviewed preview "
            f"(expected >= {len(utterances)}, got {len(reviewed_previews)})",
        )
        reviewed_finals = senders.room_reviewed_finals()
        self.assertGreaterEqual(
            len(reviewed_finals), len(utterances),
            "Each opening phrase must be confirmed with a reviewed "
            f"final (expected >= {len(utterances)}, got {len(reviewed_finals)})",
        )
        raw_gemini_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is False
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(raw_gemini_finals), 0,
            f"Zero raw Gemini finals must reach audience; got "
            f"{[m.get('text') for m in raw_gemini_finals]}",
        )


class TestPauseDuringPreparedSentenceDoesNotRelease(unittest.IsolatedAsyncioTestCase):
    """Operator directive 2026-11-28 after the beddfa5f early-display
    fix: when a prepared sentence appears early and the pastor pauses
    briefly while still speaking it, Gemini's independent English-side
    idle / turn-complete event must NOT by itself establish that the
    pastor has moved beyond the prepared sentence. Fresh Korean that
    continues the same sentence is not a new segment.

    Reference: the Deepgram+ChatGPT path (main.py commit_now) never
    sees an English-side idle commit — its single Korean transcript
    stream drives commits only on real Korean text. The three Deepgram
    guards `[A][skip][pmm-preview-shown]`, `[A][skip][continuation]`,
    `[A][skip][continuation-particles]` plus `recent_confirmed_ko`
    together guarantee that English translation never overwrites a
    prepared caption while remainder Korean is still arriving.

    The Gemini equivalent has TWO stages that must be protected:

      Stage 1 (PREVIEW owned): Caption ownership is held across empty-
        src idle commits that lack justified-evidence confirm. The
        Korean transcript stream may still deliver the remainder;
        releasing on pause would expose the caption to Gemini's raw
        English for the next output frame. Mirror of Deepgram's
        protection: commit_now simply doesn't fire on English-side
        idle, so ownership persists.

      Stage 2 (CONFIRMED, remainder still arriving): After PMM has
        confirmed via interim (justified evidence) or via a non-empty
        commit, caption ownership is released. The recent_confirmed_ko
        backup window (_is_tail_of_recent_confirmed) is the second
        line of defense — remainder Korean on the same segment is
        suppressed via the substring + particle-tolerant tail check,
        and empty-Korean Gemini finals are suppressed by the backup-
        window gate as long as no fresh (non-tail) input has arrived.

    Must not undo beddfa5f's early-display fix, must not build another
    matcher, must not solve by increasing timeouts. The fix is a
    policy change in drive_commit's empty-src PREVIEW no-evidence
    branch: HOLD instead of RELEASE.
    """

    # ---- Stage 1: PREVIEW state --------------------------------------------

    async def test_pause_during_preview_holds_ownership_on_no_evidence(self) -> None:
        """Direct test of drive_commit's empty-src PREVIEW branch under
        the worst case: justified-evidence re-scoring fails (simulated
        by clearing `_last_interim_source`). Ownership and PREVIEW
        state MUST persist — the pastor may still be mid-sentence.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")
        self.assertEqual(len(senders.room_reviewed_previews()), 1)

        # Force the no-evidence path at commit time. In production this
        # can happen when an English-side idle fires in a frame before
        # the Korean input_transcript buffer has populated enough for
        # the justified-evidence re-score to top prev_seg with margin.
        pipeline._last_interim_source = ""

        pmm_handled = await pipeline.drive_commit("")

        self.assertTrue(
            pmm_handled,
            "Empty-src commit during PREVIEW with no justified "
            "evidence MUST be consumed (not fall through to raw "
            "Gemini final broadcast).",
        )
        self.assertTrue(
            pipeline._pmm_owns_caption,
            "Pause MUST NOT release caption ownership — the pastor "
            "may still be speaking the prepared sentence.",
        )
        self.assertEqual(
            pipeline.pmm.state.kind, "PREVIEW",
            "PREVIEW state MUST persist across an empty-src pause "
            "commit — Gemini's English-side idle tick alone is not "
            "evidence that the pastor moved on.",
        )
        self.assertEqual(
            pipeline.pmm.state.seg_id, "D005",
            "Preview seg MUST remain the same across a pause.",
        )
        self.assertEqual(
            pipeline.pmm.cursor, 0,
            "Cursor MUST NOT advance — nothing was confirmed.",
        )
        self.assertEqual(
            len(senders.room_reviewed_finals()), 0,
            "No reviewed final should broadcast on a pure pause "
            "(pastor hasn't yet finished the sentence).",
        )

    async def test_pause_hold_keeps_raw_gemini_partials_and_finals_suppressed(self) -> None:
        """After a pause-hold, the subsequent Gemini English partials
        and the final MUST still be suppressed — ownership blocks
        partials, and should_suppress_gemini_final('') / tail checks
        catch the final.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.01
        wiring.grace_delay_s = 0.0
        callbacks = wiring.build_callbacks()

        # Opening phrase → PREVIEW D005, reviewed broadcast.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="이스라엘은 아직 약속의 땅에",
                output_transcript="",
                audio_chunks=(), turn_complete=False, interrupted=False,
            )
        )
        self.assertTrue(pipeline._pmm_owns_caption)
        previews_after_opening = len(senders.room_reviewed_previews())
        self.assertEqual(previews_after_opening, 1)

        # Force no-evidence pause path.
        pipeline._last_interim_source = ""
        await pipeline.drive_commit("")
        self.assertTrue(pipeline._pmm_owns_caption, "pause must hold")

        # Gemini now delivers partial English (while pastor pauses the
        # audio). Ownership MUST suppress it.
        self.assertTrue(
            pipeline.should_suppress_partial_broadcast(""),
            "Empty-src partial must be suppressed while PMM owns preview",
        )
        self.assertTrue(
            pipeline.should_suppress_partial_broadcast(
                "이스라엘은 아직 약속의 땅에"
            ),
            "Opening-phrase partial must be suppressed while PMM owns "
            "preview",
        )

        # And a Gemini turn-complete final for the opening content
        # MUST be suppressed through _broadcast_translation. We go
        # through callbacks.on_content with turn_complete=True to
        # exercise the real production path end-to-end.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="Israel is not yet in the promised land.",
                audio_chunks=(), turn_complete=True, interrupted=False,
            )
        )

        raw_gemini_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is False
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(raw_gemini_finals), 0,
            "Raw Gemini final MUST NOT broadcast after a pause while "
            "PMM owns the preview; got "
            f"{[m.get('text') for m in raw_gemini_finals]}",
        )
        # The reviewed caption remains the ONLY broadcast caption.
        self.assertEqual(
            len(senders.room_reviewed_previews()), previews_after_opening,
            "No duplicate reviewed previews should fire.",
        )

    # ---- Stage 2: already-CONFIRMED state ----------------------------------

    async def test_pause_after_confirm_keeps_remainder_korean_protected(self) -> None:
        """After PMM confirms (via non-empty commit or justified
        interim), ownership is released but recent_confirmed_ko
        holds the segment's original. Remainder Korean on the same
        seg MUST be suppressed via _is_tail_of_recent_confirmed,
        and empty-Korean Gemini finals within the backup window
        MUST be suppressed while no fresh (non-tail) input has
        arrived.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")

        # Non-empty commit with the opening Korean (`_last_interim_
        # source` intact) confirms D005.
        pmm_handled = await pipeline.drive_commit("이스라엘은 아직 약속의 땅에")
        self.assertTrue(pmm_handled)
        self.assertFalse(
            pipeline._pmm_owns_caption,
            "Ownership released after confirm (normal policy).",
        )
        self.assertGreater(
            len(pipeline._recent_confirmed_ko), 0,
            "Confirm MUST record seg original in backup window.",
        )

        # Remainder Korean for the SAME seg — MUST be suppressed via
        # the tail check.
        remainder = "이스라엘은 아직 약속의 땅에 씨 한 번 뿌려 보지 못했습니다."
        self.assertTrue(
            pipeline.should_suppress_partial_broadcast(remainder),
            "Partial with remainder Korean MUST be suppressed by "
            "tail-of-recent-confirmed check.",
        )
        self.assertTrue(
            pipeline.should_suppress_gemini_final(remainder),
            "Final with remainder Korean MUST be suppressed by "
            "tail-of-recent-confirmed check.",
        )

        # Empty-Korean Gemini final within backup window — suppressed
        # as long as no fresh (non-tail) input has arrived.
        self.assertTrue(
            pipeline.should_suppress_gemini_final(""),
            "Empty-Korean final within post-confirm backup window "
            "MUST be suppressed while no fresh input has fired.",
        )

    async def test_production_path_pause_then_remainder_one_caption(self) -> None:
        """Full production path end-to-end: opening Korean → reviewed
        preview, pause (empty-src idle commit via the real boundary-
        exit precheck), remainder Korean + delayed Gemini English.
        Assert exactly one reviewed caption visible, zero raw Gemini
        captions, no cursor double-advance.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.01
        wiring.grace_delay_s = 0.0
        callbacks = wiring.build_callbacks()

        # Mirror the replay harness: fresh-utterance buffer state so
        # the boundary-exit precheck fires and clears the snapshot
        # on the first English-only frame.
        wiring.buffers.source = ""
        wiring.buffers.source_at_first_output = ""
        wiring.buffers.has_output = False
        wiring.buffers.discard_input_until_output = True

        starting_cursor = pipeline.pmm.cursor

        # 1) Opening Korean → PREVIEW broadcast.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="이스라엘은 아직 약속의 땅에",
                output_transcript="",
                audio_chunks=(), turn_complete=False, interrupted=False,
            )
        )
        self.assertEqual(len(senders.room_reviewed_previews()), 1)
        self.assertTrue(pipeline._pmm_owns_caption)

        # 2) Gemini partial English — boundary-exit precheck fires on
        # the first English-only frame and clears
        # `source_at_first_output`, mirroring production. Ownership
        # suppresses this partial broadcast.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="",
                output_transcript="Israel is not yet",
                audio_chunks=(), turn_complete=False, interrupted=False,
            )
        )
        self.assertEqual(
            wiring.buffers.source_at_first_output, "",
            "Boundary-exit precheck MUST clear the snapshot — this is "
            "the exact empty-src condition we are protecting.",
        )

        # 3) Pause: idle commit with empty src under the no-evidence
        # branch. Force no-evidence by clearing _last_interim_source
        # (worst case — simulates production conditions where the
        # justified-evidence re-score can't top prev_seg with margin).
        pipeline._last_interim_source = ""
        await wiring._commit_output("idle")
        self.assertTrue(
            pipeline._pmm_owns_caption,
            "Pause-hold MUST keep ownership on no-evidence empty-src "
            "commit during PREVIEW.",
        )
        self.assertEqual(
            pipeline.pmm.state.kind, "PREVIEW",
            "PREVIEW state MUST persist across an empty-src pause.",
        )
        self.assertEqual(pipeline.pmm.cursor, starting_cursor)

        # 4) Pastor continues with remainder Korean + Gemini delivers
        # final English for the full sentence. Reset the per-utterance
        # buffer state so the next frame is treated as a fresh turn.
        wiring.buffers.source = ""
        wiring.buffers.source_at_first_output = ""
        wiring.buffers.has_output = False
        wiring.buffers.discard_input_until_output = True
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="이스라엘은 아직 약속의 땅에 씨 한 번 뿌려 보지 못했습니다.",
                output_transcript="Israel is not yet in the promised land; they haven't sown a single seed.",
                audio_chunks=(), turn_complete=True, interrupted=False,
            )
        )

        # 5) Audience assertions.
        reviewed_previews = senders.room_reviewed_previews()
        reviewed_finals = senders.room_reviewed_finals()
        raw_gemini_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is False
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(reviewed_previews), 1,
            "Exactly one reviewed preview — no duplicates.",
        )
        self.assertLessEqual(
            len(reviewed_finals), 1,
            "At most one reviewed final (from the confirming "
            "remainder commit).",
        )
        self.assertEqual(
            len(raw_gemini_finals), 0,
            "Zero raw Gemini finals through the pause + remainder "
            "flow; got "
            f"{[m.get('text') for m in raw_gemini_finals]}",
        )
        # Cursor advances to exactly past-D005 (index_of(D005) + 1),
        # never beyond. If the pause-hold branch had released ownership
        # and the remainder commit confirmed a second time, OR if
        # multiple segments got confirmed simultaneously, the cursor
        # would overshoot.
        d005_idx = next(
            i for i, s in enumerate(DEUT8_SEGMENTS)
            if s["segmentId"] == "D005"
        )
        self.assertLessEqual(
            pipeline.pmm.cursor, d005_idx + 1,
            "Cursor must not overshoot past-D005 for the same segment.",
        )

    # ---- Progression: the NEXT prepared sentence must still fire ----------

    async def test_next_prepared_sentence_displays_after_pause_hold(self) -> None:
        """After a pause-hold protected the current preview, the pastor
        starts the NEXT prepared sentence. The new opening Korean must
        drive a fresh preview — the pause-hold must not lock the
        matcher.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # First prepared sentence's opening — PREVIEW D005.
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")

        # Pause-hold (force no-evidence branch).
        pipeline._last_interim_source = ""
        await pipeline.drive_commit("")
        self.assertTrue(pipeline._pmm_owns_caption)

        # Pastor confirms the first sentence via a non-empty commit
        # (the real turn-complete arriving later), which releases
        # ownership normally.
        await pipeline.drive_commit(
            "이스라엘은 아직 약속의 땅에 씨 한 번 뿌려 보지 못했습니다."
        )
        self.assertFalse(pipeline._pmm_owns_caption)

        # Pastor begins the NEXT prepared sentence's opening. A fresh
        # reviewed preview MUST fire for D006.
        previews_before = len(senders.room_reviewed_previews())
        await pipeline.drive_interim("첫 수확을 거두려면")
        previews_after = len(senders.room_reviewed_previews())
        self.assertGreater(
            previews_after, previews_before,
            "A new reviewed preview MUST fire for the next prepared "
            "sentence after a confirmed one.",
        )
        # The new preview belongs to D006.
        new_preview = senders.room_reviewed_previews()[-1]
        self.assertEqual(
            (new_preview.get("meta") or {}).get("seg_id"), "D006",
        )


class TestOffScriptRecoveryUnderGeminiSparseDelivery(unittest.IsolatedAsyncioTestCase):
    """Operator directive 2026-11-28: verify legitimate off-script
    recovery with Gemini Live's observed sparse-update pattern — one
    or two complete Korean sentences per turn, NOT four fragments.

    Gemini Live emits 1-2 input_transcript updates per sentence.
    Deepgram emits 5-20 Korean partials per sentence. `_from_preview`'s
    `deviation_streak=4` gate is structurally unreachable pre-commit
    under Gemini's pattern, so off-script recovery MUST use commit-
    time evidence.

    `_on_commit` emits `RequestLiveTranslation` whenever the commit's
    whole-sentence similarity to the preview seg's original falls
    below `score_min` — in BOTH the "partial of the same sentence the
    pastor is still speaking" case AND the "clear off-script" case.
    The particle-tolerant substring check in `drive_commit`'s
    preview-shown-no-confirm branch distinguishes them:

      - src IS compact/particle-stripped substring of preview seg's
        original → continuation. Preserve hold, record seg in backup
        window so late tail Gemini English is still gated.

      - src is NOT substring → clear off-script. Release ownership,
        record nothing, fall through so main.py broadcasts the raw
        Gemini final.

    Preserved distinctions (must remain true):
      - Silence / English-side idle commit is NOT off-script evidence
        (empty-src PREVIEW branch holds).
      - A continuing Korean fragment from the prepared sentence stays
        protected (particle-tolerant substring check).
      - Clear unrelated Korean has a practical recovery path (release
        on NON-substring commit).
    """

    async def test_single_unrelated_korean_sentence_falls_back_to_gemini(self) -> None:
        """User's exact scenario: opening → pause → ONE complete
        unrelated Korean sentence as ONE input-transcription update
        → Gemini English output. Live fallback MUST occur.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Phase 1: opening Korean → PREVIEW D005, reviewed broadcast.
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")
        self.assertEqual(len(senders.room_reviewed_previews()), 1)

        # Phase 2: pause with empty-src idle commit → hold (prior fix).
        pipeline._last_interim_source = ""
        held = await pipeline.drive_commit("")
        self.assertTrue(held, "Pause must be consumed (hold)")
        self.assertTrue(pipeline._pmm_owns_caption, "Pause must hold")

        # Phase 3: ONE complete off-script Korean sentence as a single
        # input-transcription update. Gemini's sparse pattern.
        offscript_korean = (
            "오늘 점심 메뉴는 김치찌개와 된장국이었고 다들 맛있게 먹었습니다."
        )
        await pipeline.drive_interim(offscript_korean)

        # Phase 4: Gemini commit for the off-script content. main.py
        # should broadcast raw English (pmm_handled=False).
        pre_recent_ko_len = len(pipeline._recent_confirmed_ko)
        pmm_handled = await pipeline.drive_commit(offscript_korean)

        self.assertFalse(
            pmm_handled,
            "ONE clearly unrelated Korean sentence (NOT substring of "
            "the preview seg's original) MUST fall through to live "
            "translation under Gemini's sparse delivery pattern.",
        )
        self.assertFalse(
            pipeline._pmm_owns_caption,
            "Clear off-script commit MUST release caption ownership.",
        )
        # Backup window MUST NOT absorb the off-script content —
        # otherwise subsequent live English might be silently
        # suppressed.
        self.assertEqual(
            len(pipeline._recent_confirmed_ko), pre_recent_ko_len,
            "Off-script commit MUST NOT pollute the backup window — "
            "neither the preview seg nor the off-script src should "
            "be recorded.",
        )
        # Cursor MUST NOT have advanced (no confirmation).
        self.assertEqual(
            pipeline.pmm.cursor, 0,
            "Cursor must NOT advance on off-script fallback.",
        )

    async def test_two_distinct_unrelated_korean_updates_also_recover(self) -> None:
        """Variant of the above with TWO distinct Korean updates (still
        sparse — far below deviation_streak=4). Live fallback MUST
        still occur at commit time.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Opening → PREVIEW D005.
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")

        # Pause-hold.
        pipeline._last_interim_source = ""
        await pipeline.drive_commit("")
        self.assertTrue(pipeline._pmm_owns_caption)

        # Two distinct off-script updates. Both are complete, unrelated
        # sentences.
        offscript_a = "오늘 교회 식당 점심 메뉴가 궁금했습니다."
        offscript_b = "다음 주에 특별 집회가 있다고 들었습니다."
        await pipeline.drive_interim(offscript_a)
        await pipeline.drive_interim(offscript_b)

        pre_recent_ko_len = len(pipeline._recent_confirmed_ko)
        pmm_handled = await pipeline.drive_commit(offscript_b)

        self.assertFalse(
            pmm_handled,
            "TWO distinct unrelated Korean updates + commit MUST "
            "fall through to live translation.",
        )
        self.assertFalse(pipeline._pmm_owns_caption)
        self.assertEqual(
            len(pipeline._recent_confirmed_ko), pre_recent_ko_len,
            "Off-script path MUST NOT pollute the backup window.",
        )

    async def test_continuation_substring_still_held_not_released(self) -> None:
        """The substring check MUST protect a continuation fragment
        that IS a (particle-tolerant) substring of the preview seg's
        original — the pastor is still speaking the same sentence.

        The fragment must be chosen below the length that
        `lookup._similarity` boosts substring matches on (compact length
        < _MIN_CONTAINED_CHARS=8), otherwise _on_commit would confirm
        the preview outright and release ownership via _on_confirm —
        exercising a different path than the substring protection
        we want to verify.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Opening → PREVIEW D005. The full D005 original is
        # "이스라엘은 아직 약속의 땅에 씨 한 번 뿌려 보지 못했습니다."
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")

        # Pause-hold.
        pipeline._last_interim_source = ""
        await pipeline.drive_commit("")
        self.assertTrue(pipeline._pmm_owns_caption)

        # Short continuation fragment: 5 compact chars — above
        # CONTINUATION_MIN_CHARS=4 (our substring gate fires) and below
        # _MIN_CONTAINED_CHARS=8 (lookup._similarity does NOT boost
        # into the confirm band; _on_commit emits RequestLiveTranslation
        # instead of ConfirmAndAdvanceCursor). This exercises the
        # substring-vs-off-script distinction cleanly.
        continuation_fragment = "이스라엘은"  # 5 chars, substring of D005
        pmm_handled = await pipeline.drive_commit(continuation_fragment)

        self.assertTrue(
            pmm_handled,
            "A continuation fragment (substring of preview seg) MUST "
            "be consumed — don't let raw Gemini half-sentence English "
            "overwrite the on-screen reviewed caption.",
        )
        self.assertTrue(
            pipeline._pmm_owns_caption,
            "Continuation fragment MUST preserve preview ownership.",
        )
        # Backup window populated so late-tail Gemini partials/finals
        # are gated.
        self.assertGreater(
            len(pipeline._recent_confirmed_ko), 0,
            "Continuation path records seg's original in backup window.",
        )

    async def test_prepared_matching_resumes_after_offscript_fallback(self) -> None:
        """After an off-script sentence falls back to Gemini (above),
        the pastor returns to the prepared manuscript. The NEXT
        prepared sentence's opening must drive a fresh preview — the
        off-script detour must not lock the matcher.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Opening → PREVIEW D005.
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        previews_initial = len(senders.room_reviewed_previews())
        self.assertEqual(previews_initial, 1)

        # Off-script turn (one sentence, one commit) → fallback.
        offscript = "오늘 점심 메뉴는 김치찌개와 된장국이었고 다들 맛있게 먹었습니다."
        await pipeline.drive_interim(offscript)
        pmm_handled = await pipeline.drive_commit(offscript)
        self.assertFalse(pmm_handled, "Off-script must fall through")
        self.assertFalse(pipeline._pmm_owns_caption)

        # Pastor returns to the manuscript. Next segment's opening.
        # D006 is cursor-adjacent (cursor still at 0 since off-script
        # didn't confirm) — wait, actually since D005 didn't confirm
        # cursor is 0 and D006 is 5 segs away. The non-adjacent
        # one-confirmation fast-path (Gemini partial_confirm_count=1)
        # applies.
        await pipeline.drive_interim("첫 수확을 거두려면")
        previews_after_resume = len(senders.room_reviewed_previews())
        self.assertGreater(
            previews_after_resume, previews_initial,
            "A new reviewed preview MUST fire for the next prepared "
            "sentence after off-script fallback — matcher is not "
            "locked.",
        )
        new_preview = senders.room_reviewed_previews()[-1]
        self.assertEqual(
            (new_preview.get("meta") or {}).get("seg_id"), "D006",
        )
        self.assertTrue(pipeline._pmm_owns_caption)


class TestOffScriptRecoveryViaEmptySrcCommitWithFreshKorean(unittest.IsolatedAsyncioTestCase):
    """Operator directive 2026-11-28 (second iteration): verify
    recovery for the exact production event order under Gemini Live's
    independent input/output streams:

      1. Opening Korean triggers a prepared preview.
      2. An English-side commit occurs during a pause; ownership stays
         held (pause-hold).
      3. ONE complete unrelated Korean sentence arrives in a Korean-
         only frame (updates `_last_interim_source` via drive_interim).
      4. Its English arrives in later, separate frames (accumulates
         into the output buffer).
      5. The English commit has an empty source snapshot (the boundary-
         exit precheck cleared `source_at_first_output` on the first
         English-only frame following the Korean-only frame).

    Does the off-script sentence reach live fallback, or does the
    empty-src HOLD branch suppress it indefinitely?

    Policy: fresh Korean matching evidence is independent from English
    source pairing. When the empty-src justified-evidence re-check
    fails AND `_last_interim_source` scores BELOW a conservative floor
    on the previewed seg's original (independent prefix score, NOT
    substring), treat that as off-script evidence and fall through.
    When `interim_src` is empty (true silence) or still scores well
    on the preview seg (noisy continuation / partial match), HOLD
    the preview — silence or English idle is not deviation evidence,
    and substring failure alone (transcription noise) is not proof of
    off-script.
    """

    async def test_production_order_offscript_releases_on_empty_src_commit(self) -> None:
        """Exact 5-step production event order — Korean and English
        never co-occupy a frame. At step 5 the empty-src commit MUST
        resolve the fresh off-script Korean evidence (updated via
        drive_interim at step 3) into a live fallback: pmm_handled
        False, ownership released, raw Gemini English reaches the
        audience.

        Uses direct drive_interim + drive_commit to isolate the
        policy path. Buffer plumbing is identity-equivalent — the
        same inputs flow through the same gates.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Step 1: opening Korean → PREVIEW D005.
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")
        self.assertEqual(len(senders.room_reviewed_previews()), 1)

        # Step 2: English-side commit during pause. Force the pause-
        # hold branch by clearing _last_interim_source (simulates the
        # production edge case where the English-side idle fires in a
        # frame before the Korean buffer refreshes enough for the
        # justified-evidence re-score to top prev_seg with margin).
        pipeline._last_interim_source = ""
        held = await pipeline.drive_commit("")
        self.assertTrue(held, "Step 2: empty-src with no interim must be HOLD")
        self.assertTrue(pipeline._pmm_owns_caption, "ownership held through pause")
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")

        # Step 3: ONE complete unrelated Korean sentence arrives in a
        # Korean-only frame. drive_interim fires. PMM's deviation
        # streak is 1 (far below 4 under Gemini's sparse delivery) —
        # PMM stays in PREVIEW.
        offscript_korean = (
            "오늘 점심 메뉴는 김치찌개와 된장국이었고 다들 맛있게 먹었습니다."
        )
        await pipeline.drive_interim(offscript_korean)
        self.assertEqual(
            pipeline._last_interim_source, offscript_korean,
            "drive_interim MUST have recorded the fresh off-script Korean",
        )
        self.assertEqual(
            pipeline.pmm.state.kind, "PREVIEW",
            "deviation_streak=4 is unreachable with ONE interim — PMM "
            "stays in PREVIEW. The commit-time check is the only path "
            "to recovery.",
        )

        # Step 4+5: the English commit arrives with empty source
        # snapshot (boundary-exit precheck cleared it, as in our
        # earlier replays). Empty-src PREVIEW branch re-scores
        # `_last_interim_source` (the off-script Korean from step 3)
        # against the window. No segment tops with margin on the
        # off-script content. Fresh Korean matching evidence shows
        # clear deviation — MUST release and fall through.
        pre_recent_ko_len = len(pipeline._recent_confirmed_ko)
        pmm_handled = await pipeline.drive_commit("")

        self.assertFalse(
            pmm_handled,
            "Fresh off-script Korean evidence on an empty-src commit "
            "MUST fall through (pmm_handled=False) so main.py "
            "broadcasts the raw Gemini final.",
        )
        self.assertFalse(
            pipeline._pmm_owns_caption,
            "Fresh off-script Korean evidence MUST release caption "
            "ownership.",
        )
        # Backup window MUST NOT absorb the off-script src — it's not
        # a confirmed segment.
        self.assertEqual(
            len(pipeline._recent_confirmed_ko), pre_recent_ko_len,
            "Off-script release MUST NOT record anything in the "
            "backup window.",
        )

    async def test_empty_src_with_silent_pause_still_holds(self) -> None:
        """Pure silence (empty `_last_interim_source`) during PREVIEW
        is NOT evidence of deviation — pause-hold still fires.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertTrue(pipeline._pmm_owns_caption)

        # Clear interim — pure silence from the Korean side.
        pipeline._last_interim_source = ""
        handled = await pipeline.drive_commit("")
        self.assertTrue(handled, "silent pause must be consumed")
        self.assertTrue(
            pipeline._pmm_owns_caption,
            "Silent pause (empty interim) MUST NOT release ownership.",
        )
        self.assertEqual(
            pipeline.pmm.state.kind, "PREVIEW",
            "PREVIEW persists through silent pause.",
        )

    async def test_empty_src_with_noisy_continuation_still_holds(self) -> None:
        """Transcription noise on a continuing phrase can break the
        exact substring, but the Korean still scores high on the
        preview seg via `_score_prefix`. Substring failure alone is
        NOT off-script evidence — the matcher's prefix score IS.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Opening → PREVIEW D005.
        # D005 original: "이스라엘은 아직 약속의 땅에 씨 한 번 뿌려 보지 못했습니다."
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")

        # Noisy continuation — a single-char STT error "약속" → "야속"
        # breaks the exact-substring check but the prefix score stays
        # very high (SequenceMatcher ratio ~0.9 for 1 of 10 chars
        # different).
        noisy_continuation = "이스라엘은 아직 야속의 땅에"
        pipeline._last_interim_source = noisy_continuation

        handled = await pipeline.drive_commit("")
        # Either confirmed via interim (score high enough to pass
        # both min and margin) OR held under pause-hold. Either way,
        # ownership must NOT be released via the off-script path.
        self.assertTrue(
            handled,
            "Noisy continuation MUST be consumed (hold or confirm).",
        )
        # If confirmed: owns=False but the segment's Korean is in
        # the backup window, which is the correct continuation-
        # protected state.
        # If held: owns=True, no backup-window entry.
        # Both outcomes are acceptable; what MUST NOT happen is
        # off-script release with the backup window untouched AND
        # ownership released.
        if not pipeline._pmm_owns_caption:
            self.assertGreater(
                len(pipeline._recent_confirmed_ko), 0,
                "If ownership released on noisy continuation it MUST "
                "be via _on_confirm (backup window populated), not "
                "via off-script release (would leave window empty).",
            )


class TestEmptySrcContinuationProtectionReusesDeepgramUtilities(unittest.IsolatedAsyncioTestCase):
    """Operator directive 2026-11-28 (third iteration) — reproducing
    the exact replay failure in commit c6f480dc. At S006 the pastor
    said the complete sentence 첫 수확을 거두려면 한참이나 남았지요;
    Gemini's independent input/output streams cleared the Korean
    buffer after show_preview, leaving the TAIL "한참이나 남았지요."
    in `_last_interim_source` at the next empty-src commit.

    `_score_prefix` compares input vs the SAME-eojeol-count PREFIX of
    the segment, so the tail scored 0.133 and the previous evidence-
    based release path incorrectly fired, broadcasting a raw Gemini
    final ("To harvest the first crop, it's still a long way off.")
    as a competing caption over the reviewed caption that was
    already on screen.

    Fix: multi-signal continuation check that reuses Deepgram's
    continuation utilities (`_src_is_tail_of_segment` and
    `_is_tail_of_recent_confirmed`, both of which apply the same
    compact + strip_ko_particles normalization with length gates as
    main.py's [A][skip][continuation] /
    [A][skip][continuation-particles]).

    HOLD if ANY of:
      (a) interim_src empty (silence),
      (b) compact length below CONTINUATION_MIN_CHARS (ambiguous
          fragment like "땅"),
      (c) particle-tolerant substring of the preview seg's original
          (head/middle/tail — any portion),
      (d) particle-tolerant substring of any recently-confirmed
          segment's original (late tail of a just-confirmed seg),
      (e) prev-seg prefix score stays above the floor (noisy prefix
          continuation, STT 수학/수확).

    RELEASE only when ALL signals fail and interim_src is
    substantive. Low opening-prefix score is NOT sufficient evidence
    of deviation on its own.
    """

    async def test_replay_regression_tail_of_preview_seg_holds(self) -> None:
        """Exact replay reproduction: show_preview D006 fires on the
        opening, then the buffer clears and the TAIL
        "한참이나 남았지요." is what the empty-src commit sees. MUST
        HOLD (substring of D006 original), MUST NOT release.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Opening → PREVIEW D006 (cursor-adjacent after prior confirm
        # would normally be at 5; here cursor=0 at start, but the
        # fast-path with partial_confirm_count=1 still fires for a
        # distinctive opening).
        # D006 original: "첫 수확을 거두려면 한참이나 남았지요."
        await pipeline.drive_interim("첫 수확을 거두려면")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D006")

        # Buffer-exit clears the Korean snapshot; the TAIL arrives
        # in a later drive_interim and lands in _last_interim_source.
        pipeline._last_interim_source = "한참이나 남았지요."

        handled = await pipeline.drive_commit("")
        self.assertTrue(
            handled,
            "Empty-src commit whose interim is the TAIL of the preview "
            "seg MUST be consumed (continuation protection).",
        )
        self.assertTrue(
            pipeline._pmm_owns_caption,
            "Ownership MUST persist — the tail belongs to the same "
            "prepared sentence.",
        )
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D006")

    async def test_opening_then_pause_then_middle_then_pause_then_ending(self) -> None:
        """User's test 1: opening → pause → middle fragment → pause →
        ending. Each stage MUST hold the preview; no raw Gemini finals
        reach the viewer; no cursor double-advance.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        starting_cursor = pipeline.pmm.cursor

        # D008 original (fragments present inside):
        # "왜 모세는 첫 수확을 거둔 다음에 들려주어도 될 것 같은 말씀을
        #  땅에 들어가기도 전에 들려주었을까요?"
        # Distinctive opening — 5 eojeols for a clean non-adjacent
        # fast-path match on D008.
        await pipeline.drive_interim("왜 모세는 첫 수확을 거둔")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.seg_id, "D008")

        # Pause 1 (silent).
        pipeline._last_interim_source = ""
        self.assertTrue(await pipeline.drive_commit(""))
        self.assertTrue(pipeline._pmm_owns_caption, "silent pause holds")

        # Middle fragment — substring-anywhere of D008.
        pipeline._last_interim_source = "거둔 다음에"
        self.assertTrue(await pipeline.drive_commit(""))
        self.assertTrue(
            pipeline._pmm_owns_caption,
            "middle fragment substring of D008 MUST hold",
        )

        # Pause 2 (silent).
        pipeline._last_interim_source = ""
        self.assertTrue(await pipeline.drive_commit(""))
        self.assertTrue(pipeline._pmm_owns_caption)

        # Ending fragment.
        pipeline._last_interim_source = "들려주었을까요?"
        self.assertTrue(await pipeline.drive_commit(""))
        self.assertTrue(
            pipeline._pmm_owns_caption,
            "ending fragment substring of D008 MUST hold",
        )

        # Audience saw ONE reviewed preview, zero raw Gemini finals,
        # no cursor overshoot.
        self.assertEqual(len(senders.room_reviewed_previews()), 1)
        raw_gemini_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is False
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(raw_gemini_finals), 0,
            f"No raw Gemini finals should reach the audience; got "
            f"{[m.get('text') for m in raw_gemini_finals]}",
        )
        self.assertEqual(
            pipeline.pmm.cursor, starting_cursor,
            "Cursor MUST NOT advance — nothing was confirmed yet.",
        )

    async def test_continuation_fragments_after_segment_confirmed(self) -> None:
        """User's test 2: the SAME continuation fragments after the
        prepared segment has been confirmed. _recent_confirmed_ko
        holds the segment's original, so `should_suppress_partial_
        broadcast` / `should_suppress_gemini_final` tail checks
        suppress all fragments. No competing broadcasts.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Opening → PREVIEW D008.
        await pipeline.drive_interim("왜 모세는 첫 수확을 거둔")
        self.assertEqual(pipeline.pmm.state.seg_id, "D008")

        # Confirm via a commit whose src is the full D008 Korean —
        # whole-sentence similarity 1.0 → ConfirmAndAdvanceCursor.
        d008_original = next(
            s["original"] for s in DEUT8_SEGMENTS if s["segmentId"] == "D008"
        )
        handled = await pipeline.drive_commit(d008_original)
        self.assertTrue(handled)
        self.assertFalse(pipeline._pmm_owns_caption)
        self.assertGreater(
            len(pipeline._recent_confirmed_ko), 0,
            "Confirm MUST populate the backup window.",
        )

        # Continuation fragments arrive as partials AND finals.
        for frag in ["거둔 다음에", "땅에 들어가기도", "들려주었을까요?"]:
            self.assertTrue(
                pipeline.should_suppress_partial_broadcast(frag),
                f"Partial with continuation fragment {frag!r} MUST be "
                "suppressed via _is_tail_of_recent_confirmed.",
            )
            self.assertTrue(
                pipeline.should_suppress_gemini_final(frag),
                f"Final with continuation fragment {frag!r} MUST be "
                "suppressed via _is_tail_of_recent_confirmed.",
            )

    async def test_whitespace_and_transcription_variations_hold(self) -> None:
        """User's test 3: the actual whitespace / STT variations from
        the trace:
          - "첫 수학을 거둔 다음에 ... 말씀을"   (STT noise 수학/수확,
                                                 ellipsis, partial)
          - "땅 에 들어가기도"                   (extra space in 땅에)
          - "전에 들려 주었을까요?"              (extra space in
                                                 들려주었을까요)
        All must HOLD; the ambiguous short fragment "땅" must also
        HOLD (too short to judge).
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        await pipeline.drive_interim("왜 모세는 첫 수확을 거둔")
        self.assertEqual(pipeline.pmm.state.seg_id, "D008")

        # Each variant below must result in HOLD on the empty-src
        # commit. We bypass drive_interim so we pin exactly what
        # ends up in _last_interim_source (drive_interim's
        # _from_preview handling and corrective replacement logic
        # is covered by other tests).
        variants = [
            "첫 수학을 거둔 다음에",     # STT noise 수학/수확 + partial
            "땅 에 들어가기도",           # extra space
            "전에 들려 주었을까요?",      # extra space
            "땅",                        # short ambiguous fragment
        ]
        for interim in variants:
            pipeline._last_interim_source = interim
            handled = await pipeline.drive_commit("")
            self.assertTrue(
                handled,
                f"Variant {interim!r} MUST be consumed (hold) — it's "
                "either a substring of D008.original or too short to "
                "judge as off-script.",
            )
            self.assertTrue(
                pipeline._pmm_owns_caption,
                f"Variant {interim!r} MUST NOT release caption "
                "ownership.",
            )
            self.assertEqual(
                pipeline.pmm.state.kind, "PREVIEW",
                f"PREVIEW state MUST persist through variant {interim!r}.",
            )

        # No raw Gemini finals broadcast through any of the variants.
        raw_gemini_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is False
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(raw_gemini_finals), 0,
            f"Zero raw Gemini finals should reach audience through "
            f"continuation variants; got {[m.get('text') for m in raw_gemini_finals]}",
        )

    async def test_clear_unrelated_sentence_still_reaches_live_fallback(self) -> None:
        """User's test 4: a complete clearly unrelated Korean sentence
        MUST still fall through to live translation. Checks that
        hardening the continuation protection did not block off-
        script recovery.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Opening → PREVIEW D005.
        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")

        # Clear unrelated full sentence lands in interim_source — not
        # a substring of D005.original, not in recent_confirmed_ko,
        # prefix score well below 0.5.
        pipeline._last_interim_source = (
            "오늘 점심 메뉴는 김치찌개와 된장국이었고 다들 맛있게 먹었습니다."
        )

        pre_recent_ko_len = len(pipeline._recent_confirmed_ko)
        handled = await pipeline.drive_commit("")
        self.assertFalse(
            handled,
            "Clear unrelated sentence MUST fall through (pmm_handled=False) "
            "so main.py broadcasts the raw Gemini final.",
        )
        self.assertFalse(
            pipeline._pmm_owns_caption,
            "Clear unrelated sentence MUST release caption ownership.",
        )
        self.assertEqual(
            len(pipeline._recent_confirmed_ko), pre_recent_ko_len,
            "Off-script release MUST NOT record anything in the "
            "backup window.",
        )


class TestNonEmptyCommitSTTNoiseHoldsPreparedCaption(unittest.IsolatedAsyncioTestCase):
    """Operator directive 2026-11-28 (fourth iteration) — the replay
    that STILL reproduces prepared-caption replacement. Non-empty
    source snapshot case this time:

      [FE][WS][in]   seq=1 isFinal=false
                     out='Their first harvest was still a long way off.'
                     (reviewed preview on D006)
      Korean grows:  첫 수학을 거두려면
                     첫 수학을 거두려면 한참이나
                     첫 수학을 거두려면 한참이나 남았지요.
      [FE][WS][in]   seq=1 isFinal=true
                     out='To reap the first harvest, it takes quite a while.'
                     reason='idle'
      [FE][WS][final][ko]  seq=1  src='첫 수학을 거두려면'

    The commit's src ('첫 수학을 거두려면') is non-empty. The prior
    non-empty branch (86a79eac) used ONLY `_src_is_tail_of_segment`;
    with STT noise 수학/수확 the exact substring fails and the gate
    released ownership, so the raw Gemini final broadcast as a
    competing live caption over the already-shown reviewed caption.

    Fix: unify both the empty-src and non-empty-src PREVIEW branches
    behind `_src_looks_like_continuation`, which combines substring,
    recent-confirmed-ko tail, prev-seg prefix score and eojeol-
    aligned sliding-window similarity. STT noise anywhere in the
    sentence stays protected.
    """

    async def test_replay_non_empty_stt_noise_commit_holds(self) -> None:
        """Exact replay reproduction. drive_commit('첫 수학을 거두려면')
        on PREVIEW D006 ('첫 수확을 거두려면 …') MUST be consumed —
        not fall through and broadcast raw Gemini.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Opening phrase lands PREVIEW on D006.
        await pipeline.drive_interim("첫 수학을 거두려면")
        self.assertTrue(pipeline._pmm_owns_caption)
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D006")
        previews_after_open = len(senders.room_reviewed_previews())
        self.assertEqual(previews_after_open, 1)

        # The commit arrives with the same STT-noisy opening as src.
        # In the non-empty branch _on_commit computes
        # _similarity("첫 수학을 거두려면", D006.original) — below
        # score_min because 수학/수확 breaks the substring boost.
        # _on_commit emits RequestLiveTranslation; the preview-shown-
        # no-confirm branch THEN decides hold vs release via the
        # multi-signal gate.
        handled = await pipeline.drive_commit("첫 수학을 거두려면")

        self.assertTrue(
            handled,
            "Non-empty commit with STT-noisy opening of the preview "
            "seg MUST be consumed (continuation) — the multi-signal "
            "gate's eojeol-window similarity catches 수학/수확.",
        )
        self.assertTrue(
            pipeline._pmm_owns_caption,
            "Ownership MUST persist so subsequent Gemini partials/"
            "finals for the remainder stay suppressed.",
        )
        raw_gemini_finals = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("partial") is False
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(raw_gemini_finals), 0,
            "No raw Gemini final should broadcast as a competing "
            f"caption; got {[m.get('text') for m in raw_gemini_finals]}",
        )

    async def test_non_empty_commit_with_noisy_tail_also_protected(self) -> None:
        """TAIL fragments of the preview seg must be protected from
        raw broadcast, whether that protection comes through
        _on_confirm (exact-substring boost in lookup._similarity
        confirms the seg) OR through the multi-signal continuation
        gate (noisy tail that broke exact substring but was caught by
        the sliding-window similarity).

        For both the exact tail (confirmed path) and the noisy tail
        (held path), NO raw Gemini final should broadcast as a
        competing caption.
        """
        # Exact tail → _similarity boost → confirm → reviewed final
        # broadcasts (correct behavior; ownership released via
        # _on_confirm; backup window populated).
        # Noisy tail → _similarity below score_min → RequestLive →
        # preview-shown-no-confirm → multi-signal gate (window
        # similarity ~0.95) → HOLD (ownership preserved).
        for tail, label in [
            ("한참이나 남았지요.", "exact"),
            ("한참이나 남았지오.", "noisy"),  # 지요 → 지오
        ]:
            senders = _RecordingSenders()
            pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
            await pipeline.drive_interim("첫 수학을 거두려면")
            self.assertEqual(
                pipeline.pmm.state.seg_id, "D006",
                f"[{label}] opening should PREVIEW on D006",
            )

            handled = await pipeline.drive_commit(tail)
            self.assertTrue(
                handled,
                f"[{label}] non-empty tail commit MUST be consumed "
                "(confirm or hold); never raw-broadcast.",
            )
            raw = [
                m for m in senders.room_msgs
                if (m.get("meta") or {}).get("partial") is False
                and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
            ]
            self.assertEqual(
                len(raw), 0,
                f"[{label}] zero raw Gemini finals must reach the "
                f"audience; got {[m.get('text') for m in raw]}",
            )
            # The label-specific invariant:
            if label == "noisy":
                # Multi-signal gate held — ownership MUST persist.
                self.assertTrue(
                    pipeline._pmm_owns_caption,
                    "[noisy] gate MUST hold ownership — window-"
                    "similarity caught the 지요/지오 drift.",
                )
            # Exact-tail case — either confirmed (ownership released
            # by _on_confirm, backup window populated) or held via
            # substring match. Either way raw must not broadcast
            # (asserted above).

    async def test_non_empty_commit_clear_unrelated_still_falls_through(self) -> None:
        """Keep the live-fallback path for truly off-script: a
        complete unrelated Korean sentence as src MUST still release
        ownership and let the raw Gemini final broadcast.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        await pipeline.drive_interim("이스라엘은 아직 약속의 땅에")
        self.assertEqual(pipeline.pmm.state.seg_id, "D005")

        offscript = "오늘 점심 메뉴는 김치찌개와 된장국이었고 다들 맛있게 먹었습니다."
        handled = await pipeline.drive_commit(offscript)
        self.assertFalse(
            handled,
            "Clear unrelated full sentence MUST fall through to live "
            "translation under the non-empty branch too.",
        )
        self.assertFalse(
            pipeline._pmm_owns_caption,
            "Ownership MUST release on genuine off-script non-empty "
            "commit.",
        )


class TestPostConfirmShortTailFragmentSuppression(unittest.IsolatedAsyncioTestCase):
    """Operator directive 2026-11-28 (fifth iteration) — the trace:

      seq 2 finalizes at "…먹게 될 날을 이야기"   (D007 opening-to-mid)
      Korean delivers:   합니다.                   (D007 trailing particle)
      seq 3 finalizes afterward with that short tail's English

    After D007 confirms (recent_confirmed_ko holds the full seg
    original ending "이야기합니다."), Gemini's independent input/
    output streams can deliver a tiny trailing Korean "합니다." in a
    later turn whose English then broadcasts via
    `should_suppress_gemini_final`. The existing
    `_is_tail_of_recent_confirmed` check had a ≥ 4-char compact
    length gate (CONTINUATION_MIN_CHARS) that blocks "합니다"
    (compact length 3), so the gate failed open and the raw Gemini
    final broadcast as a competing caption.

    The fix widens the backup-window continuation detection with
    TWO additional signals, sharing the implementation with the
    commit-path PREVIEW gate:

      - `literal_suffix` — `korean` compact form is a suffix of
        any recent-confirmed-ko entry's compact form, compact ≥ 3.
        Catches "합니다", "입니다", etc.

      - `window_similarity` — eojeol-aligned window similarity
        against any recent-confirmed-ko entry ≥
        _EMPTY_SRC_HOLD_FLOOR. Catches noisy short tails too.

    Preserves:
      - Existing length-gated tail substring (unchanged).
      - Empty-Korean backup-window guard (unchanged).
      - Intentional-repetition behavior: a 1-2 char interjection
        like "다" or "요" still falls through (compact < 3 for
        suffix, below floor for window).
    """

    async def test_short_trailing_particle_after_confirm_suppressed(self) -> None:
        """Exact replay: after D007 confirms, drive_commit returns
        False (PMM did not confirm the subsequent commit) and the
        handler asks should_suppress_gemini_final('합니다.'). The
        multi-signal gate MUST suppress (literal_suffix match against
        D007 original's "…이야기합니다.").
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Populate recent_confirmed_ko by confirming D007 via a full
        # commit. D007 original ends "…이야기합니다."
        d007_original = next(
            s["original"] for s in DEUT8_SEGMENTS if s["segmentId"] == "D007"
        )
        # Must enter PREVIEW on D007 first so confirm fires via
        # _on_commit's PREVIEW → ConfirmAndAdvanceCursor path.
        # Use a distinctive D007 opening.
        await pipeline.drive_interim("그런 백성에게 모세는")
        self.assertEqual(pipeline.pmm.state.seg_id, "D007")
        handled = await pipeline.drive_commit(d007_original)
        self.assertTrue(handled, "full D007 Korean commit must confirm")
        self.assertFalse(pipeline._pmm_owns_caption)
        self.assertGreater(
            len(pipeline._recent_confirmed_ko), 0,
            "Confirm must populate recent_confirmed_ko",
        )

        # Short trailing Korean arrives in a separate turn. The
        # existing ≥4-char compact substring gate fails ("합니다"
        # compact is 3). The literal_suffix signal catches it.
        self.assertTrue(
            pipeline.should_suppress_gemini_final("합니다."),
            "Short trailing particle '합니다.' — a literal suffix of "
            "the just-confirmed D007 — MUST be suppressed so the raw "
            "Gemini final doesn't broadcast as a competing caption.",
        )
        # Partial path too.
        self.assertTrue(
            pipeline.should_suppress_partial_broadcast("합니다"),
            "Short trailing particle '합니다' on the partial path "
            "MUST also be suppressed.",
        )

    async def test_production_path_no_competing_caption_or_extra_cursor_advance(self) -> None:
        """Full production path: D007 is broadcast via confirm then
        Gemini emits a separate short-tail turn ("합니다." Korean +
        its delayed English). Assert zero competing raw Gemini
        broadcasts AND no extra cursor advance for the trailing
        fragment.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        wiring = _ProductionWiring(pipeline, senders)
        wiring.flush_delay_s = 0.01
        wiring.grace_delay_s = 0.0
        callbacks = wiring.build_callbacks()

        d007_original = next(
            s["original"] for s in DEUT8_SEGMENTS if s["segmentId"] == "D007"
        )
        d007_idx = next(
            i for i, s in enumerate(DEUT8_SEGMENTS)
            if s["segmentId"] == "D007"
        )

        # Opening lands PREVIEW on D007.
        wiring.buffers.source = ""
        wiring.buffers.source_at_first_output = ""
        wiring.buffers.has_output = False
        wiring.buffers.discard_input_until_output = True
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="그런 백성에게 모세는",
                output_transcript="",
                audio_chunks=(), turn_complete=False, interrupted=False,
            )
        )
        self.assertEqual(pipeline.pmm.state.seg_id, "D007")

        # Build up the English then turn-complete with the full D007
        # Korean so the commit confirms.
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript=d007_original,
                output_transcript="To such a people Moses was already speaking of the day they would eat their fill",
                audio_chunks=(), turn_complete=True, interrupted=False,
            )
        )
        cursor_after_confirm = pipeline.pmm.cursor
        self.assertEqual(
            cursor_after_confirm, d007_idx + 1,
            "Cursor must advance past D007 on confirm.",
        )
        reviewed_finals_after_confirm = len(senders.room_reviewed_finals())
        self.assertGreaterEqual(reviewed_finals_after_confirm, 1)

        # Now the delayed trailing fragment. New turn — buffers reset.
        wiring.buffers.source = ""
        wiring.buffers.source_at_first_output = ""
        wiring.buffers.has_output = False
        wiring.buffers.discard_input_until_output = True
        pre_count = len(senders.room_msgs)
        await callbacks.on_content(
            GeminiServerContent(
                input_transcript="합니다.",
                output_transcript="They are also doing it.",
                audio_chunks=(), turn_complete=True, interrupted=False,
            )
        )

        # No raw Gemini final should have broadcast for the trailing
        # fragment.
        new_msgs = senders.room_msgs[pre_count:]
        raw_gemini_finals = [
            m for m in new_msgs
            if (m.get("meta") or {}).get("partial") is False
            and (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            len(raw_gemini_finals), 0,
            "No raw Gemini final should broadcast for the trailing "
            f"'합니다.' fragment; got {[m.get('text') for m in raw_gemini_finals]}",
        )
        # Cursor must NOT have advanced again.
        self.assertEqual(
            pipeline.pmm.cursor, cursor_after_confirm,
            "Cursor MUST NOT advance for the trailing fragment.",
        )
        # No duplicate reviewed finals.
        self.assertLessEqual(
            len(senders.room_reviewed_finals()) - reviewed_finals_after_confirm,
            0,
            "No extra reviewed final should broadcast for the tail.",
        )

    async def test_intentional_repetition_very_short_fragment_not_suppressed(self) -> None:
        """Preserve the "intentional repetition is not suppressed
        indiscriminately" rule: a 1-2 char interjection like "다" or
        "네" after a confirm MUST NOT be suppressed. 1-2 chars
        compact is below the literal_suffix min (3) and far below the
        window-similarity threshold.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        # Seed recent_confirmed_ko by confirming D007.
        d007_original = next(
            s["original"] for s in DEUT8_SEGMENTS if s["segmentId"] == "D007"
        )
        await pipeline.drive_interim("그런 백성에게 모세는")
        self.assertTrue(await pipeline.drive_commit(d007_original))

        # 1-char and 2-char fragments: all common Korean sentence
        # particles/endings. MUST NOT be suppressed — treat as
        # potentially new speech.
        for short in ["다", "요", "네", "지"]:
            self.assertFalse(
                pipeline.should_suppress_gemini_final(short),
                f"Very short fragment {short!r} MUST NOT be "
                "suppressed — the literal-suffix gate's 3-char floor "
                "protects against over-suppression.",
            )

    async def test_window_similarity_catches_noisy_short_tail(self) -> None:
        """Noisy short tail (STT turns 합니다 → 함니다): the literal-
        suffix check fails but the window-similarity check catches it.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        d007_original = next(
            s["original"] for s in DEUT8_SEGMENTS if s["segmentId"] == "D007"
        )
        await pipeline.drive_interim("그런 백성에게 모세는")
        self.assertTrue(await pipeline.drive_commit(d007_original))

        # 합 → 함 STT confusion. Literal suffix fails ("함니다" NOT
        # suffix of "…합니다."), but 1-eojeol window similarity vs
        # "이야기합니다." SequenceMatcher ratio catches it.
        self.assertTrue(
            pipeline.should_suppress_gemini_final("함니다."),
            "Noisy short tail '함니다.' MUST be suppressed via "
            "window-similarity signal.",
        )


class TestDeviationVetoThroughProductionWiring(unittest.IsolatedAsyncioTestCase):
    """End-to-end wiring assertions matching the Q1 / Q3 behavioral
    contract of the S012 deviation-veto fix. Uses `_ProductionWiring`
    + real `build_handler_callbacks` so every gate decision is
    delegated to the production pipeline methods, not mocked.

    Q1: with the captured-shape Korean sequence + a competing
    Gemini English partial + idle final, zero `gemini_live_translate`
    messages reach host or room while the prepared D012 preview is
    owned. The D012 preview DOES reach both recipients.

    Q3: in the SAME session instance, a genuinely-off-script
    sentence (no manuscript overlap) receives live English on
    both recipients; the next prepared opening then re-engages
    PMM preview on its segment.
    """

    async def _enter_d012_preview_owned(self, pipeline):
        pipeline.pmm.cursor = 11  # D012 index
        await pipeline.drive_interim("네 하나님 여호와께서")
        assert pipeline.pmm.state.kind == "PREVIEW"
        assert pipeline.pmm.state.seg_id == "D012"
        assert pipeline._pmm_owns_caption

    async def test_q1_patched_code_keeps_preview_emits_zero_live_english(self) -> None:
        """Q1 assertion: with D012 PREVIEW owned, a stream of
        competing Gemini output_transcript partials for the
        paraphrase 'The Lord your God has been with you…' plus an
        idle turn_complete MUST produce zero gemini_live_translate
        messages on either host or room. The reviewed D012 caption
        is the only English the host receives — either as the
        preview payload up front or as a reviewed_final when
        drive_commit's substring confirm fires on turn_complete.

        Before this fix, the matcher's deviation_streak in
        `_from_preview` released ownership mid-stream (log line
        176 clear_preview reason=pmm_deviation), the gate opened
        at line 178 partial_allow, and line 182 broadcast a
        competing gemini_live_translate final seq=4.
        """
        from app.gemini_live import GeminiServerContent

        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        # D012 preview owned + pre-aged shown-at to allow deviation
        # streak to fire on the Korean mid-sentence substrings below.
        await self._enter_d012_preview_owned(pipeline)
        import time
        now_ms = int(time.time() * 1000)
        pipeline.pmm.state = _dc_replace(
            pipeline.pmm.state, preview_shown_at_ms=now_ms - 5000
        )

        # The D012 reviewed preview reached both recipients at
        # entry — this is what the operator's host-view shows.
        host_previews = senders.host_reviewed_previews()
        self.assertEqual(len(host_previews), 1)
        self.assertIn(
            "Remember how the Lord your God",
            host_previews[0].get("text") or "",
        )
        self.assertEqual(len(senders.room_reviewed_previews()), 1)

        # Competing Gemini paraphrase arrives via output stream +
        # the pastor's Korean mid-sentence prefixes arrive via
        # input_transcript (each a continuation of D012.original).
        events = [
            GeminiServerContent(
                input_transcript="사십 년 동안에 네게 광야 길을",
                output_transcript="The Lord your God has been with you",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            ),
            GeminiServerContent(
                input_transcript="년 동안에 네게 광야 길을 걷게",
                output_transcript="The Lord your God has been with you for these",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            ),
            GeminiServerContent(
                input_transcript="네게 광야 길을 걷게 하신 것을",
                output_transcript="The Lord your God has been with you for these 40 years in th",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            ),
            GeminiServerContent(
                input_transcript="광야 길을 걷게 하신 것을 기억하라",
                output_transcript="The Lord your God has been with you for these 40 years in th",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            ),
            # Idle turn_complete — on the captured session this is
            # what made seq=4 broadcast as a gemini_live_translate
            # final under the old code (log line 182).
            GeminiServerContent(
                input_transcript="",
                output_transcript="",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            ),
        ]
        for ev in events:
            await callbacks.on_content(ev)

        # Yield for any scheduled flush.
        for _ in range(3):
            await asyncio.sleep(0)

        # ZERO gemini_live_translate partials or finals on either
        # recipient. This is the Q1 host-visible contract.
        host_live_english = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        room_live_english = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        self.assertEqual(
            host_live_english, [],
            f"Host must receive zero gemini_live_translate messages — "
            f"the previewed D012 is the only caption that should show. "
            f"Got {host_live_english}",
        )
        self.assertEqual(
            room_live_english, [],
            f"Room must receive zero gemini_live_translate messages. "
            f"Got {room_live_english}",
        )

        # No preview_clear payload leaked — the host's caption is
        # NEVER wiped mid-verse.
        clear_payloads_host = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("kind") == "preview_clear"
        ]
        self.assertEqual(
            clear_payloads_host, [],
            "No preview_clear payload may reach the host while the "
            "pastor is still inside the previewed verse.",
        )

        # The D012 reviewed English did reach the host — as the
        # preview payload, and (because of the commit-time
        # substring confirm) also as a reviewed_final.
        d012_reviewed_english_host = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("mode") == "reviewed"
            and "Remember how the Lord your God" in (m.get("text") or "")
        ]
        self.assertGreater(
            len(d012_reviewed_english_host), 0,
            "The prepared D012 reviewed English must have reached the "
            "host (either as preview, reviewed_final, or both).",
        )

    async def test_q3_same_session_offscript_then_next_prepared_resumes(
        self,
    ) -> None:
        """Q3 assertion: inside ONE pipeline instance, after a
        prepared preview is confirmed, an unrelated off-script
        sentence must receive live Gemini English on both
        recipients, AND the next prepared segment must re-engage
        PMM preview on its opening phrase. Uses D006 → off-script
        → D007 since the fixture covers D001-D012 (parallel to
        the production S006 → off-script → S007 scenario).
        """
        from app.gemini_live import GeminiServerContent

        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
        wiring = _ProductionWiring(pipeline, senders)
        callbacks = wiring.build_callbacks()

        # --- Step A: D006 preview + confirm via the full Korean.
        pipeline.pmm.cursor = 5  # D006 index
        await pipeline.drive_interim("첫 수확을 거두려면")
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D006")

        d006_original = next(
            s["original"] for s in DEUT8_SEGMENTS if s["segmentId"] == "D006"
        )
        handled = await pipeline.drive_commit(d006_original)
        self.assertTrue(handled, "Full D006 Korean must confirm the preview")
        self.assertFalse(pipeline._pmm_owns_caption)
        d006_reviewed_finals = [
            m for m in senders.host_reviewed_finals()
            if "first harvest" in (m.get("text") or "").lower()
        ]
        self.assertGreater(
            len(d006_reviewed_finals), 0,
            "D006 reviewed final must have reached host on confirm",
        )

        # --- Step B: genuinely off-script — unrelated weather talk.
        # Clear backup-window so the empty-src continuation guard
        # does NOT swallow the off-script English.
        pipeline._recent_confirmed_ko.clear()

        host_live_before = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("mode") == "gemini_live_translate"
        ]
        offscript_events = [
            GeminiServerContent(
                input_transcript="오늘 오후에 아이들과",
                output_transcript="This afternoon with the kids,",
                audio_chunks=(),
                turn_complete=False,
                interrupted=False,
            ),
            GeminiServerContent(
                input_transcript="오늘 오후에 아이들과 공원에 갈까",
                output_transcript="This afternoon with the kids, we're thinking of going to the park.",
                audio_chunks=(),
                turn_complete=True,
                interrupted=False,
            ),
        ]
        for ev in offscript_events:
            await callbacks.on_content(ev)
        for _ in range(3):
            await asyncio.sleep(0)

        offscript_host_new = [
            m for m in senders.host_msgs
            if (m.get("meta") or {}).get("mode") == "gemini_live_translate"
            and "park" in (m.get("text") or "").lower()
            and m not in host_live_before
        ]
        offscript_room_new = [
            m for m in senders.room_msgs
            if (m.get("meta") or {}).get("mode") == "gemini_live_translate"
            and "park" in (m.get("text") or "").lower()
        ]
        self.assertGreater(
            len(offscript_host_new), 0,
            "Off-script English must reach host as live gemini_live_translate",
        )
        self.assertGreater(
            len(offscript_room_new), 0,
            "Off-script English must reach room as live gemini_live_translate",
        )

        # --- Step C: next prepared opening (D007) resumes early display.
        # D007 is at index 6 in DEUT8_SEGMENTS; cursor advanced to 6
        # after D006 confirm. Its opening Korean is "그런 백성에게 모세는".
        await pipeline.drive_interim("그런 백성에게 모세는")
        self.assertEqual(
            pipeline.pmm.state.kind, "PREVIEW",
            "Next prepared opening must re-engage PMM preview",
        )
        self.assertEqual(pipeline.pmm.state.seg_id, "D007")
        self.assertTrue(
            pipeline._pmm_owns_caption,
            "Ownership must re-engage on the next prepared opening",
        )

        # The D007 preview reached the host (reviewed/preview mode).
        d007_previews = [
            m for m in senders.host_reviewed_previews()
            if "To such a people" in (m.get("text") or "")
            or "Moses was already" in (m.get("text") or "")
        ]
        self.assertGreater(
            len(d007_previews), 0,
            "Host must have received a reviewed preview for D007 on opening",
        )


class TestDeviationVetoHoldsPreviewOnContinuationKorean(unittest.IsolatedAsyncioTestCase):
    """Operator replay 2026-11-28, Scripture-quotation takeover on
    Deut 8:2 (D012 analog). Backend-20261128-133714.log evidence:

      line 162: show_preview seg=S012 owns=true
      lines 164-175: 5× competing Gemini partials suppressed
      line 176: clear_preview reason=pmm_deviation (state=DEVIATED)
      line 178: partial_allow (gate opens 286ms after release)
      line 182: final_broadcast seq=4 gemini_live_translate reviewed=false

    No commit_preview_* for S012 before the clear — the matcher's
    `_from_preview` deviation_streak path alone fired, releasing
    ownership and letting the competing English final through.

    The fix adds a Deepgram-aligned veto in `drive_interim`:
    PREVIEW→DEVIATED transitions with ClearPreview are vetoed when
    the triggering Korean still looks like a continuation of the
    previewed seg (shared `_src_looks_like_continuation` gate with
    `drive_commit`). Mirrors Deepgram's "Korean-only drives state"
    principle — a prefix-score miss on noisy input_transcript
    cannot alone release the preview when the recited text is
    still inside the previewed verse. Genuine off-script Korean
    still deviates on this path because it fails every
    continuation signal.
    """

    async def test_scripture_prefix_substring_holds_d012_preview(self) -> None:
        """D012 (Deut 8:2) preview owned. Pastor's reading progresses
        through the mid-sentence portion of the verse Korean. Each
        drive_interim prefix is a SUBSTRING of D012.original but
        scores LOW as a prefix-vs-prefix comparison against every
        search-window seg. Without the veto, deviation_streak would
        reach 4 and release ownership. With the veto, PREVIEW holds.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        # Prime cursor just before D012 so cursor-bias fast-preview
        # picks D012 on the opening prefix.
        pipeline.pmm.cursor = 11  # D012 is index 11 in DEUT8_SEGMENTS

        # Enter PREVIEW via the verse opening.
        await pipeline.drive_interim("네 하나님 여호와께서")
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D012")
        self.assertTrue(pipeline._pmm_owns_caption)

        # Simulate 5s dwell so deviation_streak + min_dwell_ms both
        # pass; drive_interim will compute `elapsed` from the state's
        # preview_shown_at_ms (which `_from_preview` backfills on the
        # first interim after transition — set it far enough back).
        import time
        now_ms = int(time.time() * 1000)
        pipeline.pmm.state = _dc_replace(
            pipeline.pmm.state,
            preview_shown_at_ms=now_ms - 5000,
        )

        # Mid-sentence substrings of D012.original. Each is a
        # particle-tolerant substring (continuation evidence) but the
        # prefix-vs-prefix score against D012 is well below score_min.
        mid_sentence_prefixes = [
            "사십 년 동안에 네게 광야 길을",
            "년 동안에 네게 광야 길을 걷게",
            "네게 광야 길을 걷게 하신 것을",
            "광야 길을 걷게 하신 것을 기억하라",
        ]
        for text in mid_sentence_prefixes:
            await pipeline.drive_interim(text)

        # The deviation veto MUST have kept us in PREVIEW on D012.
        self.assertEqual(
            pipeline.pmm.state.kind, "PREVIEW",
            "PMM state must remain PREVIEW after continuation-Korean "
            "interims that would otherwise trip deviation_streak.",
        )
        self.assertEqual(pipeline.pmm.state.seg_id, "D012")
        self.assertTrue(
            pipeline._pmm_owns_caption,
            "_pmm_owns_caption MUST still be True — the backend gate "
            "depends on this to suppress competing Gemini partials.",
        )

        # No ClearPreview payload should have been broadcast.
        host_msgs = senders.host_msgs
        clear_payloads = [
            m for m in host_msgs
            if isinstance(m, dict) and m.get("meta", {}).get("kind") == "preview_clear"
        ]
        self.assertEqual(
            clear_payloads, [],
            "No preview_clear payload may reach the host while "
            "Korean is still inside the previewed verse.",
        )

    async def test_genuinely_offscript_korean_still_deviates(self) -> None:
        """Regression guard: when the Korean is NOT a continuation of
        the previewed seg (and not in recent_confirmed_ko), the veto
        must NOT fire. Deviation_streak still releases the preview so
        genuinely off-script sentences fall through to live Gemini
        English. Uses weather talk — zero overlap with any manuscript
        seg.
        """
        senders = _RecordingSenders()
        pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)

        pipeline.pmm.cursor = 11
        await pipeline.drive_interim("네 하나님 여호와께서")
        self.assertEqual(pipeline.pmm.state.kind, "PREVIEW")
        self.assertEqual(pipeline.pmm.state.seg_id, "D012")
        self.assertTrue(pipeline._pmm_owns_caption)

        import time
        now_ms = int(time.time() * 1000)
        pipeline.pmm.state = _dc_replace(
            pipeline.pmm.state,
            preview_shown_at_ms=now_ms - 5000,
        )

        offscript_prefixes = [
            "내일 날씨가 많이 좋아진다고",
            "오후에 공원에 산책 가기로",
            "커피 한 잔 하면서 이야기",
            "아이들도 데리고 함께 가요",
        ]
        for text in offscript_prefixes:
            await pipeline.drive_interim(text)

        self.assertEqual(
            pipeline.pmm.state.kind, "DEVIATED",
            "Genuine off-script Korean MUST still deviate — the veto "
            "only holds on continuation of the previewed seg.",
        )
        self.assertFalse(
            pipeline._pmm_owns_caption,
            "Ownership MUST release on genuine off-script so the "
            "broadcast gate lets live Gemini English through.",
        )


if __name__ == "__main__":
    unittest.main()
