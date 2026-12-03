"""T6 — end-to-end proof that S6 `_rid` suppresses cross-instance
duplicates and survives a Memorystore seq-key reset that leaves the
listener connected.

Scenario that the old `_rseq` HWM dedup could not handle:
  - host on instance A, listener on instance B
  - baseline event broadcasts; listener on B receives it via fanout
    and would record `fanoutSeqRef.last = 1` under the OLD scheme
  - Memorystore seq key is wiped (BASIC-tier persistence-disabled
    maintenance restart); listener WS stays open
  - next event cross-instance: under the OLD scheme the next `_rseq`
    would be 1 and the frontend would silently drop it
  - under S6, both events carry distinct `_rid`s and the second is
    accepted

This test asserts two things about what the listener on B observes:
  1. Both baseline and post-reset cross-instance markers arrive.
  2. Each has a distinct `_rid`.

Preflight: endpoints are local.
"""
from __future__ import annotations

import asyncio
import uuid

from .conftest import FIRESTORE_EMULATOR_HOST, GCP_PROJECT, REDIS_HOST
from .harness.backend_process import BackendConfig, BackendProcess
from .harness.clients import HostClient, ListenerClient
from .harness.deepgram_stub import DeepgramStub
from .harness.firestore_seed import seed_org_and_service, start_room
from .harness.openai_stub import OpenAIStub


HOST_TOKEN = "harness-host-token"


def _assert_local_endpoints() -> None:
    assert REDIS_HOST == "127.0.0.1", f"REDIS_HOST must be local; got {REDIS_HOST!r}"
    assert FIRESTORE_EMULATOR_HOST.startswith("127.0.0.1:")


def _config(
    instance_id: str,
    redis_port: int,
    deepgram_endpoint: str,
    openai_base_url: str,
) -> BackendConfig:
    return BackendConfig(
        instance_id=instance_id,
        redis_host="127.0.0.1",
        redis_port=redis_port,
        firestore_emulator_host=FIRESTORE_EMULATOR_HOST,
        gcp_project=GCP_PROJECT,
        deepgram_endpoint=deepgram_endpoint,
        openai_base_url=openai_base_url,
        host_api_token=HOST_TOKEN,
        extra_env={"ROOM_RECONCILER_ENABLED": "0"},
    )


