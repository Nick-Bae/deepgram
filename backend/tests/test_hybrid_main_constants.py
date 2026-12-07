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


def test_idle_flush_inner_fn_resolves_constants_via_module_globals() -> None:
    """Exercise the exact LEGB path the production NameError traversed.

    The real hybrid handler creates _schedule_idle_flush as an inner
    function whose globals are app.main's module __dict__. Python
    resolves bare names in function bodies through Local → Enclosing
    → Global → Builtin. By compiling a tiny inner function against
    app.main.__dict__ and actually calling it, we prove both names
    resolve from module scope the same way the real inner function
    does — not just that they exist on the module, but that a
    function compiled with those globals can read them.
    """
    import asyncio
    import textwrap
    from app import main

    src = textwrap.dedent(
        """
        async def _probe():
            # Exactly the two references that triggered the 2026-12-07
            # production NameError on hybrid revision 00189-5n7.
            idle_sec = GEMINI_LIVE_IDLE_FLUSH_MS / 1000.0
            grace_sec = GEMINI_LIVE_MID_SENTENCE_GRACE_MS / 1000.0
            return idle_sec, grace_sec
        """
    )
    ns: dict = {}
    exec(compile(src, "<idle_flush_probe>", "exec"), main.__dict__, ns)

    idle_sec, grace_sec = asyncio.run(ns["_probe"]())
    assert idle_sec > 0
    assert grace_sec >= 0
