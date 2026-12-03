"""T5-host — host registration during a Redis outage + recovery.

T5 covers listener registration during an outage. The user's §5.A
verification adds the host path: new host session rejected while
Redis is dark, then retry after recovery and verify that a
translation actually reaches a listener.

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


async def _wait_for_reconnect(backend: BackendProcess, *, timeout: float = 120.0) -> None:
    marker = "redis pubsub reconnected"
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if marker in backend.logs():
            return
        await asyncio.sleep(0.5)
    raise AssertionError("Backend did not reconnect in time")


def test_t5_host_host_registration_rejected_during_outage(
    admin_store, redis_outage_proxies,
):
    assert REDIS_HOST == "127.0.0.1"
    asyncio.run(_run(admin_store, redis_outage_proxies))


async def _run(admin_store, redis_outage_proxies):
    proxy, _ = redis_outage_proxies
    await asyncio.to_thread(proxy.set_enabled, True)

    org_id = f"org-t5h-{uuid.uuid4().hex[:8]}"
    slug = f"church-t5h-{uuid.uuid4().hex[:8]}"
    service_key = "sunday"
    room_id = f"room-t5h-{uuid.uuid4().hex[:8]}"

    deepgram_stub = DeepgramStub()
    openai_stub = OpenAIStub()
    backend = None
    host_client = None
    listener = None
    try:
        seed_org_and_service(admin_store, org_id=org_id, slug=slug, service_key=service_key, host_token=HOST_TOKEN)
        await deepgram_stub.start()
        await openai_stub.start()
        backend = BackendProcess(BackendConfig(
            instance_id="t5h",
            redis_host="127.0.0.1",
            redis_port=proxy.redis_port,
            firestore_emulator_host=FIRESTORE_EMULATOR_HOST,
            gcp_project=GCP_PROJECT,
            deepgram_endpoint=deepgram_stub.endpoint,
            openai_base_url=openai_stub.base_url,
            host_api_token=HOST_TOKEN,
            extra_env={"ROOM_RECONCILER_ENABLED": "0"},
        ))
        backend.start()
        backend.wait_ready(timeout=45.0)
        start_room(admin_store, org_id=org_id, service_key=service_key, room_id=room_id)

        # Redis dark BEFORE host attempts to join.
        await asyncio.to_thread(proxy.set_enabled, False)
        await asyncio.sleep(2.0)

        # Host attempt during outage — must be rejected.
        host_client = HostClient(
            backend.ws_url, org_id=org_id, room_id=room_id,
            service_key=service_key, church_slug=slug, host_token=HOST_TOKEN,
        )
        host_registered = False
        try:
            await host_client.connect()
            # If connect() returned, give the backend a moment to
            # decide. A rejected host closes the socket immediately
            # (host_subscription_not_ready → RuntimeError → 1011).
            try:
                await host_client.wait_closed(timeout=3.0)
                host_registered = False
            except Exception:
                # Still open? Then it got through — which is a failure
                # under the current design.
                host_registered = True
        except Exception:
            host_registered = False
        assert not host_registered, (
            "Host registration MUST be rejected during a Redis outage; "
            "current design closes with host_subscription_not_ready. "
            "If this policy changes, update this test in the same commit."
        )
        try:
            await host_client.close()
        except Exception:
            pass

        # Restore Redis.
        await asyncio.to_thread(proxy.set_enabled, True)
        await _wait_for_reconnect(backend)

        # Retry — host must succeed now, and a translation must flow
        # end-to-end to a fresh listener.
        host_client = HostClient(
            backend.ws_url, org_id=org_id, room_id=room_id,
            service_key=service_key, church_slug=slug, host_token=HOST_TOKEN,
        )
        await host_client.connect()
        await deepgram_stub.wait_for_client_count(1, timeout=15.0)

        listener = ListenerClient(
            backend.ws_url, org_id=org_id, room_id=room_id,
            service_key=service_key, church_slug=slug,
        )
        await listener.connect()
        await listener.wait_for_frame(
            lambda m: m.get("type") == "JOINED" and m.get("roomId") == room_id,
            timeout=15.0,
        )

        marker = _mk_marker("postrecovery")
        await deepgram_stub.send_transcript(f"안녕하세요 {marker}", is_final=True)
        frame = await listener.wait_for_frame(_marker_predicate(marker), timeout=25.0)
        # S6 end-to-end: the delivered frame must carry a `_rid`.
        assert isinstance(frame.get("_rid"), str) and len(frame["_rid"]) > 0
    finally:
        try:
            await asyncio.to_thread(proxy.set_enabled, True)
        except Exception:
            pass
        for t in (listener, host_client):
            if t is not None:
                try:
                    await t.close()
                except BaseException:
                    pass
        if backend is not None:
            try:
                backend.stop()
            finally:
                pass
        for stub in (deepgram_stub, openai_stub):
            try:
                await stub.stop()
            except BaseException:
                pass
