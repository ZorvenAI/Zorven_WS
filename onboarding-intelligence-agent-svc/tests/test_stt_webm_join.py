"""#746 and #748: WebM audio that joins a recorder mid-stream.

#746: after a RECORD_ONLY recovery, or on a reconnected socket, a new STT loop
gets the recorder's audio with no WebM init segment. The adapter used to send
those bytes to Google anyway. It now asks for a resync before opening any
stream: the browser restarts its recorder, and the new `start` carries that
recorder's origin (#738).

#748: in a multi-mic session the browser restarts *every* recorder on a
resync, but the server ignored the new `start` while any one stream was still
running. It now ends the running streams and restarts them all.

No mocks. The Google adapter here has a project but credentials that don't
exist: if it ever built its client or opened a stream, loading them would
fail and the test would see that error instead of a resync.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import queue
import threading
import time
from pathlib import Path
from typing import AsyncIterator

import pytest
import redis as redis_sync

from app.cache.redis_manager import TenantKeys
from app.circuit_breaker.breaker import BreakerRegistry, CircuitBreaker, State
from app.providers.stt import (
    DEPENDENCY,
    WEBM_LEAD_IN_CHUNKS,
    WEBM_LEAD_IN_MAX_CHUNKS,
    FakeSTTAdapter,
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

FIXTURE = Path(__file__).parent / "fixtures" / "mediarecorder_20s.webm"
WEBM = "audio/webm;codecs=opus"
TENANT = "t-1"  # the tenant the handshake stub authorises
EVENT = {"text": "hello there", "is_final": True, "t_start": 0.25, "t_end": 0.5}


CREDENTIALS = "/nonexistent/oia-test-credentials.json"
#: How the stream fails once it opens: proof it got past the header check.
MISSING_CREDENTIALS = (
    f"FileNotFoundError: [Errno 2] No such file or directory: '{CREDENTIALS}'"
)


def _described(error: BaseException | None) -> str:
    return f"{type(error).__name__}: {error}"


def _breaker() -> CircuitBreaker:
    """The real STT breaker, opening on its first failure, so a counted
    failure is visible through its state."""
    config = BreakerRegistry().get(DEPENDENCY).config
    return CircuitBreaker(dataclasses.replace(config, failure_threshold=1))


def _adapter(breaker: CircuitBreaker) -> GoogleSTTAdapter:
    return GoogleSTTAdapter(
        project="oia-test-no-such-project",
        credentials_path=CREDENTIALS,
        breaker=breaker,
    )


def _mid_recorder(n: int = WEBM_LEAD_IN_CHUNKS + 2, size: int = 104) -> list[bytes]:
    """Real recorder audio from well past its init segment."""
    data = FIXTURE.read_bytes()
    start = len(data) // 2
    return [data[start + i * size : start + (i + 1) * size] for i in range(n)]


async def _paced(chunks: list[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk
        await asyncio.sleep(0.02)


# ── The adapter ──────────────────────────────────────────────────────


@pytest.mark.unit
async def test_headerless_webm_asks_for_a_resync_without_opening_a_stream():
    breaker = _breaker()
    adapter = _adapter(breaker)
    began = time.monotonic()

    with pytest.raises(STTUnavailable) as raised:
        async for _ in adapter.stream(_paced(_mid_recorder()), codec=WEBM):
            pass

    assert raised.value.resync is True
    assert time.monotonic() - began < 1.0
    assert adapter._client is None, "a Google client was built"
    assert breaker.state is State.CLOSED, "a mid-recorder join counted as a failure"


@pytest.mark.unit
async def test_a_header_split_across_chunks_is_still_recognised():
    """MediaRecorder's first chunk is ~100 bytes, but nothing guarantees the
    four ID bytes arrive in one piece. The audio must reach the stream
    unchanged, so the stream opens (and here fails on the missing
    credentials) rather than asking for a resync."""
    data = FIXTURE.read_bytes()
    adapter = _adapter(_breaker())

    with pytest.raises(STTUnavailable) as raised:
        async for _ in adapter.stream(
            _paced([data[:2], data[2:3], data[3:200]]), codec=WEBM
        ):
            pass

    assert raised.value.resync is False
    assert _described(raised.value.__cause__) == MISSING_CREDENTIALS


@pytest.mark.unit
async def test_a_stale_chunk_ahead_of_the_header_is_skipped_not_resynced():
    """#746 review: a pre-#751 browser can deliver the old recorder's last
    chunk after the new `start`. Answering that with a resync restarts the
    recorder into the same race, in a loop; the chunk is dropped instead and
    the stream opens on the header (here, failing on the missing
    credentials)."""
    data = FIXTURE.read_bytes()
    stale = _mid_recorder(2)
    adapter = _adapter(_breaker())

    with pytest.raises(STTUnavailable) as raised:
        async for _ in adapter.stream(_paced([*stale, data[:200]]), codec=WEBM):
            pass

    assert raised.value.resync is False
    assert _described(raised.value.__cause__) == MISSING_CREDENTIALS


@pytest.mark.unit
async def test_a_header_that_is_never_finished_cannot_grow_the_buffer():
    """Every chunk ends in the first bytes of an EBML ID, so the scan always
    sees "maybe a header". It must still give up at its cap and resync."""
    teaser = b"\x00" * 100 + b"\x1a\x45\xdf"
    adapter = _adapter(_breaker())

    async def endless() -> AsyncIterator[bytes]:
        for _ in range(WEBM_LEAD_IN_MAX_CHUNKS * 10):
            yield teaser

    with pytest.raises(STTUnavailable) as raised:
        async for _ in adapter.stream(endless(), codec=WEBM):
            pass

    assert raised.value.resync is True
    assert adapter._client is None


@pytest.mark.unit
async def test_webm_audio_that_ends_before_any_byte_opens_nothing():
    breaker = _breaker()
    adapter = _adapter(breaker)

    results = [r async for r in adapter.stream(_paced([]), codec=WEBM)]

    assert results == []
    assert adapter._client is None
    assert breaker.state is State.CLOSED


@pytest.mark.unit
async def test_linear16_is_not_checked_for_a_webm_header():
    adapter = _adapter(_breaker())

    with pytest.raises(STTUnavailable) as raised:
        async for _ in adapter.stream(_paced([b"\x00" * 320]), codec="LINEAR16"):
            pass

    assert raised.value.resync is False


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
    django_stub["body"] = {"approved": True, "questionnaire_status": "APPROVED"}
    made: list[str] = []

    def session_id(name: str) -> str:
        sid = f"webm-join-{name}-{int(time.time() * 1000) % 100000}"
        made.append(sid)
        return sid

    yield client, session_id
    keys = TenantKeys(TENANT)
    for sid in made:
        redis_client.delete(
            keys.live_frames(sid),
            keys.live_markers(sid),
            keys.session(sid),
            keys.transcript(sid),
        )


def _next_frame_of(socket, kind: str, timeout: float = 5.0) -> dict:
    """The next frame of type ``kind``. Read on a thread: TestClient's
    receive has no timeout, and a missing frame must fail, not hang."""
    found: queue.Queue[dict] = queue.Queue()

    def read() -> None:
        for _ in range(50):
            frame = socket.receive_json()
            if frame.get("type") == kind:
                found.put(frame)
                return

    threading.Thread(target=read, daemon=True).start()
    try:
        return found.get(timeout=timeout)
    except queue.Empty:
        raise AssertionError(f"no {kind!r} frame within {timeout}s") from None


def _finals(redis_client, sid: str) -> list[dict]:
    key = TenantKeys(TENANT).live_frames(sid)
    frames = map(json.loads, redis_client.lrange(key, 0, -1) or [])
    return [f for f in frames if f.get("type") == "transcript.final"]


def _start(**extra) -> str:
    return json.dumps(
        {
            "type": "start",
            "recording_id": "rec-746",
            "codec": WEBM,
            "sample_rate": 48000,
            **extra,
        }
    )


TWO_MICS = [
    {"stream_index": 0, "speaker_name": "Op", "speaker_role": "operator"},
    {"stream_index": 1, "speaker_name": "Client", "speaker_role": "client"},
]


@pytest.mark.integration
def test_a_socket_joining_mid_recorder_gets_a_resync(live):
    """A reconnected socket: the replayed `start`, then the recorder's audio
    from wherever it has got to."""
    sock_client, session_id = live
    sock_client.app.state.stt = _adapter(_breaker())
    with open_socket(sock_client, session_id=session_id("reconnect")) as socket:
        socket.send_text(_start(recorder_origin_s=42.0))
        for chunk in _mid_recorder():
            socket.send_bytes(chunk)

        frame = _next_frame_of(socket, "resync", timeout=1.0)

    assert frame["reason"] == "restart recorder"
    assert sock_client.app.state.stt._client is None


@pytest.mark.integration
def test_two_headerless_mics_get_one_resync_not_two(live):
    """#748 review: each mic's stream joins mid-recorder after a reconnect,
    but restartAudio() restarts every recorder, so one resync is enough. Two
    restarted the recorders twice, and the second `start` was ignored."""
    sock_client, session_id = live
    sock_client.app.state.stt = _adapter(_breaker())
    with open_socket(sock_client, session_id=session_id("two-mics")) as socket:
        socket.send_text(_start(streams=TWO_MICS, recorder_origin_s=10.0))
        for chunk in _mid_recorder():
            socket.send_bytes(b"\x00" + chunk)
            socket.send_bytes(b"\x01" + chunk)
        _next_frame_of(socket, "resync")
        # Both mics' audio arrived together, so a second resync would follow
        # within milliseconds.
        with pytest.raises(AssertionError, match="no 'resync' frame"):
            _next_frame_of(socket, "resync", timeout=1.5)


@pytest.mark.integration
def test_a_start_after_one_mic_resyncs_restarts_every_mic(live, redis_client):
    """#748: mic 0 asks for a resync while mic 1 is still running. The
    browser restarts both recorders and sends one `start`; both streams must
    restart on its origin. Before, the `start` was ignored and neither mic
    was transcribed again."""
    sock_client, session_id = live
    sid = session_id("multi")
    sock_client.app.state.stt = _adapter(_breaker())
    with open_socket(sock_client, session_id=sid) as socket:
        socket.send_text(_start(streams=TWO_MICS, recorder_origin_s=10.0))
        for chunk in _mid_recorder():
            socket.send_bytes(b"\x00" + chunk)  # mic 0 only; mic 1 stays open
        _next_frame_of(socket, "resync")

        # The restarted recorders' stream, as a fake so it produces finals.
        sock_client.app.state.stt = FakeSTTAdapter(events=[EVENT])
        socket.send_text(_start(streams=TWO_MICS, recorder_origin_s=42.0))

        deadline = time.monotonic() + 20
        speakers: set[int] = set()
        while speakers != {0, 1} and time.monotonic() < deadline:
            speakers = {f["speaker"] for f in _finals(redis_client, sid)}
            time.sleep(0.05)

    finals = _finals(redis_client, sid)
    assert speakers == {0, 1}, f"only speakers {speakers} restarted"
    first: dict[int, dict] = {}
    for f in finals:
        first.setdefault(f["speaker"], f)
    for speaker in (0, 1):
        assert first[speaker]["t_start"] == pytest.approx(EVENT["t_start"] + 42.0)
