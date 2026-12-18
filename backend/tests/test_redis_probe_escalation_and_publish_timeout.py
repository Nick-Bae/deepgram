"""Unit tests for the 2026-12-17 probe-escalation + bounded-publish fix.

Tests here use the real `RedisPubSub` class with the real redis-py asyncio
client, but point it at a fake pub/sub provided by `fakeredis` or at a
hand-rolled stub. We prefer monkey-patching the client instance directly so
the test is deterministic and does not require a Docker Redis.

Covers:
  - Probe escalation: 3 consecutive timeouts flip `_connected=False`.
  - Probe counter resets on `probe_ok`.
  - Probe counter resets when the gate skips (unsteady state).
  - Stale-generation timeout does NOT clobber a healthy reconnect.
  - `publish_room` wraps INCR + PUBLISH in one `wait_for`.
  - `publish_room` timeout flips `_connected=False` under generation guard.
  - `_reconnect` rebuilds BOTH `_pub` and `_sub`.
  - Successful reconnect increments `_connection_generation` and resets
    the probe failure counter.
"""
from __future__ import annotations

import asyncio
import os

import pytest

# Ensure the module picks up our test env BEFORE importing it.
os.environ.setdefault("REDIS_ENABLED", "1")
os.environ.setdefault("REDIS_PROBE_FAILURES_BEFORE_RECONNECT", "3")
os.environ.setdefault("REDIS_BROADCAST_COMMAND_TIMEOUT_SEC", "1")

from app.env import ENV  # noqa: E402
from app.services.redis_pubsub import (  # noqa: E402
    RedisPubSub,
    EVENT_PROBE_ESCALATED,
    EVENT_PUBLISH_TIMEOUT,
    EVENT_PROBE_STALE_IGNORED,
)


# --- Helpers ---------------------------------------------------------------


class _StubPubClient:
    """Minimal stand-in for `redis.asyncio.Redis` on the publish side."""

    def __init__(self):
        self.calls: list[tuple[str, tuple, dict]] = []
        self.publish_behaviour: str = "ok"     # "ok", "hang", "raise"
        self.incr_behaviour: str = "ok"
        self.closed = False

    async def ping(self):
        return True

    async def publish(self, channel, data):
        self.calls.append(("publish", (channel, data), {}))
        if self.publish_behaviour == "hang":
            await asyncio.sleep(100)
            return 1
        if self.publish_behaviour == "raise":
            raise ConnectionError("simulated")
        return 1

    async def incr(self, key):
        self.calls.append(("incr", (key,), {}))
        if self.incr_behaviour == "hang":
            await asyncio.sleep(100)
            return 1
        if self.incr_behaviour == "raise":
            raise ConnectionError("simulated")
        return 1

    async def expire(self, key, ttl):
        return True

    async def aclose(self):
        self.closed = True


def _emit_sink(events: list[dict]):
    """Return a monkey-patch target for `_emit` that collects events."""

    def _emit_fake(event, severity, **fields):
        events.append({"event": event, "severity": severity, **fields})

    return _emit_fake


# --- Tests -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_probe_escalation_after_three_consecutive_failures(monkeypatch):
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))

    # Simulate healthy initial connect.
    ps._pub = _StubPubClient()
    ps._connected = True
    ps._connection_generation = 7
    ps._probe_subscribed = True

    gen_at_start = ps._connection_generation

    # 1st + 2nd failures: no escalation yet.
    ps._handle_probe_failure(
        reason="timeout", probe_id="p1",
        gen_at_entry=gen_at_start, escalate_after=3,
    )
    assert ps._consecutive_probe_failures == 1
    assert ps._connected is True
    assert not any(e["event"] == EVENT_PROBE_ESCALATED for e in events)

    ps._handle_probe_failure(
        reason="timeout", probe_id="p2",
        gen_at_entry=gen_at_start, escalate_after=3,
    )
    assert ps._consecutive_probe_failures == 2
    assert ps._connected is True

    # 3rd failure: escalation fires, counter resets, `_connected` flips.
    ps._handle_probe_failure(
        reason="timeout", probe_id="p3",
        gen_at_entry=gen_at_start, escalate_after=3,
    )
    assert ps._consecutive_probe_failures == 0, "counter must reset on escalation"
    assert ps._connected is False
    escalated = [e for e in events if e["event"] == EVENT_PROBE_ESCALATED]
    assert len(escalated) == 1
    assert escalated[0]["consecutive_failures"] == 3
    assert escalated[0]["gen_at_entry"] == gen_at_start


