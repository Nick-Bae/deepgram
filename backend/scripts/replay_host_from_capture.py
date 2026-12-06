"""Host-side symptom replay from a saved PMM_GEMINI_CAPTURE_FILE.

Walks the capture's `role=host` outbound events in arrival order and
simulates the state transitions that TranslationBox.tsx's receive
useEffect would apply, reporting the trajectory of the host's
`translated` state (its current displayed caption).

The host page has TWO receive paths that both feed one display:
  * useDeepgramProducer  → lastTranslation state (from the host's own
                          /ws/stt/gemini-live-translate socket)
  * useTranslationSocket → last state (from the broadcast room WS)

Backend emits each payload to BOTH; our capture records `role=host`
for the producer-side send. Per TranslationBox:4843-4939 the useEffect
picks the higher of (lastTranslation.seq, last.seq) and renders
incoming.text. The simulation below models that single effective path.

Behaviour this models (TranslationBox useEffect summary, verbatim semantics):
  - For a message with meta.is_final=true and seq<=lastHandledSeq: skip.
  - For a non-final message: setTranslated(incoming) iff
      dwellElapsed >= 1500 ms OR incoming.length >= 30
    where dwellElapsed = now - lastFinalTranslatedAt.
  - For a final message passing dedup: setTranslated(incoming);
    lastFinalTranslatedAt = now; lastHandledSeq = seq.
  - Reviewed messages: have no `partial`/`is_final` on the preview
    payload → treated as non-final; length gate (reviewed previews are
    always long) ensures setTranslated(incoming).

Does NOT model TTS / audio / correction UI — only the displayed
caption state the user sees.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def load_rows(p: Path) -> list[dict]:
    rows = []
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", help="path to capture.jsonl")
    parser.add_argument("--window-around", help="PMM diag evt name to centre the window on",
                        default="show_preview")
    parser.add_argument("--window-pre-ms", type=int, default=5000)
    parser.add_argument("--window-post-ms", type=int, default=15000)
    parser.add_argument("--seg", help="filter to this seg_id (optional)", default=None)
    args = parser.parse_args()

    rows = load_rows(Path(args.capture))
    if not rows:
        print("empty capture")
        sys.exit(1)

    # Find window centre
    centre = None
    for r in rows:
        if r.get("kind") != "pmm_diag":
            continue
        if r.get("evt") != args.window_around:
            continue
        if args.seg and r.get("seg") != args.seg:
            continue
        centre = r
        break
    if centre is None:
        print(f"no pmm_diag {args.window_around} ({args.seg}) found")
        sys.exit(2)
    t0 = centre["t_ms"]
    lo = t0 - args.window_pre_ms
    hi = t0 + args.window_post_ms

    print(f"window: {args.window_around} seg={centre.get('seg')} t_ms={t0}")
    print(f"window bounds: {lo} .. {hi} ({(hi-lo)/1000:.1f}s)")

    # Replay state — initial values mirror TranslationBox mount defaults.
    translated: str = ""
    last_final_translated_at: int = 0  # ms clock
    last_handled_seq: int = 0

    # Walk host-bound outbound events in the window.
    host_outbound = [
        r for r in rows
        if r.get("kind") == "outbound" and r.get("role") == "host"
        and lo <= r.get("t_ms", 0) <= hi
    ]
    print(f"\nhost-bound outbound events in window: {len(host_outbound)}")

    print(f"\n{'rel_ms':>8} {'mode':<22} {'partial':<8} {'is_final':<9} {'seq':<6} text")
    print("-" * 140)
    for ev in host_outbound:
        rel = ev["t_ms"] - t0
        mode = ev.get("mode") or ""
        partial = ev.get("partial")
        is_final = bool(ev.get("is_final"))
        seq = ev.get("seq")
        text = ev.get("text_clip") or ""
        print(f"{rel:>+8} {mode:<22} {str(partial):<8} {str(is_final):<9} {str(seq):<6} {text[:70]!r}")

    # Simulated effect: emit translated-state transitions
    print(f"\n{'rel_ms':>8} translated-state transition (what the host displays)")
    print("-" * 140)
    prev_translated = translated
    for ev in host_outbound:
        rel = ev["t_ms"] - t0
        now_ms = ev["t_ms"]
        incoming = (ev.get("text_clip") or "").strip()
        meta_is_final = bool(ev.get("is_final"))
        seq = ev.get("seq") or 0

        # Skip empty payloads.
        if not incoming:
            continue
        # Dedup: a repeat final for the same seq is a no-op.
        if meta_is_final and seq and seq <= last_handled_seq:
            print(f"{rel:>+8} (skip dedup: final seq={seq} already handled)")
            continue

        if meta_is_final:
            # Final: setTranslated + update lastFinalTranslatedAt.
            translated = incoming
            last_final_translated_at = now_ms
            if seq:
                last_handled_seq = seq
            tag = "final"
        else:
            # Partial branch: dwell OR length gate.
            dwell = now_ms - last_final_translated_at if last_final_translated_at else 1_000_000
            if dwell >= 1500 or len(incoming) >= 30:
                translated = incoming
                tag = f"partial ok (dwell={dwell}ms len={len(incoming)})"
            else:
                tag = f"partial gated (dwell={dwell}ms<1500 and len={len(incoming)}<30)"

        if translated != prev_translated:
            print(f"{rel:>+8} [{tag}] translated → {translated[:100]!r}")
            prev_translated = translated
        else:
            # No visible change but log the attempt
            print(f"{rel:>+8} [{tag}] (no caption change; same as prior)")

    print("\n=== FINAL HOST translated STATE ===")
    print(f"  {translated[:140]!r}")


if __name__ == "__main__":
    main()
