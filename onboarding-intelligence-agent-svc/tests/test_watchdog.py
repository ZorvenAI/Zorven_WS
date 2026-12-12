"""M-04 — stuck-session watchdog tests.

No mocks (#744). Real Redis; a real ``BackendClient`` posting to a local HTTP
stand-in for Django; a real ``EventEmitter`` on a Kafka-disabled producer, as
``app.main`` builds it in an environment without a broker. Assertions are on
the requests the stand-in actually received.

Each sweep is scoped to the test's own tenant with ``pattern``, so it can't
finalise another tenant's session on a shared Redis, and another test's
stale session can't land in this test's assertions.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from app.cache.redis_manager import TenantKeys
from app.circuit_breaker.breaker import BreakerRegistry
from app.core.config import get_settings
from app.events.emitter import EventEmitter
from app.logic.watchdog import KEY_PREFIX, _scan_and_close
from app.messaging.producer import KafkaProducer
from app.services.backend_client import FINALIZE_STUCK_PATH, BackendClient

pytestmark = [pytest.mark.integration]

TIMEOUT_S = 300
SERVICE_TOKEN = "wd-test-token"


@pytest.fixture
async def redis_client(live_redis):
    """Raw Redis client from the live_redis manager fixture."""
    return live_redis.client


@pytest.fixture
def django_stub():
    """A local stand-in for Django's finalize-stuck endpoint.

    Records every POST it receives; answers ``state["status"]``.
    """
    state: dict[str, Any] = {"status": 200, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            state["requests"].append(
                {
                    "path": self.path,
                    "tenant": self.headers.get("X-Tenant-ID"),
                    "token": self.headers.get("X-Service-Token"),
                    "body": body,
                }
            )
            payload = json.dumps({"status": "GATHERED"}).encode()
            self.send_response(state["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_address[1]}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def backend(django_stub):
    # A breaker of its own: the 5xx test must not open a shared one.
    return BackendClient(
        django_stub["url"],
        SERVICE_TOKEN,
        breaker=BreakerRegistry().get("backend"),
    )


@pytest.fixture
async def events():
    settings = get_settings().model_copy(update={"KAFKA_BOOTSTRAP_SERVERS": ""})
    emitter = EventEmitter(KafkaProducer(settings))
    yield emitter
    await emitter.stop()


def _finalised(stub) -> list[tuple[str, str]]:
    """(tenant, session) for every finalize-stuck request the stub received."""
    prefix, suffix = FINALIZE_STUCK_PATH.split("{session_id}")
    return [
        (r["tenant"], r["path"][len(prefix) : -len(suffix)])
        for r in stub["requests"]
        if r["path"].startswith(prefix) and r["path"].endswith(suffix)
    ]


def _own(tenant_id: str) -> str:
    """This tenant's session keys, built the way the code writes them."""
    return TenantKeys(tenant_id).session("*")


async def _write_session_with_heartbeat(
    redis_client, tenant_id: str, session_id: str, heartbeat: float
):
    key = TenantKeys(tenant_id).session(session_id)
    await redis_client.hset(key, "mode", "LIVE")
    await redis_client.hset(key, "last_heartbeat", str(heartbeat))
    await redis_client.expire(key, 3600)
    return key


async def _write_session_without_heartbeat(
    redis_client, tenant_id: str, session_id: str
):
    key = TenantKeys(tenant_id).session(session_id)
    await redis_client.hset(key, "mode", "PREP")
    await redis_client.expire(key, 3600)
    return key


@pytest.fixture
async def ids(redis_client):
    """Unique tenant/session ids per test, and cleanup that runs even when
    the test fails (#737).

    The ids used to be fixed and the keys were deleted only after every
    assertion passed. A failed or killed run left the watchdog's claim key
    (``SET NX EX 120``) behind, and the next run within two minutes found
    its session already claimed: ``assert 0 == 1`` with nothing wrong.
    """
    made: list[tuple[str, str]] = []

    def new(label: str) -> tuple[str, str]:
        suffix = uuid.uuid4().hex[:8]
        pair = (f"wd-{label}-{suffix}", f"sess-{label}-{suffix}")
        made.append(pair)
        return pair

    yield new
    for tenant_id, session_id in made:
        await redis_client.delete(
            TenantKeys(tenant_id).session(session_id),
            # No TenantKeys builder: the watchdog formats its claim key
            # itself (app/logic/watchdog.py), so this mirrors that.
            f"{KEY_PREFIX}{tenant_id}:watchdog:{session_id}",
        )


async def test_stuck_session_watchdog_finalises(
    redis_client, backend, events, django_stub, ids
):
    """A session with a stale heartbeat is finalized and the heartbeat cleared."""
    tenant_id, session_id = ids("stuck")
    stale_hb = time.time() - TIMEOUT_S - 60
    key = await _write_session_with_heartbeat(
        redis_client, tenant_id, session_id, stale_hb
    )

    closed = await _scan_and_close(
        redis_client, backend, events, TIMEOUT_S, pattern=_own(tenant_id)
    )

    assert closed == 1
    assert _finalised(django_stub) == [(tenant_id, session_id)]
    request = django_stub["requests"][0]
    assert request["token"] == SERVICE_TOKEN
    assert request["body"] == {"reason": "watchdog_stuck_session"}
    assert await redis_client.hget(key, "last_heartbeat") is None


