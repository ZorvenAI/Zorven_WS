"""Transcript timestamps across STT stream rollovers, against real STT v2 (#731).

``GoogleSTTAdapter`` replaces its Google stream every ``stream_limit_s``
seconds. Each new stream's word offsets start again at zero, so the adapter
must add how far into the meeting that stream began. Before #731 it added the
time since the *previous* stream started, which is right for the second
stream and wrong for every one after it: from the third stream on, lines were
stamped minutes too early.

These tests feed a real recording in real time (the adapter's clock is wall
time, as it is in a live meeting) with a short ``stream_limit_s`` so a
70-second fixture crosses several rollovers, and check the timestamps Google
hands back against the recording's own length.

Needs Application Default Credentials that can call STT v2 in the project
named by ``OIA_TEST_STT_PROJECT`` (default ``zorven-503517``). Without them
the tests skip; with ``OIA_TEST_GOOGLE_STT`` set they fail instead, so a run
that promised real STT cannot pass by covering nothing. CI has no STT
credentials, so these run locally only.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import AsyncIterator

import pytest
from structlog.testing import capture_logs

from app.providers.stt import OVERLAP_S, GoogleSTTAdapter, STTResult
from app.providers.webm import CLUSTER_ID, cluster_timecode

pytestmark = pytest.mark.integration

FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "tests"
    / "fixtures"
    / "two_speaker_onboarding_sample.wav"
)
PROJECT = os.environ.get("OIA_TEST_STT_PROJECT", "zorven-503517")
STREAM_LIMIT_S = 10
CHUNK_S = 0.1


def _adc_available() -> bool:
    # Refresh, not just load: an expired ADC file loads fine and only fails
    # once the stream opens, which would read as an STT failure.
    try:
        import google.auth
        import google.auth.transport.requests

        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        creds.refresh(google.auth.transport.requests.Request())
        return True
    except Exception:
        return False


@pytest.fixture(scope="module", autouse=True)
def _real_stt() -> None:
    reason = None
    if not FIXTURE.exists():
        reason = f"audio fixture missing: {FIXTURE}"
    elif not _adc_available():
        reason = "no Application Default Credentials for Google STT v2"
    if reason:
        if os.environ.get("OIA_TEST_GOOGLE_STT"):
            pytest.fail(f"OIA_TEST_GOOGLE_STT is set but {reason}")
        pytest.skip(reason)


def _fixture_pcm() -> tuple[bytes, int, float]:
    with wave.open(str(FIXTURE)) as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2
        rate = w.getframerate()
        frames = w.getnframes()
        return w.readframes(frames), rate, frames / rate


async def _paced(chunks: list[bytes], seconds_each: float) -> AsyncIterator[bytes]:
    """Yield chunks on a real-time schedule, as a browser would send them."""
    start = time.monotonic()
    for i, chunk in enumerate(chunks):
        due = start + i * seconds_each
        delay = due - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        yield chunk


async def _transcribe(
    chunks: list[bytes], seconds_each: float, *, codec: str, sample_rate: int
) -> list[STTResult]:
    adapter = GoogleSTTAdapter(project=PROJECT, stream_limit_s=STREAM_LIMIT_S)
    finals = []
    with capture_logs() as logs:
        async for result in adapter.stream(
            _paced(chunks, seconds_each), sample_rate=sample_rate, codec=codec
        ):
            if result.is_final and result.text.strip():
                finals.append(result)
    # Prove the rollovers happened rather than infer them from the fixture's
    # length: a stream that never rolls over gets correct timestamps for free
    # (a 70 s recording is well inside Google's cap), so the timeline checks
    # alone could pass while covering nothing.
    opened = [e for e in logs if e["event"] == "stt_worker_stream_opened"]
    assert len(opened) >= 4, f"{len(opened)} STT streams opened; need 4+"
    return finals


def _timeline_problems(finals: list[STTResult], duration_s: float) -> list[str]:
    """Everything wrong with the transcript's timeline; empty when it is right."""
    if len(finals) < 5:
        return [f"only {len(finals)} finals: {[f.text for f in finals]}"]
    problems = []

    # Lines from the outgoing and incoming streams interleave during the
    # overlap, so a step back of up to the overlap is expected, plus a second
    # for a sentence that straddles the handover (measured: 5.2 s). The bug
    # stepped back a whole stream: 10-15 s here, 280 s in production.
    for prev, cur in zip(finals, finals[1:]):
        if cur.t_start < prev.t_start - (OVERLAP_S + 1.0):
            problems.append(
                f"t_start went back from {prev.t_start:.1f}s ({prev.text!r}) "
                f"to {cur.t_start:.1f}s ({cur.text!r})"
            )

    # The last words of a 70 s recording are spoken near its end. With the
    # pre-#731 offsets they were stamped at roughly 25 s.
    last_end = max(f.t_end for f in finals)
    if not duration_s - 10 <= last_end <= duration_s + 3:
        problems.append(
            f"last line ends at {last_end:.1f}s; recording is {duration_s:.1f}s"
        )
    return problems


