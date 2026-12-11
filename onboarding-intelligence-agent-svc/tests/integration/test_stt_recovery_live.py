"""A WebM stream Google refuses is not reopened on every chunk (#734).

Real Google STT v2, real gRPC. A freshly generated, unregistered
service-account key makes every stream fail inside its worker with
``Unauthenticated: 401`` — the same path as expired ADC in the issue — with
no credentials of ours involved. The audio is the MediaRecorder fixture,
paced the way the browser sends it (20 s of audio, ~104 bytes per 20 ms).

Before the fix this opened ~337 streams over the 20 s. Needs outbound
HTTPS to Google; without it the test fails rather than skips.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import AsyncIterator

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from structlog.testing import capture_logs

from app.circuit_breaker.breaker import BreakerRegistry
from app.providers.stt import (
    DEPENDENCY,
    MAX_FAILED_RECOVERIES,
    GoogleSTTAdapter,
    STTUnavailable,
)

pytestmark = pytest.mark.integration

FIXTURE = Path(__file__).parents[1] / "fixtures" / "mediarecorder_20s.webm"
TIMESLICE_S = 0.02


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
                "project_id": "oia-test-unregistered",
                "private_key_id": "0" * 40,
                "private_key": pem,
                "client_email": "nobody@oia-test-unregistered.iam.gserviceaccount.com",
                "client_id": "1",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        )
    )
    return path


async def _browser_paced(data: bytes) -> AsyncIterator[bytes]:
    per_chunk = max(1, round(len(data) / 20 * TIMESLICE_S))  # fixture is 20 s
    for i in range(0, len(data), per_chunk):
        yield data[i : i + per_chunk]
        await asyncio.sleep(TIMESLICE_S)


async def test_refused_webm_stream_backs_off_and_gives_up(unregistered_key):
    breaker = BreakerRegistry().get(DEPENDENCY)
    breaker.reset()
    adapter = GoogleSTTAdapter(
        project="oia-test-unregistered",
        credentials_path=str(unregistered_key),
        breaker=breaker,
    )

    started = time.monotonic()
    with capture_logs() as logs, pytest.raises(STTUnavailable) as raised:
        async for _ in adapter.stream(
            _browser_paced(FIXTURE.read_bytes()), codec="webm-opus", sample_rate=48000
        ):
            pass
    took = time.monotonic() - started
    events = [entry["event"] for entry in logs]

    # Not a resync: that would have the browser restart its recorder and
    # open a fresh stream — the same loop one level up.
    assert raised.value.resync is False
    assert type(raised.value.__cause__).__name__ == "Unauthenticated"
    # The first stream plus one restart per backoff step, then stop.
    assert events.count("stt_worker_stream_opened") == MAX_FAILED_RECOVERIES + 1
    assert events.count("stt_container_recovery_gave_up") == 1
    # Well before the 20 s of audio ran out.
    assert took < 12, f"gave up after {took:.1f} s"
    # Counted against the breaker, so repeated sessions open it.
    assert len(breaker._failures) == 1
    breaker.reset()
