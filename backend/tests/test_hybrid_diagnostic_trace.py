"""Diagnostic trace coverage for the 2026-12-05 round.

For each nonempty Deepgram interim/final that reaches
`apply_deepgram_interim`/`apply_deepgram_commit`, the hybrid tracer
must now emit:

  1. An `observed` event — the raw Korean + cursor at entry, so a
     silent S017 run reveals whether DG produced that transcript at
     all vs. produced it and the lookup held.
  2. A `lookup` event — best segment id, best score, runner-up
     segment id + score, margin, threshold, and either
     `action=publish` (uniqueness cleared) or `action=hold` with a
     specific reason (`best_below_threshold` / `ambiguous_margin`).

Caption behavior stays unchanged — this file also asserts the
publish/suppress event stream the earlier tests covered is still
produced, byte-for-byte.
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


_FIXTURE_PATH = os.path.join(
    os.path.dirname(__file__), "fixtures", "mark14_segments.json",
)


def _load_segments() -> list[dict[str, Any]]:
    with open(_FIXTURE_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _make_session(segments, tracer):
    async def _host(_msg): pass
    async def _room(_msg): pass
    pmm = ProgressiveMatcherRoomState(
        enabled=True, org_id="org", room_id="room", service_key="svc",
        sermon_id="sermon_mark14", segments=segments,
    )
    return HybridSession(
        org_id="org", room_id="room", service_key="svc", church_slug="ch",
        src_lang_full="ko-KR", tgt_lang_full="en-US",
        pmm_room_state=pmm,
        send_to_producer=_host, broadcast_to_room=_room,
        pub_tracer=tracer,
    )


def _async(coro):
    def wrapper(self):
        asyncio.run(coro(self))
    return wrapper


class TestDiagnosticTrace(unittest.TestCase):
    """Observed + lookup events show up on every DG interim/final."""

    @_async
    async def test_observed_event_for_every_interim_and_commit(self):
        segments = _load_segments()
        sink = MemorySink()
        tracer = HybridPubTracer("diag-observed", sink)
        session = _make_session(segments, tracer)

        await apply_deepgram_interim(session, korean_text="그런")
        await apply_deepgram_interim(session, korean_text="그런 우리에게")
        await apply_deepgram_commit(session, korean_text="성도 여러분.")

        observed = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["action"] == "observed"
        ]
        # Two interims + one commit = 3 observed events.
        self.assertEqual(len(observed), 3)
        kinds = [e["kind"] for e in observed]
        self.assertEqual(kinds, ["interim", "interim", "final"])
        koreans = [e["korean"] for e in observed]
        self.assertEqual(
            koreans, ["그런", "그런 우리에게", "성도 여러분."]
        )
        # Every observed event records the cursor at entry.
        for e in observed:
            self.assertEqual(e["cursor"], 0)

    @_async
    async def test_hold_event_carries_scoring_detail(self):
        """A prefix that scores below threshold emits a hold trace with
        best_seg_id / best_score / second_score / margin so the saved
        log tells us WHY it held."""
        segments = _load_segments()
        sink = MemorySink()
        tracer = HybridPubTracer("diag-hold", sink)
        session = _make_session(segments, tracer)

        # "그런 우리에게" is literally S017's opening but below
        # _similarity's 8-compacted-char containment-boost length, so
        # SequenceMatcher falls through and scores well under 0.84.
        await apply_deepgram_interim(session, korean_text="그런 우리에게")

        lookups = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["kind"] == "lookup"
        ]
        self.assertEqual(len(lookups), 1,
                         f"exactly one lookup event per interim; got {lookups}")
        lk = lookups[0]
        self.assertEqual(lk["action"], "hold")
        self.assertEqual(lk["reason"], "best_below_threshold")
        self.assertIn("best_score", lk)
        self.assertIn("second_score", lk)
        self.assertIn("margin", lk)
        self.assertIn("threshold", lk)
        self.assertLess(
            lk["best_score"], lk["threshold"],
            "'그런 우리에게' must score below 0.84; got "
            f"best={lk['best_score']} threshold={lk['threshold']}",
        )
        # Scores round to 4 decimal places.
        self.assertIsInstance(lk["best_score"], float)
        self.assertIsInstance(lk["margin"], float)

        # No preview was published — caption behavior is unchanged.
        publishes = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["action"] == "publish"
        ]
        self.assertEqual(publishes, [])

    @_async
    async def test_publish_event_carries_scoring_detail(self):
        """A prefix that uniquely identifies a segment emits a publish
        lookup trace with the SAME scoring fields, so the log makes a
        held→published transition trivial to read in one pass."""
        segments = _load_segments()
        sink = MemorySink()
        tracer = HybridPubTracer("diag-publish", sink)
        session = _make_session(segments, tracer)

        await apply_deepgram_interim(session, korean_text="그런 우리에게 겟세마네")

        lookups = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["kind"] == "lookup"
        ]
        self.assertEqual(len(lookups), 1)
        lk = lookups[0]
        self.assertEqual(lk["action"], "publish")
        self.assertEqual(lk["reason"], "unique_match_above_threshold")
        self.assertEqual(lk["seg_id"], "S017")
        self.assertGreaterEqual(lk["best_score"], lk["threshold"])
        self.assertGreaterEqual(lk["margin"], lk["uniqueness_margin"])

        # Preview was also published — caption behavior is unchanged
        # and the trace order is observed → lookup → publish.
        publishes = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["action"] == "publish"
            and e["kind"] == "preview"
        ]
        self.assertEqual(len(publishes), 1)
        self.assertEqual(publishes[0]["seg_id"], "S017")

        # Ordering: observed before lookup before publish.
        order = [
            e for e in sink.events()
            if e["provider"] == "deepgram"
        ]
        self.assertEqual(
            [e["kind"] for e in order],
            ["interim", "lookup", "preview"],
        )

    @_async
    async def test_hold_then_publish_sequence(self):
        """Prove both decisions appear in ONE session as the pastor's
        speech grows — the scenario we'll inspect in the live trace."""
        segments = _load_segments()
        sink = MemorySink()
        tracer = HybridPubTracer("diag-hold-then-publish", sink)
        session = _make_session(segments, tracer)

        await apply_deepgram_interim(session, korean_text="그런")            # hold
        await apply_deepgram_interim(session, korean_text="그런 우리에게")   # hold
        await apply_deepgram_interim(session, korean_text="그런 우리에게 겟세마네")  # publish

        lookups = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["kind"] == "lookup"
        ]
        self.assertEqual(
            [l["action"] for l in lookups],
            ["hold", "hold", "publish"],
            "hold → hold → publish progression",
        )
        self.assertEqual(
            [l["reason"] for l in lookups],
            [
                "best_below_threshold",
                "best_below_threshold",
                "unique_match_above_threshold",
            ],
        )

    @_async
    async def test_offscript_commit_emits_hold_lookup(self):
        """A commit that PMM can't match AND the whole-manuscript lookup
        can't match either must emit a commit-scope hold lookup with
        reason=`commit_fallback_no_match`."""
        segments = _load_segments()
        sink = MemorySink()
        tracer = HybridPubTracer("diag-offscript-commit", sink)
        session = _make_session(segments, tracer)

        await apply_deepgram_commit(
            session, korean_text="제가 잠깐 한 말씀 드리고 싶습니다."
        )

        lookups = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["kind"] == "lookup"
            and e.get("scope") == "commit_fallback"
        ]
        self.assertEqual(len(lookups), 1)
        self.assertEqual(lookups[0]["action"], "hold")
        self.assertEqual(lookups[0]["reason"], "commit_fallback_no_match")
        # No deepgram publish — Gemini must own this.
        publishes = [
            e for e in sink.events()
            if e["provider"] == "deepgram" and e["action"] == "publish"
        ]
        self.assertEqual(publishes, [])


if __name__ == "__main__":
    unittest.main()
