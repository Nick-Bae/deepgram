"""Regression: the Gemini idle-flush constants must be defined at the
module level of app.main.

They are referenced inside the hybrid WS handler's inner function
_schedule_idle_flush, which Python resolves lazily. If either constant
is missing, hybrid sessions NameError the first time Gemini output
goes idle — not at import, not in CI handshake tests, only in
production the first time a real microphone session pauses.

See the 2026-12-07 production incident on revision 00189-5n7
(HYBRID_ENGINE_ENABLED=1): 'Gemini leg failed: name
"GEMINI_LIVE_IDLE_FLUSH_MS" is not defined'.
"""
from __future__ import annotations


def test_gemini_live_idle_flush_ms_defined_in_range() -> None:
    from app import main

    assert hasattr(main, "GEMINI_LIVE_IDLE_FLUSH_MS"), (
        "GEMINI_LIVE_IDLE_FLUSH_MS missing; hybrid _schedule_idle_flush "
        "will NameError at runtime"
    )
    value = main.GEMINI_LIVE_IDLE_FLUSH_MS
    assert isinstance(value, int)
    assert 200 <= value <= 5000


def test_gemini_live_mid_sentence_grace_ms_defined_in_range() -> None:
    from app import main

    assert hasattr(main, "GEMINI_LIVE_MID_SENTENCE_GRACE_MS"), (
        "GEMINI_LIVE_MID_SENTENCE_GRACE_MS missing; hybrid "
        "_schedule_idle_flush will NameError at runtime"
    )
    value = main.GEMINI_LIVE_MID_SENTENCE_GRACE_MS
    assert isinstance(value, int)
    assert 0 <= value <= 5000
