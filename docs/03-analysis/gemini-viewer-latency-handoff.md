# Gemini viewer latency handoff

## Scope and checkout

- Branch at implementation time: `feat/maintenance-lock`
- Base checkout SHA: `3ee475cbc5b2d7a35ba2a73fbc625f0559e2dcdd`
- Evidence in this handoff is local and synthetic. No staging or production
  viewer session was available, so no deployed latency claim is made.
- The Gemini idle-finalization delay remains `1.0` second. Turn-complete,
  polling, TTS/audio, Redis, storage, and translation behavior are unchanged.

## Delivery-path finding

The public church viewer and `/display` both consume `useSubtitleSocket`.
Their primary path is the room-scoped WebSocket. The church viewer's five-second
segment poll is a recovery path and is preferred only while its WebSocket is
disconnected. Gemini sends both a new message shape and a legacy
`type: "translation"` shape; the viewer accepts the legacy final and ignores
the new shape, so the dual delivery does not create two captions.

In the old/default display path, a final is queued behind `nextSlotAtRef`.
The previous caption leaves a dwell timer active even after the queue empties,
so a later accepted final can still wait. The actual wait is workload-dependent
and was not measured against a deployed session here.

## Change

`NEXT_PUBLIC_GEMINI_IMMEDIATE_FINALS=1` enables the immediate path at frontend
build time. A rebuild is required when changing it. The default is disabled.

When enabled, accepted Gemini finals:

- continue to exclude partials;
- retain existing sequence ordering and stale-sequence rejection;
- replace only entries with the same sequence;
- admit every sentence from one final in one state update;
- retain four visible entries total;
- preserve existing duplicate-text suppression;
- do not wait for `nextSlotAtRef` or a residual empty-queue dwell timer.

Other engines and reviewed-preview messages retain their old pacing behavior.
No caption from a different sequence is skipped or replaced to catch up.

`NEXT_PUBLIC_VIEWER_LATENCY_TRACE=1` enables bounded, text-free browser logs.
The logs record room, sequence, revision, acceptance/rejection, queue depth,
residual dwell, visibility state, and browser-local receipt-to-React-DOM-commit
duration. The DOM duration uses `performance.now()`. It is not a physical-paint
measurement.

`GEMINI_VIEWER_LATENCY_TRACE=1` enables text-free backend JSON events for
commit-requested and broadcast-ready stages. Backend UTC time may correlate
events, but must not be subtracted from browser time as precise network latency
without clock-offset correction.

## Verification completed

```text
cd frontend && npm test
PASS: viewer display, room lifecycle, Gemini immediate-caption, and WS-close tests

cd frontend && npx tsc --noEmit
PASS

cd frontend && NEXT_PUBLIC_GEMINI_IMMEDIATE_FINALS=1 \
  NEXT_PUBLIC_VIEWER_LATENCY_TRACE=1 npm run build
PASS (two pre-existing unused-variable warnings in TranslationBox.tsx)

cd backend && .venv/bin/python -m py_compile app/main.py app/gemini_live.py
PASS

cd backend && .venv/bin/python -m unittest \
  tests.test_gemini_live tests.test_gemini_live_handler tests.test_gemini_live_session
PASS: 58 tests
```

The focused tests cover Gemini identification despite a reviewed-mode override,
atomic multi-sentence admission, same-sequence replacement, ordered burst
retention, and four-entry eviction. Existing viewer tests cover room lifecycle
and terminal/reconnect display behavior. Production build validation covers both
public consumers of the shared hook.

## Remaining live checks

Run the same controlled sermon sample twice in a foreground browser, first with
the immediate switch disabled and then enabled. Keep diagnostics enabled for
both builds. Report count, median, p95, and maximum `receiptToDomMs`, split by
foreground/background state, plus backend finalization-reason counts. Inspect a
burst of more than four entries manually: all accepted finals remain ordered,
but finite four-line capacity means older entries can leave the viewport quickly
and React may coalesce commits during a same-task burst. This patch does not
claim that every burst caption remains readable for a minimum duration.

Also verify text/audio alignment. Audio scheduling was intentionally unchanged,
so immediate text can precede audio by more than it did under viewer pacing.

The existing duplicate policy suppresses identical wording across distinct
sequences for 45 seconds. This is a pre-existing possible content-loss behavior
and was deliberately not broadened in this focused change.

## Rollback

Set `NEXT_PUBLIC_GEMINI_IMMEDIATE_FINALS=0` (or remove it) and rebuild the
frontend. This restores the old pacing path without a backend change. Disable
both trace flags after collecting evidence to remove diagnostic logs.

## Streaming viewer follow-up

`NEXT_PUBLIC_GEMINI_STREAMING_VIEWER=1` enables a separate build-time mode
that shows Gemini partial translations as one active caption. It defaults off
and requires a frontend rebuild. The active preview occupies one of the four
visible entries; up to three completed entries remain above it.

Both Gemini WebSocket message formats normalize to the same room-scoped
sequence identity. Partial updates are throttled to 120 ms and replace only the
active preview. A matching final cancels pending partial work and is promoted
in place immediately even when `NEXT_PUBLIC_GEMINI_IMMEDIATE_FINALS=0`.
Final-only TTS, persistence, fallback polling, and the backend's 1,000 ms idle
timeout remain unchanged.

Gemini interruption now emits a transient `gemini_preview_clear` event with
sequence and preview epoch. The viewer clears only an exact match, so a delayed
clear cannot erase a newer preview that reused the same next sequence. Room
change, reconnect, teardown, and a matching final also cancel pending partial
timers and clear preview state.

The production build was verified with streaming enabled and immediate finals
explicitly disabled:

```text
NEXT_PUBLIC_GEMINI_STREAMING_VIEWER=1 \
NEXT_PUBLIC_GEMINI_IMMEDIATE_FINALS=0 \
NEXT_PUBLIC_VIEWER_LATENCY_TRACE=1 npm run build
PASS
```

Rollback is independent: remove/set `NEXT_PUBLIC_GEMINI_STREAMING_VIEWER=0`
and rebuild. The earlier immediate-finals switch can remain enabled or disabled.
