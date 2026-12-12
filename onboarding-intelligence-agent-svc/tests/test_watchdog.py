"""M-04 — stuck-session watchdog tests.

Tests run against real Redis. The watchdog scans for session keys with stale
heartbeats and calls the backend to finalize them.
"""

from __future__ import annotations

import time
import uuid
from unittest.mock import AsyncMock

import pytest

from app.cache.redis_manager import TenantKeys
from app.logic.watchdog import KEY_PREFIX, _scan_and_close

pytestmark = [pytest.mark.integration]

TIMEOUT_S = 300


@pytest.fixture
async def redis_client(live_redis):
    """Raw Redis client from the live_redis manager fixture."""
    return live_redis.client


@pytest.fixture
def mock_backend():
    backend = AsyncMock()
    backend.finalize_stuck_session = AsyncMock(return_value={"status": "GATHERED"})
    return backend


@pytest.fixture
def mock_events():
    events = AsyncMock()
    events.emit = AsyncMock()
    return events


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


def _finalised(backend) -> list[tuple[str, str]]:
    """Sessions the sweep finalised. The sweep covers all of DB 2, so other
    tests' stale sessions may be among them; assert on your own."""
    return [
        (c.kwargs["tenant_id"], c.kwargs["session_id"])
        for c in backend.finalize_stuck_session.await_args_list
    ]


async def test_stuck_session_watchdog_finalises(
    redis_client, mock_backend, mock_events, ids
):
    """A session with a stale heartbeat is finalized and the heartbeat cleared."""
    tenant_id, session_id = ids("stuck")
    stale_hb = time.time() - TIMEOUT_S - 60
    key = await _write_session_with_heartbeat(
        redis_client, tenant_id, session_id, stale_hb
    )

    closed = await _scan_and_close(redis_client, mock_backend, mock_events, TIMEOUT_S)

    assert closed == len(_finalised(mock_backend))
    assert _finalised(mock_backend).count((tenant_id, session_id)) == 1
    hb = await redis_client.hget(key, "last_heartbeat")
    assert hb is None


async def test_watchdog_ignores_fresh_sessions(
    redis_client, mock_backend, mock_events, ids
):
    """A session with a recent heartbeat is left alone."""
    tenant_id, session_id = ids("fresh")
    fresh_hb = time.time() - 10
    key = await _write_session_with_heartbeat(
        redis_client, tenant_id, session_id, fresh_hb
    )

    await _scan_and_close(redis_client, mock_backend, mock_events, TIMEOUT_S)

    assert (tenant_id, session_id) not in _finalised(mock_backend)
    assert await redis_client.hget(key, "last_heartbeat") == str(fresh_hb)


async def test_watchdog_ignores_sessions_without_heartbeat(
    redis_client, mock_backend, mock_events, ids
):
    """PREP/PROCESS sessions have no heartbeat and should be skipped."""
    tenant_id, session_id = ids("prep")
    key = await _write_session_without_heartbeat(redis_client, tenant_id, session_id)

    await _scan_and_close(redis_client, mock_backend, mock_events, TIMEOUT_S)

    assert (tenant_id, session_id) not in _finalised(mock_backend)
    assert await redis_client.hget(key, "mode") == "PREP"


async def test_watchdog_retains_heartbeat_on_finalize_failure(
    redis_client, mock_backend, mock_events, ids
):
    """When Django returns None (failure), the heartbeat stays so next sweep retries."""
    mock_backend.finalize_stuck_session = AsyncMock(return_value=None)
    tenant_id, session_id = ids("fail")
    stale_hb = time.time() - TIMEOUT_S - 60
    key = await _write_session_with_heartbeat(
        redis_client, tenant_id, session_id, stale_hb
    )

    closed = await _scan_and_close(redis_client, mock_backend, mock_events, TIMEOUT_S)

    assert closed == 0
    assert (tenant_id, session_id) in _finalised(mock_backend)
    assert await redis_client.hget(key, "last_heartbeat") == str(stale_hb)


async def test_watchdog_skips_summary_keys(
    redis_client, mock_backend, mock_events, ids
):
    """Summary keys should not be treated as sessions."""
    tenant_id, session_id = ids("summary")
    key = TenantKeys(tenant_id).session(session_id) + ":summary"
    await redis_client.set(key, "some-summary", ex=3600)

    try:
        await _scan_and_close(redis_client, mock_backend, mock_events, TIMEOUT_S)

        # Not `closed == 0`: the sweep covers all of DB 2 (#737).
        finalised = _finalised(mock_backend)
        assert all(t != tenant_id for t, _ in finalised), finalised
        assert await redis_client.get(key) == "some-summary"
    finally:
        await redis_client.delete(key)


async def test_a_wrong_type_key_does_not_end_the_sweep(
    redis_client, mock_backend, mock_events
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
    tenant = "wrongtype-t1"
    bad_key = TenantKeys(tenant).session("aaa-not-a-hash")
    await redis_client.set(bad_key, "test-data", ex=3600)

    stale = time.time() - (TIMEOUT_S + 60)
    good_key = await _write_session_with_heartbeat(
        redis_client, tenant, "zzz-stuck-after-the-bad-key", stale
    )
    claim = f"{KEY_PREFIX}{tenant}:watchdog:zzz-stuck-after-the-bad-key"
    await redis_client.delete(claim)

    try:
        closed = await _scan_and_close(
            redis_client, mock_backend, mock_events, TIMEOUT_S
        )

        assert closed >= 1, (
            "the stuck session was not finalised, so the wrong-type key is "
            "still cutting the sweep short"
        )
        finalised = [
            c.kwargs.get("session_id")
            for c in mock_backend.finalize_stuck_session.await_args_list
        ]
        assert "zzz-stuck-after-the-bad-key" in finalised, finalised
    finally:
        await redis_client.delete(bad_key, good_key, claim)
