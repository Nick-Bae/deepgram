"""Session capture for Gemini PMM debugging.

Logging-only. No behavior change. Writes one JSONL file containing, in
arrival order:

  * `provider` events — each GeminiServerContent frame received from
    the Gemini Live API (input_transcript, output_transcript,
    turn_complete, interrupted, has_audio).
  * `pmm_diag` events — every `_diag(...)` call emitted by
    gemini_pmm.py (show_preview, clear_preview, partial_allow,
    broadcast_reviewed_final, deviation_vetoed_preview_continuation,
    etc.). Mirrors what `[PMM-DIAG]` prints to stdout.
  * `outbound` events — every payload the pipeline sends via
    `_send_to_producer` (host) or `_broadcast_to_room` (room). Role
    tags which path. Captures meta + text clip; NOT the audio.
  * `session_init` event — org_id/room_id/service_key/church_slug and
    the reviewed-sermon segments the pipeline was built with. Lets
    an offline replay reconstruct the exact matcher inputs.

Enabled by setting `PMM_GEMINI_CAPTURE_FILE=/abs/path/capture.jsonl`
before starting the backend. Appends. Creates parent dirs on first
write. Swallows all errors so the hot path cannot break on a disk
hiccup or permission issue.

Operator restarts the backend with the env var set, runs the
passage once, stops the backend, hands over the JSONL. The passage
is then replayable offline with no further live run.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Optional


_CAPTURE_FILE: Optional[str] = (os.getenv("PMM_GEMINI_CAPTURE_FILE") or "").strip() or None
_LOCK = threading.Lock()
_DIRS_READY = False


def is_enabled() -> bool:
    return _CAPTURE_FILE is not None


def _ensure_parent() -> None:
    global _DIRS_READY
    if _DIRS_READY or _CAPTURE_FILE is None:
        return
    try:
        parent = os.path.dirname(_CAPTURE_FILE)
        if parent:
            os.makedirs(parent, exist_ok=True)
    except Exception:
        pass
    _DIRS_READY = True


def write(kind: str, **fields: Any) -> None:
    """Append one event. No-op if capture is disabled. Never raises."""
    if _CAPTURE_FILE is None:
        return
    try:
        _ensure_parent()
        payload = {
            "t_ms": int(time.time() * 1000),
            "kind": kind,
            **fields,
        }
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with _LOCK:
            with open(_CAPTURE_FILE, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.write("\n")
    except Exception:
        pass
