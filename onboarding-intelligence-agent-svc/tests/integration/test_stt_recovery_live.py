"""A WebM stream Google refuses is not reopened on every chunk (#734).

Real Google STT v2, real gRPC. A freshly generated, unregistered
service-account key makes every stream fail inside its worker — usually
``Unauthenticated: 401``, the same path as expired ADC in the issue, though
Google has also answered with a 500 — with no credentials of ours involved.
The audio is the MediaRecorder fixture, paced the way the browser sends it
(20 s of audio, ~104 bytes per 20 ms).

Before the fix this opened ~383 streams over the 20 s.

Needs HTTPS to Google. Without it these skip, or fail when
``OIA_TEST_GOOGLE_STT`` is set (as for the rollover suite).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import socket as net
import threading
import time
from pathlib import Path
from typing import AsyncIterator

import pytest
import redis as redis_sync
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from structlog.testing import capture_logs

from app.cache.redis_manager import TenantKeys
from app.circuit_breaker.breaker import BreakerRegistry, CircuitBreaker, State
from app.providers.webm import CLUSTER_ID
from app.providers.stt import (
    DEPENDENCY,
    MAX_FAILED_RECOVERIES,
    GoogleSTTAdapter,
    STTUnavailable,
)

from tests.conftest import REDIS_URL, redis_available
from tests.test_ws_handshake import (  # noqa: F401 - fixtures used by name
    client,
    django_stub,
    live_company,
    open_socket,
)

pytestmark = pytest.mark.integration

FIXTURE = Path(__file__).parents[1] / "fixtures" / "mediarecorder_20s.webm"
FIXTURE_S = 20.0
TIMESLICE_S = 0.02
PROJECT = "oia-test-unregistered"
#: The tenant the handshake stub authorises.
TENANT = "t-1"


@pytest.fixture(autouse=True)
def _google_reachable() -> None:
    try:
        net.create_connection(("oauth2.googleapis.com", 443), timeout=3).close()
    except OSError as exc:
        reason = f"Google is unreachable: {exc}"
        if os.environ.get("OIA_TEST_GOOGLE_STT"):
            pytest.fail(f"OIA_TEST_GOOGLE_STT set but {reason}")
        pytest.skip(reason)


@pytest.fixture
def unregistered_key(tmp_path: Path) -> Path:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    path = tmp_path / "unregistered-sa.json"
    path.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": PROJECT,
                "private_key_id": "0" * 40,
                "private_key": pem,
                "client_email": f"nobody@{PROJECT}.iam.gserviceaccount.com",
                "client_id": "1",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        )
    )
    return path


def _trips_on_one_failure() -> CircuitBreaker:
    """The real STT breaker, opening on its first failure, so whether the
    adapter counted one is visible through its public state."""
    config = BreakerRegistry().get(DEPENDENCY).config
    return CircuitBreaker(dataclasses.replace(config, failure_threshold=1))


def _chunks(seconds: float = FIXTURE_S) -> list[bytes]:
    data = FIXTURE.read_bytes()
    per_chunk = max(1, round(len(data) / FIXTURE_S * TIMESLICE_S))
    count = int(seconds / TIMESLICE_S)
    return [data[i : i + per_chunk] for i in range(0, len(data), per_chunk)][:count]


async def _browser_paced(chunks: list[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk
        await asyncio.sleep(TIMESLICE_S)


def _adapter(key: Path, breaker: CircuitBreaker) -> GoogleSTTAdapter:
    return GoogleSTTAdapter(project=PROJECT, credentials_path=str(key), breaker=breaker)


def _described(error: BaseException | None) -> str:
    """How the worker logs an error, so a cause can be matched to its line."""
    return f"{type(error).__name__}: {error}"


def _last_worker_error(logs: list[dict]) -> str:
    """The error the last Google stream died with, as the worker logged it."""
    errors = [e["error"] for e in logs if e["event"] == "stt_worker_error"]
    assert errors, "no stream failed"
    return errors[-1]


async def test_refused_webm_stream_backs_off_and_gives_up(unregistered_key):
    breaker = _trips_on_one_failure()
    adapter = _adapter(unregistered_key, breaker)

    started = time.monotonic()
    with capture_logs() as logs, pytest.raises(STTUnavailable) as raised:
        async for _ in adapter.stream(
            _browser_paced(_chunks()), codec="webm-opus", sample_rate=48000
        ):
            pass
    took = time.monotonic() - started
    events = [entry["event"] for entry in logs]

    # Not a resync: that would have the browser restart its recorder and
    # open a fresh stream, the same loop one level up.
    assert raised.value.resync is False
    assert raised.value.retries_exhausted is True
    assert _last_worker_error(logs) == _described(raised.value.__cause__)
    # The first stream plus one per backoff step, then stop.
    assert events.count("stt_worker_stream_opened") == MAX_FAILED_RECOVERIES + 1
    assert events.count("stt_container_recovery_gave_up") == 1
    # Well before the 20 s of audio ran out.
    assert took < 12, f"gave up after {took:.1f} s"
    assert breaker.state is State.OPEN


async def test_audio_ending_during_a_backoff_is_still_a_failure(unregistered_key):
    """Review of #742: a meeting that stopped while the adapter was waiting to
    retry a refused stream returned cleanly, and the breaker recorded a
    success for it. Short refused sessions then never tripped it."""
    breaker = _trips_on_one_failure()
    adapter = _adapter(unregistered_key, breaker)

    with capture_logs() as logs, pytest.raises(STTUnavailable) as raised:
        async for _ in adapter.stream(
            _browser_paced(_chunks(seconds=1.5)),
            codec="webm-opus",
            sample_rate=48000,
        ):
            pass

    events = [entry["event"] for entry in logs]
    assert "stt_container_recovery_gave_up" not in events  # ended first
    assert raised.value.retries_exhausted is False
    assert _last_worker_error(logs) == _described(raised.value.__cause__)
    assert breaker.state is State.OPEN


# ── Over a real socket ──────────────────────────────────────────────


@pytest.fixture
def redis_client():
    if not redis_available():
        pytest.skip("Redis is not running on localhost:6379")
    conn = redis_sync.from_url(REDIS_URL, decode_responses=True)
    yield conn
    conn.close()


def _webm_start(**extra) -> str:
    return json.dumps(
        {
            "type": "start",
            "recording_id": "rec-738",
            "codec": "audio/webm;codecs=opus",
            "sample_rate": 48000,
            **extra,
        }
    )


def _receive_until(socket, wanted: str, timeout: float) -> list[str]:
    """Frame types the client receives, up to and including `wanted`.

    In a thread, because ``receive_json`` has no timeout: a frame that never
    comes must fail the test, not hang it (#738)."""
    seen: list[str] = []

    def pump() -> None:
        while True:
            kind = socket.receive_json().get("type")
            seen.append(kind)
            if kind == wanted:
                return

    worker = threading.Thread(target=pump, daemon=True)
    worker.start()
    worker.join(timeout)
    return seen


def _wait_for(probe, timeout: float = 30.0):
    """Poll an effect rather than sleep a fixed time (see the markers suite)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        seen = probe()
        if seen:
            return seen
        time.sleep(0.1)
    return probe()


def test_a_session_whose_credentials_are_refused_degrades_visibly(
    client, django_stub, redis_client, unregistered_key  # noqa: F811
):
    """Review of #742: when the adapter gives up on an auth cause, ws.py took
    its silent auth branch — no RECORD_ONLY, no ERR-07, no recovery probe —
    so live transcription stopped for the rest of the meeting, unannounced,
    even after the credentials were renewed."""
    breaker = client.app.state.breakers.get(DEPENDENCY)
    breaker.reset()
    client.app.state.stt = _adapter(unregistered_key, breaker)
    django_stub["body"] = {"approved": True, "questionnaire_status": "APPROVED"}
    sid = f"stt-734-{int(time.time() * 1000) % 100000}"
    keys = TenantKeys(TENANT)

    def err_07():
        frames = redis_client.lrange(keys.live_frames(sid), 0, -1) or []
        return [f for f in map(json.loads, frames) if f.get("code") == "ERR-07"]

    try:
        with open_socket(client, session_id=sid) as socket:
            socket.send_text(
                json.dumps(
                    {
                        "type": "start",
                        "recording_id": "rec-734",
                        "codec": "audio/webm;codecs=opus",
                        "sample_rate": 48000,
                    }
                )
            )
            for chunk in _chunks():
                socket.send_bytes(chunk)
                time.sleep(TIMESLICE_S)
                if err_07():
                    break
            frames = _wait_for(err_07)
            mode = redis_client.hget(keys.session(sid), "mode")
    finally:
        breaker.reset()
        redis_client.delete(keys.live_frames(sid), keys.session(sid))

    assert frames, "no ERR-07: the auth branch swallowed the give-up"
    assert frames[0]["recoverable"] is True
    assert mode == "RECORD_ONLY"


def test_a_reconnected_socket_asks_the_browser_to_restart_its_recorder(
    client, django_stub, redis_client, unregistered_key  # noqa: F811
):
    """#738 review: a reconnected socket receives WebM without its init
    segment, which went to the old socket. The adapter can't join it and
    raises resync; #697 had removed the frame that tells the browser to
    restart its recorder, so live transcription stopped silently for the
    rest of the meeting. The browser must now receive `resync`."""
    breaker = client.app.state.breakers.get(DEPENDENCY)
    breaker.reset()
    client.app.state.stt = _adapter(unregistered_key, breaker)
    django_stub["body"] = {"approved": True, "questionnaire_status": "APPROVED"}
    sid = f"stt-738-{int(time.time() * 1000) % 100000}"
    keys = TenantKeys(TENANT)

    data = FIXTURE.read_bytes()
    mid_recorder = data[data.index(CLUSTER_ID, 1) :]  # no EBML header, no Tracks
    per_chunk = max(1, round(len(data) / FIXTURE_S * TIMESLICE_S))

    seen: list[str] = []
    try:
        with open_socket(client, session_id=sid) as socket:
            socket.send_text(
                json.dumps(
                    {
                        "type": "start",
                        "recording_id": "rec-738",
                        "codec": "audio/webm;codecs=opus",
                        "sample_rate": 48000,
                        "recorder_origin_s": 120.0,
                    }
                )
            )
            for i in range(0, len(mid_recorder), per_chunk):
                socket.send_bytes(mid_recorder[i : i + per_chunk])
                time.sleep(TIMESLICE_S)
                if i // per_chunk == 150:  # ~3 s: past the first backoff
                    break
            seen = _receive_until(socket, "resync", timeout=30.0)
    finally:
        breaker.reset()
        redis_client.delete(
            keys.live_frames(sid), keys.live_markers(sid), keys.session(sid)
        )

    assert seen[-1] == "resync", seen


def test_after_a_resync_the_next_start_is_placed_by_the_recorders_clock(
    client, django_stub, redis_client, unregistered_key  # noqa: F811
):
    """#738, the same-socket case: a stream ends in resync, the browser
    restarts its recorder and sends `start` again. Its finals must sit at the
    new recorder's origin, not at the wall-clock time the dead stream ran,
    which also counts the pause before the browser restarted."""
    from app.providers.stt import FakeSTTAdapter

    breaker = client.app.state.breakers.get(DEPENDENCY)
    breaker.reset()
    client.app.state.stt = _adapter(unregistered_key, breaker)
    django_stub["body"] = {"approved": True, "questionnaire_status": "APPROVED"}
    sid = f"stt-738s-{int(time.time() * 1000) % 100000}"
    keys = TenantKeys(TENANT)
    event = {
        "text": "after the restart",
        "is_final": True,
        "t_start": 0.25,
        "t_end": 0.5,
    }

    data = FIXTURE.read_bytes()
    mid_recorder = data[data.index(CLUSTER_ID, 1) :]
    per_chunk = max(1, round(len(data) / FIXTURE_S * TIMESLICE_S))

    def finals():
        frames = map(
            json.loads, redis_client.lrange(keys.live_frames(sid), 0, -1) or []
        )
        return [f for f in frames if f.get("type") == "transcript.final"]

    try:
        with open_socket(client, session_id=sid) as socket:
            socket.send_text(_webm_start(recorder_origin_s=0.0))
            for i in range(0, per_chunk * 150, per_chunk):
                socket.send_bytes(mid_recorder[i : i + per_chunk])
                time.sleep(TIMESLICE_S)
            assert _receive_until(socket, "resync", timeout=30.0)[-1:] == ["resync"]

            time.sleep(2.0)  # wall-clock that is not audio
            client.app.state.stt = FakeSTTAdapter(events=[event])
            socket.send_text(_webm_start(recorder_origin_s=42.0))
            got = _wait_for(finals, timeout=20.0)
    finally:
        breaker.reset()
        redis_client.delete(
            keys.live_frames(sid),
            keys.live_markers(sid),
            keys.session(sid),
            keys.transcript(sid),
        )

    assert got, "no final after the restart"
    assert got[0]["t_start"] == pytest.approx(event["t_start"] + 42.0)