@pytest.mark.asyncio
async def test_linear16_timestamps_keep_rising_across_rollovers():
    pcm, rate, duration = _fixture_pcm()
    step = int(rate * CHUNK_S) * 2
    chunks = [pcm[i : i + step] for i in range(0, len(pcm), step)]

    finals = await _transcribe(chunks, CHUNK_S, codec="LINEAR16", sample_rate=rate)

    assert _timeline_problems(finals, duration) == []


@pytest.mark.asyncio
async def test_webm_opus_timestamps_keep_rising_across_rollovers(tmp_path):
    # The container path re-sends the WebM init segment to each new stream and
    # has its own offset; the browser records WebM/Opus, so this is the path
    # live meetings take.
    if not shutil.which("ffmpeg"):
        if os.environ.get("OIA_TEST_GOOGLE_STT"):
            pytest.fail("OIA_TEST_GOOGLE_STT is set but ffmpeg is missing")
        pytest.skip("ffmpeg is needed to encode the WebM fixture")
    _, _, duration = _fixture_pcm()
    webm = tmp_path / "fixture.webm"
    subprocess.run(
        [
            "ffmpeg", "-loglevel", "error", "-i", str(FIXTURE),
            "-c:a", "libopus", "-ar", "48000", "-ac", "1",
            # A cluster per second, like MediaRecorder with a timeslice:
            # the adapter can only start a stream on a cluster boundary.
            "-cluster_time_limit", "1000", str(webm),
        ],
        check=True,
    )  # fmt: skip
    data = webm.read_bytes()
    n = int(duration / CHUNK_S)
    size = -(-len(data) // n)
    chunks = [data[i : i + size] for i in range(0, len(data), size)]

    finals = await _transcribe(
        chunks, duration / len(chunks), codec="WEBM_OPUS", sample_rate=48000
    )

    assert _timeline_problems(finals, duration) == []


@pytest.mark.asyncio
async def test_overlap_does_not_repeat_lines():
    # Both streams transcribe the 5 s overlap and stamp the same words about
    # 0.1 s apart (measured: 42.2 s and 42.3 s). Same text within 2 s of
    # another line is a repeat; an honest repetition by a speaker is further
    # apart than that.
    pcm, rate, _ = _fixture_pcm()
    step = int(rate * CHUNK_S) * 2
    chunks = [pcm[i : i + step] for i in range(0, len(pcm), step)]

    finals = await _transcribe(chunks, CHUNK_S, codec="LINEAR16", sample_rate=rate)

    lines = [(f.t_start, f.text.strip().lower()) for f in finals]
    repeats = [
        (a, b)
        for i, a in enumerate(lines)
        for b in lines[i + 1 :]
        if a[1] == b[1] and abs(a[0] - b[0]) <= 2.0
    ]
    assert repeats == [], repeats


# ── #735: Cluster-aligned joins and audio-clock offsets ───────────────────


def _mediarecorder_like_webm(tmp_path: Path) -> bytes:
    """The fixture encoded the way MediaRecorder writes it: 60 ms Opus frames,
    a Cluster every 120 ms."""
    if not shutil.which("ffmpeg"):
        if os.environ.get("OIA_TEST_GOOGLE_STT"):
            pytest.fail("OIA_TEST_GOOGLE_STT is set but ffmpeg is missing")
        pytest.skip("ffmpeg is needed to encode the WebM fixture")
    webm = tmp_path / "mr.webm"
    subprocess.run(
        [
            "ffmpeg", "-loglevel", "error", "-i", str(FIXTURE),
            "-c:a", "libopus", "-frame_duration", "60", "-ar", "48000",
            "-ac", "1", "-cluster_time_limit", "120", str(webm),
        ],
        check=True,
    )  # fmt: skip
    return webm.read_bytes()


def _clusters(data: bytes) -> list[tuple[int, int]]:
    """(byte offset, Timecode ms) of every Cluster in a whole file."""
    out, i = [], -1
    while (i := data.find(CLUSTER_ID, i + 1)) >= 0:
        tc = cluster_timecode(data, i)
        if tc is not None:
            out.append((i, tc))
    return out


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9']+", text.lower()))


def _lost_lines(control: list[STTResult], rolling: list[STTResult]) -> list[str]:
    """Control lines with no counterpart in the rolling transcript.

    A counterpart starts within 2 s and shares at least 60 % of the words.
    Not exact words: Google re-recognises the same audio a little differently
    with different context (measured: "52 to 500" in the control, "50 to 500"
    after a rollover, same sentence at 60.9 s vs 60.86 s). A lost stretch of
    speech has no counterpart at all.
    """
    lost = []
    for c in control:
        cw = _words(c.text)
        if not any(
            abs(r.t_start - c.t_start) <= 2.0
            and len(cw & _words(r.text)) >= 0.6 * len(cw)
            for r in rolling
        ):
            lost.append(f"{c.t_start:.1f}s {c.text.strip()!r}")
    return lost


@pytest.mark.asyncio
async def test_webm_rollovers_join_on_clusters_and_keep_the_audio_clock(tmp_path):
    data = _mediarecorder_like_webm(tmp_path)
    cl = _clusters(data)
    # Cut every chunk in the middle of a Cluster, so a rollover that joins at
    # "the current chunk" (pre-#735) always starts mid-Cluster.
    cuts = [a + (b - a) // 2 for (a, _), (b, _) in zip(cl, cl[1:])]
    edges = [0, *cuts, len(data)]
    chunks = [data[a:b] for a, b in zip(edges, edges[1:])]
    duration = cl[-1][1] / 1000 + 0.12

    # Control: one stream, never rolled over, fed as fast as Google takes it.
    control = GoogleSTTAdapter(project=PROJECT, stream_limit_s=10_000)
    control_finals = [
        r
        async for r in control.stream(
            _paced(chunks, 0.01), sample_rate=48000, codec="WEBM_OPUS"
        )
        if r.is_final and r.text.strip()
    ]

    async def stalled() -> AsyncIterator[bytes]:
        # The first audio reaches the adapter late, as the start-up burst in
        # #665 did (2.3-8.7 s). Wall-clock offsets carried this into every
        # later stream; audio-clock offsets must not.
        await asyncio.sleep(3.0)
        async for c in _paced(chunks, duration / len(chunks)):
            yield c

    adapter = GoogleSTTAdapter(project=PROJECT, stream_limit_s=STREAM_LIMIT_S)
    with capture_logs() as logs:
        finals = [
            r
            async for r in adapter.stream(
                stalled(), sample_rate=48000, codec="WEBM_OPUS"
            )
            if r.is_final and r.text.strip()
        ]
    offsets = [e["offset_s"] for e in logs if e["event"] == "stt_worker_stream_opened"]
    timecodes = {tc / 1000 for _, tc in cl}

    assert len(offsets) >= 4, f"{len(offsets)} STT streams opened; need 4+"
    # Every stream starts on a Cluster and is stamped with its Timecode.
    assert [o for o in offsets if round(o, 3) not in timecodes] == []
    # Nothing the control heard is lost at a rollover.
    assert _lost_lines(control_finals, finals) == []
    assert _timeline_problems(finals, duration) == []


def test_building_the_client_does_not_block_the_event_loop(tmp_path):
    # Run in a fresh interpreter: the import is the slow part, and this test
    # process has already imported the library.
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import asyncio, sys, threading, time\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})\n"
        "from app.providers.stt import GoogleSTTAdapter\n"
        # Which threads load the client library. Timing alone can't show it:
        # an import on the loop thread stalled it anywhere from 0.1 to 0.75 s
        # across runs, inside the noise of a busy machine.
        "loop_imports = set()\n"
        "def hook(event, args):\n"
        "    if (event == 'import' and args[0].startswith('google.cloud.speech')\n"
        "            and threading.current_thread() is threading.main_thread()):\n"
        "        loop_imports.add(args[0])\n"
        "sys.addaudithook(hook)\n"
        "async def main():\n"
        f"    a = GoogleSTTAdapter(project={PROJECT!r})\n"
        "    gaps, last = [], time.monotonic()\n"
        "    async def tick():\n"
        "        nonlocal last\n"
        "        while True:\n"
        "            await asyncio.sleep(0.05)\n"
        "            now = time.monotonic(); gaps.append(now - last); last = now\n"
        "    t = asyncio.create_task(tick())\n"
        "    start = time.monotonic()\n"
        # As on a cold start: the lifespan's warm-up is still running when
        # the first meeting opens a stream (the case review found blocking).
        "    warm = asyncio.create_task(a.warm())\n"
        "    await asyncio.sleep(0)\n"
        "    async def audio():\n"
        "        for _ in range(10):\n"
        "            yield bytes(3200)\n"
        "            await asyncio.sleep(0.1)\n"
        "    try:\n"
        "        async for _ in a.stream(audio()):\n"
        "            pass\n"
        "    except Exception as exc:\n"
        "        print('stream:', type(exc).__name__, file=sys.stderr)\n"
        "    await warm\n"
        "    t.cancel()\n"
        "    print(round(max(gaps), 3), round(time.monotonic() - start, 2),\n"
        "          a._client is not None, ','.join(sorted(loop_imports)) or '-')\n"
        "asyncio.run(main())\n"
    )
    out = subprocess.run(
        [sys.executable, str(probe)], capture_output=True, text=True, check=True
    ).stdout.split()
    worst_gap, took, built, on_loop = float(out[-4]), float(out[-3]), out[-2], out[-1]

    assert built == "True"
    # The cause: every import of the library happens off the loop thread,
    # including the first stream's, which once raced the warm-up's.
    assert on_loop == "-", f"imported on the loop thread: {on_loop}"
    # The symptom, bounded loosely for a busy machine: before #735 the loop
    # stood still for the whole build (3-7 s).
    assert worst_gap < 1.0, f"loop blocked {worst_gap}s of a {took}s build"
