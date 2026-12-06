"""Offline replay of a PMM_GEMINI_CAPTURE_FILE JSONL.

Reads one capture file produced by a local backend run, reconstructs
the production wiring with the recorded sermon segments + starting
matcher state, feeds the recorded provider frames and timer-driven
idle commits back through `build_handler_callbacks` in their original
order, and prints:

  * each outbound caption (what the host/room receives this run)
  * each PMM diag event (same shape as [PMM-DIAG] stdout lines)
  * a parity check against the original captured outbound sequence

Usage:
    python backend/scripts/replay_pmm_capture.py <capture.jsonl> \\
        [--verbose]

Behavior-free: only the recorded provider frames + idle-commit markers
drive the replay, so re-running on a changed codebase shows exactly
how that change would have handled the recorded session.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
sys.path.insert(0, str(BACKEND))

from app.gemini_live import GeminiServerContent  # noqa: E402
from tests.test_gemini_pmm_integration import (  # noqa: E402
    _RecordingSenders,
    _ProductionWiring,
    _make_pipeline_with_segments,
)


def _load(capture_path: Path) -> list[dict]:
    rows: list[dict] = []
    with capture_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _fmt_outbound_captured(ev: dict) -> str:
    return (
        f"role={ev.get('role')} "
        f"mode={ev.get('mode')} kind={ev.get('kind_meta')} "
        f"partial={ev.get('partial')} is_final={ev.get('is_final')} "
        f"seq={ev.get('seq')} seg={ev.get('seg_id')} "
        f"text={ev.get('text_clip')!r}"
    )


def _fmt_outbound_replay(m: dict) -> str:
    meta = m.get("meta") or {}
    return (
        f"mode={meta.get('mode')} "
        f"kind={meta.get('kind')} partial={meta.get('partial')} "
        f"is_final={meta.get('is_final')} "
        f"seq={meta.get('seq') or meta.get('segment_id')} "
        f"seg={meta.get('seg_id')} "
        f"text={(m.get('text') or m.get('payload') or '')[:120]!r}"
    )


async def replay(capture_path: Path, verbose: bool) -> int:
    rows = _load(capture_path)
    if not rows:
        print(f"[replay] empty capture: {capture_path}")
        return 1

    init = next((r for r in rows if r.get("kind") == "session_init"), None)
    if not init:
        print("[replay] missing session_init event; cannot rebuild pipeline")
        return 2

    segments = init.get("segments") or []
    cursor = int(init.get("initial_cursor") or 0)
    enabled = bool(init.get("matcher_enabled"))
    initial_state = init.get("initial_state_kind")

    # Preserve interleaved order of provider frames and timer events so
    # idle commits fire at the same relative point in the stream.
    streaming = [
        r for r in rows
        if r.get("kind") in ("provider", "timer", "pmm_diag", "outbound")
    ]
    providers = [r for r in streaming if r.get("kind") == "provider"]
    timers = [r for r in streaming if r.get("kind") == "timer"]
    captured_outbound = [r for r in streaming if r.get("kind") == "outbound"]
    captured_room_outbound = [r for r in captured_outbound if r.get("role") == "room"]
    captured_diag = [r for r in streaming if r.get("kind") == "pmm_diag"]

    print(
        f"[replay] segments={len(segments)} cursor={cursor} "
        f"enabled={enabled} initial_state={initial_state} "
        f"provider_frames={len(providers)} timer_events={len(timers)} "
        f"captured_room_outbound={len(captured_room_outbound)} "
        f"captured_pmm_diag={len(captured_diag)}"
    )

    senders = _RecordingSenders()
    pipeline = _make_pipeline_with_segments(senders, segments)
    if cursor:
        pipeline.pmm.cursor = cursor
    wiring = _ProductionWiring(pipeline, senders)
    callbacks = wiring.build_callbacks()

    # Replay: walk the interleaved stream. provider → on_content.
    # timer(commit_output, reason=idle) → invoke _commit_output path
    # directly by dispatching a turn_complete frame if the capture
    # shows one, otherwise drive_commit against the recorded snapshot.
    # The simplest honest route is to replay providers only and let the
    # _ProductionWiring idle-flush fire on its own real-time clock.
    # Keeping both options so operators can bisect.
    for ev in streaming:
        kind = ev.get("kind")
        if kind == "provider":
            await callbacks.on_content(GeminiServerContent(
                input_transcript=ev.get("input_transcript") or "",
                output_transcript=ev.get("output_transcript") or "",
                audio_chunks=(),
                turn_complete=bool(ev.get("turn_complete")),
                interrupted=bool(ev.get("interrupted")),
            ))
        elif kind == "timer" and ev.get("event") == "commit_output":
            # Deterministic idle-commit injection — the recorded snapshot
            # is what the live run called drive_commit with. Feed the
            # same Korean to drive_commit so reviewed-lookup / dedup run
            # exactly as live.
            src_snapshot = ev.get("src_snapshot_clip") or ""
            if src_snapshot:
                await pipeline.drive_commit(src_snapshot)
    for _ in range(3):
        await asyncio.sleep(0)

    # Emit parity report. Only `room` outbound is compared (the host
    # socket mirrors it on both the gemini partial path and the reviewed
    # path).
    replay_room = [m for m in senders.room_msgs if (m.get("meta") or {}).get("mode")]
    print("\n=== captured outbound (room role, chronological) ===")
    for ev in captured_room_outbound:
        print("  " + _fmt_outbound_captured(ev))

    print(f"\n=== replay outbound (room, {len(replay_room)} msgs) ===")
    for m in replay_room:
        print("  " + _fmt_outbound_replay(m))

    if verbose:
        print("\n=== captured pmm_diag events ===")
        for ev in captured_diag:
            evt = ev.get("evt")
            seg = ev.get("seg")
            cursor_v = ev.get("cursor")
            print(f"  evt={evt} seg={seg} cursor={cursor_v}")

    print(
        f"\n[replay] captured_room_count={len(captured_room_outbound)} "
        f"replay_room_count={len(replay_room)} "
        f"final_state_kind={pipeline.pmm.state.kind} "
        f"owns={pipeline._pmm_owns_caption}"
    )
    # Exit non-zero if room outbound counts diverge — signal to the
    # operator that current code would emit a different caption sequence
    # from the captured live run.
    return 0 if len(replay_room) == len(captured_room_outbound) else 3


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", help="path to capture.jsonl")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    path = Path(args.capture).resolve()
    if not path.exists():
        print(f"not found: {path}")
        sys.exit(66)
    sys.exit(asyncio.run(replay(path, verbose=args.verbose)))


if __name__ == "__main__":
    main()
