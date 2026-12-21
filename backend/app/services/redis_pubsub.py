# backend/app/services/redis_pubsub.py
"""Cross-instance broadcast fanout via Redis Pub/Sub.

Design: docs/02-design/features/redis-pubsub-fanout.design.md

Public API used by ConnectionManager:
    await pubsub.start()
    await pubsub.stop()
    await pubsub.publish_room(org_id, room_id, message)  -> stamped seq
    await pubsub.ensure_subscription(org_id, room_id, callback)
    await pubsub.release_subscription(org_id, room_id)

When ENV.REDIS_ENABLED is False, start() is a no-op and every call short-circuits
so callers can invoke unconditionally.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import sys
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from app.env import ENV

log = logging.getLogger("redis_pubsub")

RoomKey = Tuple[str, str]
DeliveryCallback = Callable[[str, str, dict], Awaitable[None]]

# Guard against pathological `attempt` values. With base=5 cap=60, the cap
# saturates by attempt 4; this bound only prevents `2**attempt` arithmetic
# overflow if a caller ever hands in a huge integer.
_ATTEMPT_SHIFT_CEIL = 30


def _backoff_delay(
    attempt: int,
    *,
    base: Optional[float] = None,
    cap: Optional[float] = None,
    rng: Optional[random.Random] = None,
) -> Tuple[float, bool]:
    """Capped exponential backoff with equal jitter.

    ceiling = min(cap, base * 2**attempt)
    delay   = ceiling/2 + U(0, ceiling/2)

    - `attempt` starts at 0 (first retry uses the base-sized window).
    - The lower-half floor prevents a zero-delay busy loop.
    - The jitter prevents synchronized multi-instance retries.
    - Returns (delay_seconds, delay_capped_bool).
    - Base/cap default to ENV values; override only in tests.
    - A custom `rng` lets tests inject a deterministic Random instance.
    """
    if base is None:
        base = ENV.REDIS_RECONNECT_BASE_SEC
    if cap is None:
        cap = ENV.REDIS_RECONNECT_CAP_SEC
    safe_attempt = max(0, min(int(attempt), _ATTEMPT_SHIFT_CEIL))
    unbounded = base * (2 ** safe_attempt)
    capped = unbounded >= cap
    ceiling = cap if capped else unbounded
    half = ceiling / 2.0
    gen = rng if rng is not None else random
    delay = half + gen.uniform(0.0, half)
    return (delay, capped)


_ENVELOPE_VERSION = 1

# PR #31 §3 (W1) structured-event schema. Every adapter event now
# emits one JSON line on stdout via `_emit` so Cloud Run parses it
# into `jsonPayload` and log-based metrics can filter on
# `jsonPayload.event="..."` and extract `jsonPayload.instance_id` as
# a metric label — no more textPayload regex, no more dependence on
# whatever root-logger level uvicorn ends up applying. The `print`
# path bypasses `logging` entirely, which is deliberate (see PR #31
# §3 W1 and PR #32's F-27 harness log-level pitfall).

_EVENT_SCHEMA_VERSION = 1

# Canonical event names — used by metric filters and by tests that
# assert the adapter emits the right event for a given code path.
# Any change here MUST be paired with a metric-filter update in
# `ops/monitoring/reconciler/` per PR #31 §3.
EVENT_STARTED = "redis_pubsub_started"
EVENT_INITIAL_CONNECT_FAILED = "redis_pubsub_initial_connect_failed"
EVENT_RECONNECTING = "redis_pubsub_reconnecting"
EVENT_RECONNECTED = "redis_pubsub_reconnected"
EVENT_RECONNECT_FAILED = "redis_pubsub_reconnect_failed"
EVENT_READER_ERROR = "redis_pubsub_reader_error"
# Probe events (task #127) are declared here so the catalogue is
# complete but are NOT emitted by this PR — the probe task itself
# lands in the probe-integration branch.
EVENT_PROBE_OK = "redis_probe_ok"
EVENT_PROBE_FAILED = "redis_probe_failed"
# 2026-12-17: Probe escalation — the probe task flips `_connected=False` after
# `REDIS_PROBE_FAILURES_BEFORE_RECONNECT` consecutive failures. The reader loop
# then enters its existing `_reconnect` path. Emitted BEFORE the flag flip so
# the operator sees the decision moment, not just the reconnect that follows.
EVENT_PROBE_ESCALATED = "redis_probe_escalated_disconnect"
# 2026-12-17: `publish_room` wraps INCR + PUBLISH in a single `wait_for`; on
# timeout we emit this + fall back to local-only. Caller MUST NOT retry — the
# server may have processed the operation, so a retry risks duplicate delivery
# on other instances. Returned `seq=None` tells the caller to skip `_rseq`
# stamping for this message.
EVENT_PUBLISH_TIMEOUT = "redis_publish_timeout"
# 2026-12-18: Emitted when a probe outcome arrives whose captured
# `gen_at_entry` no longer matches the current `_connection_generation`,
# so the counter is not mutated. Covers both stale failures (ignored
# before increment/escalation) and stale successes (ignored before
# counter reset). Rare in steady state — a burst means a probe that
# started before a reconnect only finished after. Useful for detecting
# interleaving pathologies in post-mortems.
EVENT_PROBE_STALE_IGNORED = "redis_probe_stale_generation_ignored"


# Fields whose values are set by the emitter itself and cannot be
# overridden by callers. Enforced by putting them LAST in the payload
# dict so a caller-provided `**fields` mapping cannot silently
# replace the identity/schema labels the metric filters key on.
_EMIT_RESERVED_FIELDS = frozenset({
    "event",
    "severity",
    "component",
    "instance_id",
    "schema_version",
    "ts",
})


def _emit(event: str, severity: str, **fields: Any) -> None:
    """Emit one structured-JSON operational event line to stdout.

    Fields ALWAYS produced by the emitter itself (reserved; caller
    cannot override): `event`, `severity`, `component`,
    `instance_id`, `schema_version`, `ts`. If a caller passes any
    of those names in `**fields`, the caller value is DROPPED — the
    emitter's value wins. Silent-drop rather than raise so a
    monitoring bug can never take down the adapter recovery path.

    `message` is a caller-provided free-form string field; it is
    populated when the caller passes a `message=` kwarg so F-27 and
    other consumers that grep for a human-readable substring keep
    working during the transition. Metric filters key off `event`
    regardless.

    Uses `print` directly, not `logging`, so:
      1. The line reaches stdout regardless of the root logger level
         (the exact pitfall PR #32's F-27 hit under uvicorn's
         `logging.config.dictConfig`).
      2. Cloud Run's log-parser reliably sees a single JSON object
         per line, populating `jsonPayload.event` etc.

    `flush=True` because uvicorn workers can otherwise buffer stdout
    across a few seconds when a shutdown is in flight, and startup /
    reconnect events are exactly the ones an operator needs to see
    IMMEDIATELY during a window.

    Output failures (BrokenPipeError, IOError, permission denied on
    an alternate stream, etc.) are SUPPRESSED. The emitter is
    best-effort by contract: a logging failure MUST NOT interrupt a
    connection-state change or recovery scheduling. Losing one
    telemetry line to a broken stdout is strictly better than
    aborting `start()` and leaving the reader task unscheduled.
    """
    # Caller fields FIRST, reserved fields LAST — dict-merge order
    # ensures the reserved fields survive any collision.
    payload = {
        **fields,
        "event": event,
        "severity": severity,
        "component": "redis_pubsub",
        "instance_id": ENV.INSTANCE_ID,
        "schema_version": _EVENT_SCHEMA_VERSION,
        "ts": _iso_now(),
    }
    try:
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        # Serialisation itself failed — e.g. a caller passed a value
        # that even `default=str` can't reduce. Fall back to a
        # minimal envelope so the metric filter still gets the event.
        try:
            line = json.dumps(
                {
                    "event": event,
                    "severity": severity,
                    "component": "redis_pubsub",
                    "instance_id": ENV.INSTANCE_ID,
                    "schema_version": _EVENT_SCHEMA_VERSION,
                    "ts": _iso_now(),
                    "message": "emit_serialisation_failed",
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        except Exception:
            return  # nothing we can do
    try:
        print(line, file=sys.stdout, flush=True)
    except Exception:
        # BrokenPipeError, IOError, closed-stdout, replaced-with-
        # raising-mock — all swallowed. See docstring: telemetry is
        # best-effort.
        pass


# ---------------------------------------------------------------------------
# Gate E remediation — safe exception classifier.
#
# Maps any BaseException to a BOUNDED enum string. Callers that previously
# emitted ``error=repr(exc)`` (which leaks ``str(exc)`` and ``exc.args``
# into Cloud Logging — potentially including host, port, password, URL,
# room ID, or transcript via a reflected redis-py exception message) now
# emit ``error_class=_classify_failure(exc)`` + a STATIC message. The
# bounded return set is enforced by callers; this helper never returns
# anything else.
#
# Important: the classifier does NOT swallow ``CancelledError``. It
# returns the label ``"cancelled"`` to let the caller log it under the
# same contract, but the caller must still re-raise (or continue the
# cancellation path) rather than treating it as an ordinary failure.
# ---------------------------------------------------------------------------

_ERROR_CLASS_ALLOWED = frozenset({
    "authentication", "timeout", "connection",
    "redis_response", "cancelled", "unexpected",
})


def _classify_failure(exc: BaseException) -> str:
    """Return a bounded error-class enum string. Never raises."""
    # Order matters: CancelledError is a BaseException subclass.
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout"
    # redis-py exceptions — import lazily so the classifier works even
    # when redis is uninstalled (disabled-mode or test environments).
    try:
        import redis.exceptions as _re  # type: ignore
    except Exception:
        _re = None  # type: ignore
    if _re is not None:
        auth_types = []
        for name in ("AuthenticationError", "AuthenticationWrongNumberOfArgsError"):
            t = getattr(_re, name, None)
            if t is not None:
                auth_types.append(t)
        if auth_types and isinstance(exc, tuple(auth_types)):
            return "authentication"
        _re_timeout = getattr(_re, "TimeoutError", None)
        if _re_timeout is not None and isinstance(exc, _re_timeout):
            return "timeout"
        _re_conn = getattr(_re, "ConnectionError", None)
        if _re_conn is not None and isinstance(exc, _re_conn):
            return "connection"
        _re_response = getattr(_re, "ResponseError", None)
        if _re_response is not None and isinstance(exc, _re_response):
            return "redis_response"
    # Standard library connection errors
    if isinstance(exc, ConnectionRefusedError):
        return "connection"
    if isinstance(exc, (ConnectionError, OSError)):
        return "connection"
    return "unexpected"


def _channel_name(org_id: str, room_id: str) -> str:
    return f"{ENV.REDIS_CHANNEL_PREFIX}:org:{org_id}:room:{room_id}"


# Probe channels are single-instance loopback (each backend
# subscribes to its OWN probe channel; another backend never
# subscribes here — that's why per-instance coverage of the
# probe is by construction). See PR #31 §3 W7 + the probe task
# design in that section.
def _probe_channel_name(instance_id: str) -> str:
    return f"{ENV.REDIS_CHANNEL_PREFIX}:probe:{instance_id}"


def _parse_probe_channel(channel: str) -> str:
    """Return the `instance_id` if `channel` matches the probe
    shape, otherwise empty string. Called from `_dispatch` BEFORE
    the production `_parse_channel` so probe traffic gets its own
    callback + suppression policy."""
    prefix = f"{ENV.REDIS_CHANNEL_PREFIX}:probe:"
    if not channel.startswith(prefix):
        return ""
    return channel[len(prefix):]


def _seq_key(org_id: str, room_id: str) -> str:
    return f"{ENV.REDIS_CHANNEL_PREFIX}:seq:{org_id}:{room_id}"


class RedisPubSub:
    """Refcounted async Redis Pub/Sub fanout.

    One publish client (`_pub`) is used for PUBLISH + INCR. One subscribe client
    (`_sub`) hosts a `pubsub()` object; each subscribed room runs a `psubscribe`
    style listener under a single reader task (`_reader_task`).
    """

    def __init__(self) -> None:
        self._enabled = bool(ENV.REDIS_ENABLED)
        self._started = False
        self._pub = None                       # redis.asyncio.Redis
        self._sub = None                       # redis.asyncio.Redis
        self._pubsub = None                    # PubSub object
        self._reader_task: Optional[asyncio.Task] = None
        self._ref_counts: Dict[RoomKey, int] = {}
        self._callback: Optional[DeliveryCallback] = None
        self._subscribed: set[RoomKey] = set()
        self._lock = asyncio.Lock()
        self._connected = False
        # 2026-12-17: Monotonic connection generation. Incremented on EVERY
        # transition into `_connected=True` (initial `start()` + every
        # successful `_reconnect`). Callers in `publish_room` and
        # `_probe_loop` capture the generation at entry and only flip
        # `_connected=False` on failure if the generation still matches.
        # This prevents an in-flight hung publish or a probe that straddles
        # a reconnect from invalidating the freshly-healthy state.
        self._connection_generation: int = 0
        # 2026-12-17: Consecutive probe-failure counter. Reset to 0 on any
        # probe_ok, on skip (unsteady connection state), and on every
        # successful reconnect. When it reaches
        # `REDIS_PROBE_FAILURES_BEFORE_RECONNECT`, the probe emits
        # `redis_probe_escalated_disconnect` and flips `_connected=False`
        # under a generation guard, then resets to 0.
        self._consecutive_probe_failures: int = 0

        # PR #31 §3 W7 — probe path. The adapter subscribes to its
        # OWN probe channel (`{prefix}:probe:{instance_id}`) so a
        # per-instance in-process probe can publish + await its
        # own message-round-trip, exercising the same `_pub` and
        # `_pubsub` clients production broadcasts use. A separate
        # `_probe_callback` receives the probe message so it
        # bypasses the production self-suppression check (the
        # publisher IS the intended recipient here, unlike
        # production broadcasts).
        self._probe_callback: Optional[Callable[[dict], Awaitable[None]]] = None
        # Whether this instance's probe subscription is currently
        # tracked as "desired" (analogous to `_ref_counts` for
        # production channels). Set unconditionally in `start()`
        # so `_reconnect`'s bulk resubscribe includes the probe
        # channel from that point on.
        self._probe_subscription_desired: bool = False
        # Whether the current live pubsub connection has an active
        # SUBSCRIBE for the probe channel (analogous to
        # `_subscribed` for production channels).
        self._probe_subscribed: bool = False
        # The 30 s in-process probe task. Set by `start()` if the
        # probe callback was registered; cancelled by `stop()`
        # BEFORE `_teardown_clients()` so no attempt runs against
        # a torn-down client.
        self._probe_task: Optional[asyncio.Task] = None
        # Per-tick probe_id → future map. The probe callback
        # (installed by `enable_probe_task()` in the default case,
        # or by the caller via `set_probe_callback` in a test/
        # override case) resolves the matching future when a probe
        # envelope arrives.
        self._probe_pending: Dict[str, asyncio.Future] = {}

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def connected(self) -> bool:
        return self._enabled and self._connected

    @property
    def desired_room_keys(self) -> set[RoomKey]:
        """Snapshot of room subscriptions this process intends to restore.

        The reader uses ``_ref_counts`` as its reconnect source of truth.  A
        stale entry there is therefore a real resource leak even when every
        websocket ownership map is already empty.
        """
        return {key for key, count in self._ref_counts.items() if count > 0}

    def set_delivery_callback(self, cb: DeliveryCallback) -> None:
        """Called by ConnectionManager to receive incoming subscribed messages."""
        self._callback = cb

    def _mark_disconnected_if_current(self, gen_at_entry: int) -> bool:
        """Flip `_connected=False` ONLY if the connection hasn't been
        rebuilt since the caller started its operation.

        Returns True if the flip happened (caller's generation still live),
        False if a reconnect has superseded this generation (caller's
        failure is stale — do nothing).

        Added 2026-12-17 to satisfy requirement 2 ("an old connection's
        delayed failure cannot invalidate a newly established healthy
        connection"). The reader loop + probe + publish_room all share this
        helper so the policy is uniform.
        """
        if self._connection_generation != gen_at_entry:
            return False
        self._connected = False
        return True

    def set_probe_callback(self, cb: Callable[[dict], Awaitable[None]]) -> None:
        """Register the probe-delivery callback (PR #31 §3 W7).

        Called by whichever component owns the in-process probe task
        (currently `RedisPubSub._probe_loop`, which is scheduled by
        `start()` when the probe callback is registered before the
        adapter is started). Receives the FULL envelope dict — the
        probe task correlates responses by the envelope's
        `probe_id` field, so the callback must forward the whole
        object rather than just a payload.

        Setting the probe callback also flags the probe subscription
        as desired so `_reconnect`'s bulk resubscribe includes it.
        Callers that want the probe active must call this BEFORE
        `start()`, or call `start()` again after registering (which
        no-ops because `_started=True`; the resubscribe pattern is
        the intended re-arm)."""
        self._probe_callback = cb
        self._probe_subscription_desired = True

    def enable_probe_task(self) -> None:
        """Install the DEFAULT in-process probe machinery:
          - Register a class-owned probe callback that resolves the
            per-tick future in `_probe_pending`.
          - Flag the probe subscription as desired so both the
            initial `start()` and every `_reconnect` include the
            probe channel in their SUBSCRIBE.

        The 30 s probe task itself is scheduled by `start()` when
        this flag is set. Callers that want to override the probe
        callback (e.g. for testing) should use `set_probe_callback`
        instead — this method's callback is a no-op override target
        via that same setter.

        Idempotent — calling twice does nothing extra."""
        if self._probe_callback is not None:
            self._probe_subscription_desired = True
            return

        async def _default_probe_callback(envelope: dict) -> None:
            probe_id = envelope.get("probe_id")
            if not isinstance(probe_id, str):
                return
            fut = self._probe_pending.pop(probe_id, None)
            if fut is not None and not fut.done():
                fut.set_result(envelope)

        self._probe_callback = _default_probe_callback
        self._probe_subscription_desired = True

    async def _probe_attempt(
        self, channel: str, envelope: dict, fut: asyncio.Future,
    ) -> None:
        """One publish + response-await round. Wrapped by the
        caller in `asyncio.wait_for(..., timeout=deadline)` so a
        single deadline covers publish AND response — matching
        PR #35 review round 2. Never emits directly; the caller
        classifies the outcome.

        Contract for the caller's classification:
          - publish raises → `fut` remains NOT-done, exception
            propagates. Caller sees `fut.done() is False` and
            classifies as `reason=publish_failed`.
          - publish succeeds, callback raises later → `fut` is
            resolved (with the exception) BEFORE the await
            re-raises. Caller sees `fut.done() is True` and
            classifies as `reason=exception`.
          - timeout → `asyncio.wait_for` cancels this coroutine
            and raises `TimeoutError` in the caller. `fut` is
            still not-done in the current stack, but the caller
            handles `TimeoutError` as its own branch before the
            generic exception branch. `finally` in the caller
            pops the pending entry and cancels the future.
        """
        # `self._pub` MAY be None at this point if `stop()` is
        # racing us. Bail cleanly rather than raising AttributeError.
        pub = self._pub
        if pub is None:
            raise ConnectionError("adapter shutting down; no pub client")
        await pub.publish(
            channel, json.dumps(envelope, ensure_ascii=False),
        )
        await fut

    async def _probe_loop(self) -> None:
        """PR #31 §3 W7 — in-process probe loop.

        On each tick:
          1. Skip if disconnected — the reader loop's `_reconnect`
             path will bring the connection back and re-subscribe
             the probe channel; publishing during a known-broken
             state would only emit a spurious failure.
          2. Skip if the probe subscription is not currently active
             on the live pubsub connection (`_probe_subscribed`)
             — same reasoning.
          3. Generate a fresh probe_id, create a per-tick future,
             stash it in `_probe_pending`, publish the envelope on
             this instance's own probe channel, then `wait_for` the
             callback to resolve the future within
             `REDIS_PROBE_DEADLINE_SEC`.
          4. On success: emit `redis_probe_ok` with `rtt_ms`.
          5. On timeout OR any exception: emit `redis_probe_failed`
             with `reason`.

        Cancelled cleanly by `stop()`. Handles CancelledError as a
        normal shutdown signal — no failure emit on cancel."""
        interval = float(ENV.REDIS_PROBE_INTERVAL_SEC)
        deadline = float(ENV.REDIS_PROBE_DEADLINE_SEC)
        escalate_after = int(ENV.REDIS_PROBE_FAILURES_BEFORE_RECONNECT)
        channel = _probe_channel_name(ENV.INSTANCE_ID)
        while self._started:
            try:
                await asyncio.sleep(interval)
                if not self._started:
                    return
                if not self._connected or self._pub is None or not self._probe_subscribed:
                    # Skip this tick — connection state is not
                    # steady. Not a probe failure: the reader-loop
                    # reconnect is what recovers it, and A5/A6 page
                    # on THAT signal.
                    # 2026-12-17: Reset escalation counter on skip —
                    # an unsteady-state gap does not count against
                    # the N-consecutive-fail threshold.
                    self._consecutive_probe_failures = 0
                    continue
                # 2026-12-17: Capture generation at START. On
                # escalation, the `_connected=False` flip only
                # applies if generation still matches — so a probe
                # that straddles a reconnect cannot clobber the
                # fresh healthy state.
                gen_at_probe_start = self._connection_generation
                probe_id = f"probe-{time.monotonic_ns():x}"
                fut: asyncio.Future = asyncio.get_running_loop().create_future()
                self._probe_pending[probe_id] = fut
                envelope = {
                    "v": _ENVELOPE_VERSION,
                    "publisher": ENV.INSTANCE_ID,
                    "ts": _iso_now(),
                    "is_probe": True,
                    "probe_id": probe_id,
                }
                t_publish = time.monotonic()
                try:
                    # ONE deadline covers publish + response wait.
                    # The earlier code only bounded `wait_for(fut)`,
                    # so a hung `_pub.publish()` would sit forever
                    # and no failure would ever emit. Wrapping the
                    # full attempt in one `wait_for` fixes that.
                    try:
                        await asyncio.wait_for(
                            self._probe_attempt(
                                channel, envelope, fut,
                            ),
                            timeout=deadline,
                        )
                    except asyncio.TimeoutError:
                        _emit(
                            EVENT_PROBE_FAILED,
                            "WARNING",
                            reason="timeout",
                            probe_id=probe_id,
                            deadline_seconds=deadline,
                            message=(
                                f"redis probe did not round-trip within "
                                f"{deadline:.2f}s"
                            ),
                        )
                        self._handle_probe_failure(
                            reason="timeout",
                            probe_id=probe_id,
                            gen_at_entry=gen_at_probe_start,
                            escalate_after=escalate_after,
                        )
                        continue
                    except Exception as exc:
                        # Distinguish publish-failure from
                        # response-callback exceptions by asking
                        # whether the future was resolved at all.
                        # A future that never resolved AND was not
                        # cancelled by the timeout branch above
                        # means publish raised before we could
                        # wait — the correlation callback would
                        # then never fire on its own.
                        if not fut.done():
                            _emit(
                                EVENT_PROBE_FAILED,
                                "WARNING",
                                reason="publish_failed",
                                probe_id=probe_id,
                                error_class=_classify_failure(exc),
                                message="redis probe publish failed",
                            )
                            self._handle_probe_failure(
                                reason="publish_failed",
                                probe_id=probe_id,
                                gen_at_entry=gen_at_probe_start,
                                escalate_after=escalate_after,
                            )
                        else:
                            _emit(
                                EVENT_PROBE_FAILED,
                                "WARNING",
                                reason="exception",
                                probe_id=probe_id,
                                error_class=_classify_failure(exc),
                                message="redis probe raised",
                            )
                            self._handle_probe_failure(
                                reason="exception",
                                probe_id=probe_id,
                                gen_at_entry=gen_at_probe_start,
                                escalate_after=escalate_after,
                            )
                        continue
                    rtt_ms = int(round((time.monotonic() - t_publish) * 1000))
                    _emit(
                        EVENT_PROBE_OK,
                        "INFO",
                        probe_id=probe_id,
                        rtt_ms=rtt_ms,
                        message=f"redis probe ok rtt_ms={rtt_ms}",
                    )
                    # 2026-12-17 / 2026-12-18: Reset the counter — but
                    # under a generation guard. Stale-generation
                    # probe_ok must not stomp a fresh generation's
                    # counter.
                    self._handle_probe_success(
                        probe_id=probe_id,
                        gen_at_entry=gen_at_probe_start,
                    )
                finally:
                    # ALWAYS clean up the pending entry — including
                    # on CancelledError (which propagates through
                    # this `finally` on its way out). Leaving
                    # entries behind would let `stop()` return with
                    # `_probe_pending` non-empty, and a subsequent
                    # `start()` on the same instance would inherit
                    # dead references.
                    self._probe_pending.pop(probe_id, None)
                    if not fut.done():
                        fut.cancel()
            except asyncio.CancelledError:
                # `stop()` cancels this task; treat as a normal
                # shutdown signal. Do NOT emit a failure event —
                # cancellation is expected.
                raise
            except Exception as exc:
                # An unexpected error in the loop body itself
                # (not in publish/await, which are handled above).
                # Emit and continue so a single bad tick doesn't
                # kill the loop forever.
                _emit(
                    EVENT_PROBE_FAILED,
                    "WARNING",
                    reason="loop_exception",
                    error_class=_classify_failure(exc),
                    exception_type=type(exc).__name__,
                    exception_repr=repr(exc)[:200],
                    message="redis probe loop iteration failed",
                )

    def _handle_probe_failure(
        self,
        *,
        reason: str,
        probe_id: str,
        gen_at_entry: int,
        escalate_after: int,
    ) -> None:
        """Increment the consecutive-failure counter; if the threshold is
        reached, emit escalation and flip `_connected=False` so the reader
        loop enters `_reconnect`.

        Added 2026-12-17. The threshold is picked up from
        `ENV.REDIS_PROBE_FAILURES_BEFORE_RECONNECT` (default 3), which
        combined with the default 30 s interval + 2 s deadline gives
        ~90 s to escalation — below a Memorystore BASIC maintenance
        primary-swap window but above an incidental network blip.

        2026-12-18: Generation guard moved BEFORE the counter increment
        (previously was only before the `_connected=False` flip). A
        probe that captured generation N at entry and reports failure
        AFTER a successful `_reconnect` advanced the generation to N+1
        is a stale observation about the retired connection — it must
        not grow the counter for the fresh connection, and it must not
        emit escalation. Emit `redis_probe_stale_generation_ignored`
        instead so the operator can see the drop in logs.
        """
        if self._connection_generation != gen_at_entry:
            _emit(
                EVENT_PROBE_STALE_IGNORED,
                "INFO",
                reason=f"probe_failed:{reason}",
                probe_id=probe_id,
                gen_at_entry=gen_at_entry,
                current_generation=self._connection_generation,
                message=(
                    "stale-generation probe failure ignored — "
                    "counter not incremented"
                ),
            )
            return
        self._consecutive_probe_failures += 1
        if self._consecutive_probe_failures < escalate_after:
            return
        _emit(
            EVENT_PROBE_ESCALATED,
            "WARNING",
            reason=reason,
            probe_id=probe_id,
            consecutive_failures=self._consecutive_probe_failures,
            gen_at_entry=gen_at_entry,
            message=(
                f"redis probe escalation: {self._consecutive_probe_failures} "
                f"consecutive failures — requesting reconnect"
            ),
        )
        # Reset counter FIRST so a stale generation-guard rejection
        # below doesn't leave the counter permanently above the threshold.
        self._consecutive_probe_failures = 0
        self._mark_disconnected_if_current(gen_at_entry)

    def _handle_probe_success(self, *, probe_id: str, gen_at_entry: int) -> None:
        """Reset the consecutive-failure counter on probe_ok — but only
        if the probe belonged to the current generation.

        Added 2026-12-18. A probe that captured generation N at entry
        and finally round-trips AFTER a successful `_reconnect` advanced
        the generation to N+1 is a stale observation about the retired
        connection. Resetting the counter on its success would stomp
        any legitimate failures the fresh connection may have begun to
        accumulate in the same interval. Although the current
        single-task probe loop interleaving makes this hard to exploit,
        the invariant is maintained defensively so a future path that
        increments the counter from outside the probe loop (e.g., a
        hypothetical publish-path escalation) cannot be undermined by
        stale successes.
        """
        if self._connection_generation != gen_at_entry:
            _emit(
                EVENT_PROBE_STALE_IGNORED,
                "INFO",
                reason="probe_ok_stale",
                probe_id=probe_id,
                gen_at_entry=gen_at_entry,
                current_generation=self._connection_generation,
                message=(
                    "stale-generation probe_ok ignored — "
                    "counter not reset"
                ),
            )
            return
        self._consecutive_probe_failures = 0

    async def start(self) -> None:
        """Start the pub/sub adapter.

        Always schedules the reader task, even when the initial Redis
        connect fails. The reader loop's `_reconnect` path is the ONLY
        thing that can bring the subscriber up once Redis becomes
        reachable, so scheduling it unconditionally is required for
        startup-recovery.

        Before the fix, `_started = True` was set before `_pub.ping()`;
        a ping failure left `_started=True` with no reader task, and
        subsequent `start()` calls short-circuited at the enabled/started
        gate. The reconnect path became unreachable and the instance
        silently degraded to local-only broadcast even after Redis
        recovered. This pattern can produce a cross-instance isolation
        outcome similar to the one seen at Track 1 Gate 2 (issue #29),
        though the Gate 2 failure was not proven to originate here.

        The initial `_pub.ping()` is wrapped in `asyncio.wait_for` with
        `REDIS_COMMAND_TIMEOUT_SEC`. `socket_connect_timeout` bounds only
        the TCP connect; once the socket is up, a server that accepts
        connections but never replies to PING would otherwise hang start()
        indefinitely and defeat the reader-loop recovery this fix installs.
        """
        if not self._enabled or self._started:
            return
        try:
            import redis.asyncio as aioredis  # type: ignore
        except Exception as exc:
            log.error("redis package not installed; disabling pubsub: %s", exc)
            self._enabled = False
            return

        # Construct clients first. If instantiation itself fails
        # (unlikely — this is object creation, not I/O), leave
        # _started=False so a retry is possible.
        try:
            self._pub = aioredis.Redis(
                host=ENV.REDIS_HOST,
                port=ENV.REDIS_PORT,
                password=ENV.REDIS_PASSWORD or None,
                socket_connect_timeout=ENV.REDIS_CONNECT_TIMEOUT_SEC,
                decode_responses=True,
            )
            self._sub = aioredis.Redis(
                host=ENV.REDIS_HOST,
                port=ENV.REDIS_PORT,
                password=ENV.REDIS_PASSWORD or None,
                socket_connect_timeout=ENV.REDIS_CONNECT_TIMEOUT_SEC,
                decode_responses=True,
            )
            self._pubsub = self._sub.pubsub(ignore_subscribe_messages=True)
        except Exception as exc:
            log.error("redis client construction failed; disabling: %s", exc)
            # Clean up whatever partial state we managed to create.
            await self._teardown_clients()
            self._enabled = False
            return

        # Initial ping. Success → _connected=True and a "started" log
        # line for the metric. Failure → _connected=False + a specific
        # initial-failure log line the metric alerts on; the reader
        # loop will then repair via _reconnect.
        #
        # `asyncio.wait_for` is REQUIRED here. `socket_connect_timeout`
        # bounds only the TCP handshake; once the socket is up, PING
        # can hang forever if the server accepts connections but never
        # replies (a common failure mode when Redis is overloaded or
        # a proxy accepts TCP but blackholes commands). Without this
        # bound, the reader task would never be scheduled and the
        # whole recovery path this fix installs would remain unreachable.
        try:
            await asyncio.wait_for(
                self._pub.ping(),
                timeout=ENV.REDIS_COMMAND_TIMEOUT_SEC,
            )
            self._connected = True
            # 2026-12-17: Advance the connection generation on every healthy
            # transition into `_connected=True`. Callers (`publish_room`,
            # `_probe_loop`) compare against this before clobbering state.
            self._connection_generation += 1
            # Fresh connection → no stale consecutive-failure debt.
            self._consecutive_probe_failures = 0
            # Gate E remediation 1: endpoint fields removed. The host /
            # port are sensitive private-VPC values; they appear in no
            # structured field and no message string. Keep only bounded
            # operational knobs useful for alert filters.
            _emit(
                EVENT_STARTED,
                "INFO",
                enabled=True,
                prefix=ENV.REDIS_CHANNEL_PREFIX,
                probe_interval_s=ENV.REDIS_PROBE_INTERVAL_SEC,
                probe_deadline_s=ENV.REDIS_PROBE_DEADLINE_SEC,
                probe_escalate_after=ENV.REDIS_PROBE_FAILURES_BEFORE_RECONNECT,
                broadcast_cmd_timeout_s=ENV.REDIS_BROADCAST_COMMAND_TIMEOUT_SEC,
                connection_generation=self._connection_generation,
                message="redis_pubsub started",
            )
        except asyncio.TimeoutError:
            self._connected = False
            # Distinct `reason` field so the operator (and A5) can
            # tell TCP-accepted-but-hung apart from connection-refused.
            # Same `event` name so the metric/filter picks up both.
            _emit(
                EVENT_INITIAL_CONNECT_FAILED,
                "WARNING",
                reason="timeout",
                timeout_seconds=ENV.REDIS_COMMAND_TIMEOUT_SEC,
                message=(
                    f"redis pubsub initial connect failed: PING timed out after "
                    f"{ENV.REDIS_COMMAND_TIMEOUT_SEC:.2f}s "
                    f"(TCP accepted but no reply); reader loop will retry"
                ),
            )
        except Exception as exc:
            self._connected = False
            # `reason=refused` covers ConnectionError shape; anything
            # else surfaces via the message field for forensic
            # inspection (still under the same `event` name).
            _emit(
                EVENT_INITIAL_CONNECT_FAILED,
                "WARNING",
                reason="refused",
                error_class=_classify_failure(exc),
                message=(
                    "redis pubsub initial connect failed; reader loop will retry"
                ),
            )

        # ALWAYS schedule the reader loop. If _connected=False, the
        # loop's first iteration enters _reconnect and continues
        # attempting until Redis becomes reachable.
        self._started = True
        self._reader_task = asyncio.create_task(
            self._reader_loop(), name="redis-pubsub-reader",
        )

        # PR #31 §3 W7 — probe task. Scheduled whenever a probe
        # callback has been registered (whether via
        # `enable_probe_task()` or an explicit `set_probe_callback`).
        # Loop skips ticks while `_connected=False`, so it's safe to
        # start it even when the initial ping failed.
        if self._probe_subscription_desired:
            self._probe_task = asyncio.create_task(
                self._probe_loop(), name="redis-pubsub-probe",
            )

        # PR #31 §3 W7 — if the probe callback has been registered
        # AND the initial ping succeeded, subscribe to this
        # instance's own probe channel here so the probe task can
        # publish + receive on its first tick. On ping failure the
        # subscribe happens on the reader loop's next `_reconnect`
        # pass, which reads `_probe_subscription_desired` and adds
        # the probe channel to the bulk SUBSCRIBE. Both paths write
        # `_probe_subscribed=True` on success.
        if self._connected and self._probe_subscription_desired:
            try:
                await asyncio.wait_for(
                    self._pubsub.subscribe(_probe_channel_name(ENV.INSTANCE_ID)),
                    timeout=ENV.REDIS_COMMAND_TIMEOUT_SEC,
                )
                self._probe_subscribed = True
            except Exception as exc:
                # Non-fatal — reader loop's `_reconnect` path will
                # pick this up in the next reconnect cycle. Emit a
                # warning so the operator can see the initial
                # probe-subscribe failed even though `start()` did
                # not itself fail.
                _emit(
                    EVENT_RECONNECT_FAILED,
                    "WARNING",
                    reason="probe_initial_subscribe_failed",
                    error_class=_classify_failure(exc),
                    message=(
                        "redis pubsub probe channel initial subscribe failed — "
                        "will retry via reader loop reconnect"
                    ),
                )
                self._connected = False  # force reader loop into _reconnect

    async def _teardown_clients(self) -> None:
        """Close and null out the pub/sub client objects. Idempotent."""
        for obj in (self._pubsub, self._sub, self._pub):
            if obj is None:
                continue
            try:
                closer = getattr(obj, "aclose", None) or getattr(obj, "close", None)
                if closer is not None:
                    res = closer()
                    if hasattr(res, "__await__"):
                        await res
            except Exception:
                pass
        self._pub = None
        self._sub = None
        self._pubsub = None

    async def stop(self) -> None:
        """Stop the adapter cleanly.

        Handles every intermediate state the fixed `start()` can leave
        behind:
          - `_started=True` with a running reader task (normal case)
          - `_started=True` with a reader task that hasn't yet observed
            the cancel (still normal)
          - `_started=False` with partially constructed clients but no
            reader task — this happens when client construction itself
            raised inside `start()`. The old `if not self._started:
            return` early-out at the top of `stop()` would have leaked
            those partial clients.
        """
        # Nothing to do only when we have neither the started flag nor
        # any lingering client objects.
        if (
            not self._started
            and self._pub is None
            and self._sub is None
            and self._pubsub is None
            and self._probe_task is None
        ):
            return
        self._started = False
        self._connected = False
        # PR #31 §3 W7 — probe task MUST be cancelled BEFORE
        # `_teardown_clients()` so no probe attempt runs against a
        # torn-down `_pub` / `_pubsub` client. Cancel before the
        # reader task so the reader can drain any final probe
        # dispatch it already saw without the probe task racing to
        # publish again.
        if self._probe_task and not self._probe_task.done():
            self._probe_task.cancel()
            try:
                await self._probe_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
        await self._teardown_clients()
        self._reader_task = None
        self._probe_task = None
        self._probe_subscribed = False
        # Leave `_probe_subscription_desired` unchanged so a
        # subsequent `start()` on the same instance re-arms the
        # probe channel without a second `set_probe_callback()`
        # call.
        self._subscribed.clear()
        self._ref_counts.clear()

    async def _next_seq(self, org_id: str, room_id: str) -> Optional[int]:
        if not self._connected or self._pub is None:
            return None
        try:
            key = _seq_key(org_id, room_id)
            seq = await self._pub.incr(key)
            # Refresh TTL each write so idle rooms let the counter expire.
            try:
                await self._pub.expire(key, ENV.REDIS_SEQ_TTL_SEC)
            except Exception:
                pass
            return int(seq)
        except Exception as exc:
            log.warning("redis INCR failed org=%s room=%s: %s", org_id, room_id, exc)
            return None

    async def publish_room(self, org_id: str, room_id: str, message: dict) -> Optional[int]:
        """Publish a message envelope; returns the assigned seq or None if not delivered.

        Works on a shallow copy of `message` — never mutates the caller's dict.
        This matters when the caller also delivers `message` locally (see
        ConnectionManager.broadcast_room's parallel path): a mutation here
        could race with json.dumps in the local send loop.

        2026-12-17: Wrapped in a single `asyncio.wait_for` bounded by
        `REDIS_BROADCAST_COMMAND_TIMEOUT_SEC` so a half-open client socket
        cannot hang the caption fanout. On timeout we:
          - emit `redis_publish_timeout` once per attempt (not the sequence
            we'd get from retrying),
          - flip `_connected=False` under a generation guard so the reader
            loop's `_reconnect` path rebuilds BOTH clients,
          - return None so the caller's local-only fallback stands.
        We do NOT retry: the server may have processed the INCR and/or
        PUBLISH before the timeout, so a retry risks duplicate fanout on
        other instances. Returned `seq=None` means this message does not
        carry an `_rseq` stamp on the local-delivery leg; viewer-side
        dedup remains correct because other instances never saw this one.
        """
        if not self._enabled or not self._connected or self._pub is None:
            return None
        # Capture state at entry so a concurrent reconnect doesn't let
        # this call's stale failure clobber the fresh client.
        pub = self._pub
        gen_at_entry = self._connection_generation
        channel = _channel_name(org_id, room_id)
        timeout_s = float(ENV.REDIS_BROADCAST_COMMAND_TIMEOUT_SEC)

        async def _do_publish() -> Optional[int]:
            seq = await self._next_seq(org_id, room_id)
            # Stamp the fanout-layer seq onto the payload under `_rseq` so the
            # frontend can dedup cross-instance duplicates without colliding
            # with any application-level `seq` field (Shape 3 messages already
            # use `message.seq` for per-host-session ordering — see
            # main.py:1487).
            published_message = dict(message)
            if seq is not None:
                published_message["_rseq"] = seq
            envelope = {
                "v": _ENVELOPE_VERSION,
                "seq": seq,
                "publisher": ENV.INSTANCE_ID,
                "ts": _iso_now(),
                "message": published_message,
            }
            await pub.publish(channel, json.dumps(envelope, ensure_ascii=False))
            return seq

        try:
            return await asyncio.wait_for(_do_publish(), timeout=timeout_s)
        except asyncio.TimeoutError:
            _emit(
                EVENT_PUBLISH_TIMEOUT,
                "WARNING",
                timeout_seconds=timeout_s,
                gen_at_entry=gen_at_entry,
                message=(
                    "redis publish_room timed out — local delivery "
                    "continues; requesting reconnect"
                ),
            )
            self._mark_disconnected_if_current(gen_at_entry)
            return None
        except Exception as exc:
            log.warning("redis PUBLISH failed org=%s room=%s: %s", org_id, room_id, exc)
            # A raised exception on the live client almost always means the
            # transport is gone. Ask the reader loop to rebuild, but only
            # if no healthy reconnect has already superseded this generation.
            self._mark_disconnected_if_current(gen_at_entry)
            return None

    async def ensure_subscription(self, org_id: str, room_id: str) -> bool:
        """Refcount++ for (org, room); subscribe if this is the first local listener.

        Returns True when this instance is (or already was) actually
        subscribed to the room's channel. Returns False if the subscription
        is pending (Redis disconnected — reader will resubscribe on reconnect).
        Raises if the underlying SUBSCRIBE call fails; the refcount is rolled
        back so a caller retry is not double-counted, and _subscribed does not
        record a phantom membership.
        """
        if not self._enabled:
            return True
        key: RoomKey = (org_id, room_id)
        async with self._lock:
            previous = self._ref_counts.get(key, 0)
            self._ref_counts[key] = previous + 1
            if previous > 0:
                # Someone else already opened this subscription. Reflect the
                # actual state — False means Redis is currently disconnected;
                # the reader loop's reconnect will resubscribe.
                return self._connected and key in self._subscribed
            try:
                await self._subscribe_channel(key)
            except BaseException:
                # Roll back the refcount on ANY exception including
                # CancelledError. Without this, a task cancelled inside
                # ensure_subscription would leave refcount > 0, and the next
                # call would see previous > 0 and skip the actual SUBSCRIBE
                # forever. `except Exception` in modern Python does not catch
                # CancelledError.
                self._ref_counts.pop(key, None)
                # Also drop any phantom _subscribed entry — refuse to lie
                # about readiness on the next call.
                self._subscribed.discard(key)
                raise
            return self._connected and key in self._subscribed

    async def release_subscription(self, org_id: str, room_id: str) -> None:
        """Refcount--; unsubscribe when the room's local listener count drops to zero."""
        if not self._enabled:
            return
        key: RoomKey = (org_id, room_id)
        async with self._lock:
            count = self._ref_counts.get(key, 0) - 1
            if count > 0:
                self._ref_counts[key] = count
                return
            self._ref_counts.pop(key, None)
            await self._unsubscribe_channel(key)

    async def forget_room_subscription(self, org_id: str, room_id: str) -> None:
        """Remove every desired refcount for a confirmed-ended local room.

        Normal disconnects release one owner at a time.  The reconciler uses
        this stronger idempotent operation only after Firestore confirms the
        room is ended and local sockets have been closed.  Popping the desired
        key while Redis is down is what prevents reconnect from resurrecting
        an ended room's subscription.
        """
        key: RoomKey = (org_id, room_id)
        async with self._lock:
            self._ref_counts.pop(key, None)
            await self._unsubscribe_channel(key)

    async def _subscribe_channel(self, key: RoomKey) -> None:
        # _subscribed now strictly means "confirmed SUBSCRIBE succeeded on
        # the current live connection." Do NOT add here when disconnected —
        # that would let ensure_subscription report a false "ready" once
        # _connected flips true, even if the resubscribe later failed. The
        # reader loop's reconnect path walks _ref_counts.keys() (the set of
        # *desired* rooms) and only adds to _subscribed on actual success.
        if not self._connected or self._pubsub is None:
            return
        try:
            # Bounded wait: this call runs under _lock. Without the timeout,
            # a hung Redis connection would freeze every caller waiting on
            # _lock (listener/host registration, releases) until process
            # restart. On timeout, mark disconnected so the reader rebuilds.
            await asyncio.wait_for(
                self._pubsub.subscribe(_channel_name(*key)),
                timeout=ENV.REDIS_COMMAND_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            log.warning("redis SUBSCRIBE timeout key=%s", key)
            self._connected = False
            raise
        except Exception as exc:
            # Any subscribe failure (ConnectionError, OSError, redis error)
            # likely means the transport is broken. Mark disconnected so the
            # reader rebuilds; otherwise repeated ensure_subscription would
            # keep hitting the same dead client.
            log.warning("redis SUBSCRIBE failed key=%s: %s", key, exc)
            self._connected = False
            raise  # caller (ensure_subscription) rolls back refcount
        self._subscribed.add(key)

    async def _unsubscribe_channel(self, key: RoomKey) -> None:
        self._subscribed.discard(key)
        if not self._connected or self._pubsub is None:
            return
        try:
            await asyncio.wait_for(
                self._pubsub.unsubscribe(_channel_name(*key)),
                timeout=ENV.REDIS_COMMAND_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            log.warning("redis UNSUBSCRIBE timeout key=%s — marking disconnected", key)
            self._connected = False
        except Exception as exc:
            # Best-effort but still mark disconnected — a failed UNSUBSCRIBE
            # usually means the transport is unhealthy. Without this, the last
            # unsubscribe in an idle period could fail silently and the reader
            # would sleep forever waiting on nothing.
            log.warning("redis UNSUBSCRIBE failed key=%s: %s — marking disconnected", key, exc)
            self._connected = False

    async def _reader_loop(self) -> None:
        """Long-lived task: read subscribed messages and dispatch to callback.

        On connection drop, back off + reconnect + resubscribe every known room.
        Idle (no subscriptions) is fine — we just sleep briefly and re-check.
        """
        attempt = 0
        while self._started:
            try:
                if self._pubsub is None or not self._connected:
                    await self._reconnect(attempt)
                    attempt = attempt + 1
                    continue
                # Nothing subscribed yet — don't poll get_message (redis client
                # raises when no channels are set on some versions/backends).
                # Nothing subscribed (production OR probe) — don't
                # poll get_message (the redis client raises on some
                # versions when no channels are set).
                if not self._subscribed and not self._probe_subscribed:
                    await asyncio.sleep(0.05)
                    continue
                attempt = 0
                msg = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg is None:
                    continue
                await self._dispatch(msg)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                _emit(
                    EVENT_READER_ERROR,
                    "WARNING",
                    error_class=_classify_failure(exc),
                    message="pubsub reader error",
                )
                # get_message() raising almost always means the subscriber's
                # transport dropped. Flip _connected so the next iteration
                # enters _reconnect and rebuilds the client; otherwise the
                # loop keeps calling the same broken _pubsub object forever
                # and this instance stops receiving terminal broadcasts —
                # provider sessions leak.
                self._connected = False
                attempt = attempt + 1
                delay, _capped = _backoff_delay(attempt)
                await asyncio.sleep(delay)

    async def _reconnect(self, attempt: int) -> None:
        delay, capped = _backoff_delay(attempt)
        _emit(
            EVENT_RECONNECTING,
            "INFO",
            attempt=attempt,
            delay_ms=int(round(delay * 1000)),
            delay_capped=capped,
            message="redis pubsub reconnecting",
        )
        await asyncio.sleep(delay)
        try:
            import redis.asyncio as aioredis  # type: ignore
            # 2026-12-17: Rebuild BOTH clients. The previous version only
            # rebuilt `_sub`; a half-open `_pub` TCP (e.g. after a
            # Memorystore primary-swap left the old client wedged) would
            # otherwise survive the reconnect and keep hanging publish
            # commands. Close old clients best-effort with a bounded wait
            # so a hung .aclose() can't stall the reconnect itself.
            old_pub = self._pub
            old_sub = self._sub
            self._pub = None
            self._sub = None
            for old in (old_sub, old_pub):
                if old is None:
                    continue
                try:
                    closer = getattr(old, "aclose", None) or getattr(old, "close", None)
                    if closer is not None:
                        res = closer()
                        if hasattr(res, "__await__"):
                            await asyncio.wait_for(
                                res, timeout=ENV.REDIS_COMMAND_TIMEOUT_SEC,
                            )
                except Exception:
                    # Best-effort close; abandoned old clients will be
                    # GC'd when their pending ops resolve or raise.
                    pass
            self._pub = aioredis.Redis(
                host=ENV.REDIS_HOST,
                port=ENV.REDIS_PORT,
                password=ENV.REDIS_PASSWORD or None,
                socket_connect_timeout=ENV.REDIS_CONNECT_TIMEOUT_SEC,
                decode_responses=True,
            )
            self._sub = aioredis.Redis(
                host=ENV.REDIS_HOST,
                port=ENV.REDIS_PORT,
                password=ENV.REDIS_PASSWORD or None,
                socket_connect_timeout=ENV.REDIS_CONNECT_TIMEOUT_SEC,
                decode_responses=True,
            )
            # PING both to confirm both legs round-trip, not just `_sub`.
            await asyncio.wait_for(self._pub.ping(), timeout=ENV.REDIS_COMMAND_TIMEOUT_SEC)
            await asyncio.wait_for(self._sub.ping(), timeout=ENV.REDIS_COMMAND_TIMEOUT_SEC)
            # Reconcile _subscribed against _ref_counts under _lock. Without the
            # lock, a concurrent release_subscription can pop the last refcount
            # for a room after we've snapshotted `desired` — we'd then subscribe
            # a room nobody wants and record it in _subscribed with no future
            # release path (orphan Redis subscription). ensure_subscription
            # blocks briefly during reconnect, which is acceptable: reconnect
            # is rare and the alternative is data loss.
            async with self._lock:
                self._pubsub = self._sub.pubsub(ignore_subscribe_messages=True)
                self._subscribed.clear()
                self._probe_subscribed = False
                desired = [k for k, count in self._ref_counts.items() if count > 0]
                # PR #31 §3 W7 — probe channel is part of the desired
                # subscription set whenever the caller has registered
                # a probe callback. Include it in the SAME bulk
                # SUBSCRIBE so probe resubscription is atomic with
                # production channel resubscription.
                probe_channel = (
                    _probe_channel_name(ENV.INSTANCE_ID)
                    if self._probe_subscription_desired
                    else None
                )
                if not desired and not probe_channel:
                    self._connected = True
                    self._connection_generation += 1
                    self._consecutive_probe_failures = 0
                    _emit(
                        EVENT_RECONNECTED,
                        "INFO",
                        rooms_resubscribed=0,
                        connection_generation=self._connection_generation,
                        message="redis pubsub reconnected; 0 rooms to resubscribe",
                    )
                    return
                # Single bulk SUBSCRIBE so the whole reconciliation is bounded
                # by ONE REDIS_COMMAND_TIMEOUT_SEC, regardless of how many
                # rooms are on this instance. Per-room timeout could stall
                # _lock for N × timeout seconds on a hung connection.
                channels = [_channel_name(*key) for key in desired]
                if probe_channel:
                    channels.append(probe_channel)
                try:
                    await asyncio.wait_for(
                        self._pubsub.subscribe(*channels),
                        timeout=ENV.REDIS_COMMAND_TIMEOUT_SEC,
                    )
                except asyncio.TimeoutError:
                    _emit(
                        EVENT_RECONNECT_FAILED,
                        "WARNING",
                        reason="bulk_subscribe_timeout",
                        rooms_desired=len(desired),
                        probe_desired=bool(probe_channel),
                        message=(
                            f"redis pubsub bulk resubscribe timeout "
                            f"({len(desired)} rooms) — will retry"
                        ),
                    )
                    self._connected = False
                    return
                except Exception as exc:
                    _emit(
                        EVENT_RECONNECT_FAILED,
                        "WARNING",
                        reason="bulk_subscribe_failed",
                        rooms_desired=len(desired),
                        probe_desired=bool(probe_channel),
                        error_class=_classify_failure(exc),
                        message=(
                            "redis pubsub bulk resubscribe failed — will retry"
                        ),
                    )
                    self._connected = False
                    return
                # All-or-nothing on the bulk call: if wait_for returned, every
                # channel was accepted. Populate _subscribed accordingly.
                self._subscribed.update(desired)
                if probe_channel:
                    self._probe_subscribed = True
                self._connected = True
                # 2026-12-17: Advance generation + reset escalation state
                # under `_lock`, atomic with `_connected=True`. Anything
                # that observed the OLD generation and later tries to
                # flip `_connected=False` will no-op via the generation
                # guard in `_mark_disconnected_if_current`.
                self._connection_generation += 1
                self._consecutive_probe_failures = 0
                _emit(
                    EVENT_RECONNECTED,
                    "INFO",
                    rooms_resubscribed=len(self._subscribed),
                    connection_generation=self._connection_generation,
                    message=(
                        f"redis pubsub reconnected; "
                        f"{len(self._subscribed)} rooms resubscribed (bulk)"
                    ),
                )
        except Exception as exc:
            _emit(
                EVENT_RECONNECT_FAILED,
                "WARNING",
                reason="ping_failed",
                error_class=_classify_failure(exc),
                message="redis reconnect failed",
            )
            self._connected = False

    async def _dispatch(self, msg: dict) -> None:
        try:
            channel = msg.get("channel") or ""
            data = msg.get("data")
            if not channel or data is None:
                return
            envelope = json.loads(data) if isinstance(data, (str, bytes)) else data
            if not isinstance(envelope, dict):
                return

            # PR #31 §3 W7 — probe branch. Probe messages are
            # self-published on `{prefix}:probe:{instance_id}` and
            # the intended recipient IS the publisher itself, so we
            # deliberately DO NOT apply the self-suppression check.
            # Probe channel matched → deliver to the probe callback
            # and return; never fall through to production dispatch.
            probe_instance = _parse_probe_channel(channel)
            if probe_instance:
                if self._probe_callback is None:
                    return
                # `is_probe=True` marker on the envelope for defence
                # in depth — a channel-name discriminator is
                # sufficient for correctness but the marker makes
                # the branch obvious in incident review.
                if not envelope.get("is_probe"):
                    return
                await self._probe_callback(envelope)
                return

            # Production branch.
            if self._callback is None:
                return
            org_id, room_id = _parse_channel(channel)
            if not org_id or not room_id:
                return
            # Skip messages we published from this instance. broadcast_room
            # already delivered them locally; re-delivering here would double
            # up on the publisher instance (see design doc §8a). The probe
            # branch above deliberately bypasses this check — see PR #31
            # §3 W7.
            if envelope.get("publisher") == ENV.INSTANCE_ID:
                return
            payload = envelope.get("message")
            if not isinstance(payload, dict):
                return
            await self._callback(org_id, room_id, payload)
        except Exception as exc:
            log.warning("dispatch error: %s", exc)


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int((time.time() % 1) * 1000):03d}Z"


def _parse_channel(channel: str) -> RoomKey:
    # `prefix:org:{orgId}:room:{roomId}` — split on ":org:" then ":room:".
    prefix = f"{ENV.REDIS_CHANNEL_PREFIX}:org:"
    if not channel.startswith(prefix):
        return ("", "")
    tail = channel[len(prefix):]
    parts = tail.split(":room:", 1)
    if len(parts) != 2:
        return ("", "")
    return (parts[0], parts[1])


# Module-level singleton, mirroring socket_manager.manager style.
pubsub = RedisPubSub()