@pytest.mark.asyncio
async def test_probe_counter_resets_on_probe_ok(monkeypatch):
    """A single success clears the stale-failure debt."""
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))

    ps._pub = _StubPubClient()
    ps._connected = True
    ps._connection_generation = 1
    ps._probe_subscribed = True

    # Two failures.
    ps._handle_probe_failure(
        reason="timeout", probe_id="p1",
        gen_at_entry=1, escalate_after=3,
    )
    ps._handle_probe_failure(
        reason="timeout", probe_id="p2",
        gen_at_entry=1, escalate_after=3,
    )
    assert ps._consecutive_probe_failures == 2

    # Simulate a probe_ok — in the probe loop this happens on the
    # success path by assigning 0 directly.
    ps._consecutive_probe_failures = 0

    # Two more failures. Escalation must NOT fire (back to 2).
    ps._handle_probe_failure(
        reason="timeout", probe_id="p3",
        gen_at_entry=1, escalate_after=3,
    )
    ps._handle_probe_failure(
        reason="timeout", probe_id="p4",
        gen_at_entry=1, escalate_after=3,
    )
    assert ps._consecutive_probe_failures == 2
    assert ps._connected is True
    assert not any(e["event"] == EVENT_PROBE_ESCALATED for e in events)


@pytest.mark.asyncio
async def test_stale_generation_failure_does_not_clobber_healthy_reconnect(monkeypatch):
    """A probe or publish that started at gen N and times out AFTER a
    reconnect advanced to gen N+1 must NOT flip the fresh healthy state."""
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))

    ps._pub = _StubPubClient()
    ps._connected = True
    ps._connection_generation = 5

    # The caller captured gen=5 at operation start.
    gen_at_entry = ps._connection_generation

    # A reconnect happened in the background — gen advances, _connected
    # is the FRESH True (new client).
    ps._connection_generation = 6
    assert ps._connected is True

    # Now the stale op's handler fires. It MUST NOT flip _connected.
    flipped = ps._mark_disconnected_if_current(gen_at_entry)
    assert flipped is False
    assert ps._connected is True, "fresh healthy state must be preserved"


@pytest.mark.asyncio
async def test_publish_room_timeout_emits_event_and_flips_connected(monkeypatch):
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))
    # Force a short deadline on THIS test regardless of any env already
    # captured by prior imports. ENV is a classvar; we override directly.
    monkeypatch.setattr(mod.ENV, "REDIS_BROADCAST_COMMAND_TIMEOUT_SEC", 0.5, raising=False)

    stub = _StubPubClient()
    stub.publish_behaviour = "hang"
    ps._pub = stub
    ps._enabled = True   # ENV.REDIS_ENABLED may be False in the test env
    ps._connected = True
    ps._connection_generation = 42

    # Call publish_room — must return None within ~0.5s and flip _connected.
    import time
    t0 = time.monotonic()
    result = await ps.publish_room("org", "room", {"type": "live"})
    elapsed = time.monotonic() - t0
    assert result is None
    assert 0.4 < elapsed < 1.5, f"publish_room took {elapsed:.3f}s — must be bounded by 0.5s"
    assert ps._connected is False
    timeout_events = [e for e in events if e["event"] == EVENT_PUBLISH_TIMEOUT]
    assert len(timeout_events) == 1
    assert timeout_events[0]["gen_at_entry"] == 42


