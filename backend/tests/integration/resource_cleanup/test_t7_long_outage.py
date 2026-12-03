"""T7 — 5-minute Redis outage. Same-instance topology. Validates:
  - local delivery continues through the WHOLE 300-second outage
    window (asserted via monotonic time)
  - the actual outage duration is >= OUTAGE_SECONDS (300 s); this
    guards against drift between the intended outage length and
    checkpoint pacing
  - Redis reconnect succeeds after the outage within the
    capped-backoff window (observed, not merely polled)
  - post-recovery delivery works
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

        loop = asyncio.get_running_loop()
        # Begin OUTAGE_SECONDS-long outage.
        await asyncio.to_thread(proxy.set_enabled, False)
        outage_start = loop.time()

        # Six checkpoints, one every 60 s, aligned to the outage
        # start so send-and-wait latency does NOT shorten the outage.
        # Six checkpoints at T = 60, 120, 180, 240, 300 s (final sits
        # AT the 300 s boundary so we only re-enable the proxy AFTER
        # the full 300 s have elapsed).
        for i in range(5):
            target_t = outage_start + (i + 1) * 60.0
            now = loop.time()
            if now < target_t:
                await asyncio.sleep(target_t - now)
            m = _mk_marker(f"out{i}")
            await deepgram_stub.send_transcript(f"안녕하세요 {m}", is_final=True)
            await listener.wait_for_frame(_marker_predicate(m), timeout=25.0)

        # Hard duration assertion before ending the outage.
        outage_elapsed = loop.time() - outage_start
        assert outage_elapsed >= OUTAGE_SECONDS, (
            f"intended outage was {OUTAGE_SECONDS} s; actually only "
            f"{outage_elapsed:.1f} s elapsed before proxy re-enable — "
            "test does not demonstrate a 5-minute outage"
        )

        # Re-enable Redis and verify reconnect + a post-recovery event.
        reconnect_requested_at = loop.time()
        await asyncio.to_thread(proxy.set_enabled, True)
        await _wait_for_reconnect(backend)
        reconnect_observed_at = loop.time()
        print(
            f"\n[T7] outage_duration_s={outage_elapsed:.1f} "
            f"reconnect_latency_s={reconnect_observed_at - reconnect_requested_at:.1f}",
            flush=True,
        )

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
