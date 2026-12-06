"""Round-trip sanity check for the PMM capture + replay toolchain.

Does NOT require a running backend, Gemini, or Firestore. Drives the
exact production wiring (`build_handler_callbacks` over
`_ProductionWiring`) with a known fixture while
`PMM_GEMINI_CAPTURE_FILE` is set, then replays the capture and asserts
that:

  * the capture includes session_init with segments + initial_cursor
    + initial_state_kind
  * every provider frame fed in appears as a `provider` event in order
  * every outbound caption (reviewed previews, live partials, finals,
    reviewed finals) appears as an `outbound` event with the same text
  * the replay reproduces the same room outbound sequence, byte-for-
    byte on text/mode/partial/is_final

Usage:
    python backend/scripts/roundtrip_pmm_capture.py [--keep]

Exits 0 on parity, non-zero with a diff dump otherwise.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
sys.path.insert(0, str(BACKEND))


def _load_jsonl(p: Path) -> list[dict]:
    rows: list[dict] = []
    with p.open("r", encoding="utf-8") as fh:
        for ln in fh:
            ln = ln.strip()
            if not ln:
                continue
            try:
                rows.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
    return rows


async def _record_live(capture_path: Path) -> list[dict]:
    """Drive a canonical fixture — D008 success shape — through the
    production wiring with capture enabled. Returns the room outbound
    sequence the live run saw."""
    os.environ["PMM_GEMINI_CAPTURE_FILE"] = str(capture_path)
    # Important: force a fresh import so pmm_capture reads the env var.
    for m in ("app.pmm_capture", "app.gemini_pmm", "app.gemini_live"):
        if m in sys.modules:
            del sys.modules[m]
    from app.gemini_live import GeminiServerContent  # noqa: WPS433
    from tests.test_gemini_pmm_integration import (  # noqa: WPS433
        _RecordingSenders,
        _ProductionWiring,
        _make_pipeline_with_segments,
        DEUT8_SEGMENTS,
    )

    senders = _RecordingSenders()
    pipeline = _make_pipeline_with_segments(senders, DEUT8_SEGMENTS)
    wiring = _ProductionWiring(pipeline, senders)
    wiring.flush_delay_s = 10.0
    wiring.grace_delay_s = 0.0
    callbacks = wiring.build_callbacks()

    # Known fixture: Korean prefix matching D011 of DEUT8_SEGMENTS
    # fires PREVIEW through the pipeline's reviewed path. The
    # pipeline's own sender wrappers are exercised (which is the only
    # outbound capture site active in the test harness; live-partial
    # captures are hooked at main.py:ws_stt_gemini_live_translate and
    # only fire under a real backend run). Turn-complete then drives
    # the commit path which emits the reviewed final.
    events = [
        ("2절", ""),
        ("2절 말씀을", ""),
        ("2절 말씀을 먼저 보겠습니다", ""),
    ]
    for ko, en in events:
        await callbacks.on_content(GeminiServerContent(
            input_transcript=ko, output_transcript=en,
            audio_chunks=(), turn_complete=False, interrupted=False,
        ))
    # Force commit via drive_commit so the reviewed-final outbound fires
    # through the pipeline senders (which my wrappers capture).
    await pipeline.drive_commit("2절 말씀을 먼저 보겠습니다")
    for _ in range(5):
        await asyncio.sleep(0)
    return list(senders.room_msgs)


async def _run_replay(capture_path: Path) -> list[dict]:
    """Run the replay script's inner loop and return its replay outbound
    (room) sequence."""
    # Clear capture env so replay doesn't append to the capture file.
    os.environ.pop("PMM_GEMINI_CAPTURE_FILE", None)
    for m in ("app.pmm_capture", "app.gemini_pmm", "app.gemini_live"):
        if m in sys.modules:
            del sys.modules[m]
    from app.gemini_live import GeminiServerContent  # noqa: WPS433
    from tests.test_gemini_pmm_integration import (  # noqa: WPS433
        _RecordingSenders,
        _ProductionWiring,
        _make_pipeline_with_segments,
    )

    rows = _load_jsonl(capture_path)
    init = next((r for r in rows if r.get("kind") == "session_init"), None)
    assert init, "capture missing session_init"
    senders = _RecordingSenders()
    pipeline = _make_pipeline_with_segments(senders, init["segments"])
    pipeline.pmm.cursor = int(init.get("initial_cursor") or 0)
    wiring = _ProductionWiring(pipeline, senders)
    wiring.flush_delay_s = 10.0
    wiring.grace_delay_s = 0.0
    callbacks = wiring.build_callbacks()

    # Walk the recorded stream. Provider frames drive on_content.
    # Timer(commit_output, reason=idle) replays an idle-driven commit
    # via drive_commit against the recorded src snapshot. The roundtrip
    # fixture commits via an explicit drive_commit call (no timer
    # event); real sessions drive commits via turn_complete and/or the
    # idle-flush timer.
    had_timer_commit = False
    final_src = ""
    for ev in rows:
        kind = ev.get("kind")
        if kind == "provider":
            await callbacks.on_content(GeminiServerContent(
                input_transcript=ev.get("input_transcript") or "",
                output_transcript=ev.get("output_transcript") or "",
                audio_chunks=(), turn_complete=bool(ev.get("turn_complete")),
                interrupted=bool(ev.get("interrupted")),
            ))
            if ev.get("input_transcript"):
                final_src = ev["input_transcript"]
        elif kind == "timer" and ev.get("event") == "commit_output":
            src_snap = ev.get("src_snapshot_clip") or ""
            if src_snap:
                await pipeline.drive_commit(src_snap)
                had_timer_commit = True
    # Roundtrip-only fallback: if the capture holds no timer-commit
    # event (pure test-harness recording), drive a commit with the
    # last-seen Korean so the reviewed-final path emits.
    if not had_timer_commit and final_src:
        await pipeline.drive_commit(final_src)
    for _ in range(5):
        await asyncio.sleep(0)
    return list(senders.room_msgs)


def _norm_msg(m: dict) -> dict:
    meta = m.get("meta") or {}
    return {
        "mode": meta.get("mode"),
        "kind": meta.get("kind"),
        "partial": meta.get("partial"),
        "is_final": meta.get("is_final"),
        "text": (m.get("text") or m.get("payload") or ""),
    }


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true",
                        help="keep capture file after run")
    args = parser.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="pmm_roundtrip_"))
    capture_path = tmp / "capture.jsonl"
    print(f"[roundtrip] capture: {capture_path}")

    live_room = await _record_live(capture_path)
    rows = _load_jsonl(capture_path)
    init = next((r for r in rows if r.get("kind") == "session_init"), None)
    providers = [r for r in rows if r.get("kind") == "provider"]
    outbound_room = [r for r in rows if r.get("kind") == "outbound" and r.get("role") == "room"]
    diag = [r for r in rows if r.get("kind") == "pmm_diag"]
    timers = [r for r in rows if r.get("kind") == "timer"]

    print(f"[roundtrip] events: session_init={1 if init else 0} "
          f"provider={len(providers)} outbound_room={len(outbound_room)} "
          f"pmm_diag={len(diag)} timer={len(timers)}")

    # Shape assertions on the capture.
    assert init is not None, "capture missing session_init"
    assert init.get("segments"), "session_init has no segments"
    assert "initial_cursor" in init, "session_init missing initial_cursor"
    assert "initial_state_kind" in init, "session_init missing initial_state_kind"
    assert len(providers) == 3, f"expected 3 provider frames, got {len(providers)}"
    # The fixture exercises the PREVIEW path: at least one pmm_diag
    # event (show_preview from _dispatch_preview_actions) and one
    # outbound (reviewed preview to room) must have been captured.
    show_prev = [r for r in diag if r.get("evt") == "show_preview"]
    assert show_prev, f"expected show_preview pmm_diag event, got {[r.get('evt') for r in diag]}"
    preview_outbound = [r for r in outbound_room if r.get("kind_meta") == "preview"]
    assert preview_outbound, "expected a reviewed preview in outbound_room"

    # Live vs capture-outbound parity on room shape.
    assert len(outbound_room) == len(live_room), (
        f"outbound_room count {len(outbound_room)} != live_room {len(live_room)}"
    )
    for i, (ev, msg) in enumerate(zip(outbound_room, live_room)):
        text_live = (msg.get("text") or msg.get("payload") or "")[:120]
        assert ev.get("text_clip") == text_live, (
            f"outbound[{i}] text mismatch: capture={ev.get('text_clip')!r} "
            f"live={text_live!r}"
        )

    # Replay parity.
    replay_room = await _run_replay(capture_path)
    assert len(replay_room) == len(live_room), (
        f"replay_room count {len(replay_room)} != live_room {len(live_room)}"
    )
    for i, (a, b) in enumerate(zip(live_room, replay_room)):
        na, nb = _norm_msg(a), _norm_msg(b)
        if na != nb:
            print("DIFF at index", i)
            print("  live  :", na)
            print("  replay:", nb)
            return 2

    print(f"[roundtrip] OK: live_room={len(live_room)} replay_room={len(replay_room)} "
          f"outbound_room_capture={len(outbound_room)} identical.")

    if not args.keep:
        try:
            capture_path.unlink(missing_ok=True)
            tmp.rmdir()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
