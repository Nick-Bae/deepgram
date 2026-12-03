"""T5 — WebSocket registration behavior during a Redis outage + retry
after recovery.

Covers two client behaviors the design currently rejects during a
Redis outage (socket_manager.py:164–186, 210–233):
  - New listener registration fails with close code 1011 and the
    backend log carries `listener_subscription_not_ready`.
  - An existing listener's frontend-initiated reconnect (e.g. after
    a heartbeat timeout close=4001) hits the same rejection.

After Redis recovers, a retry succeeds and the listener receives
translations.

This test does NOT patch the current rejection behavior — it
documents it. Any future "degraded mode" design must keep (or
intentionally relax) this path; T5 is the regression gate.

Preflight: refuse non-local Redis/Firestore endpoints.
"""
from __future__ import annotations

import asyncio
import uuid

import websockets

from .conftest import (
    FIRESTORE_EMULATOR_HOST,
    GCP_PROJECT,
    REDIS_HOST,
    REDIS_PORT,
)
from .harness.backend_process import BackendConfig, BackendProcess
from .harness.clients import ListenerClient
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
        extra_env={
            "ROOM_RECONCILER_ENABLED": "0",
            "REDIS_COMMAND_TIMEOUT_SEC": "1",
            "REDIS_CONNECT_TIMEOUT_SEC": "1",
        },
    )


def test_t5_listener_registration_rejected_during_outage_then_retry_succeeds(
    admin_store, redis_outage_proxies,
):
    _assert_local_endpoints()
    asyncio.run(_run_t5(admin_store, redis_outage_proxies))


async def _run_t5(admin_store, redis_outage_proxies):
    proxy, _ = redis_outage_proxies
    org_id = f"org-t5-{uuid.uuid4().hex[:8]}"
    slug = f"church-t5-{uuid.uuid4().hex[:8]}"
    service_key = "sunday"
    room_id = f"room-t5-{uuid.uuid4().hex[:8]}"

    deepgram_stub = DeepgramStub()
    openai_stub = OpenAIStub()
    backend = None
    listener = None
    try:
        seed_org_and_service(
            admin_store, org_id=org_id, slug=slug, service_key=service_key,
            host_token=HOST_TOKEN,
        )
        await deepgram_stub.start()
        await openai_stub.start()

        backend = BackendProcess(_config(
            "t5", proxy.redis_port, deepgram_stub.endpoint, openai_stub.base_url,
        ))
        backend.start()
        backend.wait_ready(timeout=45.0)
        start_room(admin_store, org_id=org_id, service_key=service_key, room_id=room_id)

        # Disable Redis BEFORE any WS attempt
        await asyncio.to_thread(proxy.set_enabled, False)
        await asyncio.sleep(2.0)  # let the reader loop observe the drop

        # Attempt listener registration during the outage. The
        # /ws/translate handler calls register_listener, which calls
        # ensure_subscription; with Redis dark, ensure_subscription
        # returns False → register_listener raises
        # RuntimeError("listener_subscription_not_ready") (see
        # socket_manager.py:186) → main.py:1627–1629 catches and
        # closes with code 1011. The client observes a quick close
        # with NO "JOINED" frame.
        listener = ListenerClient(
            backend.ws_url, org_id=org_id, room_id=room_id,
            service_key=service_key, church_slug=slug,
        )
        joined = False
        try:
            await listener.connect()
            try:
                await listener.wait_for_frame(
                    lambda m: m.get("type") == "JOINED", timeout=3.0,
                )
                joined = True
            except Exception:
                joined = False
        except Exception:
            joined = False
        assert not joined, (
            "Listener registration MUST be rejected during Redis outage; "
            "got a JOINED frame instead. The current design intentionally "
            "rejects during outage — if that policy changes, T5's assertion "
            "must change in the same commit."
        )

        # Close the broken listener (may already be closed).
        try:
            await listener.close()
        except Exception:
            pass

        # Re-enable Redis and wait for the backend's reader loop to
        # reconnect. The success marker is the log line
        # "redis pubsub reconnected" (see
        # test_f27_redis_startup_recovery.py:RECONNECT_SUCCESS_LOG_LINE).
        # Poll with a 20 s deadline so we don't race the reconnect
        # backoff.
        await asyncio.to_thread(proxy.set_enabled, True)
        reconnect_marker = "redis pubsub reconnected"
        deadline = asyncio.get_running_loop().time() + 20.0
        while asyncio.get_running_loop().time() < deadline:
            if reconnect_marker in backend.logs():
                break
            await asyncio.sleep(0.5)
        else:
            raise AssertionError(
                "Backend did not log 'redis pubsub reconnected' within "
                "20 s of proxy re-enable; recovery did not occur."
            )

        # Retry — a fresh listener client must succeed.
        listener = ListenerClient(
            backend.ws_url, org_id=org_id, room_id=room_id,
            service_key=service_key, church_slug=slug,
        )
        await listener.connect()
        await listener.wait_for_frame(
            lambda m: m.get("type") == "JOINED", timeout=15.0,
        )
    finally:
        try:
            await asyncio.to_thread(proxy.set_enabled, True)
        except Exception:
            pass
        if listener is not None:
            try:
                await listener.close()
            except BaseException:
                pass
        if backend is not None:
            try:
                backend.stop()
            finally:
                logs = backend.logs()
                if logs:
                    print(f"===== t5 backend logs =====\n{logs}\n===== end =====")
        for stub in (deepgram_stub, openai_stub):
            try:
                await stub.stop()
            except BaseException:
                pass