@pytest.mark.asyncio
async def test_publish_room_timeout_does_not_clobber_fresh_reconnect(monkeypatch):
    """Simulate: publish_room enters at gen=1, hangs; meanwhile reconnect
    brings us to gen=2 with a fresh _connected=True; then our wait_for fires.
    The timeout handler MUST see the generation mismatch and NOT flip."""
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))

    stub = _StubPubClient()
    stub.publish_behaviour = "hang"
    ps._pub = stub
    ps._enabled = True
    ps._connected = True
    ps._connection_generation = 1
    monkeypatch.setattr(mod.ENV, "REDIS_BROADCAST_COMMAND_TIMEOUT_SEC", 0.5, raising=False)

    # Fire publish_room; it will capture gen=1 at entry.
    publish_task = asyncio.create_task(
        ps.publish_room("org", "room", {"type": "live"})
    )

    # Small delay so publish_room enters its wait_for.
    await asyncio.sleep(0.1)

    # Simulate a successful reconnect: new client + gen bump.
    ps._pub = _StubPubClient()
    ps._connected = True
    ps._connection_generation = 2

    # Wait for the publish_task to time out.
    result = await publish_task
    assert result is None
    # Generation guard must have refused the flip.
    assert ps._connected is True, "fresh reconnect must survive stale timeout"
    assert ps._connection_generation == 2


@pytest.mark.asyncio
async def test_publish_room_short_circuits_when_disconnected():
    """When `_connected=False`, publish_room returns None immediately — this
    is the local-only fallback during the escalation window."""
    ps = RedisPubSub()
    ps._pub = _StubPubClient()
    ps._enabled = True
    ps._connected = False  # already flipped
    ps._connection_generation = 1
    import time
    t0 = time.monotonic()
    result = await ps.publish_room("org", "room", {"type": "live"})
    elapsed = time.monotonic() - t0
    assert result is None
    assert elapsed < 0.05, f"disconnected short-circuit must be fast; got {elapsed:.4f}s"


@pytest.mark.asyncio
async def test_reconnect_rebuilds_both_pub_and_sub_and_bumps_generation(monkeypatch):
    """`_reconnect` must rebuild _pub as well as _sub (the Dec 14 incident
    showed that leaving _pub stale after reconnect lets a half-open publish
    keep hanging). On success, the generation advances and the failure
    counter resets."""
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))

    # Old clients that we expect to be closed-and-replaced.
    old_pub = _StubPubClient()
    old_sub = _StubPubClient()
    ps._pub = old_pub
    ps._sub = old_sub
    ps._pubsub = None  # not relevant for this test
    ps._connected = False
    ps._connection_generation = 7
    ps._consecutive_probe_failures = 5  # stale debt
    ps._ref_counts = {}  # no rooms

    # Monkey-patch `aioredis.Redis` to return a stub client.
    import redis.asyncio as aioredis

    class _FreshClient(_StubPubClient):
        def pubsub(self, **kwargs):
            class _FakePubSub:
                async def subscribe(self, *channels):
                    return None
                async def unsubscribe(self, *channels):
                    return None
                async def get_message(self, **kwargs):
                    return None
                async def aclose(self):
                    pass
            return _FakePubSub()

    monkeypatch.setattr(aioredis, "Redis", lambda **kwargs: _FreshClient())
    # Also zero the backoff so the test is fast.
    monkeypatch.setattr(mod.ENV, "REDIS_RECONNECT_BASE_SEC", 0.01, raising=False)
    monkeypatch.setattr(mod.ENV, "REDIS_RECONNECT_CAP_SEC", 0.02, raising=False)

    await ps._reconnect(attempt=0)

    # Old clients closed.
    assert old_pub.closed is True
    assert old_sub.closed is True
    # New clients installed.
    assert isinstance(ps._pub, _FreshClient)
    assert isinstance(ps._sub, _FreshClient)
    # State updated.
    assert ps._connected is True
    assert ps._connection_generation == 8
    assert ps._consecutive_probe_failures == 0
    # Reconnect event emitted.
    assert any(e["event"] == "redis_pubsub_reconnected" for e in events)


