"""Hybrid Deepgram + Gemini Live translation session.

A single WebSocket endpoint that opens BOTH upstream sessions and
feeds them one microphone stream:

  - Deepgram owns the progressive-manuscript-matcher cursor. Its
    Korean interims drive `pmm_advance`; on ShowPreview /
    ReplacePreview / ConfirmAndAdvanceCursor it publishes the reviewed
    English via `HybridSession.publish_english`. On
    RequestLiveTranslation it does NOTHING — spontaneous English is
    Gemini's job in this mode (the GPT text-translation fallback is
    bypassed).

  - Gemini Live drives its existing audio-in / English-out pipeline
    through `GeminiPMMPipeline` constructed with `advance_matcher=False`
    and a shared `recent_confirmed_ko` list. Its suppression gates fire
    against what Deepgram just confirmed, so Gemini's late A-tail
    English is dropped after Deepgram has moved on to B. Its reviewed-
    text lookup inside `_broadcast_translation`-equivalent is kept —
    the shared `emitted_review_text_keys` set dedups the race where
    both legs independently resolve the same reviewed segment.

Both legs publish exclusively through `HybridSession.publish_english`.
That one function is the "single publication decision" the operator
asked for: it checks shared dedup, assigns a shared sequence number,
and fans out to the host producer + room broadcast.

Handoff policy (prepared A → spontaneous B → prepared C):

  1. While Deepgram-PMM is in PREVIEW, Gemini partials are suppressed
     by the existing `should_suppress_partial_broadcast` gate reading
     the shared matcher state — same gate the standalone Gemini
     handler already uses.

  2. When Deepgram-PMM confirms A, A's Korean is appended to the
     shared `recent_confirmed_ko` list. Gemini's `_continuation_of_
     recent_confirmed` multi-signal check (tail substring / literal
     suffix / eojeol-aligned window similarity) suppresses any late
     Gemini final whose paired `source_at_first_output` is A-identified.

  3. When Gemini's paired Korean is NOT A-identified, the Gemini final
     is published — this is B's spontaneous English.

  4. When Deepgram-PMM enters PREVIEW for C, reviewed C publishes. We
     do NOT clear Gemini's `_buffers.output` on cursor advance —
     losing that would drop B's tail. Gemini's `_commit_output` on
     turn_complete still flushes B's final; if it arrives after C's
     reviewed preview the listener's existing seq-aware caption dedup
     orders them.

Irreducible ambiguity we do NOT hide:

  A single Gemini turn may span A-tail → B-start without emitting an
  intervening `turn_complete`. Gemini's `source_at_first_output` is
  taken at the moment English production STARTS, it does not
  re-snapshot across Korean sentence boundaries. If that snapshot
  reads as A-continuation, the whole chunk is dropped — losing the
  B-start contained in the same turn. If the snapshot reads as
  anything else, the whole chunk is published — potentially leaking
  A-tail English on top of reviewed A. We prefer the "A survives a
  pause" side. No phrase list, no grace timer attempts to hide this
  boundary.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from app.sermon_review.lookup import (
    DEFAULT_THRESHOLD as REVIEWED_LOOKUP_THRESHOLD,
    find_unique_segment_for_prefix,
    get_reviewed_text_from_segments,
    score_prefix_against_segments,
)

# Uniqueness margin that `find_unique_segment_for_prefix` applies —
# mirror it here so the diagnostic trace records the exact threshold
# the hold/publish decision used.
REVIEWED_LOOKUP_UNIQUENESS_MARGIN: float = 0.10
from app.sermon_review.progressive_matcher import (
    ClearPreview as PMMClearPreview,
    CommitEvent as PMMCommitEvent,
    ConfirmAndAdvanceCursor as PMMConfirmAndAdvanceCursor,
    InterimEvent as PMMInterimEvent,
    ReplacePreview as PMMReplacePreview,
    RequestLiveTranslation as PMMRequestLiveTranslation,
    ShowPreview as PMMShowPreview,
    advance as pmm_advance,
)
from app.sermon_review.room_state import ProgressiveMatcherRoomState


def _norm_ws(s: str) -> str:
    return " ".join((s or "").split())


RECENT_CONFIRMED_WINDOW_SEC: float = 6.0


@dataclass
class HybridSession:
    """Per-WS shared state for the hybrid endpoint.

    Owned by `run_hybrid_session`. Both the Deepgram leg and the
    Gemini leg hold a reference and call `publish_english` as the
    SINGLE outbound path. All dedup, seq, matcher-state live here;
    no leg owns its own copy.
    """

    org_id: str
    room_id: str
    service_key: Optional[str]
    church_slug: Optional[str]
    src_lang_full: str
    tgt_lang_full: str
    pmm_room_state: ProgressiveMatcherRoomState
    send_to_producer: Callable[[dict[str, Any]], Awaitable[None]]
    broadcast_to_room: Callable[[dict[str, Any]], Awaitable[Any]]

    # Shared outbound state (the whole point of this class).
    recent_confirmed_ko: list[tuple[float, str]] = field(default_factory=list)
    emitted_review_text_keys: set[str] = field(default_factory=set)
    emitted_review_segment_ids: set[str] = field(default_factory=set)
    seq: int = 0
    # Diagnostic counters updated by the consumer loop. Read by the
    # error-reporting code when either upstream closes prematurely so
    # the toast can say whether audio was actually reaching the
    # provider or the handler just sat there with an open socket.
    client_pcm_frames: int = 0
    dg_audio_bytes: int = 0
    dg_send_errors: int = 0
    gemini_chunks_sent: int = 0
    # Optional publish tracer. When wired by the hybrid endpoint, every
    # publish or suppression decision in this file and in the Gemini
    # pipeline records a structured event. Opt-in via
    # HYBRID_PUB_TRACE_FILE at the endpoint. Default: no-op.
    pub_tracer: Optional[Any] = None
    # ---- Preview/turn-taint state ----------------------------------
    # The hybrid design is: Deepgram's matcher publishes the reviewed
    # caption EARLY (PREVIEW) before the pastor finishes the segment;
    # Gemini must not publish a parallel paraphrase while that preview
    # is on screen, nor finish a Gemini turn that started during a
    # preview — even after the matcher confirms, because the Gemini
    # final arrives AFTER confirm and still competes with the same
    # on-screen reviewed caption. See the 2026-12-04 S004 trace.
    #
    # Two fields express the rule:
    #   preview_active_seg_id — set on ShowPreview/ReplacePreview,
    #     cleared on ClearPreview (deviation) and ConfirmAndAdvance
    #     (segment finished). A cleared flag does NOT re-admit the
    #     currently-tainted Gemini turn; it only allows the NEXT
    #     Gemini turn to publish normally.
    #   gemini_turn_tainted_by_preview — set the first time
    #     _broadcast_gemini_english fires while preview_active_seg_id
    #     is set, OR every subsequent call within the same Gemini
    #     turn. Cleared at the Gemini turn boundary (`_commit_output`
    #     in the hybrid handler, which fires on turn_complete and
    #     idle flush — the Gemini output-buffer lifecycle boundary).
    preview_active_seg_id: Optional[str] = None
    gemini_turn_tainted_by_preview: bool = False

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def record_confirmed_segment(self, korean: str) -> None:
        """Append the pastor's Korean for a just-confirmed segment to
        the shared recent-confirmed list. Used by the Deepgram leg's
        ConfirmAndAdvanceCursor handler. The Gemini leg's
        `_continuation_of_recent_confirmed` gate reads this list, so
        after Deepgram confirms A any late Gemini final whose paired
        Korean is a tail/suffix/high-window-similarity of A is dropped.

        Entries are not TTL'd here — the pipeline's check reads
        `RECENT_CONFIRMED_WINDOW_SEC` on each query. Pruning on every
        write would bound the list size; appended entries carry a
        timestamp so a long session doesn't accumulate stale rows
        beyond the usable check window.
        """
        ko = (korean or "").strip()
        if not ko:
            return
        self.recent_confirmed_ko.append((time.time(), ko))
        # Bound list growth. Entries outside the check window are
        # never read, so pruning here is cosmetic — but useful for
        # multi-hour services.
        now = time.time()
        self.recent_confirmed_ko[:] = [
            (ts, k)
            for ts, k in self.recent_confirmed_ko
            if now - ts <= RECENT_CONFIRMED_WINDOW_SEC
        ]

    # ---- Preview / Gemini-turn-taint lifecycle (one place) ---------

    def note_preview_shown(self, seg_id: str) -> None:
        """Deepgram matcher just published a reviewed PREVIEW for this
        segment. Any subsequent Gemini broadcast call enters the
        tainted lifecycle (see `gemini_turn_should_suppress` below).
        """
        self.preview_active_seg_id = seg_id
        print(f"[HYBRID-DIAG][preview-shown] seg_id={seg_id}")

    def note_preview_cleared(self) -> None:
        """Preview cleared (deviation). Future Gemini broadcasts in a
        NEW Gemini turn are eligible again; any CURRENT tainted turn
        remains tainted until its own commit — the final should still
        not reach the screen alongside whatever replaced the preview.
        """
        prev = self.preview_active_seg_id
        self.preview_active_seg_id = None
        print(f"[HYBRID-DIAG][preview-cleared] prev_seg_id={prev}")

    def note_confirmed(self, _seg_id: str) -> None:
        """Deepgram matcher confirmed the segment. The preview window
        closes (next segment's preview can register), but the
        currently-in-flight Gemini turn — tainted while the preview
        was up — stays tainted until its own commit. Confirm alone
        must NOT make the delayed Gemini final eligible again.
        """
        self.preview_active_seg_id = None
        print(f"[HYBRID-DIAG][preview-confirmed] seg_id={_seg_id}")

    def gemini_turn_should_suppress(self) -> Optional[str]:
        """Return a suppress-reason string when the current Gemini
        broadcast must be blocked, or None when it can proceed.

        Two ways a broadcast gets blocked:
          1. A preview is currently on screen (new taint, this is the
             first broadcast within the preview window).
          2. The current Gemini turn was ALREADY tainted by a preview
             earlier in the turn, and the turn hasn't committed yet.

        Case 2 catches the delayed final — Gemini's `turn_complete`
        arrives after Deepgram's confirm, so without case 2 the
        confirm would make the Gemini final eligible again.
        """
        if self.preview_active_seg_id:
            return f"preview_active_for_seg:{self.preview_active_seg_id}"
        if self.gemini_turn_tainted_by_preview:
            return "preview_tainted_turn"
        return None

    def mark_gemini_turn_tainted(self) -> None:
        """Called by the hybrid handler when a Gemini broadcast is
        about to be suppressed because of the preview rule. Persists
        across the confirm → final boundary within one Gemini turn.
        """
        already = self.gemini_turn_tainted_by_preview
        self.gemini_turn_tainted_by_preview = True
        if not already:
            print(
                f"[HYBRID-DIAG][taint-set] "
                f"active_seg_id={self.preview_active_seg_id}"
            )

    def clear_gemini_turn_taint(self) -> None:
        """Called by `_commit_output` in the hybrid handler — the
        Gemini output-buffer lifecycle boundary (turn_complete or
        idle flush). The NEXT Gemini turn starts fresh and is
        eligible to publish normally when no preview is active.
        """
        was = self.gemini_turn_tainted_by_preview
        self.gemini_turn_tainted_by_preview = False
        if was:
            print(f"[HYBRID-DIAG][taint-clear] was_tainted=True")

    async def publish_english(
        self,
        text: str,
        *,
        partial: bool,
        src_text: str,
        mode: str,
        meta_extra: Optional[dict[str, Any]] = None,
        reviewed_segment_id: Optional[str] = None,
        provider: str = "deepgram",
    ) -> bool:
        """The single publication decision. Both legs route here.

        Returns True if published, False if suppressed.

        Dedup rule: non-partial reviewed captions are keyed on the
        normalized lowercase reviewed text. A Deepgram leg that
        publishes "I am God Almighty." marks the key; a subsequent
        Gemini leg call (via its internal reviewed-text lookup) with
        the same text returns False without broadcasting. This
        matches the dedup the existing Deepgram handler already
        enforces across its PMM / interim-match / commit paths.

        Partials are NOT deduped by text — a continuing live caption
        for B may repeat prefix wording as more Korean arrives.
        """
        clean = _norm_ws(text)
        clean_src = _norm_ws(src_text)
        if not clean:
            if self.pub_tracer is not None:
                self.pub_tracer.emit(
                    provider=provider,
                    kind="preview" if partial else "final",
                    action="suppress",
                    reason="empty_english",
                    korean=clean_src,
                    seg_id=reviewed_segment_id,
                )
            return False
        reviewed_dedup_key = ""
        if not partial and mode == "reviewed":
            reviewed_dedup_key = clean.lower()
            if reviewed_dedup_key in self.emitted_review_text_keys:
                if self.pub_tracer is not None:
                    self.pub_tracer.emit(
                        provider=provider,
                        kind="final",
                        action="suppress",
                        reason="dup_reviewed_text_key",
                        korean=clean_src,
                        english=clean,
                        seg_id=reviewed_segment_id,
                    )
                return False
            if (
                reviewed_segment_id
                and reviewed_segment_id in self.emitted_review_segment_ids
            ):
                if self.pub_tracer is not None:
                    self.pub_tracer.emit(
                        provider=provider,
                        kind="final",
                        action="suppress",
                        reason="dup_reviewed_segment_id",
                        korean=clean_src,
                        english=clean,
                        seg_id=reviewed_segment_id,
                    )
                return False

        assigned_seq = self.next_seq()
        print(
            f"[HYBRID-DIAG][publish] provider={provider} "
            f"partial={partial} mode={mode} seq={assigned_seq} "
            f"seg_id={reviewed_segment_id} "
            f"en={clean[:60]!r} ko={clean_src[:60]!r}"
        )
        meta_payload: dict[str, Any] = {
            "mode": mode,
            "partial": partial,
            "segment_id": assigned_seq,
            "rev": 0,
            "seq": assigned_seq,
            "is_final": not partial,
            "source_text": clean_src,
            "source_lang": self.src_lang_full,
            "hybrid": True,
        }
        if meta_extra:
            meta_payload.update(meta_extra)
        if reviewed_segment_id:
            meta_payload["reviewed_segment_id"] = reviewed_segment_id
            meta_payload["source_version"] = "sermon-review"
        if self.org_id:
            meta_payload["org_id"] = self.org_id
        if self.room_id:
            meta_payload["room_id"] = self.room_id
        if self.service_key:
            meta_payload["service_key"] = self.service_key
        if self.church_slug:
            meta_payload["church_slug"] = self.church_slug

        live_msg_new = {
            "mode": "realtime" if partial else "live",
            "text": clean,
            "seq": assigned_seq,
            "src": {"text": clean_src, "lang": self.src_lang_full},
            "tgt": {"lang": self.tgt_lang_full},
            "meta": meta_payload.copy(),
            "orgId": self.org_id,
            "roomId": self.room_id,
        }
        live_msg_legacy = {
            "type": "translation",
            "payload": clean,
            "lang": self.tgt_lang_full,
            "meta": meta_payload.copy(),
        }

        if not partial and reviewed_dedup_key:
            self.emitted_review_text_keys.add(reviewed_dedup_key)
        if not partial and reviewed_segment_id:
            self.emitted_review_segment_ids.add(reviewed_segment_id)

        await self.send_to_producer(live_msg_new)
        await self.send_to_producer(live_msg_legacy)
        try:
            await asyncio.gather(
                self.broadcast_to_room(live_msg_new),
                self.broadcast_to_room(live_msg_legacy),
            )
        except Exception as exc:  # pragma: no cover
            print("[HYBRID][broadcast-error]", exc)
        if self.pub_tracer is not None:
            meta_kind = (meta_extra or {}).get("kind")
            if meta_kind == "preview":
                # Reviewed caption displayed before the pastor
                # finishes the segment. Always traced as "preview"
                # regardless of partial=False, because the user's
                # vocabulary separates preview (will be refined)
                # from final (committed).
                kind = "preview"
            elif partial:
                kind = "partial"
            else:
                kind = "final"
            self.pub_tracer.emit(
                provider=provider,
                kind=kind,
                action="publish",
                reason=meta_kind or mode,
                korean=clean_src,
                english=clean,
                seg_id=reviewed_segment_id,
                seq=assigned_seq,
                dests=["host", "room"],
            )
        return True

    async def publish_preview_clear(self) -> None:
        """Broadcast a matcher-level clear so the listener drops a
        previously-shown reviewed preview that is no longer current.
        Does not touch Gemini's running partial.
        """
        message = {
            "type": "translation_preview_clear",
            "seq": self.seq + 1,
            "orgId": self.org_id,
            "roomId": self.room_id,
        }
        await self.send_to_producer(message)
        try:
            await self.broadcast_to_room(message)
        except Exception as exc:  # pragma: no cover
            print("[HYBRID][preview-clear-broadcast-error]", exc)


def _find_segment(
    segments: list[dict[str, Any]], seg_id: str
) -> Optional[dict[str, Any]]:
    for seg in segments:
        if str(seg.get("segmentId") or "") == seg_id:
            return seg
    return None


def _reviewed_text_for_segment(
    segments: list[dict[str, Any]], seg_id: str
) -> str:
    seg = _find_segment(segments, seg_id)
    if not seg:
        return ""
    for key in ("reviewedTranslation", "reviewedText"):
        val = seg.get(key)
        if val and isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _segment_original(segments: list[dict[str, Any]], seg_id: str) -> str:
    seg = _find_segment(segments, seg_id)
    if not seg:
        return ""
    return str(seg.get("original") or "").strip()


async def apply_deepgram_interim(
    session: HybridSession,
    *,
    korean_text: str,
    now_ms: Optional[int] = None,
) -> None:
    """Run the matcher on a Deepgram Korean interim and publish any
    resulting reviewed preview. Pure state transition + a single
    publish — no timers, no scripture detection, no script-match.
    Those paths live in the standalone Deepgram handler; the hybrid
    endpoint intentionally keeps this leg narrow because Gemini
    handles the live-English surface.
    """
    if not session.pmm_room_state.enabled:
        return
    text = (korean_text or "").strip()
    if not text:
        return
    # Diag trace (observed). Records every nonempty DG interim that
    # entered this coroutine, so a silent-at-apply trace tells us DG
    # produced no transcript at this time rather than that scoring held.
    if session.pub_tracer is not None and session.pub_tracer.enabled:
        session.pub_tracer.emit(
            provider="deepgram", kind="interim", action="observed",
            reason="apply_deepgram_interim", korean=text,
            extra={"cursor": session.pmm_room_state.cursor},
        )
    try:
        from app.sermon_review.progressive_matcher import DEFAULT_CONFIG
    except Exception:
        return
    now_ms_val = now_ms if now_ms is not None else int(time.time() * 1000)
    prior_state = session.pmm_room_state.state
    new_state, actions = pmm_advance(
        prior_state,
        PMMInterimEvent(prefix=text, now_ms=now_ms_val),
        cursor=session.pmm_room_state.cursor,
        segments=session.pmm_room_state.segments,
        config=DEFAULT_CONFIG,
    )
    session.pmm_room_state.state = new_state
    for action in actions:
        await _dispatch_matcher_action(session, action)

    # Interim-level cursor-miss preview (2026-12-04 round 3). If PMM
    # didn't fire a preview (segment out of its window at session
    # start), ask the cursor-independent reviewed lookup whether this
    # interim UNIQUELY identifies one segment.
    produced_matcher_preview = any(
        isinstance(a, (PMMShowPreview, PMMReplacePreview)) for a in actions
    )
    if not produced_matcher_preview and session.preview_active_seg_id is None:
        # Compute scoring diagnostics BEFORE deciding — so the trace
        # shows the exact scores the hold/publish decision used.
        diag = score_prefix_against_segments(
            text, session.pmm_room_state.segments
        )
        margin = round(diag["best_score"] - diag["second_score"], 4)
        threshold_ok = diag["best_score"] >= REVIEWED_LOOKUP_THRESHOLD
        margin_ok = margin >= REVIEWED_LOOKUP_UNIQUENESS_MARGIN
        will_publish = (
            threshold_ok and margin_ok
            and diag["best_reviewed"] and diag["best_seg_id"]
        )
        hold_reason = None
        if not threshold_ok:
            hold_reason = "best_below_threshold"
        elif not margin_ok:
            hold_reason = "ambiguous_margin"
        elif not diag["best_reviewed"] or not diag["best_seg_id"]:
            hold_reason = "missing_reviewed_text_or_id"

        if session.pub_tracer is not None and session.pub_tracer.enabled:
            session.pub_tracer.emit(
                provider="deepgram", kind="lookup",
                action="publish" if will_publish else "hold",
                reason=("unique_match_above_threshold"
                        if will_publish else (hold_reason or "hold")),
                korean=text,
                seg_id=diag["best_seg_id"],
                extra={
                    "best_score": diag["best_score"],
                    "second_seg_id": diag["second_seg_id"],
                    "second_score": diag["second_score"],
                    "margin": margin,
                    "threshold": REVIEWED_LOOKUP_THRESHOLD,
                    "uniqueness_margin": REVIEWED_LOOKUP_UNIQUENESS_MARGIN,
                },
            )

        if will_publish:
            session.note_preview_shown(diag["best_seg_id"])
            await session.publish_english(
                diag["best_reviewed"],
                partial=False,
                src_text=text,
                mode="reviewed",
                meta_extra={
                    "kind": "preview",
                    "cursor_miss_fallback": True,
                },
                reviewed_segment_id=diag["best_seg_id"],
            )


async def apply_deepgram_commit(
    session: HybridSession,
    *,
    korean_text: str,
    now_ms: Optional[int] = None,
) -> None:
    """Run the matcher commit on a Deepgram final transcript. Publishes
    the reviewed English and advances the shared cursor on
    ConfirmAndAdvanceCursor. On RequestLiveTranslation the leg emits
    nothing — the Gemini leg owns spontaneous English in this mode."""
    if not session.pmm_room_state.enabled:
        return
    text = (korean_text or "").strip()
    if not text:
        return
    # Diag trace (observed) — same shape as the interim path.
    if session.pub_tracer is not None and session.pub_tracer.enabled:
        session.pub_tracer.emit(
            provider="deepgram", kind="final", action="observed",
            reason="apply_deepgram_commit", korean=text,
            extra={"cursor": session.pmm_room_state.cursor},
        )
    try:
        from app.sermon_review.progressive_matcher import DEFAULT_CONFIG
    except Exception:
        return
    now_ms_val = now_ms if now_ms is not None else int(time.time() * 1000)
    prior_state = session.pmm_room_state.state
    new_state, actions = pmm_advance(
        prior_state,
        PMMCommitEvent(full_text=text, now_ms=now_ms_val),
        cursor=session.pmm_room_state.cursor,
        segments=session.pmm_room_state.segments,
        config=DEFAULT_CONFIG,
    )
    session.pmm_room_state.state = new_state
    for action in actions:
        await _dispatch_matcher_action(session, action, commit_src=text)


async def _dispatch_matcher_action(
    session: HybridSession,
    action: Any,
    *,
    commit_src: str = "",
) -> None:
    if isinstance(action, (PMMShowPreview, PMMReplacePreview)):
        reviewed_text = (action.reviewed_text or "").strip()
        if not reviewed_text:
            return
        # Announce that a preview is on-screen for seg_id BEFORE the
        # publish. The hybrid's Gemini broadcast hook reads this field
        # on every Gemini publish attempt and suppresses + taints the
        # current Gemini turn. See HybridSession.note_preview_shown.
        session.note_preview_shown(action.seg_id)
        await session.publish_english(
            reviewed_text,
            partial=False,
            src_text=_segment_original(
                session.pmm_room_state.segments, action.seg_id
            ),
            mode="reviewed",
            meta_extra={"kind": "preview"},
            reviewed_segment_id=action.seg_id,
        )
    elif isinstance(action, PMMClearPreview):
        # Deviation. Preview flag clears; any Gemini turn already
        # tainted stays tainted until its own commit (do not reopen
        # mid-turn). The NEXT Gemini turn can publish normally.
        session.note_preview_cleared()
        await session.publish_preview_clear()
    elif isinstance(action, PMMConfirmAndAdvanceCursor):
        reviewed_text = _reviewed_text_for_segment(
            session.pmm_room_state.segments, action.seg_id
        )
        confirmed_ko = commit_src or _segment_original(
            session.pmm_room_state.segments, action.seg_id
        )
        session.record_confirmed_segment(confirmed_ko)
        # Confirm clears the preview flag so a new segment's preview
        # can register next, but the currently-in-flight Gemini turn
        # (if any) stays tainted — its delayed final must NOT reach
        # the screen alongside this confirmed reviewed caption.
        session.note_confirmed(action.seg_id)
        session.pmm_room_state.advance_cursor_to(action.seg_id)
        if reviewed_text:
            await session.publish_english(
                reviewed_text,
                partial=False,
                src_text=confirmed_ko,
                mode="reviewed",
                meta_extra={"kind": "final"},
                reviewed_segment_id=action.seg_id,
            )
        session.pmm_room_state.reset_for_next_utterance()
    elif isinstance(action, PMMRequestLiveTranslation):
        # Hybrid mode: Gemini Live owns spontaneous English. The
        # Deepgram leg does not call the GPT text-translation
        # fallback.
        #
        # EXCEPTION (2026-12-04 fix). When the pastor starts partway
        # through the manuscript, PMM's search window
        # [cursor-1, cursor+5] can't see the segment they're
        # speaking — cursor pins to 0 at session start and e.g. S017
        # is simply out of range. The standalone Deepgram+ChatGPT
        # handler masks this because its `send_translation` calls
        # `get_reviewed_text` on EVERY Deepgram final, which is
        # cursor-independent and scans the whole manuscript. The
        # hybrid had no such fallback, so a mid-sermon start showed
        # only Gemini's live paraphrase for the first sentence.
        #
        # Reuse exactly the function the baseline uses, in-memory
        # (no second Firestore round-trip — segments were cached at
        # session start). On a fuzzy hit we:
        #   * publish the reviewed FINAL via the shared publish
        #     point (so dedup + seq + host/room fanout are the
        #     same as PMM's own confirm path);
        #   * advance the cursor past the matched segment — the
        #     NEXT sentence will fall inside PMM's window and get
        #     its fast preview via the normal ShowPreview path;
        #   * record the matched Korean for Gemini's continuation
        #     gate (so Gemini's late same-sentence final is
        #     dropped);
        #   * clear preview_active_seg_id so a new preview can
        #     register — but keep any gemini_turn_tainted_by_preview
        #     intact so a Gemini turn tainted by an earlier preview
        #     still completes its suppression lifecycle.
        if session.pmm_room_state.enabled and commit_src:
            # Scoring diag emitted BEFORE deciding — same shape as the
            # interim-level trace so one scan shows every lookup that
            # ran and why it did or didn't fire.
            diag = score_prefix_against_segments(
                commit_src, session.pmm_room_state.segments
            )
            margin = round(diag["best_score"] - diag["second_score"], 4)
            match = get_reviewed_text_from_segments(
                commit_src, session.pmm_room_state.segments
            )
            will_publish = match is not None
            if session.pub_tracer is not None and session.pub_tracer.enabled:
                session.pub_tracer.emit(
                    provider="deepgram", kind="lookup",
                    action="publish" if will_publish else "hold",
                    reason=("commit_fallback_hit"
                            if will_publish
                            else "commit_fallback_no_match"),
                    korean=commit_src,
                    seg_id=diag["best_seg_id"],
                    extra={
                        "best_score": diag["best_score"],
                        "second_seg_id": diag["second_seg_id"],
                        "second_score": diag["second_score"],
                        "margin": margin,
                        "threshold": REVIEWED_LOOKUP_THRESHOLD,
                        "scope": "commit_fallback",
                    },
                )
            if will_publish:
                reviewed_text, matched_ids = match
                primary_seg_id = matched_ids[-1] if matched_ids else None
                session.record_confirmed_segment(commit_src)
                if primary_seg_id:
                    session.pmm_room_state.advance_cursor_to(primary_seg_id)
                    session.note_confirmed(primary_seg_id)
                await session.publish_english(
                    reviewed_text,
                    partial=False,
                    src_text=commit_src,
                    mode="reviewed",
                    meta_extra={"kind": "final", "cursor_miss_fallback": True},
                    reviewed_segment_id=primary_seg_id,
                )
                session.pmm_room_state.reset_for_next_utterance()
        return


def _extract_deepgram_transcript(frame: dict[str, Any]) -> tuple[str, bool, bool]:
    """Pull (transcript, is_final, speech_final) out of a Deepgram
    streaming response frame. Returns empty transcript when the frame
    carries no ASR content.

    IMPORTANT: Deepgram uses the `channel` field in two completely
    different shapes:
      * Results frames: `channel` is a DICT: `{"alternatives": [...]}`
      * VAD events (SpeechStarted, UtteranceEnd): `channel` is a LIST
        of channel indices, e.g. `[0, 1]`.

    Dispatching by `frame["type"]` first — as the standalone Deepgram
    handler does at main.py:3921-3989 — is REQUIRED. Doing `.get()` on
    the channel field without a type check blows up with
    `AttributeError: 'list' object has no attribute 'get'` the moment
    DG sends its first VAD event (observed 2026-12-04: hybrid dg-leg
    died at frame #1 whenever the first DG event was SpeechStarted;
    the surrounding `except Exception` made it look like an
    "upstream_closed" event when in fact the socket was still open).
    """
    if frame.get("type") != "Results":
        return "", False, False
    channel = frame.get("channel")
    if not isinstance(channel, dict):
        return "", False, False
    alternatives = channel.get("alternatives") or []
    if not alternatives:
        return "", False, False
    transcript = str(alternatives[0].get("transcript") or "").strip()
    is_final = bool(frame.get("is_final"))
    speech_final = bool(frame.get("speech_final"))
    return transcript, is_final, speech_final


async def run_deepgram_leg(
    session: HybridSession,
    dg_ws: Any,
) -> tuple[int, int, Optional[int], Optional[str]]:
    """Consume Deepgram responses and drive the shared matcher.

    Returns (frames_recv, transcripts_recv, close_code, close_reason)
    so the handler can surface a useful error message when DG closes
    without ever producing a transcript (the most common silent-failure
    mode of the previous version).

    Intentionally thin: interim transcripts → `apply_deepgram_interim`;
    final transcripts → `apply_deepgram_commit`. The standalone
    Deepgram handler's richer commit-flow heuristics (CJK holds,
    extension-after-commit, punctuation dedup, scripture detection,
    script-match) are not replicated here because Gemini owns live
    English in this mode; the matcher's own confirmation logic is
    enough to drive reviewed display.

    Also emits `stt.partial` frames to the host producer on every
    transcript so the host console's "what you just said" strip
    updates as the operator speaks — the exact same host-feedback
    channel the standalone Deepgram handler uses (main.py:4019).
    Without this, hybrid mode looks dead whenever Gemini happens to
    be slow or quiet, because the matcher alone only publishes on
    PREVIEW / CONFIRM.
    """
    print("[HYBRID][dg-leg] started")
    frames_recv = 0
    transcripts_recv = 0
    first_frames_raw: list[str] = []
    try:
        async for raw in dg_ws:
            frames_recv += 1
            if isinstance(raw, bytes):
                try:
                    raw = raw.decode("utf-8")
                except Exception:
                    continue
            if frames_recv <= 5:
                first_frames_raw.append(str(raw)[:400])
                print(f"[HYBRID][dg-leg][raw #{frames_recv}] {str(raw)[:400]}")
            try:
                frame = json.loads(raw)
            except Exception:
                continue
            transcript, is_final, _speech_final = _extract_deepgram_transcript(frame)
            if not transcript:
                continue
            transcripts_recv += 1
            try:
                await session.send_to_producer(
                    {"type": "stt.partial", "text": transcript}
                )
            except Exception as exc:  # pragma: no cover
                print("[HYBRID][dg-leg][producer-send-error]", exc)
            if transcripts_recv <= 5 or transcripts_recv % 20 == 0:
                print(
                    f"[HYBRID][dg-leg] #{transcripts_recv} is_final={is_final} "
                    f"text={transcript[:80]!r}"
                )
            if is_final:
                await apply_deepgram_commit(session, korean_text=transcript)
            else:
                await apply_deepgram_interim(session, korean_text=transcript)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print("[HYBRID][deepgram-leg-error]", exc)
    close_code = getattr(dg_ws, "close_code", None)
    close_reason = getattr(dg_ws, "close_reason", None)
    print(
        f"[HYBRID][dg-leg] exit frames={frames_recv} transcripts={transcripts_recv} "
        f"close_code={close_code} close_reason={close_reason!r}"
    )
    # Stash the raw frames on the dg_ws so the handler can surface them
    # in the error toast — the stdout path isn't visible to the operator.
    try:
        setattr(dg_ws, "_hybrid_first_frames", first_frames_raw)
    except Exception:
        pass
    return frames_recv, transcripts_recv, close_code, close_reason


async def deepgram_keepalive(dg_ws: Any) -> None:
    """Send a Deepgram KeepAlive control message once immediately plus
    every 5 s. Protects against the streaming socket closing for
    inactivity during the small window between connect and the first
    audio chunk (and later, any speech pauses). Deepgram's default
    inactivity timeout is ~10 s; the 5 s cadence keeps a healthy
    margin.
    """
    try:
        try:
            await dg_ws.send(json.dumps({"type": "KeepAlive"}))
        except Exception as exc:
            print("[HYBRID][dg-keepalive][initial-error]", exc)
        while True:
            await asyncio.sleep(5.0)
            try:
                await dg_ws.send(json.dumps({"type": "KeepAlive"}))
            except Exception as exc:
                print("[HYBRID][dg-keepalive][error]", exc)
                return
    except asyncio.CancelledError:
        raise