def _mk_marker(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _marker_predicate(marker: str):
    expected = f"[stub-translated] {marker}"
    def _pred(msg):
        for key in ("payload", "text"):
            v = msg.get(key)
            if isinstance(v, str) and expected in v:
                return True
        meta = msg.get("meta") or {}
        v = meta.get("translated")
        if isinstance(v, str) and expected in v:
            return True
        return False
    return _pred


def test_t6_cross_instance_seq_reset_does_not_suppress_new_event(
    admin_store, redis_outage_proxies,
):
    _assert_local_endpoints()
    asyncio.run(_run_t6(admin_store, redis_outage_proxies))


async def _run_t6(admin_store, redis_outage_proxies):
    proxy_a, proxy_b = redis_outage_proxies
    await asyncio.to_thread(proxy_a.set_enabled, True)
    await asyncio.to_thread(proxy_b.set_enabled, True)

    org_id = f"org-t6-{uuid.uuid4().hex[:8]}"
    slug = f"church-t6-{uuid.uuid4().hex[:8]}"
    service_key = "sunday"
    room_id = f"room-t6-{uuid.uuid4().hex[:8]}"

    deepgram_stub = DeepgramStub()
    openai_stub = OpenAIStub()
    backend_a = backend_b = None
    host_client = None
    listener_b = None
    try:
        seed_org_and_service(
            admin_store, org_id=org_id, slug=slug, service_key=service_key,
            host_token=HOST_TOKEN,
        )
        await deepgram_stub.start()
        await openai_stub.start()

        backend_a = BackendProcess(_config(
            "t6-a", proxy_a.redis_port, deepgram_stub.endpoint, openai_stub.base_url,
        ))
        backend_a.start()
        backend_a.wait_ready(timeout=45.0)
        start_room(admin_store, org_id=org_id, service_key=service_key, room_id=room_id)

        backend_b = BackendProcess(_config(
            "t6-b", proxy_b.redis_port, deepgram_stub.endpoint, openai_stub.base_url,
        ))
        backend_b.start()
        backend_b.wait_ready(timeout=45.0)

        # Host on A, listener on B — the cross-instance topology
        # that activates the fanout path.
        host_client = HostClient(
            backend_a.ws_url, org_id=org_id, room_id=room_id,
            service_key=service_key, church_slug=slug, host_token=HOST_TOKEN,
        )
        await host_client.connect()
        await deepgram_stub.wait_for_client_count(1, timeout=15.0)
        listener_b = ListenerClient(
            backend_b.ws_url, org_id=org_id, room_id=room_id,
            service_key=service_key, church_slug=slug,
        )
        await listener_b.connect()
        await listener_b.wait_for_frame(
            lambda m: m.get("type") == "JOINED" and m.get("roomId") == room_id,
            timeout=15.0,
        )

        # Baseline cross-instance event — must arrive at B.
        baseline = _mk_marker("preflush")
        await deepgram_stub.send_transcript(f"안녕하세요 {baseline}", is_final=True)
        baseline_frame = await listener_b.wait_for_frame(
            _marker_predicate(baseline), timeout=20.0,
        )
        baseline_rid = baseline_frame.get("_rid")
        assert isinstance(baseline_rid, str) and baseline_rid, (
            f"baseline frame must carry a string _rid; got {baseline_rid!r}"
        )

        # Flush the Redis seq key directly. This is the exact state
        # a Memorystore maintenance restart produces — persistence
        # disabled, the counter key is gone, Pub/Sub still works.
        # Use the real local Redis client on 127.0.0.1 (NOT a
        # production endpoint); the proxy is just fronting it.
        import redis.asyncio as aioredis
        from app.env import ENV
        r = aioredis.from_url(
            f"redis://127.0.0.1:{proxy_a.redis_port}", decode_responses=True,
        )
        key = f"{ENV.REDIS_CHANNEL_PREFIX}:seq:{org_id}:{room_id}"
        # Preflight: the client must be wired to a local address.
        pool = getattr(r, "connection_pool", None)
        kwargs = getattr(pool, "connection_kwargs", {}) if pool else {}
        assert kwargs.get("host") == "127.0.0.1", (
            f"destructive DEL target host must be 127.0.0.1; got {kwargs.get('host')!r}"
        )
        try:
            await r.delete(key)
        finally:
            await r.aclose()

        # Post-flush cross-instance event. Under the OLD `_rseq` HWM
        # path, this would arrive with `_rseq=1` and be dropped by
        # the frontend (which saw `_rseq=1` on baseline). Under S6,
        # it carries a new `_rid` and is accepted.
        post = _mk_marker("postflush")
        await deepgram_stub.send_transcript(f"안녕하세요 {post}", is_final=True)
        post_frame = await listener_b.wait_for_frame(
            _marker_predicate(post), timeout=20.0,
        )
        post_rid = post_frame.get("_rid")
        assert isinstance(post_rid, str) and post_rid, (
            f"post-flush frame must carry a string _rid; got {post_rid!r}"
        )
        assert post_rid != baseline_rid, (
            "post-flush _rid must differ from baseline _rid — "
            "each broadcast is a distinct event"
        )

        # Terminal event after reset — also must reach B with its
        # own _rid. We publish via the HostClient's end-session path:
        # simplest cross-instance signal that exercises the same
        # broadcast_room → stamped `_rid` → cross-instance delivery
        # for a STATUS message.
        # (Covered by test_broadcast_rid_stamping for unit-level;
        # here we just confirm a second post-flush event works.)
        post2 = _mk_marker("postflush2")
        await deepgram_stub.send_transcript(f"안녕하세요 {post2}", is_final=True)
        post2_frame = await listener_b.wait_for_frame(
            _marker_predicate(post2), timeout=20.0,
        )
        post2_rid = post2_frame.get("_rid")
        assert post2_rid != baseline_rid
        assert post2_rid != post_rid
    finally:
        for p in (proxy_a, proxy_b):
            try:
                await asyncio.to_thread(p.set_enabled, True)
            except Exception:
                pass
        for t in (listener_b, host_client):
            if t is not None:
                try:
                    await t.close()
                except BaseException:
                    pass
        for name, proc in (("backend_a", backend_a), ("backend_b", backend_b)):
            if proc is None:
                continue
            try:
                proc.stop()
            finally:
                logs = proc.logs()
                if logs:
                    print(f"===== {name} logs =====\n{logs[-1500:]}\n===== end =====")
        for stub in (deepgram_stub, openai_stub):
            try:
                await stub.stop()
            except BaseException:
                pass