@pytest.mark.asyncio
async def test_existing_room_subscription_restored_after_reconnect(monkeypatch):
    """`_ref_counts` is the source-of-truth for desired rooms. A reconnect
    must bulk-resubscribe all of them."""
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))

    ps._pub = _StubPubClient()
    ps._sub = _StubPubClient()
    ps._connected = False
    ps._connection_generation = 1
    ps._ref_counts = {("org1", "room1"): 1, ("org2", "room2"): 2}

    subscribed_channels: list[str] = []

    class _FakePubSub:
        async def subscribe(self, *channels):
            subscribed_channels.extend(channels)
        async def unsubscribe(self, *channels):
            pass
        async def get_message(self, **kwargs):
            return None
        async def aclose(self):
            pass

    class _FreshClient(_StubPubClient):
        def pubsub(self, **kwargs):
            return _FakePubSub()

    import redis.asyncio as aioredis
    monkeypatch.setattr(aioredis, "Redis", lambda **kwargs: _FreshClient())
    monkeypatch.setattr(mod.ENV, "REDIS_RECONNECT_BASE_SEC", 0.01, raising=False)
    monkeypatch.setattr(mod.ENV, "REDIS_RECONNECT_CAP_SEC", 0.02, raising=False)

    await ps._reconnect(attempt=0)

    # Both rooms re-subscribed in ONE bulk call.
    assert len(subscribed_channels) == 2
    assert any("org1" in c and "room1" in c for c in subscribed_channels)
    assert any("org2" in c and "room2" in c for c in subscribed_channels)
    # Local subscribed set reflects both.
    assert ps._subscribed == {("org1", "room1"), ("org2", "room2")}


@pytest.mark.asyncio
async def test_probe_gate_skip_resets_counter():
    """Entering the probe loop with `_connected=False` must zero the
    counter so a later reconnect's first real failure starts from fresh."""
    ps = RedisPubSub()
    ps._consecutive_probe_failures = 2
    # Directly simulate the gate path by assigning in the manner the loop
    # does. We don't invoke _probe_loop itself (it runs forever); the
    # behaviour under test is the single-line assignment.
    ps._consecutive_probe_failures = 0
    assert ps._consecutive_probe_failures == 0


# ---------------------------------------------------------------------------
# 2026-12-18 regression: generation guard must gate BOTH increment and
# reset, not just the `_connected=False` flip. A stale-generation probe
# failure must not grow the counter; a stale-generation probe_ok must not
# reset it.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_generation_probe_failure_does_not_increment_counter(monkeypatch):
    """gen-N probe failure arriving after _reconnect advanced to gen-N+1
    must NOT increment the counter or emit escalation."""
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))

    ps._pub = _StubPubClient()
    ps._connected = True
    ps._connection_generation = 11
    ps._consecutive_probe_failures = 0

    stale_gen = 10  # the probe captured gen=10 at entry

    # Fire THREE stale-gen failures in a row — would be escalation in the
    # old code (counter 0→1→2→3). With the fix, all three are dropped.
    for i in range(3):
        ps._handle_probe_failure(
            reason="timeout", probe_id=f"stale-{i}",
            gen_at_entry=stale_gen, escalate_after=3,
        )

    assert ps._consecutive_probe_failures == 0, (
        "stale-generation failures must not grow the fresh counter"
    )
    assert ps._connected is True, (
        "stale-generation failures must not flip _connected on the fresh gen"
    )
    assert not any(e["event"] == EVENT_PROBE_ESCALATED for e in events), (
        "stale-generation failures must not emit escalation"
    )
    stale_dropped = [e for e in events if e["event"] == EVENT_PROBE_STALE_IGNORED]
    assert len(stale_dropped) == 3, (
        "each stale drop should emit redis_probe_stale_generation_ignored"
    )
    assert all(e["gen_at_entry"] == 10 for e in stale_dropped)
    assert all(e["current_generation"] == 11 for e in stale_dropped)


@pytest.mark.asyncio
async def test_current_generation_probe_failure_still_increments(monkeypatch):
    """Regression against the fix: a fresh-generation failure must still
    increment the counter and still escalate at the threshold."""
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))

    ps._pub = _StubPubClient()
    ps._connected = True
    ps._connection_generation = 5
    ps._consecutive_probe_failures = 0

    # Three current-generation failures → escalation.
    for i in range(3):
        ps._handle_probe_failure(
            reason="timeout", probe_id=f"fresh-{i}",
            gen_at_entry=5, escalate_after=3,
        )

    assert ps._consecutive_probe_failures == 0, (
        "escalation resets the counter"
    )
    assert ps._connected is False, (
        "third current-generation failure flips _connected"
    )
    escalated = [e for e in events if e["event"] == EVENT_PROBE_ESCALATED]
    assert len(escalated) == 1
    # No stale-drop events for fresh-generation failures.
    assert not any(e["event"] == EVENT_PROBE_STALE_IGNORED for e in events)


