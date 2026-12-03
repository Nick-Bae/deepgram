"""Unit tests for S6 `_rid` stamping in
`ConnectionManager.broadcast_room` (backend/app/socket_manager.py).

Each test either:
  - uses the module-level `manager` singleton + a mocked `pubsub`, or
  - uses a fresh `ConnectionManager` and inspects what the local-
    delivery path saw.

Uses fakeredis where a RedisPubSub is needed; endpoints are local.
"""
from __future__ import annotations

import asyncio
import re
import unittest
from typing import List
from unittest.mock import AsyncMock

import fakeredis.aioredis as fake_aio
from fakeredis import FakeServer

from app.services.redis_pubsub import RedisPubSub
from app.socket_manager import ConnectionManager


_UUID_HEX = re.compile(r"^[0-9a-f]{32}$")


class _FakeWS:
    def __init__(self) -> None:
        self.sent: List[dict] = []

    async def accept(self) -> None:
        pass

    async def send_json(self, obj: dict) -> None:
        self.sent.append(dict(obj))


class RidStampingTests(unittest.IsolatedAsyncioTestCase):
    """Local-delivery path: `_rid` must be stamped when pubsub is off."""

    async def asyncSetUp(self) -> None:
        self.manager = ConnectionManager()
        self.ws = _FakeWS()
        self.manager.join_room(self.ws, "ark", "s1", "listener")

    async def test_rid_stamped_on_local_delivery(self) -> None:
        orig = {"type": "translation", "payload": "hi"}
        await self.manager.broadcast_room("ark", "s1", orig)
        await asyncio.sleep(0.01)
        self.assertEqual(len(self.ws.sent), 1)
        delivered = self.ws.sent[0]
        self.assertIn("_rid", delivered, "local delivery must carry _rid")
        self.assertTrue(_UUID_HEX.match(delivered["_rid"]),
                        f"_rid must be a uuid4 hex; got {delivered['_rid']!r}")

    async def test_caller_dict_is_not_mutated(self) -> None:
        orig = {"type": "translation", "payload": "hi"}
        before = dict(orig)
        await self.manager.broadcast_room("ark", "s1", orig)
        await asyncio.sleep(0.01)
        self.assertNotIn("_rid", orig,
                         "caller's dict must not be mutated; _rid was added in place")
        self.assertEqual(orig, before)

    async def test_each_broadcast_gets_a_unique_rid(self) -> None:
        for i in range(50):
            await self.manager.broadcast_room(
                "ark", "s1", {"type": "translation", "payload": f"m{i}"},
            )
        await asyncio.sleep(0.05)
        rids = [m["_rid"] for m in self.ws.sent]
        self.assertEqual(len(rids), 50)
        self.assertEqual(len(set(rids)), 50, "all rids must be distinct")

    async def test_terminal_broadcast_also_gets_rid(self) -> None:
        await self.manager.broadcast_room(
            "ark", "s1",
            {"type": "STATUS", "orgId": "ark", "roomId": "s1",
             "roomStatus": "ended", "viewerCount": 0},
        )
        await asyncio.sleep(0.01)
        self.assertEqual(len(self.ws.sent), 1)
        self.assertIn("_rid", self.ws.sent[0])

    async def test_display_config_gets_rid(self) -> None:
        await self.manager.broadcast_room(
            "ark", "s1", {"type": "display_config", "speed": 1.0},
        )
        await asyncio.sleep(0.01)
        self.assertEqual(len(self.ws.sent), 1)
        self.assertIn("_rid", self.ws.sent[0])

    async def test_caller_pre_stamped_rid_is_overwritten(self) -> None:
        """Design: always-overwrite. A caller-supplied `_rid` (even a
        plausible one) is replaced with a fresh server-generated
        UUID. Prevents accidental propagation of client-influenced
        identifiers through any future caller path."""
        orig = {"type": "translation", "_rid": "caller-supplied-id"}
        await self.manager.broadcast_room("ark", "s1", orig)
        await asyncio.sleep(0.01)
        delivered_rid = self.ws.sent[0]["_rid"]
        self.assertNotEqual(delivered_rid, "caller-supplied-id")
        self.assertTrue(_UUID_HEX.match(delivered_rid))

    async def test_invalid_pre_stamp_is_replaced(self) -> None:
        """Empty / non-string `_rid` is also overwritten. Same
        contract as any other pre-stamp."""
        orig = {"type": "translation", "_rid": ""}
        await self.manager.broadcast_room("ark", "s1", orig)
        await asyncio.sleep(0.01)
        delivered_rid = self.ws.sent[0]["_rid"]
        self.assertTrue(_UUID_HEX.match(delivered_rid))


def _install_fake_redis(ps: RedisPubSub, server: FakeServer) -> None:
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


