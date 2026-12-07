"""Hybrid preview-ownership suppression — the S004 2026-12-04 fix.

Exact order the operator specified:

  1. Gemini starts "Celsus"  →  must publish (no preview yet)
  2. Deepgram publishes S004 prepared PREVIEW
  3. Gemini continues "Celsus argued that…" with empty Korean source
     →  must be SUPPRESSED (preview_active_for_seg:S004)
  4. Deepgram CONFIRMS S004 (preview flag clears)
  5. Gemini sends the FINAL for that same output
     →  must STILL be SUPPRESSED (preview_tainted_turn) — confirmation
        alone must not re-admit the delayed final.

Also covered in the same test session:

  * After the Gemini turn's commit boundary, a genuinely new
    off-script Gemini translation (fresh turn, no preview) publishes.
  * The next prepared sentence's PREVIEW still fires early.

Uses the real HybridSession state machine + real matcher dispatcher
(`apply_deepgram_interim`, `apply_deepgram_commit`); a thin
`_broadcast_gemini_english_mirror` reproduces the hybrid handler's
exact decision order (preview-taint check → pipeline gates → publish).
"""
from __future__ import annotations

import asyncio
import unittest
from typing import Any, Optional

from app.gemini_pmm import GeminiPMMPipeline
from app.hybrid_deepgram_gemini import (
    HybridSession,
    apply_deepgram_commit,
    apply_deepgram_interim,
)
from app.hybrid_pub_trace import HybridPubTracer, MemorySink
from app.sermon_review.room_state import ProgressiveMatcherRoomState


# Three segments: S003 (pre-Celsus setup, confirmed before test), S004
# (the Celsus sentence being tested), S005 (the next prepared segment).
SEGMENTS: list[dict[str, Any]] = [
    {
        "segmentId": "S004",
        "order": 1,
        "original": "켈수스는 이런 취지로 물었습니다.",
        "reviewedTranslation": "What Celsus asked was, in effect, this.",
        "status": "Reviewed",
    },
    {
        "segmentId": "S005",
        "order": 2,
        "original": "정말 하나님의 아들이라면 어째서 그렇게 슬퍼하고 괴로워했으며,",
        "reviewedTranslation": "If Jesus really was the Son of God, why was he so overcome with sorrow and distress?",
        "status": "Reviewed",
    },
]