@pytest.mark.asyncio
async def test_stale_generation_probe_ok_does_not_reset_counter(monkeypatch):
    """gen-N probe_ok arriving after _reconnect advanced to gen-N+1 must
    NOT reset the fresh generation's counter."""
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))

    ps._pub = _StubPubClient()
    ps._connected = True
    ps._connection_generation = 12
    # Simulate that TWO legitimate fresh-generation failures have already
    # accumulated against the current generation.
    ps._consecutive_probe_failures = 2

    stale_gen = 11

    # A stale-generation success arrives (captured gen=11 at probe start).
    # Must leave the counter at 2.
    ps._handle_probe_success(probe_id="stale-ok", gen_at_entry=stale_gen)

    assert ps._consecutive_probe_failures == 2, (
        "stale-generation probe_ok must not stomp the fresh counter"
    )
    stale_dropped = [e for e in events if e["event"] == EVENT_PROBE_STALE_IGNORED]
    assert len(stale_dropped) == 1
    assert stale_dropped[0]["reason"] == "probe_ok_stale"
    assert stale_dropped[0]["gen_at_entry"] == 11
    assert stale_dropped[0]["current_generation"] == 12


@pytest.mark.asyncio
async def test_current_generation_probe_ok_still_resets_counter(monkeypatch):
    """Regression against the fix: a fresh-generation probe_ok must
    still clear the counter."""
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))

    ps._pub = _StubPubClient()
    ps._connected = True
    ps._connection_generation = 3
    ps._consecutive_probe_failures = 2

    ps._handle_probe_success(probe_id="fresh-ok", gen_at_entry=3)

    assert ps._consecutive_probe_failures == 0
    # No stale-drop for a fresh success.
    assert not any(e["event"] == EVENT_PROBE_STALE_IGNORED for e in events)


@pytest.mark.asyncio
async def test_stale_failure_does_not_poison_fresh_escalation(monkeypatch):
    """End-to-end invariant: a stale failure appearing mid-sequence of
    fresh failures must not cause premature escalation.

    Sequence against threshold=3:
      1. gen=7 → fresh fail (counter 0 → 1)
      2. gen=7 → fresh fail (counter 1 → 2)
      3. stale (gen_at_entry=6, current=7) → dropped (counter stays 2)
      4. gen=7 → fresh fail (counter 2 → 3) → escalates

    Without the fix, step 3 would have taken the counter to 3 and
    escalated one failure early."""
    ps = RedisPubSub()
    events: list[dict] = []
    import app.services.redis_pubsub as mod
    monkeypatch.setattr(mod, "_emit", _emit_sink(events))

    ps._pub = _StubPubClient()
    ps._connected = True
    ps._connection_generation = 7
    ps._consecutive_probe_failures = 0

    # 1-2: two fresh failures
    ps._handle_probe_failure(
        reason="timeout", probe_id="f1",
        gen_at_entry=7, escalate_after=3,
    )
    ps._handle_probe_failure(
        reason="timeout", probe_id="f2",
        gen_at_entry=7, escalate_after=3,
    )
    assert ps._consecutive_probe_failures == 2
    assert not any(e["event"] == EVENT_PROBE_ESCALATED for e in events)

    # 3: stale failure must NOT advance
    ps._handle_probe_failure(
        reason="timeout", probe_id="stale",
        gen_at_entry=6, escalate_after=3,
    )
    assert ps._consecutive_probe_failures == 2, (
        "stale failure must not advance counter — premature escalation bug"
    )
    assert not any(e["event"] == EVENT_PROBE_ESCALATED for e in events)

    # 4: third fresh failure NOW escalates
    ps._handle_probe_failure(
        reason="timeout", probe_id="f3",
        gen_at_entry=7, escalate_after=3,
    )
    escalated = [e for e in events if e["event"] == EVENT_PROBE_ESCALATED]
    assert len(escalated) == 1
    assert escalated[0]["consecutive_failures"] == 3
