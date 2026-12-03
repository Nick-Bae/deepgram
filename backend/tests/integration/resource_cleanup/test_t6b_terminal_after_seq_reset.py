"""T6b — targeted terminal-event delivery after a Redis seq reset.

Scope: T6 proves cross-instance TRANSLATION markers are delivered
with distinct _rids after `DEL worshiptranslate:seq:{...}` flushes
the Redis INCR counter. T6b adds the parallel assertion for a
TERMINAL STATUS frame delivered via the shipped End Service
endpoint — the lifecycle broadcast path, which is what listeners
depend on to close down a worship service cleanly.

This test does NOT change production lifecycle code. It reuses the
same httpx + Bearer-token pattern F-26 uses to end a room, paired
with the direct-Redis DEL of the seq key already proven by T6.

Preflight: endpoints are local.
"""
from __future__ import annotations

import asyncio
import json
import uuid

import httpx

from .conftest import FIRESTORE_EMULATOR_HOST, GCP_PROJECT, REDIS_HOST
from .harness.backend_process import BackendConfig, BackendProcess
from .harness.clients import HostClient, ListenerClient
from .harness.deepgram_stub import DeepgramStub
from .harness.firestore_seed import seed_org_and_service, start_room
from .harness.openai_stub import OpenAIStub


HOST_TOKEN = "harness-host-token"
HOST_BEARER = "t6b-host-bearer"
HOST_UID = "t6b-host-uid"
STUB_MAPPING = {HOST_BEARER: HOST_UID}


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


def _terminal_predicate(msg):
    return (
        msg.get("type") == "STATUS"
        and msg.get("roomStatus") == "ended"
    )


def _config(instance_id: str, deepgram_endpoint: str, openai_base_url: str, redis_port: int) -> BackendConfig:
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


def test_t6b_terminal_delivered_after_seq_reset(
    admin_store, redis_outage_proxies, monkeypatch,
):
    assert REDIS_HOST == "127.0.0.1"
    monkeypatch.setenv("E2E_STUB_AUTH_MAPPING", json.dumps(STUB_MAPPING))
    asyncio.run(_run(admin_store, redis_outage_proxies))


async def _run(admin_store, redis_outage_proxies):
    proxy_a, proxy_b = redis_outage_proxies
    await asyncio.to_thread(proxy_a.set_enabled, True)
    await asyncio.to_thread(proxy_b.set_enabled, True)

    org_id = f"org-t6b-{uuid.uuid4().hex[:8]}"
    slug = f"church-t6b-{uuid.uuid4().hex[:8]}"
    service_key = "sunday"
    room_id = f"room-t6b-{uuid.uuid4().hex[:8]}"

    deepgram_stub = DeepgramStub()
    openai_stub = OpenAIStub()
    backend_a = backend_b = None
    host_client = None
    listener_b = None

    try:
        # Seed org + service + members/<HOST_UID> = host, so the
        # authenticated End Service call passes the role guard.
        seed_org_and_service(
            admin_store,
            org_id=org_id,
            slug=slug,
            service_key=service_key,
            host_token=HOST_TOKEN,
            e2e_host_uid=HOST_UID,
        )
        await deepgram_stub.start()
        await openai_stub.start()

        backend_a = BackendProcess(
            _config("t6b-a", deepgram_stub.endpoint, openai_stub.base_url, proxy_a.redis_port)
        )
        backend_a.start()
        backend_a.wait_ready(timeout=45.0)

        backend_b = BackendProcess(
            _config("t6b-b", deepgram_stub.endpoint, openai_stub.base_url, proxy_b.redis_port)
        )
        backend_b.start()
        backend_b.wait_ready(timeout=45.0)

        start_room(admin_store, org_id=org_id, service_key=service_key, room_id=room_id)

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

        # Baseline translation — listener on B receives it (cross-instance).
        baseline = _mk_marker("preflush")
        await deepgram_stub.send_transcript(f"안녕하세요 {baseline}", is_final=True)
        baseline_frame = await listener_b.wait_for_frame(
            _marker_predicate(baseline), timeout=20.0,
        )
        baseline_rid = baseline_frame.get("_rid")
        assert isinstance(baseline_rid, str) and baseline_rid

        # Flush the Redis seq key (simulates maintenance restart).
        import redis.asyncio as aioredis
        from app.env import ENV
        r = aioredis.from_url(
            f"redis://127.0.0.1:{proxy_a.redis_port}", decode_responses=True,
        )
        key = f"{ENV.REDIS_CHANNEL_PREFIX}:seq:{org_id}:{room_id}"
        pool = getattr(r, "connection_pool", None)
        kwargs = getattr(pool, "connection_kwargs", {}) if pool else {}
        assert kwargs.get("host") == "127.0.0.1", (
            f"destructive DEL target host must be 127.0.0.1; got {kwargs.get('host')!r}"
        )
        try:
            await r.delete(key)
        finally:
            await r.aclose()

        # End Service via backend_a's HTTP route. Broadcasts STATUS
        # cross-instance; listener_b (on backend_b) must receive it
        # AND the frame must carry a fresh server-generated _rid
        # (distinct from the baseline marker's _rid).
        end_url = f"{backend_a.base_url}/api/org/{org_id}/room/{room_id}/end"
        async with httpx.AsyncClient(timeout=15.0) as http:
            resp = await http.post(
                end_url,
                headers={"Authorization": f"Bearer {HOST_BEARER}"},
                json={"reason": "host_end"},
            )
        assert resp.status_code == 200, (
            f"End Service returned {resp.status_code}: {resp.text[:200]}"
        )

        terminal_frame = await listener_b.wait_for_frame(
            _terminal_predicate, timeout=20.0,
        )
        terminal_rid = terminal_frame.get("_rid")
        assert isinstance(terminal_rid, str) and terminal_rid, (
            f"terminal STATUS frame must carry a string _rid; "
            f"got {terminal_rid!r}  (frame={terminal_frame!r})"
        )
        assert terminal_rid != baseline_rid, (
            "terminal _rid must differ from baseline _rid — each "
            "broadcast is a distinct event"
        )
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
        for proc in (backend_a, backend_b):
            if proc is not None:
                try:
                    proc.stop()
                except BaseException:
                    pass
        for stub in (deepgram_stub, openai_stub):
            try:
                await stub.stop()
            except BaseException:
                pass
