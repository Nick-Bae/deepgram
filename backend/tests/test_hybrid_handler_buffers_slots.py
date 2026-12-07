"""Regression tests for the hybrid handler's buffer-field contract.

Production incident 2026-12-07: the hybrid Deepgram+Gemini handler
in main.py reads and writes `source_at_first_output`, `has_output`,
and `discard_input_until_output` on `_buffers` (a `HandlerBuffers`
instance), but `HandlerBuffers.__slots__` only declared `source` and
`output`. The first idle-flush raised:

    AttributeError: 'HandlerBuffers' object has no attribute
    'source_at_first_output'

at main.py line 6021. The exception propagated out of `_commit_output`
into `_flush_if_idle`, whose try/except only catches `CancelledError`,
so the task died silently. The `hybrid.clear_gemini_turn_taint()` line
never ran, which left `gemini_turn_tainted_by_preview` set to True for
the rest of the session — every subsequent Gemini partial, including
the pastor's spontaneous off-script Korean, was suppressed with
reason=`preview_tainted_turn` before reaching `publish_english`.
Viewers saw no English for the spontaneous sentence.

Cloud Run log evidence from room_f629e105e06f, revision
worshiptranslate-backend-00191-58d, is reproduced in the PR body.

These tests document the field contract. They FAIL on the deployed
source (missing slots) and PASS after the fix (slots added).
"""

from __future__ import annotations

from app.gemini_live import HandlerBuffers


def test_handler_buffers_declares_hybrid_commit_output_fields() -> None:
    """main.py `_commit_output` reads and writes 5 fields. Each must
    be present in `__slots__` so attribute access does not raise."""
    expected = {
        "source",
        "output",
        "source_at_first_output",
        "has_output",
        "discard_input_until_output",
    }
    actual = set(HandlerBuffers.__slots__)
    missing = expected - actual
    assert not missing, (
        f"HandlerBuffers.__slots__ missing fields required by the "
        f"hybrid handler's _commit_output: {sorted(missing)}. "
        f"Present: {sorted(actual)}."
    )


def test_handler_buffers_default_values_match_hybrid_handler_contract() -> None:
    """Fresh instance must expose the 5 fields with sensible defaults:
    strings empty, booleans False. `_commit_output` reads
    `source_at_first_output.strip()` before any producer-driven
    population, so the default must be a string."""
    buf = HandlerBuffers()
    assert buf.source == ""
    assert buf.output == ""
    assert buf.source_at_first_output == ""
    assert buf.has_output is False
    assert buf.discard_input_until_output is False


def test_hybrid_commit_output_access_pattern_does_not_raise() -> None:
    """Simulate the exact sequence of reads/writes `_commit_output`
    performs at main.py:6021-6026. This is the narrowest possible
    reproduction of the production AttributeError."""
    buf = HandlerBuffers()
    buf.source = "이제 앞에서 살펴본 스데반 과"
    buf.output = "Now, let's look at Stephen, whom we just discussed"

    # Line 6021 (read)
    src_text = buf.source_at_first_output.strip()
    assert src_text == ""

    # Lines 6022-6026 (writes). All three must accept the assignment.
    buf.output = ""
    buf.source = ""
    buf.source_at_first_output = ""
    buf.has_output = False
    buf.discard_input_until_output = True

    assert buf.output == ""
    assert buf.source == ""
    assert buf.source_at_first_output == ""
    assert buf.has_output is False
    assert buf.discard_input_until_output is True


def test_handler_buffers_slots_block_undeclared_attributes() -> None:
    """Slots must remain a closed set — an un-declared attribute
    assignment is still rejected. Prevents a future caller from
    silently depending on a field that was never declared."""
    buf = HandlerBuffers()
    try:
        buf.not_a_real_field = "x"  # type: ignore[attr-defined]
    except AttributeError:
        return
    raise AssertionError(
        "Expected AttributeError when assigning an undeclared field; "
        "HandlerBuffers must keep __slots__ as a closed set."
    )
