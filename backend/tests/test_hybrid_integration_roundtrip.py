"""Integration test — real hybrid callbacks, mocked providers.

Drives the full S097-prepared → suppressed-Gemini-paraphrase →
idle-flush → confirm → spontaneous-group-photo sequence through:

  * A real `HybridSession` with mock `send_to_producer` and
    `broadcast_to_room` that capture every outbound message.
  * The real `build_handler_callbacks` from `app.gemini_live` — the
    SAME factory the production handler in main.py calls.
  * A `_commit_output` and `_flush_if_idle` pair that are a byte-for-
    byte copy of main.py:6017-6080 (their behavior is what we're
    verifying).

Every assertion is driven by what the test captures the backend
publishing to the room. The captures are then handed to the listener
replay for pixel-level Q3 verification.

The test is gated on the fix: it FAILS on origin/main (AttributeError
in `_commit_output` prevents the taint-clear path, so the spontaneous
Gemini broadcast never leaves the backend) and PASSES on the fix
branch.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import types
import unittest
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional
from unittest.mock import MagicMock

# Test-only workaround: the hybrid module's transitive import chain
# reaches openpyxl via app.sermon_review.xlsx_export; the local venv
# has an openpyxl/numpy ABI mismatch unrelated to this fix. Stub the
# xlsx_export module so HybridSession's import succeeds. CI does not
# trip this — its venv has a clean openpyxl.
# Attempt to satisfy openpyxl's numpy dep when the venv's numpy is
# corrupted (missing __init__.py). openpyxl.compat.numbers only
# references `numpy.short`, `numpy.ushort`, `numpy.uint8` ... so
# a stub that supplies those names is enough.
if "numpy" in sys.modules and getattr(sys.modules["numpy"], "short", None) is None:
    for _attr in (
        "short", "ushort", "intc", "uintc", "intp", "uintp",
        "uint8", "uint16", "uint32", "uint64",
        "int8", "int16", "int32", "int64",
        "float16", "float32", "float64",
        "bool_", "floating", "integer",
    ):
        if not hasattr(sys.modules["numpy"], _attr):
            setattr(sys.modules["numpy"], _attr, type(_attr, (), {}))

try:
    import openpyxl  # noqa: F401
    _openpyxl_ok = True
except Exception:
    _openpyxl_ok = False

if not _openpyxl_ok:
    # Local venv has a numpy/openpyxl ABI mismatch unrelated to this
    # fix. Stub the entire app.sermon_review package so its transitive
    # openpyxl import never runs. CI's venv has a working openpyxl, so
    # this block is a no-op there.
    _sr = types.ModuleType("app.sermon_review")
    _lookup = types.ModuleType("app.sermon_review.lookup")

    def _get_reviewed_text(*_a: Any, **_k: Any) -> Optional[str]:  # type: ignore[type-arg]
        return None

    _lookup.get_reviewed_text = _get_reviewed_text
    _lookup.ReviewedLookupKey = object
    _lookup.DEFAULT_THRESHOLD = 0.84
    _lookup.find_unique_segment_for_prefix = lambda *_a, **_k: None
    _lookup.get_reviewed_text_from_segments = lambda *_a, **_k: None
    _lookup.score_prefix_against_segments = lambda *_a, **_k: []

    _pmm = types.ModuleType("app.sermon_review.progressive_matcher")
    for _n in (
        "ClearPreview", "CommitEvent", "ConfirmAndAdvanceCursor",
        "InterimEvent", "ReplacePreview", "RequestLiveTranslation",
        "ShowPreview", "ProgressiveManuscriptMatcher",
    ):
        setattr(_pmm, _n, type(_n, (), {}))
    _pmm.advance = lambda *_a, **_k: []

    _rs = types.ModuleType("app.sermon_review.room_state")
    _rs.ProgressiveMatcherRoomState = type("ProgressiveMatcherRoomState", (), {})

    sys.modules["app.sermon_review"] = _sr
    sys.modules["app.sermon_review.lookup"] = _lookup
    sys.modules["app.sermon_review.progressive_matcher"] = _pmm
    sys.modules["app.sermon_review.room_state"] = _rs

from app.gemini_live import (
    GeminiServerContent,
    HandlerBuffers,
    build_handler_callbacks,
)
from app.hybrid_deepgram_gemini import HybridSession


# ---------- helpers ---------------------------------------------------


@dataclass
class CapturedBroadcast:
    role: str  # "producer" or "room"
    kind: str  # "new" or "legacy" shape
    payload: dict[str, Any] = field(default_factory=dict)


class _NullTracer:
    enabled = False


class _StubGeminiPipeline:
    """A no-op gemini pipeline. The hybrid handler calls
    `gemini_pipeline.drive_commit(src_text)` from _commit_output; under
    advance_matcher=False, this is a documented no-op."""

    async def drive_commit(self, _src_text: str) -> None:
        return None

    def should_suppress_partial_broadcast(self, _ko: str) -> bool:
        return False

    def should_suppress_gemini_final(self, _ko: str) -> bool:
        return False

    def maybe_remember_suppressed_broadcast(self, *_a, **_k) -> None:
        return None


# ---------- main test fixture -----------------------------------------


class HybridRoundtrip:
    """Builds the real callback bundle + a `_commit_output`/`_flush_if_idle`
    pair that mirrors main.py:6017-6080 exactly. Captures every message
    the backend tries to publish.
    """

    def __init__(self, pmm_enabled: bool = True) -> None:
        self.captures: list[CapturedBroadcast] = []
        self.flush_task: Optional[asyncio.Task] = None
        self._buffers = HandlerBuffers()
        self._pipeline = _StubGeminiPipeline()
        self._pmm_enabled = pmm_enabled

        async def _send_to_producer(message: dict[str, Any]) -> None:
            self._classify(message, role="producer")

        async def _broadcast_to_room(message: dict[str, Any]) -> None:
            self._classify(message, role="room")

        self.hybrid = HybridSession(
            org_id="ark",
            room_id="room_test",
            service_key="sun-11am",
            church_slug="ark",
            src_lang_full="Korean",
            tgt_lang_full="English",
            pmm_room_state=MagicMock(enabled=pmm_enabled),
            send_to_producer=_send_to_producer,
            broadcast_to_room=_broadcast_to_room,
        )

        async def _broadcast_gemini_english(
            text: str,
            *,
            partial: bool,
            src_text: str = "",
            finalization_reason: Optional[str] = None,
        ) -> None:
            """Mirror of main.py's inner _broadcast_gemini_english.
            This is the function `_commit_output` calls to publish a
            Gemini final. Must go through the suppression gate AND
            through publish_english so our capture sees the same
            message the production backend would emit."""
            clean = (text or "").strip()
            if not clean:
                return
            preview_suppress_reason = self.hybrid.gemini_turn_should_suppress()
            if preview_suppress_reason is not None:
                self.hybrid.mark_gemini_turn_tainted()
                return
            await self.hybrid.publish_english(
                clean,
                partial=partial,
                src_text=(src_text or "").strip(),
                mode="realtime" if partial else "live",
                provider="gemini",
            )

        self._broadcast_gemini_english = _broadcast_gemini_english

        async def _commit_output(reason: str) -> None:
            """BYTE-FOR-BYTE mirror of main.py:6017-6050."""
            text = self._buffers.output.strip()
            if not text:
                return
            src_text = self._buffers.source_at_first_output.strip()
            self._buffers.output = ""
            self._buffers.source = ""
            self._buffers.source_at_first_output = ""
            self._buffers.has_output = False
            self._buffers.discard_input_until_output = True
            current_task = asyncio.current_task()
            if (
                self.flush_task
                and self.flush_task is not current_task
                and not self.flush_task.done()
            ):
                self.flush_task.cancel()
            self.flush_task = None
            await self._pipeline.drive_commit(src_text)
            await self._broadcast_gemini_english(
                text,
                partial=False,
                src_text=src_text,
                finalization_reason=reason,
            )
            self.hybrid.clear_gemini_turn_taint()

        self._commit_output = _commit_output

        def _schedule_idle_flush(delay: Optional[float] = None) -> None:
            """Mirror of main.py:6052-6080, but with the `grace_delay`
            path skipped — tests drive the flush explicitly."""
            if self.flush_task and not self.flush_task.done():
                self.flush_task.cancel()
            # real handler sleeps IDLE_FLUSH_MS; tests invoke
            # `trigger_idle_flush` directly to avoid real-time waits.

        self._dispatch = build_handler_callbacks(
            self._buffers,
            send_to_producer=_send_to_producer,
            broadcast_translation=lambda text, partial, src: self._broadcast_gemini_english(
                text, partial=partial, src_text=src
            ),
            broadcast_audio=self._noop_audio,
            commit_output=_commit_output,
            on_interrupted=self._noop_interrupted,
            is_closed=lambda: False,
            schedule_idle_flush=_schedule_idle_flush,
        )

    async def _noop_audio(self, _data: str) -> None:
        return None

    def _noop_interrupted(self) -> None:
        return None

    def _classify(self, message: dict[str, Any], *, role: str) -> None:
        kind = "legacy" if message.get("type") == "translation" else "new"
        self.captures.append(CapturedBroadcast(role=role, kind=kind, payload=message))

    async def feed(self, content: GeminiServerContent) -> None:
        await self._dispatch.on_content(content)

    async def trigger_idle_flush(self) -> None:
        """Run `_commit_output("idle")` inside an asyncio.Task that
        mirrors the real `_flush_if_idle` wrapper — including the fact
        that it catches ONLY `CancelledError`, so the AttributeError
        from an unpatched `_commit_output` propagates and the task dies
        silently. We await the task and check its exception explicitly
        so the test captures the exact production failure mode."""
        async def _flush_if_idle() -> None:
            try:
                await self._commit_output("idle")
            except asyncio.CancelledError:
                pass

        task = asyncio.create_task(_flush_if_idle())
        await task
        # If the task died on an exception, re-raise it here so the
        # test can observe it (mirrors `Task exception was never
        # retrieved` but retrievable in the test context).
        if task.exception() is not None:
            raise task.exception()

    def room_broadcasts(
        self,
        *,
        kind: Optional[str] = None,
        mode: Optional[str] = None,
        seg_id: Optional[str] = None,
    ) -> list[CapturedBroadcast]:
        results = [c for c in self.captures if c.role == "room"]
        if kind is not None:
            results = [c for c in results if c.kind == kind]
        if mode is not None:
            results = [
                c for c in results
                if (c.payload.get("meta") or {}).get("mode") == mode
            ]
        if seg_id is not None:
            results = [
                c for c in results
                if (c.payload.get("meta") or {}).get("reviewed_segment_id") == seg_id
            ]
        return results


# ---------- Q1: full sequence --------------------------------------------


class HybridRoundtripTests(unittest.IsolatedAsyncioTestCase):

    async def test_full_sequence_prepared_then_spontaneous(self) -> None:
        """The full real-mic sequence from room_f629e105e06f.

        Phase 1: Gemini partial arrives BEFORE PMM matches (should
                 publish — Deepgram's preview hasn't fired yet).
        Phase 2: Deepgram's PMM matches S097; the reviewed preview is
                 published via the Deepgram leg (hybrid.note_preview_shown
                 + publish_english with mode=reviewed).
        Phase 3: Gemini partial arrives DURING preview (must suppress and
                 taint the turn).
        Phase 4: Idle flush fires (triggers _commit_output). The commit
                 broadcast is suppressed by preview_active_for_seg:S097,
                 THEN taint is cleared. On unpatched code, _commit_output
                 raises AttributeError BEFORE reaching clear_taint.
        Phase 5: Deepgram confirms S097 (preview cleared, taint already
                 cleared in Phase 4).
        Phase 6: Gemini partial for the pastor's spontaneous "group
                 photo" sentence — MUST publish. On unpatched code,
                 taint is still set → suppressed → viewer silent.
        """
        rt = HybridRoundtrip()

        # ---- Phase 1: Gemini pre-match partial ----
        await rt.feed(GeminiServerContent(
            input_transcript="이제 앞에서 살펴본 스데반 과",
            output_transcript="Now, let's look at Stephen, whom we just",
            audio_chunks=(),
            turn_complete=False,
            interrupted=False,
        ))

        # ---- Phase 2: Deepgram publishes S097 preview ----
        rt.hybrid.note_preview_shown("S097")
        await rt.hybrid.publish_english(
            "Do you see Stephen and Jesus a little differently now?",
            partial=False,
            src_text="예수님의 모습이 조금 다르게",
            mode="reviewed",
            meta_extra={"kind": "preview"},
            reviewed_segment_id="S097",
            provider="deepgram",
        )

        # ---- Phase 3: Gemini partial during preview (must suppress) ----
        await rt.feed(GeminiServerContent(
            input_transcript="예수님의 모습이 조금 다르게 보이지 않으십니까?",
            output_transcript="Now, let's look at Stephen, whom we just discussed, and Jesus",
            audio_chunks=(),
            turn_complete=False,
            interrupted=False,
        ))

        # ---- Phase 4: idle flush ----
        # Here is the entire reason PR #60 exists: on origin/main this
        # raises AttributeError on `source_at_first_output` and dies
        # before `clear_gemini_turn_taint()` runs.
        await rt.trigger_idle_flush()

        # After idle flush:
        #   * hybrid.gemini_turn_tainted_by_preview MUST be False
        #   * No Gemini final reached the room (the commit broadcast
        #     was suppressed by preview_active_for_seg:S097).
        self.assertFalse(
            rt.hybrid.gemini_turn_tainted_by_preview,
            "After _commit_output, taint MUST be cleared. If it stayed "
            "True, the subsequent spontaneous Gemini turn will be "
            "suppressed with reason=preview_tainted_turn.",
        )

        # ---- Phase 5: Deepgram confirms S097 ----
        rt.hybrid.note_confirmed("S097")
        self.assertIsNone(rt.hybrid.preview_active_seg_id)

        # ---- Phase 6: spontaneous Gemini turn (new group-photo) ----
        await rt.feed(GeminiServerContent(
            input_transcript="오늘은 예배가 끝나고 다 같이 사진을 찍겠습니다",
            output_transcript="Today, after the service, let us take a group photo together.",
            audio_chunks=(),
            turn_complete=True,  # drives commit_output
            interrupted=False,
        ))

        # ---- Assertions on what the room actually received ----
        reviewed = rt.room_broadcasts(mode="reviewed", seg_id="S097", kind="new")
        self.assertEqual(
            len(reviewed), 1,
            f"S097 reviewed preview must reach the room exactly once; "
            f"got {len(reviewed)}.",
        )
        self.assertEqual(
            reviewed[0].payload["text"],
            "Do you see Stephen and Jesus a little differently now?",
        )

        spontaneous = [
            c for c in rt.room_broadcasts(kind="new")
            if "group photo" in (c.payload.get("text") or "")
            or "take a group" in (c.payload.get("text") or "")
        ]
        self.assertGreaterEqual(
            len(spontaneous), 1,
            "The spontaneous group-photo Gemini caption MUST reach the "
            "room. If this is 0, the taint-never-cleared bug is still "
            "present and viewers will see no English for off-script "
            "Korean after any PMM-matched preview.",
        )
        self.assertIn("after the service", spontaneous[-1].payload["text"])

        # ---- Hand captures to the listener replay harness ----
        # Write the captured room broadcasts out so the replay script
        # (q3_fix_flow_replay.mjs) can feed the EXACT frames the backend
        # emitted. This replaces the hand-constructed fixtures in the
        # previous replay.
        out_path = os.environ.get("HYBRID_ROUNDTRIP_OUT")
        if out_path:
            with open(out_path, "w", encoding="utf-8") as fh:
                json.dump(
                    [
                        {"role": c.role, "kind": c.kind, "payload": c.payload}
                        for c in rt.captures
                    ],
                    fh,
                    ensure_ascii=False,
                    indent=2,
                )


# ---------- Q2: Korean-source contract ----------------------------------


class HybridKoreanPairingTests(unittest.IsolatedAsyncioTestCase):

    async def test_source_at_first_output_when_next_korean_arrives_early(self) -> None:
        """When Korean for sentence B arrives BEFORE Gemini finishes
        the English for sentence A, the final Gemini caption must NOT
        pair A's English with A+B's merged Korean (which the plain
        `buffers.source` would carry). The field `source_at_first_output`
        is the local tree's answer: snapshot the Korean at the moment
        English production starts, and freeze it until commit.

        PR #60's minimal patch initializes the field but does not
        populate it, so this test documents what source the viewer
        actually sees. Whether it's "" (safe-but-empty) or the correct
        Korean A (snapshot semantics) is the Q2 decision point.
        """
        rt = HybridRoundtrip()

        # Korean for sentence A arrives first.
        await rt.feed(GeminiServerContent(
            input_transcript="이제 앞에서 살펴본 스데반",
            output_transcript="",
            audio_chunks=(),
            turn_complete=False,
            interrupted=False,
        ))

        # First English output for sentence A arrives. This is the
        # snapshot moment in the local tree.
        await rt.feed(GeminiServerContent(
            input_transcript="",
            output_transcript="Now, let's look at",
            audio_chunks=(),
            turn_complete=False,
            interrupted=False,
        ))

        # Korean for sentence B arrives WHILE A's English is still in
        # flight. In the local tree the snapshot is frozen; the field
        # must not pick up B.
        await rt.feed(GeminiServerContent(
            input_transcript="오늘은 예배가 끝나고",
            output_transcript="",
            audio_chunks=(),
            turn_complete=False,
            interrupted=False,
        ))

        # Trigger the idle flush — _commit_output reads
        # source_at_first_output and emits the Gemini final with it.
        await rt.trigger_idle_flush()

        # Find the Gemini final emitted by _commit_output.
        gemini_finals = [
            c for c in rt.room_broadcasts(kind="new")
            if (c.payload.get("meta") or {}).get("mode") == "live"
            and not (c.payload.get("meta") or {}).get("partial")
        ]
        self.assertGreaterEqual(
            len(gemini_finals), 1,
            "Expected a Gemini final from _commit_output('idle').",
        )
        src_text = gemini_finals[-1].payload["src"]["text"]

        # DANGEROUS outcome: mispairing (A's English labelled with
        # A+B's Korean).
        self.assertNotIn(
            "오늘은 예배가 끝나고", src_text,
            "Gemini final carried Korean from the NEXT sentence — "
            "mispairing. A paraphrase labelled with the wrong Korean "
            "is a correctness bug, not a cosmetic one.",
        )

        # Contract after porting the local first-output snapshot
        # behavior: the final carries the Korean source AS OF the
        # moment English production started (sentence A's Korean),
        # frozen until commit.
        self.assertIn(
            "이제 앞에서", src_text,
            f"Gemini final should carry sentence A's Korean (snapshot "
            f"taken at first output). Got: {src_text!r}. Empty-string "
            f"would mean the slots-only fix is in place but the "
            f"dispatch-side snapshot logic has not been ported.",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
