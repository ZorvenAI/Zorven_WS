"""#738: STT times follow the browser's audio clock, over a real socket.

A `start` frame may carry ``recorder_origin_s``: the recording time at which
the MediaRecorder now sending audio began. STT times are relative to that
recorder, so the server adds it. Before this, the server added the wall-clock
time the previous STT stream ran, kept in per-socket state. After a reconnect
(a new socket, where ``useLiveSocket`` replays the cached `start`) that sum
was 0, and the transcript restarted at the recording's beginning.

`FakeSTTAdapter` stamps the fixture's own times, so any shift seen in Redis is
the offset the handler applied.
"""

from __future__ import annotations

import json
import math
import time

import pytest
import redis as redis_sync
from pydantic import ValidationError

from app.api.schemas import StartFrame
from app.cache.redis_manager import TenantKeys

from tests.conftest import REDIS_URL, redis_available
from tests.test_ws_handshake import (  # noqa: F401 - fixtures used by name
    client,
    django_stub,
    live_company,
    open_socket,
)

TENANT = "t-1"  # the tenant the handshake stub authorises
EVENT = {"text": "hello there", "is_final": True, "t_start": 0.25, "t_end": 0.5}


def _start(**extra) -> str:
    return json.dumps(
        {
            "type": "start",
            "recording_id": "rec-738",
            "codec": "audio/webm;codecs=opus",
            "sample_rate": 48000,
            **extra,
        }
    )


# ── Schema ───────────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize("value", [0.0, 42.5, 86_400.0])
def test_a_valid_origin_is_kept_exactly(value):
    frame = StartFrame.model_validate_json(_start(recorder_origin_s=value))
    assert frame.recorder_origin_s == value


@pytest.mark.unit
def test_an_absent_origin_is_none():
    assert StartFrame.model_validate_json(_start()).recorder_origin_s is None


@pytest.mark.unit
@pytest.mark.parametrize("value", [-0.001, 86_400.5, math.inf, math.nan])
def test_an_impossible_origin_is_rejected(value):
    """A garbage clock must refuse the frame, not shift a transcript."""
    frame = json.loads(_start())
    frame["recorder_origin_s"] = value
    with pytest.raises(ValidationError):
        StartFrame.model_validate(frame)


# ── Over a real socket ───────────────────────────────────────────────


@pytest.fixture
def redis_client():
    if not redis_available():
        pytest.skip("Redis is not running on localhost:6379")
    conn = redis_sync.from_url(REDIS_URL, decode_responses=True)
    yield conn
    conn.close()


@pytest.fixture
def live(client, django_stub, redis_client):  # noqa: F811
    from app.providers.stt import FakeSTTAdapter

    client.app.state.stt = FakeSTTAdapter(events=[EVENT])
    django_stub["body"] = {"approved": True, "questionnaire_status": "APPROVED"}
    made: list[str] = []

    def session_id(name: str) -> str:
        sid = f"origin-{name}-{int(time.time() * 1000) % 100000}"
        made.append(sid)
        return sid

    yield client, session_id
    keys = TenantKeys(TENANT)
    for sid in made:
        redis_client.delete(
            keys.live_frames(sid), keys.live_markers(sid), keys.session(sid)
        )


def _first_final(redis_client, sid: str, timeout: float = 20.0) -> dict:
    """Poll the effect rather than sleep (see test_ws_transcript_markers)."""
    key = TenantKeys(TENANT).live_frames(sid)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for raw in redis_client.lrange(key, 0, -1) or []:
            frame = json.loads(raw)
            if frame.get("type") == "transcript.final":
                return frame
        time.sleep(0.05)
    raise AssertionError(f"no transcript.final for {sid} within {timeout}s")


@pytest.mark.integration
def test_a_reconnected_socket_places_finals_at_the_recorders_origin(live, redis_client):
    """The case #738 found worse than reported: a new socket whose replayed
    `start` belongs to a recorder that began 42 s into the recording."""
    sock_client, session_id = live
    sid = session_id("reconnect")
    with open_socket(sock_client, session_id=sid) as socket:
        socket.send_text(_start(recorder_origin_s=42.0))
        final = _first_final(redis_client, sid)

    assert final["t_start"] == pytest.approx(EVENT["t_start"] + 42.0)
    assert final["t_end"] == pytest.approx(EVENT["t_end"] + 42.0)


@pytest.mark.integration
def test_without_an_origin_the_old_behaviour_is_kept(live, redis_client):
    """Older clients, until the frontend ships (D-3): no field, no shift on a
    socket's first start, exactly as before."""
    sock_client, session_id = live
    sid = session_id("legacy")
    with open_socket(sock_client, session_id=sid) as socket:
        socket.send_text(_start())
        final = _first_final(redis_client, sid)

    assert final["t_start"] == pytest.approx(EVENT["t_start"])
