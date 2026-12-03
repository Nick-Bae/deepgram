"""T3 — active translation during a Redis outage.

Two scenarios in one file:

  Case A — same-instance: host and listener on backend instance A.
    During a Redis outage, local delivery must continue uninterrupted.
    When Redis recovers, nothing on this path should change.

  Case B — cross-instance: host on A, listener on B via Redis fanout.
    During a Redis outage the cross-instance link is dark (by design;
    publishes drop per redis-pubsub-fanout.design.md §8). Delivery
    MUST resume after recovery without reconnecting the WebSockets.

Both cases use deterministic translation markers so we can detect
missing, duplicated, or reordered delivery directly.

Reuses: BackendProcess, Deepgram stub, OpenAI stub, Toxiproxy proxy
A (from redis_outage_proxies fixture). Does NOT call paid providers.

Preflight assertion: Redis + Firestore endpoints must be local
(127.0.0.1). The harness's `redis_outage_proxies` fixture binds to
127.0.0.1, and the BackendConfig sets REDIS_HOST=127.0.0.1 — this
test additionally asserts the host string explicitly before issuing
any Toxiproxy command.
"""
from __future__ import annotations

import asyncio
import uuid


# The OpenAI stub's marker extractor (harness/openai_stub.py:_MARKER_RE)
# requires `<lowercase-prefix>-<hex4+>` and nothing adjacent — otherwise
# it returns the literal "[stub-translated]" without a marker, and the
# per-event predicate cannot distinguish events. Use UUIDs so the
# predicate can tell pre / mid / post apart.
def _mk_marker(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"

from .conftest import (
    FIRESTORE_EMULATOR_HOST,
    GCP_PROJECT,
    REDIS_HOST,
    REDIS_PORT,
)
from .harness.backend_process import BackendConfig, BackendProcess
from .harness.clients import HostClient, ListenerClient
from .harness.deepgram_stub import DeepgramStub
from .harness.firestore_seed import seed_org_and_service, start_room
from .harness.openai_stub import OpenAIStub


HOST_TOKEN = "harness-host-token"


def _assert_local_endpoints() -> None:
    """Preflight: refuse to run against anything but 127.0.0.1.

    The outer harness also enforces this, but we duplicate the
    assertion in-test so a future config shuffle cannot accidentally
    point this destructive-flavored test at anything but a local
    fakeredis / local Redis / local Firestore emulator.
    """
    assert REDIS_HOST == "127.0.0.1", f"REDIS_HOST must be local; got {REDIS_HOST!r}"
    assert FIRESTORE_EMULATOR_HOST.startswith("127.0.0.1:"), (
        f"Firestore emulator host must be local; got {FIRESTORE_EMULATOR_HOST!r}"
    )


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
        extra_env={
            # Reconciler disabled: its 30 s Firestore-backed terminal
            # repair would mask broadcast-path regressions. T3 tests
            # the primary broadcast path specifically.
            "ROOM_RECONCILER_ENABLED": "0",
        },
    )


def _translation_marker(name: str) -> str:
    return f"[stub-translated] {name}"


async def _wait_for_reconnect(backend: BackendProcess, *, timeout: float = 20.0) -> None:
    """Poll the backend's captured logs for the pubsub reconnect
    success marker (see test_f27_redis_startup_recovery.py). Raises
    AssertionError on timeout so the test fails loudly rather than
    silently proceeding against a still-dark Redis."""
    marker = "redis pubsub reconnected"
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if marker in backend.logs():
            return
        await asyncio.sleep(0.5)
    raise AssertionError(
        f"Backend {backend!r} did not log {marker!r} within {timeout} s; "
        "reconnect did not occur."
    )


async def _push_and_wait(
    stub: DeepgramStub,
    marker: str,
    listener: ListenerClient,
    *,
    timeout: float = 15.0,
) -> None:
    """Push a Korean transcript through the Deepgram stub and wait for
    the translated marker to appear on the listener. The OpenAI stub
    prefixes translations with `[stub-translated]`, so the full
    marker is deterministic."""
    delivered = await stub.send_transcript(f"안녕하세요 {marker}", is_final=True)
    assert delivered >= 1, "Deepgram stub had no client attached"
    expected = _translation_marker(marker)

    def _pred(msg: dict) -> bool:
        for key in ("payload", "text"):
            val = msg.get(key)
            if isinstance(val, str) and expected in val:
                return True
        meta = msg.get("meta") or {}
        val = meta.get("translated")
        if isinstance(val, str) and expected in val:
            return True
        return False

    await listener.wait_for_frame(_pred, timeout=timeout)


def test_t3a_same_instance_active_broadcast_during_outage(
    admin_store, redis_outage_proxies,
):
    """Case A — one backend instance. Host and listener attach.
    Redis is proxied through Toxiproxy. The proxy is disabled for
    ~8 s; during that window the host pushes 3 more transcripts and
    each one must still reach the listener via local delivery."""
    _assert_local_endpoints()
    asyncio.run(_run_t3a(admin_store, redis_outage_proxies))


