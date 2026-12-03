"""T2 — same-instance sequence-reset safety.

The question this test closes:

  If Memorystore's seq counter resets (BASIC-tier maintenance restart
  with persistence disabled), what does a listener on the SAME Cloud
  Run instance as the host see?

  `--max-instances=1` is the steady-state production configuration,
  but Cloud Run's track-1 rollout evidence (see
  docs/03-analysis/track-1-rollout-observation.md §Instance appearance)
  showed two instances co-existed for ~62 seconds during a revision
  handover. So "same instance" is not a stable assumption — the
  invariant we DO rely on is the publisher-side filter at
  redis_pubsub.py:444: when an envelope's publisher is this instance,
  the subscriber loop skips re-delivery. Combined with the local-first
  path in socket_manager.py:567–575, this means local listeners never
  see `_rseq` stamped on their messages, and the frontend's
  fanoutSeqRef stays at `null` indefinitely.

This test asserts that invariant. If it breaks (e.g. a refactor
mutates the original `message` dict before local delivery, or the
publisher self-filter is removed), the frontend dedup bug from
`fanoutSeqDedup.test.ts` would activate even under --max-instances=1.

Uses fakeredis — no external Redis required. Verified local: see
HARNESS_REDIS_HOST / HARNESS_FIRESTORE_EMULATOR_HOST constants in
tests/integration/resource_cleanup/conftest.py for the other suites.
This suite needs no environment variables.
"""
from __future__ import annotations

import asyncio
import unittest

import fakeredis.aioredis as fake_aio
from fakeredis import FakeServer

from app.env import ENV
from app.services.redis_pubsub import RedisPubSub
from app.socket_manager import ConnectionManager


