"""List the Clusters in a MediaRecorder WebM stream, with their audio time.

Walks the EBML structure (Segment children, then each Cluster's Timecode)
over the whole reassembled stream, so a Cluster ID straddling a chunk
boundary is still found. MediaRecorder writes Clusters of unknown size, whose
end is only the next Cluster; that one is found by searching for the ID, and a
match counts only if a Timecode element immediately follows it, so Opus
payload bytes that happen to spell the ID are not taken for a Cluster. Maps each Cluster's byte position back to the chunk that
carried it, using ``chunk_offsets`` from ``server.py``.

    python clusters.py out/runs/short30-5.webm out/runs/run-short30-5.json
"""

from __future__ import annotations

import bisect
import json
import sys
from pathlib import Path

SEGMENT, CLUSTER, TIMECODE = 0x18538067, 0x1F43B675, 0xE7
CLUSTER_ID = b"\x1f\x43\xb6\x75"


def _vint(b: bytes, i: int, keep_marker: bool) -> tuple[int, int]:
    first = b[i]
    n = 1
    while n <= 8 and not first & (0x80 >> (n - 1)):
        n += 1
    v = first if keep_marker else first & (0xFF >> n)
    for k in range(1, n):
        v = (v << 8) | b[i + k]
    unknown = not keep_marker and v == (1 << (7 * n)) - 1
    return (-1 if unknown else v), i + n


def _next_cluster(data: bytes, start: int) -> int:
    i = data.find(CLUSTER_ID, start)
    while i != -1:
        try:
            _, j = _vint(data, i + 4, False)  # Cluster size
            tc_id, _ = _vint(data, j, True)
        except IndexError:
            break
        if tc_id == TIMECODE:
            return i
        i = data.find(CLUSTER_ID, i + 1)
    return len(data)


def clusters(data: bytes) -> list[tuple[int, int]]:
    """(byte offset, timecode ms) for every Cluster."""
    out = []
    i = 0
    while i < len(data) - 8:
        eid, j = _vint(data, i, True)
        size, k = _vint(data, j, False)
        if eid == SEGMENT:
            i = k  # descend; MediaRecorder writes unknown-size Segment/Clusters
            continue
        if eid == CLUSTER:
            tc_id, a = _vint(data, k, True)
            tc_size, c = _vint(data, a, False)
            tc = (
                int.from_bytes(data[c : c + tc_size], "big") if tc_id == TIMECODE else -1
            )
            out.append((i, tc))
            if size == -1:
                # Unknown size: its end is the next real Cluster.
                i = _next_cluster(data, c + tc_size)
                continue
        if size == -1:
            break
        i = k + size
    return out


if __name__ == "__main__":
    data = Path(sys.argv[1]).read_bytes()
    run = json.loads(Path(sys.argv[2]).read_text())
    starts = [o for _, o in run["chunk_offsets"]]
    idxs = [i for i, _ in run["chunk_offsets"]]
    br = run["browser"]
    t = {c[0]: c[1] - br["startCtx"] for c in br["chunks"]}
    found = clusters(data)
    print(f"{len(found)} clusters in {len(data)} bytes")
    for off, tc in found:
        chunk = idxs[bisect.bisect_right(starts, off) - 1]
        print(f"  timecode {tc / 1000:8.3f} s  chunk {chunk:5}  audio {t[chunk]:8.3f} s")