async def test_watchdog_ignores_fresh_sessions(
    redis_client, backend, events, django_stub, ids
):
    """A session with a recent heartbeat is left alone."""
    tenant_id, session_id = ids("fresh")
    fresh_hb = time.time() - 10
    key = await _write_session_with_heartbeat(
        redis_client, tenant_id, session_id, fresh_hb
    )

    closed = await _scan_and_close(
        redis_client, backend, events, TIMEOUT_S, pattern=_own(tenant_id)
    )

    assert closed == 0
    assert django_stub["requests"] == []
    assert await redis_client.hget(key, "last_heartbeat") == str(fresh_hb)


async def test_watchdog_ignores_sessions_without_heartbeat(
    redis_client, backend, events, django_stub, ids
):
    """PREP/PROCESS sessions have no heartbeat and should be skipped."""
    tenant_id, session_id = ids("prep")
    key = await _write_session_without_heartbeat(redis_client, tenant_id, session_id)

    closed = await _scan_and_close(
        redis_client, backend, events, TIMEOUT_S, pattern=_own(tenant_id)
    )

    assert closed == 0
    assert django_stub["requests"] == []
    assert await redis_client.hget(key, "mode") == "PREP"


async def test_watchdog_retains_heartbeat_on_finalize_failure(
    redis_client, backend, events, django_stub, ids
):
    """When Django fails, the heartbeat stays and the claim is released, so
    the next sweep retries."""
    django_stub["status"] = 500
    tenant_id, session_id = ids("fail")
    stale_hb = time.time() - TIMEOUT_S - 60
    key = await _write_session_with_heartbeat(
        redis_client, tenant_id, session_id, stale_hb
    )

    closed = await _scan_and_close(
        redis_client, backend, events, TIMEOUT_S, pattern=_own(tenant_id)
    )

    assert closed == 0
    assert _finalised(django_stub) == [(tenant_id, session_id)]
    assert await redis_client.hget(key, "last_heartbeat") == str(stale_hb)
    claim = f"{KEY_PREFIX}{tenant_id}:watchdog:{session_id}"
    assert await redis_client.exists(claim) == 0


async def test_watchdog_skips_summary_keys(
    redis_client, backend, events, django_stub, ids
):
    """Summary keys should not be treated as sessions."""
    tenant_id, session_id = ids("summary")
    key = TenantKeys(tenant_id).session(session_id) + ":summary"
    await redis_client.set(key, "some-summary", ex=3600)

    try:
        closed = await _scan_and_close(
            redis_client, backend, events, TIMEOUT_S, pattern=_own(tenant_id)
        )

        assert closed == 0
        assert django_stub["requests"] == []
        assert await redis_client.get(key) == "some-summary"
    finally:
        await redis_client.delete(key)


async def test_a_scoped_sweep_leaves_other_tenants_alone(
    redis_client, backend, events, django_stub, ids
):
    """#744: a test's sweep used to cover all of DB 2, finalising any other
    tenant's stale session it found on the shared Redis."""
    mine, my_session = ids("mine")
    other, other_session = ids("other")
    stale = time.time() - TIMEOUT_S - 60
    await _write_session_with_heartbeat(redis_client, mine, my_session, stale)
    other_key = await _write_session_with_heartbeat(
        redis_client, other, other_session, stale
    )

    await _scan_and_close(redis_client, backend, events, TIMEOUT_S, pattern=_own(mine))

    assert _finalised(django_stub) == [(mine, my_session)]
    assert await redis_client.hget(other_key, "last_heartbeat") == str(stale)


async def test_a_wrong_type_key_does_not_end_the_sweep(
    redis_client, backend, events, django_stub, ids
):
    """§3.3: one key of the wrong type used to abort the whole pass.

    The assertion that matters is not "no exception" but that the stuck
    session **after** the bad key is still finalised. A guard that swallowed
    the error and stopped scanning would pass an exception-only test while
    leaving the defect exactly as it was: sessions later in scan order never
    examined, silently, on every sweep.

    `tests/e2e/test_gdpr_erasure.py` is how this arises in practice -- it
    seeds every key with `set(k, "test-data")`, including the session path
    where production writes a hash. DB 2 is shared with ten other services,
    so a foreign key at this path is not something this service controls.
    """
    tenant, _ = ids("wrongtype")
    bad_key = TenantKeys(tenant).session("aaa-not-a-hash")
    await redis_client.set(bad_key, "test-data", ex=3600)

    stale = time.time() - (TIMEOUT_S + 60)
    good_key = await _write_session_with_heartbeat(
        redis_client, tenant, "zzz-stuck-after-the-bad-key", stale
    )
    claim = f"{KEY_PREFIX}{tenant}:watchdog:zzz-stuck-after-the-bad-key"

    try:
        closed = await _scan_and_close(
            redis_client, backend, events, TIMEOUT_S, pattern=_own(tenant)
        )

        assert closed == 1, (
            "the stuck session was not finalised, so the wrong-type key is "
            "still cutting the sweep short"
        )
        assert _finalised(django_stub) == [(tenant, "zzz-stuck-after-the-bad-key")]
    finally:
        await redis_client.delete(bad_key, good_key, claim)
