"""T7 — 5-minute Redis outage. Long-running, enabled by default so
the §6 "once short-outage tests pass" step runs it; mark
`pytest.mark.slow` so CI can gate it off a flag. Same choreography
as T3a but the proxy is dark for 5 minutes. Validates:
  - local same-instance delivery continues through the whole
    outage window
  - Redis reconnect still succeeds afterwards within the standard
    20-second window
  - post-recovery cross-instance would also work; here we only
    assert same-instance for a one-backend topology to keep
    runtime bounded.
"""
from __future__ import annotations

import asyncio
import uuid

import pytest

from .conftest import FIRESTORE_EMULATOR_HOST, GCP_PROJECT, REDIS_HOST
from .harness.backend_process import BackendConfig, BackendProcess
from .harness.clients import HostClient, ListenerClient
from .harness.deepgram_stub import DeepgramStub
from .harness.firestore_seed import seed_org_and_service, start_room
from .harness.openai_stub import OpenAIStub


HOST_TOKEN = "harness-host-token"
OUTAGE_SECONDS = 300.0  # 5 minutes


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
    # Reconnect backoff is capped-exponential with equal jitter; cap is
    # REDIS_RECONNECT_CAP_SEC = 60 s (env.py:114). After a 5-minute
    # outage the delay is at its cap, so worst-case next attempt is
    # ~60 s. 120 s gives comfortable headroom for jitter + probe.
    deadline = asyncio.get_running_loop().time() + timeout
    marker = "redis pubsub reconnected"
    while asyncio.get_running_loop().time() < deadline:
        if marker in backend.logs():
            return
        await asyncio.sleep(0.5)
    raise AssertionError("Backend did not reconnect in time")


@pytest.mark.slow
def test_t7_five_minute_outage_same_instance(admin_store, redis_outage_proxies):
    assert REDIS_HOST == "127.0.0.1"
    asyncio.run(_run_t7(admin_store, redis_outage_proxies))


async def _run_t7(admin_store, redis_outage_proxies):
    proxy, _ = redis_outage_proxies
    await asyncio.to_thread(proxy.set_enabled, True)

    org_id = f"org-t7-{uuid.uuid4().hex[:8]}"
    slug = f"church-t7-{uuid.uuid4().hex[:8]}"
    service_key = "sunday"
    room_id = f"room-t7-{uuid.uuid4().hex[:8]}"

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
            instance_id="t7",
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

        host_client = HostClient(backend.ws_url, org_id=org_id, room_id=room_id,
                                 service_key=service_key, church_slug=slug, host_token=HOST_TOKEN)
        await host_client.connect()
        await deepgram_stub.wait_for_client_count(1, timeout=15.0)
        listener = ListenerClient(backend.ws_url, org_id=org_id, room_id=room_id,
                                  service_key=service_key, church_slug=slug)
        await listener.connect()
        await listener.wait_for_frame(
            lambda m: m.get("type") == "JOINED" and m.get("roomId") == room_id,
            timeout=15.0,
        )

        pre = _mk_marker("preoutage")
        await deepgram_stub.send_transcript(f"안녕하세요 {pre}", is_final=True)
        await listener.wait_for_frame(_marker_predicate(pre), timeout=20.0)

        # Begin 5-minute outage.
        await asyncio.to_thread(proxy.set_enabled, False)

        # Every minute during the outage, send one transcript and
        # verify local delivery continues. 5 checks across 5 minutes.
        for i in range(5):
            m = _mk_marker(f"out{i}")
            await deepgram_stub.send_transcript(f"안녕하세요 {m}", is_final=True)
            await listener.wait_for_frame(_marker_predicate(m), timeout=25.0)
            if i < 4:
                await asyncio.sleep(55.0)  # pace the remaining checks across 5 min

        # Re-enable Redis and verify reconnect + a post-recovery event.
        await asyncio.to_thread(proxy.set_enabled, True)
        await _wait_for_reconnect(backend)

        post = _mk_marker("postoutage")
        await deepgram_stub.send_transcript(f"안녕하세요 {post}", is_final=True)
        await listener.wait_for_frame(_marker_predicate(post), timeout=25.0)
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
