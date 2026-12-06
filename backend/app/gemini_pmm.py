"""Gemini + PMM (Progressive Manuscript Matcher) caption-only pipeline.

Extracted from the Gemini WS handler closure in main.py so the exact
production logic can be exercised directly from tests with mocked host
and listener senders. The handler owns:

  - A GeminiPMMPipeline instance (one per WS session)
  - Calls pipeline.drive_interim(korean) on every Korean partial
  - Calls pipeline.drive_commit(src) on every turn_complete
  - Calls pipeline.should_suppress_partial_broadcast() before emitting
    Gemini partial English captions to the viewer
  - Calls pipeline.should_suppress_gemini_final(korean) before emitting
    Gemini's own turn_complete final

----------------------------------------------------------------------
Display policy — caption only, intentionally minimal
----------------------------------------------------------------------

On every `ConfirmAndAdvanceCursor(seg_id, src)` from PMM:

  - If seg_id is the SAME as the last broadcast reviewed final:
      - Do NOT broadcast a new reviewed final. The caption already
        shows this segment's reviewed English; a re-broadcast would
        flicker or re-append the same line.
      - Do NOT advance the sermon cursor. Suppressing a repetition
        must not have a cursor side-effect.
      - Return "handled" so the caller also suppresses Gemini's own
        turn_complete final for this sentence.
  - Otherwise (first time this seg OR a return to it AFTER having
    broadcast a different seg in between):
      - Advance cursor MONOTONICALLY (only forward — if the matched
        seg is behind the current cursor, cursor stays where it is).
      - Broadcast the reviewed final.
      - Record this seg_id as the last broadcast.

Rationale: the "last broadcast seg_id" is a direct, local signal. It
distinguishes "pastor keeps saying the same sentence" (caption stays
stable) from "pastor moved on and came back" (new broadcast). The
pipeline no longer uses completion-ratio or positional-coverage
heuristics for this decision. If a case cannot be resolved by this
rule alone, the policy outputs are listed below.

----------------------------------------------------------------------
Audio is independent
----------------------------------------------------------------------

Caption dedup here does NOT affect audio. Gemini's synthesized English
PCM (`translated_audio`) is routed by the handler through
`_broadcast_audio`, which this pipeline never touches. The operator's
decision on audio alignment is a separate change (§9 of the design
doc) and does not go through this class.

----------------------------------------------------------------------
Residual ambiguities under the simplified policy
----------------------------------------------------------------------

 (L1) Deliberate full-sentence repetition vs Gemini-internal
      duplicate turn. Both appear as a same-seg re-confirm → caption
      is NOT re-broadcast either way. Policy output is the same for
      both ambiguous inputs — no claim of distinguishing them.

 (L2) Short-clause deliberate repetition. PMM's own thresholds
      (min_prefix_chars=8, partial_confirm_count=2, cursor-bias
      relaxations only when the matched seg is cursor-adjacent) will
      frequently PREVENT a short-clause second utterance from
      re-confirming at all; PMM returns RequestLiveTranslation and
      the Gemini live final is subject to the backup-window
      suppression below. Observable: one reviewed caption + possibly
      one Gemini live caption suppressed by the backup check.

 (L3) Long split-turn continuation. Same-seg → suppress (caption
      already shows the reviewed English). No ratio check needed;
      the signal is simply "same seg_id as last broadcast".

 (L4) Pastor returns to an earlier seg after broadcasting other
      segments in between. last_broadcast_seg_id is different →
      broadcast. Cursor stays at the higher position (monotonic).

----------------------------------------------------------------------
Backup window — Gemini's OWN turn_complete finals
----------------------------------------------------------------------

Reached only when drive_commit returned False (PMM did not confirm).
The pipeline keeps a short time-windowed record of recently-confirmed
segment originals and drops Gemini finals whose Korean is a compact-
substring of one of them. Mirrors the Deepgram handler at
main.py:3304-3365. Length ratio is NOT used — just compact-substring
and particle-tolerant substring with a minimum-char gate to let
short legitimate phrases through.

----------------------------------------------------------------------
Thresholds (minimal)
----------------------------------------------------------------------

  CONFIRMED_KO_WINDOW_SEC   — how long a confirmed segment remains
                              in the backup window. 6s; mirrors
                              Deepgram's constant at main.py:2538.
  CONTINUATION_MIN_CHARS    — floor for substring suppression to
                              avoid suppressing one-syllable commits
                              ("네", "아멘"). 4; mirrors Deepgram at
                              main.py:3332.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import replace as _dc_replace
from typing import Any, Awaitable, Callable, Optional


# Env-gated diagnostic logger. Off by default so the hot path emits
# no extra output. Operator enables with PMM_GEMINI_DIAG=1 before
# restarting the backend for one controlled reproduction. Every
# emitted line is one JSON object prefixed with [PMM-DIAG] so a
# simple `grep PMM-DIAG` dumps the trace.
_PMM_DIAG_ENABLED: bool = os.getenv("PMM_GEMINI_DIAG") == "1"


def _diag(evt: str, **kw: Any) -> None:
    # Mirror to capture file first (independent of stdout diag flag) so
    # the JSONL retains the full PMM transition trace for offline replay
    # even when stdout diag is off. No-op if PMM_GEMINI_CAPTURE_FILE
    # unset.
    try:
        from app import pmm_capture as _capture
        if _capture.is_enabled():
            _capture.write("pmm_diag", evt=evt, **kw)
    except Exception:
        pass
    if not _PMM_DIAG_ENABLED:
        return
    payload = {"evt": evt, "t_ms": int(time.time() * 1000), **kw}
    try:
        print("[PMM-DIAG] " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    except Exception:
        # never let diag break production
        pass


def _clip(s: Optional[str], n: int = 60) -> str:
    if not s:
        return ""
    return s if len(s) <= n else s[:n] + "…"

from app.sermon_review.progressive_matcher import (
    ClearPreview as PMMClearPreview,
    CommitEvent as PMMCommitEvent,
    ConfirmAndAdvanceCursor as PMMConfirmAndAdvanceCursor,
    DEFAULT_CONFIG as PMM_CONFIG,
    InterimEvent as PMMInterimEvent,
    ReplacePreview as PMMReplacePreview,
    RequestLiveTranslation as PMMRequestLiveTranslation,
    ShowPreview as PMMShowPreview,
    advance as pmm_advance,
)
from app.utils.hangul import strip_ko_particles


# Strip anything that is not Hangul, Latin letter, or digit. Matches
# lookup._COMPACT_RE semantics. Used for substring comparisons so
# comma/period/space differences between the pastor's spoken Korean
# and the sermon's written Korean don't block the check.
_COMPACT_RE = re.compile(r"[^0-9A-Za-z가-힣]+")


def _compact(s: str) -> str:
    return _COMPACT_RE.sub("", s or "")


def _norm_ws(s: str) -> str:
    return " ".join((s or "").split())


CONFIRMED_KO_WINDOW_SEC: float = 6.0
CONTINUATION_MIN_CHARS: int = 4

# Floor for the empty-src PREVIEW branch's off-script-release path.
# `_last_interim_source` is scored against the previewed seg's
# original via the matcher's existing `_score_prefix`. A score at or
# above this floor means the matcher still considers prev_seg a
# plausible match (continuation, possibly with transcription noise);
# a score strictly below means clear deviation — fresh Korean
# evidence independent of the English source pairing. The matcher's
# confirm bars are 0.72 (cursor_bias_score_min) and 0.78 (score_min);
# this floor sits well under both so STT noise on a continuing phrase
# stays protected while clearly unrelated Korean (which scores near
# zero against the preview seg's prefix) triggers recovery.
_EMPTY_SRC_HOLD_FLOOR: float = 0.5


def _src_is_tail_of_segment(src: str, seg_original: str) -> bool:
    """Standalone particle-tolerant substring check: is `src` a
    (compact or particle-stripped) substring of `seg_original`?

    Used by drive_commit's preview-shown-no-confirm branch to tell
    "partial of the same sentence the pastor is still speaking" from
    "clear off-script sentence". Mirrors the length-gated checks used
    in `_is_tail_of_recent_confirmed`, but against a single segment
    original instead of the recent-confirmed window.
    """
    if not src or not seg_original:
        return False
    src_compact = _compact(src)
    seg_compact = _compact(seg_original)
    if not src_compact or not seg_compact:
        return False
    if (
        len(src_compact) >= CONTINUATION_MIN_CHARS
        and src_compact in seg_compact
    ):
        return True
    src_particles = strip_ko_particles(src)
    seg_particles = strip_ko_particles(seg_original)
    if (
        len(src_particles) >= 8
        and src_particles in seg_particles
    ):
        return True
    return False


def _best_window_similarity(src: str, seg_original: str) -> float:
    """Highest `_similarity(src, window)` over all eojeol-aligned
    windows of `seg_original` whose eojeol count equals `src`'s.

    Noise tolerance for mid-sentence/tail continuation: an STT error
    like 수학 vs 수확 breaks the exact-substring check, but the window
    at the matching eojeol position still has very high similarity
    under `_similarity`'s SequenceMatcher fallback. Prefix-anchored
    `_score_prefix` collapses on mid/tail fragments (prefix of input
    vs prefix of seg); this scan handles ANY position.
    """
    if not src or not seg_original:
        return 0.0
    from app.sermon_review.lookup import _similarity as _lookup_similarity
    src_eojeols = src.split()
    seg_eojeols = seg_original.split()
    n = len(src_eojeols)
    if n == 0 or n > len(seg_eojeols):
        return 0.0
    best = 0.0
    for i in range(0, len(seg_eojeols) - n + 1):
        window = " ".join(seg_eojeols[i:i + n])
        score = _lookup_similarity(src, window)
        if score > best:
            best = score
    return best


class GeminiPMMPipeline:
    """Per-WS-session PMM pipeline for the Gemini Live Translate route.

    Public API:
      await drive_interim(korean_text)
      await drive_commit(src_text) -> bool
      should_suppress_partial_broadcast() -> bool
      should_suppress_gemini_final(korean) -> bool
    """

    def __init__(
        self,
        *,
        pmm_room_state: Any,
        src_lang_full: str,
        tgt_lang_full: str,
        org_id: Optional[str],
        room_id: Optional[str],
        service_key: Optional[str],
        church_slug: Optional[str],
        engine_name: str,
        provider: str,
        send_to_producer: Callable[[dict[str, Any]], Awaitable[None]],
        broadcast_to_room: Callable[[dict[str, Any]], Awaitable[None]],
        next_seq: Callable[[], int],
        advance_matcher: bool = True,
        recent_confirmed_ko: Optional[list] = None,
        pub_tracer: Optional[Any] = None,
    ) -> None:
        # advance_matcher — when False, drive_interim / drive_commit do
        # all the dedup + suppression bookkeeping they always did, but
        # SKIP every mutation of self.pmm (no pmm_advance call, no
        # cursor move, no preview-action dispatch) and drive_commit
        # always returns False. Used by the hybrid Deepgram+Gemini
        # endpoint: Deepgram owns the single manuscript cursor; the
        # Gemini leg must see, but not advance, that cursor.
        #
        # recent_confirmed_ko — when provided, the pipeline uses the
        # caller's list (mutable, shared) instead of creating its own.
        # In hybrid mode the Deepgram leg appends confirmed Korean
        # here and the Gemini leg's continuation gates read from the
        # same list, so Gemini suppressions respect what Deepgram just
        # confirmed.
        self.pmm = pmm_room_state
        self.src_lang_full = src_lang_full
        self.tgt_lang_full = tgt_lang_full
        self.org_id = org_id
        self.room_id = room_id
        self.service_key = service_key
        self.church_slug = church_slug
        self.engine_name = engine_name
        self.provider = provider
        self._send_to_producer = send_to_producer
        self._broadcast_to_room = broadcast_to_room
        self._next_seq = next_seq
        self._advance_matcher = advance_matcher
        self._shared_recent_confirmed_ko = recent_confirmed_ko
        # Hybrid publication tracer. Opt-in; no-op when None. Covers
        # the Gemini-side publish/suppress sites that bypass
        # HybridSession.publish_english — specifically the
        # continuation-of-recent-confirmed gate and the live
        # broadcast paths (reviewed_final, spontaneous live partial
        # and final, replay-after-empty-src).
        self._pub_tracer = pub_tracer
        # Capture: wrap senders so every outbound payload is recorded
        # in JSONL, tagged with role (host|room). Logging-only; the
        # original callables are called unchanged. No-op when
        # PMM_GEMINI_CAPTURE_FILE is unset.
        try:
            from app import pmm_capture as _capture
            if _capture.is_enabled():
                _orig_host = self._send_to_producer
                _orig_room = self._broadcast_to_room

                async def _wrap_host(payload: dict[str, Any]) -> None:
                    try:
                        _capture.write(
                            "outbound",
                            role="host",
                            type=payload.get("type"),
                            mode=(payload.get("meta") or {}).get("mode"),
                            kind_meta=(payload.get("meta") or {}).get("kind"),
                            partial=(payload.get("meta") or {}).get("partial"),
                            is_final=(payload.get("meta") or {}).get("is_final"),
                            seq=(payload.get("meta") or {}).get("seq")
                                or (payload.get("meta") or {}).get("segment_id")
                                or payload.get("seq"),
                            seg_id=(payload.get("meta") or {}).get("seg_id"),
                            text_clip=(payload.get("text") or payload.get("payload") or "")[:120],
                            src_clip=(
                                (((payload.get("src") or {}).get("text")) or "")
                                or ((payload.get("meta") or {}).get("source_text") or "")
                            )[:120],
                        )
                    except Exception:
                        pass
                    await _orig_host(payload)

                async def _wrap_room(payload: dict[str, Any]) -> None:
                    try:
                        _capture.write(
                            "outbound",
                            role="room",
                            type=payload.get("type"),
                            mode=(payload.get("meta") or {}).get("mode"),
                            kind_meta=(payload.get("meta") or {}).get("kind"),
                            partial=(payload.get("meta") or {}).get("partial"),
                            is_final=(payload.get("meta") or {}).get("is_final"),
                            seq=(payload.get("meta") or {}).get("seq")
                                or (payload.get("meta") or {}).get("segment_id")
                                or payload.get("seq"),
                            seg_id=(payload.get("meta") or {}).get("seg_id"),
                            text_clip=(payload.get("text") or payload.get("payload") or "")[:120],
                            src_clip=(
                                (((payload.get("src") or {}).get("text")) or "")
                                or ((payload.get("meta") or {}).get("source_text") or "")
                            )[:120],
                        )
                    except Exception:
                        pass
                    await _orig_room(payload)

                self._send_to_producer = _wrap_host
                self._broadcast_to_room = _wrap_room
                # One-shot session_init with the sermon segments AND the
                # starting matcher state so an offline replay can rebuild
                # the matcher inputs end-to-end.
                try:
                    _initial_state = getattr(self.pmm, "state", None)
                    _capture.write(
                        "session_init",
                        org_id=self.org_id,
                        room_id=self.room_id,
                        service_key=self.service_key,
                        church_slug=self.church_slug,
                        engine_name=self.engine_name,
                        provider=self.provider,
                        src_lang_full=self.src_lang_full,
                        tgt_lang_full=self.tgt_lang_full,
                        sermon_id=getattr(self.pmm, "sermon_id", None),
                        matcher_enabled=bool(getattr(self.pmm, "enabled", False)),
                        initial_cursor=int(getattr(self.pmm, "cursor", 0) or 0),
                        initial_state_kind=getattr(_initial_state, "kind", None),
                        initial_state_seg_id=getattr(_initial_state, "seg_id", None),
                        segments=list(getattr(self.pmm, "segments", []) or []),
                    )
                except Exception:
                    pass
        except Exception:
            pass
        # seg_id of the most-recent broadcast reviewed final. Used
        # by _on_confirm to detect "same sentence as last caption"
        # and suppress the re-broadcast.
        self._last_broadcast_seg_id: Optional[str] = None
        self._last_interim_source: str = ""
        # Shared-list mode: when the hybrid Deepgram+Gemini endpoint
        # injects a list, use it so both legs read/write the same
        # recent-confirmed buffer. Otherwise own a fresh per-pipeline
        # list (the existing, unchanged behavior for the standalone
        # Gemini endpoint).
        self._recent_confirmed_ko: list[tuple[float, str]] = (
            self._shared_recent_confirmed_ko
            if self._shared_recent_confirmed_ko is not None
            else []
        )
        self._pmm_owns_caption: bool = False
        # Flag: has a drive_interim with NEW (non-tail) Korean been
        # received since the most recent PMM-handled commit? Used to
        # distinguish:
        #   (a) delayed English for the just-confirmed sentence
        #       (leak — empty src, no fresh input yet) → suppress
        #   (b) genuine new content whose English happens to arrive
        #       with empty src (fresh input has landed) → allow
        # Initialized True so the pipeline doesn't suppress anything
        # before the first commit. Reset False on every confirm;
        # flipped True by drive_interim on non-tail Korean.
        self._has_fresh_input_since_commit: bool = True
        # Buffered English suppressed under the empty-src rule,
        # awaiting a fresh drive_interim to replay with the pastor's
        # now-known Korean source. Holds (text, is_final) so the
        # replay can match the shape of the original broadcast.
        self._pending_empty_src_text: Optional[str] = None
        self._pending_empty_src_is_final: bool = False
        # Record of the most-recent Gemini-live-translate broadcast
        # (reviewed finals have their own dedup via
        # _last_broadcast_seg_id). Used to adapt Deepgram's exact-
        # Korean dedup (main.py:3301) and [A][extension] delta
        # reduction (main.py:3453-3471) to Gemini's pattern — where
        # the same Korean turn can emit multiple finals whose English
        # may diverge, repeat, or extend the prior.
        self._last_broadcast_final_ko_norm: str = ""
        self._last_broadcast_final_en_norm: str = ""
        self._last_broadcast_final_ts: float = 0.0

    def _emit_pub(
        self,
        *,
        kind: str,
        action: str,
        reason: str,
        korean: str = "",
        english: str = "",
        seg_id: Optional[str] = None,
        seq: Optional[int] = None,
        dests: Optional[list] = None,
    ) -> None:
        """Opt-in publish-trace emitter. No-op when self._pub_tracer is
        None. Covers Gemini's own publish/suppress sites (which bypass
        HybridSession.publish_english).
        """
        if self._pub_tracer is None:
            return
        try:
            self._pub_tracer.emit(
                provider="gemini",
                kind=kind,
                action=action,
                reason=reason,
                korean=korean or "",
                english=english or "",
                seg_id=seg_id,
                seq=seq,
                dests=dests,
            )
        except Exception:
            pass

    # ---- public helpers the handler calls ----------------------------------

    def _continuation_of_recent_confirmed(
        self,
        korean: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[str]:
        """Shared multi-signal continuation detector used by BOTH
        suppression gates (`should_suppress_partial_broadcast` /
        `should_suppress_gemini_final`). Returns a reason string on
        hit (for diag telemetry), None otherwise.

        Signals fire in order of strictness. Any signal → True.

          (a) `tail_substring` — the existing length-gated particle-
              tolerant substring check (`_is_tail_of_recent_confirmed`).
              Mirrors Deepgram main.py `[A][skip][continuation]`
              (compact ≥ CONTINUATION_MIN_CHARS=4) and
              `[A][skip][continuation-particles]` (particle-stripped
              ≥ 8).

          (b) `literal_suffix` — `korean`'s compact form is a literal
              suffix of any recently-confirmed segment's compact
              original, compact-length ≥ 3. Catches split-turn
              trailing fragments like "합니다" (D007 tail
              "이야기합니다.") that fail the ≥ 4-char substring gate
              but are unambiguously a particle/ending of the just-
              confirmed segment. 3 chars is the minimum where the
              suffix is informative — 1-2 chars ("다", "요") are
              common sentence endings shared across many segments
              and would over-suppress.

          (c) `window_similarity` — eojeol-aligned best-window
              similarity vs any recent entry ≥
              _EMPTY_SRC_HOLD_FLOOR. Catches noisy continuations
              (STT errors like 지요/지오) at any eojeol position.

        Same CONFIRMED_KO_WINDOW_SEC time budget as
        `_is_tail_of_recent_confirmed`.
        """
        if not korean:
            return None
        if not self.src_lang_full.startswith("ko"):
            return None
        if self._is_tail_of_recent_confirmed(korean, now=now):
            return "tail_substring"
        if not self._recent_confirmed_ko:
            return None
        k_compact = _compact(korean)
        now_ts = now if now is not None else time.time()
        if len(k_compact) >= 3:
            for ts, ko in self._recent_confirmed_ko:
                if now_ts - ts > CONFIRMED_KO_WINDOW_SEC:
                    continue
                if _compact(ko).endswith(k_compact):
                    return "literal_suffix"
        for ts, ko in self._recent_confirmed_ko:
            if now_ts - ts > CONFIRMED_KO_WINDOW_SEC:
                continue
            if _best_window_similarity(korean, ko) >= _EMPTY_SRC_HOLD_FLOOR:
                return "window_similarity"
        return None

    def should_suppress_partial_broadcast(
        self,
        korean: str = "",
        *,
        now: Optional[float] = None,
    ) -> bool:
        """Returns True when the handler should NOT broadcast a
        Gemini partial English caption. Three independent conditions,
        ALL of which mirror Deepgram's existing continuation-leak
        protection (main.py:3304-3365 / 3618-3636):

          (a) PMM is actively showing a reviewed preview on screen.

          (b) The pastor's current Korean buffer (`korean`) is a
              continuation of a recently-confirmed segment under
              `_continuation_of_recent_confirmed`'s multi-signal
              check (tail substring, literal suffix, or window
              similarity). Catches trailing-partial leaks when
              buffers.source still holds the sentence's remaining
              Korean AND short split-turn fragments like "합니다"
              that fail the 4-char substring gate.

          (c) EMPTY Korean buffer within the 6s post-confirm window.
              Gemini can deliver output_transcript (English) AFTER
              _commit_output has already cleared buffers.source and
              buffers.output. Without this guard the trailing English
              would broadcast with an empty Korean source and append
              as a fresh caption line. Mirrors Deepgram's
              [A][skip][pmm-preview-shown] pending-buffer cleanup —
              the pending state is cancelled so stray leftover
              English can't resurrect.

        Genuinely new off-script speech starts a NEW drive_interim
        with non-tail Korean. The caller is expected to call
        drive_interim first on each fresh Korean input; new content
        that is NOT a continuation of any entry in the backup window
        produces a False return from this gate.
        """
        if self._pmm_owns_caption:
            _diag(
                "suppress_partial_owned_preview",
                korean_clip=_clip(korean),
            )
            return True
        if korean:
            reason = self._continuation_of_recent_confirmed(korean, now=now)
            if reason:
                _diag(
                    "suppress_partial_continuation",
                    korean_clip=_clip(korean),
                    reason=reason,
                )
                self._emit_pub(
                    kind="partial",
                    action="suppress",
                    reason=f"continuation_of_recent_confirmed:{reason}",
                    korean=korean,
                )
                return True
            # Non-empty Korean that is not a tail — new content.
            return False
        # Empty Korean. Suppress ONLY if we're inside the post-confirm
        # backup window AND no drive_interim with new (non-tail)
        # Korean has fired yet. Once drive_interim sees fresh input,
        # the flag flips and empty-src broadcasts (unusual edge case)
        # are allowed through. This prevents the empty-src gate from
        # silently discarding new off-script English whose
        # output_transcript happens to arrive before (or interleaved
        # with) the pastor's new input_transcript.
        if self._in_backup_window(now=now) and not self._has_fresh_input_since_commit:
            _diag(
                "suppress_partial_empty_src_backup_window",
                korean_clip=_clip(korean),
            )
            return True
        return False

    def should_suppress_gemini_final(
        self,
        korean: str,
        *,
        now: Optional[float] = None,
    ) -> bool:
        """Drop a Gemini turn_complete final whose Korean is a
        continuation of a recently-confirmed segment. Uses the shared
        multi-signal continuation detector (substring, literal
        suffix, window similarity), plus the empty-Korean guard for
        buffered idle-flush finals that fire after the source buffer
        was cleared.

        The literal-suffix signal is critical for Gemini's independent
        input/output streams: after D007 confirms on the full sentence
        "…이야기합니다.", Gemini can then emit a tiny trailing final
        whose Korean is just "합니다.". The ≥ 4-char substring gate
        blocks it; literal_suffix (compact ≥ 3) catches it.
        """
        if korean:
            reason = self._continuation_of_recent_confirmed(korean, now=now)
            if reason:
                _diag(
                    "suppress_gemini_final_continuation",
                    korean_clip=_clip(korean),
                    reason=reason,
                )
                self._emit_pub(
                    kind="final",
                    action="suppress",
                    reason=f"continuation_of_recent_confirmed:{reason}",
                    korean=korean,
                )
                return True
        if (
            not korean
            and self._in_backup_window(now=now)
            and not self._has_fresh_input_since_commit
        ):
            _diag(
                "suppress_gemini_final_empty_src_backup_window",
            )
            return True
        return False

    # ---- Gemini-final adjust/suppress (ports Deepgram patterns) ----------

    def note_gemini_final_broadcast(self, korean: str, text: str) -> None:
        """Handler calls this AFTER broadcasting a Gemini live final.
        Records (ko, en, ts) so the next final can be checked against
        it for extension/subset/duplicate patterns."""
        self._last_broadcast_final_ko_norm = _norm_ws(korean)
        self._last_broadcast_final_en_norm = _norm_ws(text)
        self._last_broadcast_final_ts = time.time()

    def maybe_adjust_gemini_final(
        self,
        korean: str,
        text: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[str]:
        """Adapts Deepgram's same-Korean dedup + extend-after-commit
        (main.py:3301 `normalized == last_norm`, 3453-3471 extension)
        to Gemini's final-with-identical-Korean pattern.

        The CORE invariant mirrors Deepgram's: a committed sentence
        whose normalized Korean matches the previous commit's within
        a short window is a duplicate — do not re-emit a second
        caption. Gemini's cumulative-English extension is an
        optimization on top: if the new English strictly starts with
        the prior English, emit only the delta rather than suppress
        the extra content.

        Return value:
          - None   → broadcast as-is (no adjustment)
          - ""     → SUPPRESS entirely (same Korean as last broadcast
                      within window — regardless of whether the English
                      diverges, is identical, or extends by nothing)
          - "<d>"  → same Korean AND new English strictly extends prior;
                      replace broadcast text with the delta only
        """
        if not self._last_broadcast_final_ko_norm:
            return None
        if not self.src_lang_full.startswith("ko"):
            return None
        now_ts = now if now is not None else time.time()
        if now_ts - self._last_broadcast_final_ts > CONFIRMED_KO_WINDOW_SEC:
            return None
        new_ko_norm = _norm_ws(korean)
        if not new_ko_norm or new_ko_norm != self._last_broadcast_final_ko_norm:
            return None  # Different Korean — not a duplicate-final case.
        new_en_norm = _norm_ws(text)
        last_en = self._last_broadcast_final_en_norm
        # Extension fast-path — new English strictly extends prior:
        # emit only the delta so viewer isn't shown the shared prefix
        # twice.
        if (
            new_en_norm
            and new_en_norm.startswith(last_en)
            and len(new_en_norm) > len(last_en)
        ):
            delta = new_en_norm[len(last_en):].strip()
            _diag(
                "final_adjust_delta",
                src_clip=_clip(korean),
                last_en_clip=_clip(last_en),
                delta_clip=_clip(delta),
            )
            return delta if delta else ""
        # Same Korean, English diverges OR is identical OR is subset:
        # SUPPRESS. One Korean → one caption, matching the stable-
        # caption repetition policy on the reviewed path.
        _diag(
            "final_adjust_suppress",
            src_clip=_clip(korean),
            last_en_clip=_clip(last_en),
            new_en_clip=_clip(new_en_norm),
        )
        return ""

    def maybe_remember_suppressed_broadcast(
        self,
        text: str,
        korean: str,
        *,
        is_final: bool,
    ) -> None:
        """Called by the handler after `should_suppress_*_broadcast`
        returned True, so the pipeline can buffer the suppressed
        text for replay when a corresponding fresh Korean input
        arrives. Non-op unless the suppression was the empty-src +
        backup-window + no-fresh-input case.

        Known limitation: the replay associates the buffered English
        with the NEXT fresh-input Korean under the assumption that
        they came from the same pastor utterance. Gemini's event
        stream does NOT carry a provider utterance ID, so this is
        an association by ordering, not by identity. If Gemini
        interleaves separate utterances (very rare in practice), the
        replayed caption will attach to the wrong Korean.
        """
        if not text:
            return
        if korean:
            # Non-empty source — the suppression was a tail match or
            # preview-owned; not a case we buffer for replay.
            return
        if self._has_fresh_input_since_commit:
            # Fresh input already landed; a parallel re-arrival of
            # empty-src output doesn't need rescue (the normal
            # cumulative-output path will replay it with src).
            return
        if not self._in_backup_window():
            # Outside backup window the gate didn't fire on
            # pipeline logic; nothing to buffer.
            return
        self._pending_empty_src_text = text
        self._pending_empty_src_is_final = is_final

    def _in_backup_window(self, *, now: Optional[float] = None) -> bool:
        """True iff any entry in _recent_confirmed_ko is within the
        6s window. Used by the empty-Korean branches above."""
        if not self._recent_confirmed_ko:
            return False
        now_ts = now if now is not None else time.time()
        return any(
            now_ts - ts <= CONFIRMED_KO_WINDOW_SEC
            for ts, _ko in self._recent_confirmed_ko
        )

    def _src_looks_like_continuation(
        self,
        src: str,
        prev_seg_original: str,
        scored: Optional[list] = None,
        prev_seg_id: Optional[str] = None,
        *,
        now: Optional[float] = None,
    ) -> bool:
        """Shared multi-signal continuation gate used by BOTH the
        empty-src and non-empty-src PREVIEW-no-confirm branches of
        `drive_commit`. Returns True when `src` is plausibly a
        continuation of the actively-previewed sentence or any
        recently-confirmed segment — meaning raw Gemini English for
        this commit MUST NOT broadcast as a competing caption.

        Each individual signal can fail on legitimate continuation
        (prefix-anchored score collapses on mid/tail; exact substring
        breaks on STT noise like 수학 vs 수확; etc.). The gate holds
        as long as ANY of them succeeds. All use the same
        whitespace/particle normalization as Deepgram's
        [A][skip][continuation] / [A][skip][continuation-particles].

          (a) empty — nothing to evaluate; HOLD by default.
          (b) short fragment (compact < CONTINUATION_MIN_CHARS) —
              too little information (e.g. "땅").
          (c) particle-tolerant substring of prev_seg.original —
              exact continuation head/middle/tail.
          (d) particle-tolerant substring of any recent-confirmed
              seg — late tail of a just-confirmed segment.
          (e) matcher's prev-seg prefix score ≥ _EMPTY_SRC_HOLD_FLOOR
              (requires precomputed `scored` list + `prev_seg_id`).
          (f) best eojeol-aligned window similarity vs
              prev_seg.original OR any recent-confirmed-ko entry
              ≥ _EMPTY_SRC_HOLD_FLOOR — tolerates STT noise anywhere
              in the sentence.
        """
        src_text = (src or "").strip()
        if not src_text:
            return True  # empty → HOLD
        src_compact_len = len(_compact(src_text))
        if src_compact_len < CONTINUATION_MIN_CHARS:
            return True  # short fragment → HOLD
        if prev_seg_original and _src_is_tail_of_segment(
            src_text, prev_seg_original
        ):
            return True
        if self._is_tail_of_recent_confirmed(src_text, now=now):
            return True
        if scored and prev_seg_id:
            for seg, score in scored:
                if str(seg.get("segmentId") or "") == prev_seg_id:
                    if score >= _EMPTY_SRC_HOLD_FLOOR:
                        return True
                    break
        if prev_seg_original:
            if _best_window_similarity(
                src_text, prev_seg_original
            ) >= _EMPTY_SRC_HOLD_FLOOR:
                return True
        now_ts = now if now is not None else time.time()
        for ts, ko in self._recent_confirmed_ko:
            if now_ts - ts > CONFIRMED_KO_WINDOW_SEC:
                continue
            if _best_window_similarity(src_text, ko) >= _EMPTY_SRC_HOLD_FLOOR:
                return True
        return False

    def _is_tail_of_recent_confirmed(
        self,
        korean: str,
        *,
        now: Optional[float] = None,
    ) -> bool:
        """Shared substring check. Compares a compact (and particle-
        tolerant) representation of `korean` against each entry in
        the 6s window of recently-confirmed segment originals.
        Minimum-char gate prevents one-syllable commits (`네`,
        `아멘`) from falsely matching.
        """
        if not self._recent_confirmed_ko:
            return False
        if not self.src_lang_full.startswith("ko"):
            return False
        now_ts = now if now is not None else time.time()
        self._recent_confirmed_ko[:] = [
            (ts, ko) for ts, ko in self._recent_confirmed_ko
            if now_ts - ts <= CONFIRMED_KO_WINDOW_SEC
        ]
        new_compact = _compact(korean)
        new_particles = strip_ko_particles(korean)
        for _ts, ko in self._recent_confirmed_ko:
            conf_compact = _compact(ko)
            conf_particles = strip_ko_particles(ko)
            if not new_compact or not conf_compact:
                continue
            if (
                len(new_compact) >= CONTINUATION_MIN_CHARS
                and new_compact in conf_compact
            ):
                return True
            if (
                len(new_particles) >= 8
                and new_particles in conf_particles
            ):
                return True
        return False

    # ---- interim path (Korean partial) ------------------------------------

    async def drive_interim(self, korean_text: str) -> None:
        if not self.pmm.enabled:
            return
        text = (korean_text or "").strip()
        if not text or text == self._last_interim_source:
            return
        self._last_interim_source = text
        # Flip the fresh-input flag when the Korean is NEW content
        # (not a tail of a recently-confirmed segment). This is how
        # the empty-Korean suppression gate learns that genuine new
        # speech has started and that any empty-src English arriving
        # now belongs to it.
        if not self._is_tail_of_recent_confirmed(text):
            just_flipped = not self._has_fresh_input_since_commit
            self._has_fresh_input_since_commit = True
            if just_flipped:
                _diag(
                    "fresh_input_flag_flipped",
                    had_pending=bool(self._pending_empty_src_text),
                    src_clip=_clip(text),
                )
            if just_flipped and self._pending_empty_src_text:
                # Out-of-order recovery: English was buffered earlier
                # under the empty-src gate; the pastor's fresh Korean
                # just arrived. Replay the English through the normal
                # senders so the viewer sees it exactly once. See
                # maybe_remember_suppressed_broadcast for the
                # known-limitation note.
                await self._replay_pending_empty_src(text)
        if not self._advance_matcher:
            # Hybrid mode: Deepgram's leg owns the single manuscript
            # cursor. The Gemini leg must NOT advance it off its own
            # Korean, or two providers would race to confirm segments
            # with slightly different Korean wording. The bookkeeping
            # above (fresh-input flag, _last_interim_source, pending-
            # empty-src replay) is preserved because the suppression
            # and dedup gates still fire against the shared matcher
            # state the Deepgram leg writes.
            return
        now_ms = int(time.time() * 1000)
        cfg = self._effective_config()
        try:
            prior_state = self.pmm.state
            new_state, actions = pmm_advance(
                prior_state,
                PMMInterimEvent(prefix=text, now_ms=now_ms),
                cursor=self.pmm.cursor,
                segments=self.pmm.segments,
                config=cfg,
            )
            # Deepgram-aligned deviation veto: PMM state transitions
            # are driven by Korean evidence. Under Gemini Live's
            # independent input/output streams, a PREVIEW→DEVIATED
            # transition can fire on noisy input_transcript prefixes
            # (STT drift on archaic/scripture Korean) while the
            # pastor is still reading the previewed verse. Mirror the
            # `drive_commit` multi-signal continuation gate: if the
            # Korean that just tripped deviation is still a
            # continuation of the previewed seg (particle-tolerant
            # substring, eojeol-aligned window similarity, or tail of
            # a recent-confirmed), hold ownership and reset the
            # streak so genuine off-script Korean still has to
            # re-accumulate deviation evidence. Captured in replay
            # 2026-11-28 S012 Deut 8:2.
            if (
                prior_state.kind == "PREVIEW"
                and new_state.kind == "DEVIATED"
                and any(isinstance(a, PMMClearPreview) for a in actions)
                and self._pmm_owns_caption
            ):
                preview_seg_id = prior_state.seg_id
                preview_seg_original = ""
                if preview_seg_id:
                    preview_seg_obj = next(
                        (s for s in self.pmm.segments
                         if str(s.get("segmentId") or "") == preview_seg_id),
                        None,
                    )
                    if preview_seg_obj:
                        preview_seg_original = str(
                            preview_seg_obj.get("original") or ""
                        ).strip()
                if preview_seg_original and self._src_looks_like_continuation(
                    text,
                    preview_seg_original,
                    scored=None,
                    prev_seg_id=preview_seg_id,
                ):
                    _diag(
                        "deviation_vetoed_preview_continuation",
                        seg=preview_seg_id,
                        korean_clip=_clip(text),
                    )
                    # Keep the previewed state; drop ClearPreview.
                    self.pmm.state = _dc_replace(prior_state, no_match_streak=0)
                    return
            self.pmm.state = new_state
            if actions:
                await self._dispatch_preview_actions(actions)
        except Exception as exc:  # pragma: no cover
            print("[PMM][gemini][interim-error]", exc)

    # ---- commit path (sentence end) ---------------------------------------

    async def drive_commit(self, src_text: str) -> bool:
        """Feed Gemini's finalized Korean into PMM. Returns True iff
        the caller should SKIP broadcasting Gemini's own turn_complete
        final (because the caption is already showing reviewed English
        for this seg)."""
        if not self.pmm.enabled:
            return False
        if not self._advance_matcher:
            # Hybrid mode: do nothing here. Deepgram's leg confirms
            # segments on its own commit flow; the Gemini leg's
            # continuation gates (`should_suppress_gemini_final`,
            # `maybe_adjust_gemini_final`) still fire against the
            # shared recent-confirmed list without the pipeline
            # driving a second matcher.
            return False
        src = (src_text or "").strip()
        if not src:
            # Empty-snapshot commit — Gemini Live's independent
            # input/output streams delivered Korean in an earlier
            # ServerContent frame than the first English output
            # frame; HandlerBuffers' boundary-exit precheck correctly
            # cleared the per-sentence snapshot (prior-frame input
            # cannot be verified as same-sentence as the current
            # English, so it must not pair with the viewer's src
            # label). But drive_interim DID receive that Korean via
            # the stt.partial path and may have scored it into a
            # PREVIEW whose reviewed English is already on screen.
            #
            # Justified-evidence check: re-score the Korean PMM
            # accumulated via drive_interim (self._last_interim_source)
            # against the search window using the SAME _score_prefix
            # function and the SAME gates that got PMM into PREVIEW
            # (cursor_bias_score_min when the preview seg is the
            # cursor-adjacent one, score_min otherwise; score_margin
            # unchanged). This is source-matching evidence — the
            # same evidence that was used for PREVIEW entry, verified
            # at commit time. If it still holds, confirm (advance
            # cursor, broadcast reviewed final, suppress the raw
            # Gemini final).
            #
            # If the evidence does NOT hold at commit time (pastor
            # went off-script after the preview or the Korean no
            # longer tops the same segment), fall through so the raw
            # Gemini final broadcasts. The unconfirmed preview MUST
            # NOT be recorded in _recent_confirmed_ko — doing so
            # would silently suppress legitimate off-script content
            # whose English happened to look like the preview seg's
            # original (see the related operator directive on
            # recovery to live translation).
            if (
                self._pmm_owns_caption
                and self.pmm.state.kind == "PREVIEW"
            ):
                prior_state = self.pmm.state
                prev_seg_id = getattr(prior_state, "seg_id", None)
                interim_src = (self._last_interim_source or "").strip()
                confirmed_via_interim = False
                score_for_diag: Optional[float] = None
                scored: list = []
                # Resolve the preview seg's original once for both the
                # confirm-via-interim and the continuation-check paths.
                prev_seg_original: str = ""
                if prev_seg_id:
                    prev_seg_obj = next(
                        (s for s in self.pmm.segments
                         if str(s.get("segmentId") or "") == prev_seg_id),
                        None,
                    )
                    if prev_seg_obj:
                        prev_seg_original = str(
                            prev_seg_obj.get("original") or ""
                        ).strip()
                if prev_seg_id and interim_src:
                    from app.sermon_review.progressive_matcher import (
                        _cursor_segment_id,
                        _score_all,
                        _search_window,
                    )
                    cfg = self._effective_config()
                    window = _search_window(
                        self.pmm.segments, self.pmm.cursor, cfg
                    )
                    scored = _score_all(interim_src, window)
                    top_seg_id = (
                        str(scored[0][0].get("segmentId") or "")
                        if scored else ""
                    )
                    top_score = scored[0][1] if scored else 0.0
                    second_score = scored[1][1] if len(scored) > 1 else 0.0
                    adjacent_seg_id = _cursor_segment_id(
                        self.pmm.cursor, self.pmm.segments
                    )
                    is_adjacent = (adjacent_seg_id == prev_seg_id)
                    effective_min = (
                        cfg.cursor_bias_score_min
                        if is_adjacent
                        else cfg.score_min
                    )
                    score_for_diag = top_score
                    if (
                        top_seg_id == prev_seg_id
                        and top_score >= effective_min
                        and (top_score - second_score) >= cfg.score_margin
                    ):
                        confirmed_via_interim = True
                if confirmed_via_interim:
                    _diag(
                        "commit_preview_confirmed_via_interim",
                        seg=prev_seg_id,
                        src_clip=_clip(interim_src),
                        top_score=score_for_diag,
                    )
                    await self._on_confirm(prev_seg_id, interim_src)
                    self._has_fresh_input_since_commit = False
                    self._last_interim_source = ""
                    return True
                # No justified-evidence CONFIRM — but under Gemini
                # Live's independent input/output streams an English-
                # side idle/turn-complete tick is not by itself proof
                # the pastor moved beyond the previewed segment.
                # Three possible real-world cases to distinguish
                # before releasing ownership:
                #
                #   (a) True silence — `interim_src` is empty. The
                #       pastor hasn't said anything since the preview
                #       was shown. HOLD; the reviewed caption stays
                #       displayed. Mirrors Deepgram's protection
                #       (main.py:3648 [A][skip][pmm-preview-shown]),
                #       which never fires on an English-side tick
                #       because its commit path is driven by Korean
                #       only.
                #
                #   (b) Continuing the SAME sentence (possibly with
                #       transcription noise that broke exact substring).
                #       The prev-seg prefix score on `interim_src`
                #       stays reasonably high — the matcher itself
                #       still considers this segment a candidate, we
                #       just missed the margin gate for confirm. HOLD.
                #
                #   (c) Clear off-script Korean arrived via a Korean-
                #       only frame after the pause. `_last_interim_
                #       source` has been replaced with the off-script
                #       content; its prev-seg prefix score collapses
                #       well below the matcher's bar. This is the
                #       deviation signal Gemini's sparse delivery
                #       pattern was missing — RELEASE ownership and
                #       fall through so main.py broadcasts the raw
                #       Gemini final.
                #
                # Multi-signal continuation gate. See
                # `_src_looks_like_continuation` for the policy — same
                # gate used by the non-empty branch below for parity
                # between the two commit paths under Gemini's
                # independent input/output streams. Release only when
                # every continuation signal fails on fresh Korean
                # evidence.
                is_continuation = self._src_looks_like_continuation(
                    interim_src,
                    prev_seg_original,
                    scored=scored,
                    prev_seg_id=prev_seg_id,
                )
                if not is_continuation:
                    _diag(
                        "commit_preview_empty_src_offscript_release",
                        seg=prev_seg_id,
                        src_clip=_clip(interim_src),
                        top_score=score_for_diag,
                    )
                    self._pmm_owns_caption = False
                    self._has_fresh_input_since_commit = False
                    self._last_interim_source = ""
                    return False
                # CRITICALLY: still do NOT record the preview seg's
                # original in _recent_confirmed_ko (the tentative-
                # preview directive stands) — ownership alone suppresses
                # partials while PREVIEW is held; it is not a
                # confirmed match.
                _diag(
                    "commit_preview_empty_src_hold",
                    seg=prev_seg_id,
                    src_clip=_clip(interim_src),
                    top_score=score_for_diag,
                )
                self._has_fresh_input_since_commit = False
                return True
            # Non-PREVIEW states (CANDIDATE, DEVIATED) under empty
            # snapshot. Mirror the transition _on_commit would have
            # made with non-empty text: progressive_matcher._on_commit
            # returns INITIAL_STATE for IDLE / CANDIDATE / DEVIATED.
            # DEVIATED is especially urgent to recover: _on_interim
            # is a no-op in that state, so without this reset no
            # future preview can fire until a non-empty-src commit
            # arrives — and under Gemini Live's independent streams
            # several consecutive sentences in a row may all commit
            # with empty snapshot. Captured in replay 2026-11-27 seq
            # 13→24 (eleven stuck DEVIATED broadcasts).
            # No broadcast change, no cursor advance, no threshold
            # change: just the state transition _on_commit would
            # naturally have performed if the normal path had run.
            if self.pmm.state.kind in ("CANDIDATE", "DEVIATED"):
                _diag(
                    "commit_non_preview_empty_src_state_reset",
                    prev_state_kind=self.pmm.state.kind,
                )
                self.pmm.reset_for_next_utterance()
                self._has_fresh_input_since_commit = False
                self._last_interim_source = ""
            return False
        now_ms = int(time.time() * 1000)
        prior_state = self.pmm.state
        was_previewing = prior_state.kind == "PREVIEW"
        cfg = self._effective_config()
        try:
            new_state, actions = pmm_advance(
                prior_state,
                PMMCommitEvent(full_text=src, now_ms=now_ms),
                cursor=self.pmm.cursor,
                segments=self.pmm.segments,
                config=cfg,
            )
            self.pmm.state = new_state
            pmm_confirmed = False
            for action in actions:
                if isinstance(action, PMMConfirmAndAdvanceCursor):
                    await self._on_confirm(action.seg_id, src)
                    pmm_confirmed = True
                elif isinstance(action, PMMRequestLiveTranslation):
                    # PMM wants the live translation path — do not
                    # suppress Gemini's final.
                    pass
            if pmm_confirmed:
                # Enter the post-confirm suppression window. Flag is
                # reset here; drive_interim re-flips it True when
                # genuinely new Korean arrives.
                self._has_fresh_input_since_commit = False
            if not pmm_confirmed and was_previewing:
                # Evidence-based deviation handling for Gemini's sparse
                # delivery pattern. Deepgram emits 5-20 Korean partials
                # per sentence so `_from_preview` reaches
                # `deviation_streak=4` BEFORE commit — ClearPreview
                # releases ownership and commit arrives with PMM out
                # of PREVIEW. Gemini Live emits 1-2 input_transcript
                # updates per sentence; deviation_streak is structurally
                # unreachable pre-commit, so the commit itself is the
                # only surviving deviation signal.
                #
                # _on_commit emits RequestLiveTranslation whenever the
                # commit's whole-sentence similarity to the preview
                # seg's original falls below score_min — i.e. in both
                # the "partial of the same sentence the pastor is
                # still speaking" case AND the "off-script sentence"
                # case. Use a particle-tolerant substring check to
                # distinguish them:
                #
                #   - src IS compact/particle-tolerant substring of
                #     preview_seg.original → continuation. Preserve
                #     the preview (keep ownership, record seg + src
                #     in backup window so late tail Gemini English
                #     is still gated). Mirrors Deepgram's
                #     [A][skip][pmm-preview-shown] at main.py:3648.
                #
                #   - src is NOT substring → clear off-script. Release
                #     ownership and fall through so main.py broadcasts
                #     the raw Gemini final (live fallback). Do NOT
                #     record anything — recording either the preview
                #     seg's original or the off-script src in the
                #     backup window would silently suppress legitimate
                #     subsequent live English.
                prev_seg_id = getattr(prior_state, "seg_id", None)
                prev_seg = None
                if prev_seg_id:
                    prev_seg = next(
                        (s for s in self.pmm.segments
                         if str(s.get("segmentId") or "") == prev_seg_id),
                        None,
                    )
                prev_seg_original = (
                    str(prev_seg.get("original") or "").strip()
                    if prev_seg else ""
                )
                # Multi-signal continuation gate — a single exact-
                # substring check is insufficient on STT noise (replay
                # 2026-11-28: pastor said "첫 수학을 거두려면 한참이나
                # 남았지요." for S006 original "첫 수확을 거두려면 …";
                # commit arrived with src="첫 수학을 거두려면" — not a
                # substring due to 수학/수확 — and the old gate
                # released ownership so raw Gemini final "To reap the
                # first harvest, it takes quite a while." broadcast as
                # a competing caption over the reviewed one).
                # Reuses the empty-src branch's multi-signal gate for
                # consistency; see `_src_looks_like_continuation`.
                src_is_continuation = self._src_looks_like_continuation(
                    src,
                    prev_seg_original,
                    scored=None,  # non-empty branch does not precompute scored
                    prev_seg_id=prev_seg_id,
                )
                _diag(
                    "commit_preview_shown_no_confirm",
                    prev_state_kind=prior_state.kind,
                    prev_seg=prev_seg_id,
                    src_clip=_clip(src),
                    owns_before=self._pmm_owns_caption,
                    src_is_continuation=src_is_continuation,
                )
                if not src_is_continuation:
                    # Off-script commit under Gemini's sparse pattern.
                    # Release ownership, record NOTHING, fall through
                    # so the raw Gemini final reaches the audience.
                    _diag(
                        "commit_preview_shown_offscript_release",
                        prev_seg=prev_seg_id,
                        src_clip=_clip(src),
                    )
                    self._pmm_owns_caption = False
                    self._has_fresh_input_since_commit = False
                    self._last_interim_source = ""
                    return False
                # Continuation of the preview seg — preserve the
                # existing guard: record the preview seg's original
                # so subsequent partials/finals carrying any tail of
                # that segment are gated by the backup window.
                if prev_seg_original:
                    self._recent_confirmed_ko.append(
                        (time.time(), prev_seg_original)
                    )
                # Also record the pastor's commit Korean as a fallback
                # for finals whose Korean doesn't trace back to a
                # known seg.
                src_clean = _norm_ws(src)
                if src_clean:
                    self._recent_confirmed_ko.append(
                        (time.time(), src_clean)
                    )
                self._has_fresh_input_since_commit = False
                self._last_interim_source = ""
                return True
            self._last_interim_source = ""
            if pmm_confirmed:
                self._pmm_owns_caption = False
                return True
            return False
        except Exception as exc:  # pragma: no cover
            print("[PMM][gemini][commit-error]", exc)
            return False

    # ---- internals --------------------------------------------------------

    def _effective_config(self):
        """Gemini-specific matcher config.

        Differences from DEFAULT_CONFIG:
          - search_window_back=5 (vs default 1) so a pastor returning
            to an already-spoken segment can be re-matched.
          - search_window_forward widened to full segments while the
            cursor is at 0 (cold start can begin anywhere in the
            sermon).
          - partial_confirm_count=1 (vs default 2). Rationale: the
            matcher's non-adjacent gate historically required two
            cumulative drive_interim calls. Deepgram satisfies that
            trivially because its STT emits many interim transcripts
            per sentence (one every ~300ms). Gemini Live's input
            transcription typically delivers only 1-2 distinct
            drive_interim calls per short sentence, so the
            2-confirmation gate structurally blocks early display
            for the exact UX the operator requested ("display the
            full prepared English as soon as a distinctive opening
            phrase identifies the segment"). The score gates
            (score_min=0.78, score_margin=0.1, min_prefix_chars=8)
            stay unchanged, so the match still has to be strong and
            unambiguous on that one partial.
        """
        back = max(5, PMM_CONFIG.search_window_back)
        if self.pmm.cursor == 0:
            return _dc_replace(
                PMM_CONFIG,
                search_window_forward=max(
                    len(self.pmm.segments), PMM_CONFIG.search_window_forward
                ),
                search_window_back=back,
                partial_confirm_count=1,
            )
        return _dc_replace(
            PMM_CONFIG,
            search_window_back=back,
            partial_confirm_count=1,
        )

    async def _dispatch_preview_actions(self, actions: list) -> None:
        """Broadcast ShowPreview / ReplacePreview / ClearPreview to
        host + listener. PMM's own state machine ensures ShowPreview
        only fires on an actual state transition, so no additional
        dedup is applied here."""
        for action in actions:
            payload: Optional[dict[str, Any]] = None
            if isinstance(action, PMMShowPreview):
                prev_owns = self._pmm_owns_caption
                self._pmm_owns_caption = True
                self.pmm.preview_shown_at_ms = int(time.time() * 1000)
                _diag(
                    "show_preview",
                    seg=action.seg_id,
                    prev_owns=prev_owns,
                    owns=True,
                    cursor=self.pmm.cursor,
                    state_kind=self.pmm.state.kind,
                    reviewed_clip=_clip(action.reviewed_text),
                )
                trace = self.pmm.trace
                if trace:
                    trace.mark_preview(
                        seg_id=action.seg_id,
                        lock_score=self.pmm.state.lock_score,
                        prefix_len=self.pmm.state.confirmations,
                    )
                payload = {
                    "type": "translation",
                    "text": action.reviewed_text,
                    "payload": action.reviewed_text,
                    "lang": self.tgt_lang_full,
                    "meta": {
                        "mode": "reviewed",
                        "kind": "preview",
                        "seg_id": action.seg_id,
                        "utterance_id": trace.utterance_id if trace else None,
                        "source_version": "sermon-review",
                    },
                    "orgId": self.org_id,
                    "roomId": self.room_id,
                }
            elif isinstance(action, PMMReplacePreview):
                prev_owns = self._pmm_owns_caption
                self._pmm_owns_caption = True
                self.pmm.preview_shown_at_ms = int(time.time() * 1000)
                _diag(
                    "replace_preview",
                    from_seg=action.from_seg_id,
                    to_seg=action.to_seg_id,
                    prev_owns=prev_owns,
                    owns=True,
                    cursor=self.pmm.cursor,
                    state_kind=self.pmm.state.kind,
                    reviewed_clip=_clip(action.reviewed_text),
                )
                trace = self.pmm.trace
                if trace:
                    trace.mark_corrective_replacement(
                        from_seg_id=action.from_seg_id,
                        to_seg_id=action.to_seg_id,
                    )
                payload = {
                    "type": "translation",
                    "text": action.reviewed_text,
                    "payload": action.reviewed_text,
                    "lang": self.tgt_lang_full,
                    "meta": {
                        "mode": "reviewed",
                        "kind": "preview_replace",
                        "from_seg_id": action.from_seg_id,
                        "seg_id": action.to_seg_id,
                        "utterance_id": trace.utterance_id if trace else None,
                        "source_version": "sermon-review",
                    },
                    "orgId": self.org_id,
                    "roomId": self.room_id,
                }
            elif isinstance(action, PMMClearPreview):
                prev_owns = self._pmm_owns_caption
                self._pmm_owns_caption = False
                self.pmm.preview_shown_at_ms = None
                # Deviation detected — the on-screen caption state
                # is out-of-sync with the segment we last broadcast.
                # Reset last_broadcast_seg_id so that if the pastor
                # returns to the same seg after the deviation, we
                # re-broadcast rather than suppress.
                self._last_broadcast_seg_id = None
                _diag(
                    "clear_preview",
                    prev_owns=prev_owns,
                    owns=False,
                    cursor=self.pmm.cursor,
                    state_kind=self.pmm.state.kind,
                    reason="pmm_deviation",
                )
                trace = self.pmm.trace
                if trace:
                    trace.mark_deviation()
                payload = {
                    "type": "translation",
                    "text": "",
                    "payload": "",
                    "lang": self.tgt_lang_full,
                    "meta": {
                        "mode": "reviewed",
                        "kind": "preview_clear",
                        "utterance_id": trace.utterance_id if trace else None,
                    },
                    "orgId": self.org_id,
                    "roomId": self.room_id,
                }
            if payload is None:
                continue
            await self._send_to_producer(payload)
            await self._broadcast_to_room(payload)

    async def _replay_pending_empty_src(self, src_korean: str) -> None:
        """Broadcast a previously-suppressed empty-src English through
        the senders now that we have a Korean source to attach. One
        shot — clears the buffer regardless of result."""
        text = self._pending_empty_src_text
        is_final = self._pending_empty_src_is_final
        self._pending_empty_src_text = None
        self._pending_empty_src_is_final = False
        if not text:
            return
        seq = self._next_seq()
        meta: dict[str, Any] = {
            "mode": "gemini_live_translate",
            "provider": self.provider,
            "engine": self.engine_name,
            "partial": not is_final,
            "is_final": is_final,
            "segment_id": seq,
            "rev": 0,
            "seq": seq,
            "preview_epoch": 0,
            "replay_reason": "out_of_order_korean_after_english",
            # Carry source on the legacy `type: translation` payload
            # too, matching the main Gemini broadcast meta.
            "source_text": src_korean,
            "source_lang": self.src_lang_full,
        }
        if self.org_id:
            meta["org_id"] = self.org_id
        if self.room_id:
            meta["room_id"] = self.room_id
        if self.service_key:
            meta["service_key"] = self.service_key
        if self.church_slug:
            meta["church_slug"] = self.church_slug
        new_shape = {
            "mode": "live" if is_final else "realtime",
            "text": text,
            "seq": seq,
            "src": {"text": src_korean, "lang": self.src_lang_full},
            "tgt": {"lang": self.tgt_lang_full},
            "meta": meta.copy(),
            "orgId": self.org_id,
            "roomId": self.room_id,
        }
        legacy_shape = {
            "type": "translation",
            "payload": text,
            "lang": self.tgt_lang_full,
            "meta": meta.copy(),
        }
        await self._send_to_producer(new_shape)
        await self._send_to_producer(legacy_shape)
        await self._broadcast_to_room(new_shape)
        await self._broadcast_to_room(legacy_shape)
        self._emit_pub(
            kind="final" if is_final else "partial",
            action="publish",
            reason="replay_pending_empty_src",
            korean=src_korean,
            english=text,
            seq=seq,
            dests=["host", "room"],
        )
        print(
            f"[PMM][gemini][replay-empty-src] is_final={is_final} "
            f"seq={seq} text='{text[:50]}' src='{src_korean[:40]}'"
        )

    def _seg_index(self, seg_id: str) -> Optional[int]:
        for i, s in enumerate(self.pmm.segments):
            if str(s.get("segmentId") or "") == seg_id:
                return i
        return None

    def _advance_cursor_monotonic(self, seg_id: str) -> None:
        """Advance the sermon cursor only FORWARD. If the matched seg
        is behind the current cursor (pastor returned to an earlier
        segment), the cursor stays where it is — no rewind.
        """
        idx = self._seg_index(seg_id)
        if idx is None:
            return
        target = idx + 1
        if target > self.pmm.cursor:
            # Use the production state's advance method where
            # available, but guard against a non-monotonic
            # implementation by also writing the max.
            try:
                self.pmm.advance_cursor_to(seg_id)
            except Exception:
                pass
            if self.pmm.cursor < target:
                self.pmm.cursor = target

    async def _on_confirm(self, seg_id: str, src_ko: str) -> None:
        """Handle ConfirmAndAdvanceCursor. Core caption policy:
        same seg_id as last broadcast → suppress (keep caption
        stable, do NOT advance cursor); else broadcast and advance
        cursor monotonically."""
        same_as_last = seg_id == self._last_broadcast_seg_id
        _diag(
            "confirm_entry",
            seg=seg_id,
            same_as_last=same_as_last,
            last_broadcast_seg=self._last_broadcast_seg_id,
            cursor=self.pmm.cursor,
            src_clip=_clip(src_ko),
        )
        if same_as_last:
            # Repetition / split-turn of the already-visible seg.
            # Don't broadcast, don't advance cursor. Reset PMM's
            # per-utterance state so the next utterance starts from
            # IDLE; keep the caption unchanged.
            self.pmm.reset_for_next_utterance()
            self._pmm_owns_caption = False
            # Keep the segment's original in the backup window so
            # Gemini's own turn_complete final for this sentence is
            # dropped by should_suppress_gemini_final if reached.
            seg = next(
                (s for s in self.pmm.segments
                 if str(s.get("segmentId") or "") == seg_id),
                None,
            )
            if seg:
                orig = str(seg.get("original") or "").strip()
                if orig:
                    self._recent_confirmed_ko.append((time.time(), orig))
            _diag("suppress_same_seg", seg=seg_id)
            return

        # Different seg from last broadcast (first time OR a return
        # after visiting another seg). Advance cursor monotonically,
        # broadcast, record.
        self._advance_cursor_monotonic(seg_id)
        trace = self.pmm.trace
        if trace:
            trace.mark_committed(whole_sentence_score=None, source="reviewed")
            trace.emit()
        self.pmm.reset_for_next_utterance()
        self._pmm_owns_caption = False

        seg = next(
            (s for s in self.pmm.segments
             if str(s.get("segmentId") or "") == seg_id),
            None,
        )
        if not seg:
            return
        reviewed_text = (
            str(seg.get("reviewedTranslation") or "").strip()
            or str(seg.get("appTranslation") or "").strip()
        )
        segment_original = str(seg.get("original") or "").strip()
        if segment_original:
            self._recent_confirmed_ko.append((time.time(), segment_original))
        if not reviewed_text:
            return

        self._last_broadcast_seg_id = seg_id
        seq = self._next_seq()
        meta_payload: dict[str, Any] = {
            "mode": "reviewed",
            "partial": False,
            "segment_id": seq,
            "reviewed_segment_id": seg_id,
            "rev": 0,
            "seq": seq,
            "is_final": True,
            "source_text": src_ko,
            # Align with the Gemini live path's meta so the legacy
            # translation shape also carries the source language and
            # a receiver never has to infer it.
            "source_lang": self.src_lang_full,
            "source_version": "sermon-review",
            "provider": self.provider,
            "engine": self.engine_name,
        }
        if self.org_id:
            meta_payload["org_id"] = self.org_id
        if self.room_id:
            meta_payload["room_id"] = self.room_id
        if self.service_key:
            meta_payload["service_key"] = self.service_key
        if self.church_slug:
            meta_payload["church_slug"] = self.church_slug
        reviewed_final = {
            "mode": "reviewed",
            "text": reviewed_text,
            "seq": seq,
            "src": {"text": src_ko, "lang": self.src_lang_full},
            "tgt": {"lang": self.tgt_lang_full},
            "meta": meta_payload.copy(),
            "orgId": self.org_id,
            "roomId": self.room_id,
        }
        reviewed_final_legacy = {
            "type": "translation",
            "payload": reviewed_text,
            "lang": self.tgt_lang_full,
            "meta": meta_payload.copy(),
        }
        await self._send_to_producer(reviewed_final)
        await self._send_to_producer(reviewed_final_legacy)
        await self._broadcast_to_room(reviewed_final)
        await self._broadcast_to_room(reviewed_final_legacy)
        await self._broadcast_to_room(
            {"type": "final_kr", "text": src_ko}
        )
        _diag(
            "broadcast_reviewed_final",
            seg=seg_id,
            seq=seq,
            owns=self._pmm_owns_caption,
            text_clip=_clip(reviewed_text),
            src_clip=_clip(src_ko),
        )
        self._emit_pub(
            kind="final",
            action="publish",
            reason="broadcast_reviewed_final",
            korean=src_ko,
            english=reviewed_text,
            seg_id=seg_id,
            seq=seq,
            dests=["host", "room"],
        )