def _make_session(tracer: HybridPubTracer) -> tuple[
    HybridSession, list[dict], list[dict]
]:
    host_msgs: list[dict] = []
    room_msgs: list[dict] = []

    async def _host(msg: dict) -> None:
        host_msgs.append(msg)

    async def _room(msg: dict) -> Any:
        room_msgs.append(msg)

    pmm = ProgressiveMatcherRoomState(
        enabled=True,
        org_id="org",
        room_id="room",
        service_key="svc",
        sermon_id="sermon",
        segments=SEGMENTS,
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


def _make_gemini_pipeline(
    session: HybridSession, tracer: HybridPubTracer
) -> GeminiPMMPipeline:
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


async def _broadcast_gemini_english_mirror(
    session: HybridSession,
    pipeline: GeminiPMMPipeline,
    tracer: HybridPubTracer,
    text: str,
    *,
    partial: bool,
    src_text: str,
) -> bool:
    """Mirror of the hybrid handler's `_broadcast_gemini_english`
    (main.py). SAME decision order as the real handler so the test
    exercises the production flow end-to-end:

      1. Preview-taint check (THIS IS THE FIX).
      2. Pipeline continuation gates (unchanged).
      3. Publish via HybridSession.publish_english with provider=gemini.
    """
    clean = text.strip()
    clean_src = src_text.strip()
    if not clean:
        return False
    # (1) preview-taint check — the fix
    suppress_reason = session.gemini_turn_should_suppress()
    if suppress_reason is not None:
        session.mark_gemini_turn_tainted()
        if tracer.enabled:
            tracer.emit(
                provider="gemini",
                kind="partial" if partial else "final",
                action="suppress",
                reason=suppress_reason,
                korean=clean_src,
                english=clean,
            )
        return False
    # (2) existing pipeline gates
    if session.pmm_room_state.enabled:
        if partial:
            if pipeline.should_suppress_partial_broadcast(clean_src):
                pipeline.maybe_remember_suppressed_broadcast(
                    clean, clean_src, is_final=False
                )
                return False
        else:
            if pipeline.should_suppress_gemini_final(clean_src):
                pipeline.maybe_remember_suppressed_broadcast(
                    clean, clean_src, is_final=True
                )
                return False
    # (3) publish
    published = await session.publish_english(
        clean,
        partial=partial,
        src_text=clean_src,
        mode="gemini_live_translate",
        meta_extra={"provider": "google"},
        provider="gemini",
    )
    if published and not partial:
        pipeline.note_gemini_final_broadcast(clean_src, clean)
    return published


async def _commit_output_mirror(session: HybridSession) -> None:
    """Mirror of the hybrid handler's `_commit_output` turn-boundary
    clear. Called at turn_complete / idle flush in the real handler.
    """
    session.clear_gemini_turn_taint()


def _publishes(events: list[dict]) -> list[dict]:
    return [e for e in events if e["action"] == "publish"]


def _suppresses(events: list[dict]) -> list[dict]:
    return [e for e in events if e["action"] == "suppress"]


def _async_test(coro):
    def wrapper(self):
        asyncio.run(coro(self))

    return wrapper


class TestHybridPreviewOwnership(unittest.TestCase):
    """The exact user-specified S004 sequence + off-script + next-preview."""

    @_async_test
    async def test_s004_exact_order(self):
        sink = MemorySink()
        tracer = HybridPubTracer("s004-test", sink)
        session, _host, _room = _make_session(tracer)
        gemini = _make_gemini_pipeline(session, tracer)

        # (1) Gemini starts "Celsus" BEFORE any preview — must publish.
        ok = await _broadcast_gemini_english_mirror(
            session, gemini, tracer, "Celsus", partial=True, src_text=""
        )
        self.assertTrue(ok, "pre-preview Gemini partial must publish")

        # (2) Deepgram publishes S004 PREVIEW (drives real matcher).
        await apply_deepgram_interim(
            session, korean_text="켈수스는 이런 취지로 물었습니다"
        )

        preview_publishes = [
            e for e in _publishes(sink.events())
            if e["provider"] == "deepgram" and e["kind"] == "preview"
        ]
        self.assertTrue(
            preview_publishes,
            f"S004 preview must publish; events={sink.events()}",
        )
        self.assertEqual(preview_publishes[0]["seg_id"], "S004")
        self.assertEqual(
            session.preview_active_seg_id, "S004",
            "preview flag must be set after ShowPreview",
        )

        # (3) Gemini continues "Celsus argued that..." with empty
        #     Korean source — must be SUPPRESSED (preview_active).
        ok = await _broadcast_gemini_english_mirror(
            session, gemini, tracer,
            "Celsus argued that with this point.",
            partial=True, src_text="",
        )
        self.assertFalse(
            ok, "Gemini partial during preview must be suppressed"
        )
        self.assertTrue(
            session.gemini_turn_tainted_by_preview,
            "current Gemini turn must be tainted after suppression",
        )

        # (4) Deepgram CONFIRMS S004 — preview flag clears, but taint
        #     stays (one Gemini turn hasn't ended).
        await apply_deepgram_commit(
            session, korean_text="켈수스는 이런 취지로 물었습니다."
        )
        self.assertIsNone(
            session.preview_active_seg_id,
            "preview flag clears on confirm",
        )
        self.assertTrue(
            session.gemini_turn_tainted_by_preview,
            "Gemini turn taint MUST persist across confirm boundary",
        )

        # (5) Gemini sends the FINAL for that same output — must STILL
        #     be suppressed. Confirmation alone must not re-admit.
        ok = await _broadcast_gemini_english_mirror(
            session, gemini, tracer,
            "Celsus argued that with this point.",
            partial=False, src_text="",
        )
        self.assertFalse(
            ok,
            "Gemini final within tainted turn must be suppressed even "
            "after Deepgram confirmed the segment",
        )

        # Confirm the trace recorded both suppressions with the right
        # reasons — partial during preview, then final after confirm.
        suppresses = [
            e for e in _suppresses(sink.events())
            if e["provider"] == "gemini"
            and e["action"] == "suppress"
            and e["reason"].startswith(("preview_active_for_seg:", "preview_tainted_turn"))
        ]
        reasons = [e["reason"] for e in suppresses]
        self.assertIn("preview_active_for_seg:S004", reasons)
        self.assertIn("preview_tainted_turn", reasons)

        # ---- off-script preservation + next preview -----------------
        # Gemini turn boundary: commit fires → clear taint.
        await _commit_output_mirror(session)
        self.assertFalse(
            session.gemini_turn_tainted_by_preview,
            "turn boundary must clear taint",
        )

        # Genuinely new off-script Gemini (not in SEGMENTS) — must publish.
        ok = await _broadcast_gemini_english_mirror(
            session, gemini, tracer,
            "And by the way, let me add a thought.",
            partial=False,
            src_text="그런데 한 가지 덧붙여 말씀드릴게요.",
        )
        self.assertTrue(
            ok,
            "fresh off-script Gemini final (no preview, no match in "
            "recent_confirmed) must publish — preserves the hybrid's "
            "whole point of carrying off-script material",
        )

        # Next prepared segment (S005) PREVIEW still fires early.
        await apply_deepgram_interim(
            session,
            korean_text="정말 하나님의 아들이라면 어째서 그렇게 슬퍼하고 괴로워했으며",
        )
        s005_previews = [
            e for e in _publishes(sink.events())
            if e["provider"] == "deepgram"
            and e["kind"] == "preview"
            and e["seg_id"] == "S005"
        ]
        self.assertTrue(
            s005_previews,
            "S005 preview must still fire — the fix must not disable "
            "the early-prepared-display path",
        )

    @_async_test
    async def test_clear_preview_releases_future_turns_only(self):
        """Deviation (PMMClearPreview) clears the preview flag; the
        CURRENT tainted turn stays tainted until its own commit.
        """
        sink = MemorySink()
        tracer = HybridPubTracer("clear-test", sink)
        session, _host, _room = _make_session(tracer)
        gemini = _make_gemini_pipeline(session, tracer)

        # Simulate a preview being shown via the public helper.
        session.note_preview_shown("S004")
        # Gemini broadcast during preview → taints the turn.
        await _broadcast_gemini_english_mirror(
            session, gemini, tracer,
            "something", partial=True, src_text="",
        )
        self.assertTrue(session.gemini_turn_tainted_by_preview)

        # Preview cleared by deviation.
        session.note_preview_cleared()
        self.assertIsNone(session.preview_active_seg_id)
        self.assertTrue(
            session.gemini_turn_tainted_by_preview,
            "ClearPreview must NOT retroactively re-admit the "
            "currently-tainted Gemini turn; it only frees future turns.",
        )

        # Same tainted turn — still suppressed.
        ok = await _broadcast_gemini_english_mirror(
            session, gemini, tracer,
            "more of the same", partial=False, src_text="",
        )
        self.assertFalse(ok)

        # Turn boundary → taint cleared.
        await _commit_output_mirror(session)
        self.assertFalse(session.gemini_turn_tainted_by_preview)

        # Fresh turn after deviation → eligible.
        ok = await _broadcast_gemini_english_mirror(
            session, gemini, tracer,
            "A fresh observation.",
            partial=True,
            src_text="새로운 생각.",
        )
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
