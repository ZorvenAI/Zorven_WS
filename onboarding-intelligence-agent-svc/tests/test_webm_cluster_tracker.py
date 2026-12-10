"""WebMClusterTracker against real MediaRecorder output (#735).

``fixtures/mediarecorder_20s.webm`` is the first 20 s of a recording made by
Chromium's MediaRecorder (opus, 20 ms timeslice) in the #665 spike, cut at a
Cluster boundary. Its Clusters are every 120 ms, Timecodes 0, 120, ... 19920,
and range from 43 bytes (silence) to several hundred, so chunk boundaries
fall everywhere: inside IDs, inside Timecodes, between Clusters.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.providers.webm import (
    CLUSTER_ID,
    EBML_ID,
    MAX_BUFFER,
    TYPICAL_CLUSTER_S,
    WebMClusterTracker,
    cluster_timecode,
    is_webm_header,
)

FIXTURE = (Path(__file__).parent / "fixtures" / "mediarecorder_20s.webm").read_bytes()
CLUSTERS = 167  # 0 .. 19.92 s in 120 ms steps
INIT_LEN = 146


def _feed(data: bytes, cuts: list[int]) -> tuple[WebMClusterTracker, list[float]]:
    """Feed ``data`` split at ``cuts``; return the tracker and each new start."""
    t = WebMClusterTracker()
    starts: list[float] = []
    edges = [0, *sorted(set(c for c in cuts if 0 < c < len(data))), len(data)]
    for a, b in zip(edges, edges[1:]):
        before = t.clusters
        t.feed(data[a:b])
        if t.clusters != before:
            starts.append(t.media_s)
    return t, starts


@pytest.mark.unit
def test_every_cluster_and_timecode_is_found_in_small_chunks():
    t, _ = _feed(FIXTURE, list(range(0, len(FIXTURE), 7)))

    assert t.clusters == CLUSTERS
    assert t.media_s == pytest.approx(19.92)
    assert t.init_segment == FIXTURE[:INIT_LEN]


@pytest.mark.unit
def test_a_cluster_id_split_across_two_chunks_is_found():
    second = FIXTURE.find(CLUSTER_ID, INIT_LEN + 1)
    # Cut inside the ID, then inside the Timecode element that follows it.
    t, starts = _feed(FIXTURE[: second + 40], [second + 2, second + 13])

    assert t.clusters == 2
    assert starts[-1] == pytest.approx(0.12)


@pytest.mark.unit
def test_cluster_id_bytes_without_a_timecode_are_not_a_cluster():
    # Opus payload can spell the Cluster ID by chance; what follows is not a
    # Timecode element, so it must not start a new Cluster.
    fake = CLUSTER_ID + b"\x81" + b"\x00" * 10
    t = WebMClusterTracker()
    t.feed(FIXTURE[: INIT_LEN + 30])
    t.feed(fake)
    t.feed(b"\x00" * 50)

    assert t.clusters == 1
    assert cluster_timecode(fake, 0) is None
    assert t.media_s == 0.0


@pytest.mark.unit
def test_join_starts_with_init_then_the_current_cluster():
    cut = FIXTURE.find(CLUSTER_ID, 5000) + 30  # partway into some Cluster
    t, _ = _feed(FIXTURE[:cut], list(range(0, cut, 97)))
    joined = t.join()

    assert joined is not None
    data, media = joined
    assert data[:INIT_LEN] == FIXTURE[:INIT_LEN]
    assert data[INIT_LEN : INIT_LEN + 4] == CLUSTER_ID
    assert cluster_timecode(data, INIT_LEN) == round(media * 1000)
    assert data.endswith(FIXTURE[cut - 30 : cut])


@pytest.mark.unit
def test_join_waits_for_the_first_cluster():
    t = WebMClusterTracker()
    t.feed(FIXTURE[: INIT_LEN - 10])

    assert t.join() is None


@pytest.mark.unit
def test_a_restarted_recorder_continues_the_clock():
    # useMeetingRecorder.restartAudio starts a new MediaRecorder on the same
    # socket: a fresh EBML header, and Timecodes from zero again.
    assert FIXTURE.startswith(EBML_ID)
    # 7-byte chunks: smaller than any Cluster, so every start is recorded.
    t, starts = _feed(FIXTURE + FIXTURE, list(range(0, 2 * len(FIXTURE), 7)))

    assert t.recorders == 2
    assert t.clusters == 2 * CLUSTERS
    first_of_second = starts[CLUSTERS]
    assert first_of_second == pytest.approx(19.92 + TYPICAL_CLUSTER_S)
    assert all(b > a for a, b in zip(starts, starts[1:]))
    assert t.media_s == pytest.approx(19.92 + TYPICAL_CLUSTER_S + 19.92)
    assert t.init_segment == FIXTURE[:INIT_LEN]


@pytest.mark.unit
def test_a_stream_without_clusters_cannot_grow_the_buffer():
    # A broken or hostile client sends bytes that never contain a Cluster.
    t, _ = _feed(FIXTURE[:4000], [])
    junk = b"\x00" * 65536
    for _ in range(4 * MAX_BUFFER // len(junk)):
        t.feed(junk)

    assert len(t._buf) <= MAX_BUFFER + len(junk)
    assert t.overflows >= 3
    # The current Cluster's start is gone, so joining now would be mid-Cluster.
    assert t.join() is None
    before = t.media_s

    # The next real Cluster restores joins, on the same recorder's clock.
    nxt = FIXTURE.find(CLUSTER_ID, 4000)
    t.feed(FIXTURE[nxt : nxt + 200])
    joined = t.join()
    assert joined is not None
    assert joined[1] == pytest.approx(cluster_timecode(FIXTURE, nxt) / 1000)
    assert joined[1] > before
    assert joined[0][:INIT_LEN] == FIXTURE[:INIT_LEN]


@pytest.mark.unit
def test_junk_before_the_first_cluster_is_never_used_as_a_header():
    t = WebMClusterTracker()
    for _ in range(2 * MAX_BUFFER // 65536 + 1):
        t.feed(b"\x00" * 65536)
    t.feed(FIXTURE[INIT_LEN : INIT_LEN + 500])

    assert t.clusters >= 1
    assert t.init_segment is None
    assert t.join() is None


@pytest.mark.unit
def test_header_id_bytes_inside_a_cluster_are_not_a_restart():
    # Opus payload can spell the EBML ID too. Without a real header after it
    # (DocType "webm"), it must not restart the clock or become the header.
    fake = EBML_ID + b"\x84" + b"\x00" * 30
    nxt = FIXTURE.find(CLUSTER_ID, 3000)
    t, _ = _feed(FIXTURE[:nxt], list(range(0, nxt, 50)))
    before = t.media_s
    t.feed(fake)
    t.feed(FIXTURE[nxt : nxt + 200])

    assert t.recorders == 1
    assert t.media_s == pytest.approx(cluster_timecode(FIXTURE, nxt) / 1000)
    assert t.media_s > before
    assert t.init_segment == FIXTURE[:INIT_LEN]
    assert is_webm_header(FIXTURE, 0)
    assert not is_webm_header(fake + b"\x00" * 300, 0)


@pytest.mark.unit
@pytest.mark.parametrize("fake_id", [EBML_ID, CLUSTER_ID], ids=["header", "cluster"])
def test_bytes_packed_with_fake_ids_are_scanned_once(fake_id):
    # A hostile client can fill a chunk with fake IDs (uvicorn accepts 16 MB
    # frames). Rescanning the rest of the buffer after each rejected one made
    # feed() quadratic, on the event loop: measured, a 256 KB chunk took
    # 6.7-10.3 s. Scanned once, it takes under 0.1 s.
    t, _ = _feed(FIXTURE[:4000], [])
    chunk = (fake_id + b"\x00") * (256 * 1024 // 5)
    started = time.perf_counter()
    t.feed(chunk)
    took = time.perf_counter() - started

    assert t.recorders == 1
    assert took < 1.0, f"{took:.2f}s to scan one 256 KB chunk"


@pytest.mark.unit
def test_a_second_restart_before_any_cluster_keeps_only_the_last_header():
    # restartAudio() twice in quick succession: recorder A sends audio, then
    # B sends only its header, then C its header and audio.
    second = FIXTURE.find(CLUSTER_ID, 2000)
    data = FIXTURE[:second] + FIXTURE[:INIT_LEN] + FIXTURE
    t, starts = _feed(data, list(range(0, len(data), 7)))

    assert t.init_segment == FIXTURE[:INIT_LEN]
    joined = t.join()
    assert joined is not None
    assert joined[0][:INIT_LEN] == FIXTURE[:INIT_LEN]
    assert joined[0][INIT_LEN : INIT_LEN + 4] == CLUSTER_ID
    assert all(b > a for a, b in zip(starts, starts[1:]))


@pytest.mark.unit
def test_a_stream_that_starts_mid_recording_cannot_be_joined():
    # After an STT recovery the adapter is fed the same recorder mid-way:
    # no header, so the bytes before the first Cluster are not one.
    mid = FIXTURE.find(CLUSTER_ID, 5000) + 20
    t, _ = _feed(FIXTURE[mid:], list(range(0, len(FIXTURE), 31)))

    assert t.clusters > 0
    assert t.init_segment is None
    assert t.join() is None


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(st.lists(st.integers(min_value=1, max_value=len(FIXTURE) - 1), max_size=600))
def test_chunking_never_changes_what_is_found(cuts):
    # The bug lived at chunk boundaries, so: wherever the stream is cut, the
    # same Clusters are found, every join starts on one, and time only rises.
    t, starts = _feed(FIXTURE, cuts)

    assert t.clusters == CLUSTERS
    assert t.media_s == pytest.approx(19.92)
    assert all(b > a for a, b in zip(starts, starts[1:]))
    joined = t.join()
    assert joined is not None
    assert joined[0][INIT_LEN : INIT_LEN + 4] == CLUSTER_ID