class RidStampingWithRedisTests(unittest.IsolatedAsyncioTestCase):
    """When pubsub is enabled, `publish_room` must publish a copy
    that carries both `_rid` (new, S6) and `_rseq` (legacy)."""

    async def asyncSetUp(self) -> None:
        self.server = FakeServer()
        self.ps = RedisPubSub()
        _install_fake_redis(self.ps, self.server)
        await self.ps.start()
        await asyncio.sleep(0.05)

        import app.services.redis_pubsub as _pubsub_mod
        import app.socket_manager as _sm_mod
        self._saved = _pubsub_mod.pubsub
        _pubsub_mod.pubsub = self.ps
        _sm_mod.pubsub = self.ps
        self.ps.set_delivery_callback(_sm_mod.manager._broadcast_local_room)
        self.manager_singleton = _sm_mod.manager
        self.ws = _FakeWS()
        self.manager_singleton.join_room(self.ws, "ark", "s1", "listener")

    async def asyncTearDown(self) -> None:
        import app.services.redis_pubsub as _pubsub_mod
        import app.socket_manager as _sm_mod
        _pubsub_mod.pubsub = self._saved
        _sm_mod.pubsub = self._saved
        try:
            self.manager_singleton.disconnect(self.ws)
        except Exception:
            pass
        await self.ps.stop()

    async def test_publish_room_carries_rid_and_rseq(self) -> None:
        orig = {"type": "translation", "payload": "hi"}
        captured_published: List[dict] = []
        original_publish = self.ps._pub.publish

        async def spy_publish(channel, data):
            import json as _json
            env = _json.loads(data)
            captured_published.append(env["message"])
            return await original_publish(channel, data)

        self.ps._pub.publish = spy_publish  # type: ignore[assignment]
        await self.manager_singleton.broadcast_room("ark", "s1", orig)
        await asyncio.sleep(0.1)
        self.assertEqual(len(captured_published), 1)
        published = captured_published[0]
        self.assertIn("_rid", published, "published payload must carry _rid")
        self.assertTrue(_UUID_HEX.match(published["_rid"]))
        self.assertIn("_rseq", published,
                      "legacy _rseq must still be present for backward compat")
        self.assertIsInstance(published["_rseq"], int)

    async def test_local_and_published_share_the_same_rid(self) -> None:
        orig = {"type": "translation", "payload": "hi"}
        published: List[dict] = []
        original_publish = self.ps._pub.publish

        async def spy_publish(channel, data):
            import json as _json
            env = _json.loads(data)
            published.append(env["message"])
            return await original_publish(channel, data)

        self.ps._pub.publish = spy_publish  # type: ignore[assignment]
        await self.manager_singleton.broadcast_room("ark", "s1", orig)
        await asyncio.sleep(0.1)

        self.assertEqual(len(published), 1)
        self.assertEqual(len(self.ws.sent), 1,
                         "local listener must still receive the event")
        self.assertEqual(
            self.ws.sent[0]["_rid"], published[0]["_rid"],
            "local-delivered and Redis-published copies must carry the SAME _rid",
        )

    async def test_seq_key_reset_does_not_affect_rid(self) -> None:
        from app.env import ENV
        orig = {"type": "translation", "payload": "pre"}
        await self.manager_singleton.broadcast_room("ark", "s1", orig)
        await asyncio.sleep(0.05)
        pre_rid = self.ws.sent[-1]["_rid"]

        # Simulate Memorystore seq-key reset.
        pool = getattr(self.ps._pub, "connection_pool", None)
        cc = getattr(pool, "connection_class", None) if pool else None
        self.assertTrue(cc is not None and "fakeredis" in cc.__module__.lower(),
                        "destructive op must target fakeredis only")
        await self.ps._pub.delete(f"{ENV.REDIS_CHANNEL_PREFIX}:seq:ark:s1")

        # Next event gets a new _rid — reset has no bearing on identity.
        await self.manager_singleton.broadcast_room(
            "ark", "s1", {"type": "translation", "payload": "post"},
        )
        await asyncio.sleep(0.05)
        post_rid = self.ws.sent[-1]["_rid"]
        self.assertNotEqual(pre_rid, post_rid)
        self.assertTrue(_UUID_HEX.match(post_rid))

    async def test_local_delivery_continues_when_pubsub_disconnected(self) -> None:
        self.ps._connected = False  # simulate Redis down
        await self.manager_singleton.broadcast_room(
            "ark", "s1", {"type": "translation", "payload": "during-outage"},
        )
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.ws.sent), 1,
                         "local delivery must continue during outage")
        self.assertIn("_rid", self.ws.sent[0])

    async def test_concurrent_broadcasts_get_distinct_rids(self) -> None:
        async def one(i: int) -> None:
            await self.manager_singleton.broadcast_room(
                "ark", "s1", {"type": "translation", "payload": f"c{i}"},
            )
        await asyncio.gather(*(one(i) for i in range(50)))
        await asyncio.sleep(0.1)
        rids = [m["_rid"] for m in self.ws.sent]
        self.assertGreaterEqual(len(rids), 50)
        self.assertEqual(len(rids), len(set(rids)),
                         "concurrent broadcasts must produce distinct rids")


if __name__ == "__main__":
    unittest.main()