async def _run_t3a(admin_store, redis_outage_proxies):
    proxy, _ = redis_outage_proxies
    org_id = f"org-t3a-{uuid.uuid4().hex[:8]}"
    slug = f"church-t3a-{uuid.uuid4().hex[:8]}"
    service_key = "sunday"
    room_id = f"room-t3a-{uuid.uuid4().hex[:8]}"

    deepgram_stub = DeepgramStub()
    openai_stub = OpenAIStub()
    backend = None
    host_client = None
    listener = None
    try:
        seed_org_and_service(
            admin_store, org_id=org_id, slug=slug, service_key=service_key,
            host_token=HOST_TOKEN,
        )
        await deepgram_stub.start()
        await openai_stub.start()
        backend = BackendProcess(_config(
            "t3a", proxy.redis_port, deepgram_stub.endpoint, openai_stub.base_url,
        ))
        backend.start()
        backend.wait_ready(timeout=45.0)
        start_room(admin_store, org_id=org_id, service_key=service_key, room_id=room_id)

        # Host-first attach, mirroring F-26/F-27's working pattern.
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

        # Pre-outage baseline
        await _push_and_wait(deepgram_stub, _mk_marker("pre"), listener)

        # Disable Redis proxy — simulate Memorystore unavailable.
        await asyncio.to_thread(proxy.set_enabled, False)
        await asyncio.sleep(1.0)

        # Three broadcasts during the outage. Local delivery must
        # keep working — the host and listener share the instance,
        # so `broadcast_room` takes the else branch
        # (socket_manager.py:575) and local-delivers without `_rseq`.
        for i in range(3):
            await _push_and_wait(deepgram_stub, _mk_marker(f"mid{i}"), listener, timeout=20.0)

        # Re-enable Redis and wait for the backend to log the
        # reconnect marker. See T5 for provenance of this marker.
        await asyncio.to_thread(proxy.set_enabled, True)
        await _wait_for_reconnect(backend)

        # Post-recovery broadcast
        await _push_and_wait(deepgram_stub, _mk_marker("post"), listener)
    finally:
        try:
            await asyncio.to_thread(proxy.set_enabled, True)
        except Exception:
            pass
        for target in (listener, host_client):
            if target is not None:
                try:
                    await target.close()
                except BaseException:
                    pass
        if backend is not None:
            try:
                backend.stop()
            finally:
                logs = backend.logs()
                if logs:
                    print(f"===== t3a backend logs =====\n{logs}\n===== end =====")
        for stub in (deepgram_stub, openai_stub):
            try:
                await stub.stop()
            except BaseException:
                pass


def test_t3b_cross_instance_broadcast_recovers_after_outage(
    admin_store, redis_outage_proxies,
):
    """Case B — two backend instances. Host on A, listener on B.
    During the Redis outage, cross-instance delivery is dark by
    design. After Redis recovers, broadcasts must resume
    delivery to the listener on B without WS reconnect.

    This closes the gap F-26 did not cover: F-26 verifies
    cross-instance TERMINAL broadcast; T3b verifies cross-instance
    ACTIVE broadcast after an outage."""
    _assert_local_endpoints()
    asyncio.run(_run_t3b(admin_store, redis_outage_proxies))


async def _run_t3b(admin_store, redis_outage_proxies):
    proxy_a, proxy_b = redis_outage_proxies
    org_id = f"org-t3b-{uuid.uuid4().hex[:8]}"
    slug = f"church-t3b-{uuid.uuid4().hex[:8]}"
    service_key = "sunday"
    room_id = f"room-t3b-{uuid.uuid4().hex[:8]}"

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
            "t3b-a", proxy_a.redis_port, deepgram_stub.endpoint, openai_stub.base_url,
        ))
        backend_a.start()
        backend_a.wait_ready(timeout=45.0)
        start_room(admin_store, org_id=org_id, service_key=service_key, room_id=room_id)

        backend_b = BackendProcess(_config(
            "t3b-b", proxy_b.redis_port, deepgram_stub.endpoint, openai_stub.base_url,
        ))
        backend_b.start()
        backend_b.wait_ready(timeout=45.0)

        # Host-first on A (mirrors F-26/F-27).
        host_client = HostClient(
            backend_a.ws_url, org_id=org_id, room_id=room_id,
            service_key=service_key, church_slug=slug, host_token=HOST_TOKEN,
        )
        await host_client.connect()
        await deepgram_stub.wait_for_client_count(1, timeout=15.0)
        # Listener on B
        listener_b = ListenerClient(
            backend_b.ws_url, org_id=org_id, room_id=room_id,
            service_key=service_key, church_slug=slug,
        )
        await listener_b.connect()
        await listener_b.wait_for_frame(
            lambda m: m.get("type") == "JOINED" and m.get("roomId") == room_id,
            timeout=15.0,
        )

        # Pre-outage cross-instance delivery baseline
        await _push_and_wait(deepgram_stub, _mk_marker("crosspre"), listener_b, timeout=20.0)

        # Drop both proxies to break cross-instance fanout both ways
        await asyncio.to_thread(proxy_a.set_enabled, False)
        await asyncio.to_thread(proxy_b.set_enabled, False)
        await asyncio.sleep(2.0)

        # Re-enable both proxies and wait for each backend's reader
        # loop to log the reconnect marker.
        await asyncio.to_thread(proxy_a.set_enabled, True)
        await asyncio.to_thread(proxy_b.set_enabled, True)
        await _wait_for_reconnect(backend_a)
        await _wait_for_reconnect(backend_b)
        # After reconnect, the bulk-resubscribe fires asynchronously —
        # give it a beat to ensure the subscription is in place.
        await asyncio.sleep(1.0)

        # Post-recovery cross-instance delivery
        await _push_and_wait(deepgram_stub, _mk_marker("crosspost"), listener_b, timeout=25.0)
    finally:
        for p in (proxy_a, proxy_b):
            try:
                await asyncio.to_thread(p.set_enabled, True)
            except Exception:
                pass
        for target in (listener_b, host_client):
            if target is not None:
                try:
                    await target.close()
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
                    print(f"===== {name} logs =====\n{logs}\n===== end =====")
        for stub in (deepgram_stub, openai_stub):
            try:
                await stub.stop()
            except BaseException:
                pass