class _FakeWS:
    """Minimal WebSocket stub recording every send_json payload."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def accept(self) -> None:
        pass

    async def send_json(self, obj: dict) -> None:
        # Shallow copy so a later mutation of `obj` by the system under
        # test wouldn't retroactively corrupt our record.
        self.sent.append(dict(obj))


def _install_fake_redis(ps: RedisPubSub, server: FakeServer) -> None:
    """Patch a `RedisPubSub` singleton to use fakeredis. Mirrors the
    private helper in tests/test_redis_pubsub.py:23–46 — intentional
    duplication so this test is self-contained and does not import
    private test utilities."""
    ps._enabled = True

    async def _fake_start() -> None:
        ps._started = True
        ps._pub = fake_aio.FakeRedis(server=server, decode_responses=True)
        ps._sub = fake_aio.FakeRedis(server=server, decode_responses=True)
        await ps._pub.ping()
        ps._pubsub = ps._sub.pubsub(ignore_subscribe_messages=True)
        ps._connected = True
        ps._reader_task = asyncio.create_task(ps._reader_loop())

    ps.start = _fake_start  # type: ignore[assignment]


class SameInstanceSeqResetTests(unittest.IsolatedAsyncioTestCase):
    """Local listeners must never see `_rseq`, regardless of Redis state."""

    async def asyncSetUp(self) -> None:
        self.server = FakeServer()
        self.ps = RedisPubSub()
        _install_fake_redis(self.ps, self.server)
        await self.ps.start()
        await asyncio.sleep(0.05)

        # Build a ConnectionManager wired to this pubsub singleton.
        # The manager imports pubsub by name from redis_pubsub; we
        # temporarily substitute the module-level singleton so
        # broadcast_room routes through OUR fakeredis-backed pubsub.
        import app.services.redis_pubsub as _pubsub_mod
        import app.socket_manager as _sm_mod
        self._saved_pubsub = _pubsub_mod.pubsub
        _pubsub_mod.pubsub = self.ps
        _sm_mod.pubsub = self.ps
        self.ps.set_delivery_callback(_sm_mod.manager._broadcast_local_room)

        self.manager = ConnectionManager()
        # The manager instance also needs its own pubsub reference —
        # the module-level `manager` singleton is what redis_pubsub's
        # set_delivery_callback routes to, so we use that for delivery
        # assertions and track the connections on it.
        self.manager_module_singleton = _sm_mod.manager

        self.ws = _FakeWS()
        self.manager_module_singleton.join_room(self.ws, "ark", "s1", "listener")

    async def asyncTearDown(self) -> None:
        import app.services.redis_pubsub as _pubsub_mod
        import app.socket_manager as _sm_mod
        _pubsub_mod.pubsub = self._saved_pubsub
        _sm_mod.pubsub = self._saved_pubsub
        try:
            self.manager_module_singleton.disconnect(self.ws)
        except Exception:
            pass
        await self.ps.stop()

    async def test_local_listener_never_sees_rseq_stamped(self) -> None:
        """Baseline: 50 publishes → local listener sees 50 messages,
        none carrying `_rseq`. This is the invariant that makes the
        frontend dedup bug inert under --max-instances=1."""
        for i in range(1, 51):
            await self.manager_module_singleton.broadcast_room(
                "ark", "s1", {"type": "translation", "payload": f"msg-{i}"},
            )
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.ws.sent), 50, "local listener must receive every broadcast")
        for sent in self.ws.sent:
            self.assertNotIn(
                "_rseq", sent,
                f"local-delivered message must NOT carry _rseq (the fanout stamp "
                f"is added only to the Redis-published copy, not the local dict). "
                f"Got: {sent!r}",
            )

    async def test_local_delivery_survives_seq_key_wipe(self) -> None:
        """Simulate Memorystore BASIC-tier maintenance restart by
        flushing the seq key mid-session. Same-instance local listener
        must still receive every subsequent broadcast with no `_rseq`
        stamping, so the frontend's fanoutSeqRef stays null and the
        dedup bug remains inert."""
        for i in range(1, 51):
            await self.manager_module_singleton.broadcast_room(
                "ark", "s1", {"type": "translation", "payload": f"pre-{i}"},
            )
        await asyncio.sleep(0.2)
        pre_count = len(self.ws.sent)
        self.assertEqual(pre_count, 50)

        # Flush ONLY the seq counter — simulates Memorystore's post-
        # maintenance state where Pub/Sub channels resumed but the
        # INCR counter has been reset.
        #
        # ASSERT the endpoint is local before destructive ops — this
        # guards against a future test misconfiguration that would
        # otherwise target production. The fakeredis client has no
        # network host, but we assert the attribute shape anyway.
        pool = getattr(self.ps._pub, "connection_pool", None)
        connection_class = getattr(pool, "connection_class", None) if pool else None
        is_fake = (
            connection_class is not None
            and "fakeredis" in connection_class.__module__.lower()
        )
        self.assertTrue(is_fake, "destructive flush must target fakeredis only")
        await self.ps._pub.delete(f"{ENV.REDIS_CHANNEL_PREFIX}:seq:ark:s1")

        # Publish 50 more with the counter reset.
        for i in range(1, 51):
            await self.manager_module_singleton.broadcast_room(
                "ark", "s1", {"type": "translation", "payload": f"post-{i}"},
            )
        await asyncio.sleep(0.2)
        self.assertEqual(
            len(self.ws.sent), 100,
            "local listener must receive every post-reset broadcast",
        )
        # None of them should carry _rseq — same invariant.
        for sent in self.ws.sent:
            self.assertNotIn(
                "_rseq", sent,
                f"local delivery leaked _rseq after seq reset: {sent!r}",
            )

    async def test_terminal_broadcast_survives_seq_wipe(self) -> None:
        """A terminal roomStatus=ended broadcast is routed through
        the same broadcast_room path. A regression where terminal
        events are dedup-gated on same-instance listeners would
        strand the browser on an ended service."""
        # Prime the pre-reset high water, then wipe.
        for i in range(1, 11):
            await self.manager_module_singleton.broadcast_room(
                "ark", "s1", {"type": "translation", "payload": f"msg-{i}"},
            )
        await self.ps._pub.delete(f"{ENV.REDIS_CHANNEL_PREFIX}:seq:ark:s1")
        await asyncio.sleep(0.05)

        terminal = {
            "type": "STATUS",
            "orgId": "ark",
            "roomId": "s1",
            "roomStatus": "ended",
            "viewerCount": 0,
            "reason": "host_end",
        }
        await self.manager_module_singleton.broadcast_room("ark", "s1", terminal)
        await asyncio.sleep(0.2)
        last = self.ws.sent[-1]
        self.assertEqual(last.get("roomStatus"), "ended")
        self.assertNotIn("_rseq", last, "terminal event must not be dedup-gated locally")


if __name__ == "__main__":
    unittest.main()
