"""Follow the Clusters of a live MediaRecorder WebM stream (#735).

A Google STT stream that starts partway into a WebM Cluster can skip audio
until it resyncs, losing speech and shifting its clock (measured in #665:
3 of 10 such joins lost speech; 20 of 20 Cluster-aligned joins lost none).
So a new stream must start at a Cluster boundary, and its offset is the
Cluster's own Timecode: MediaRecorder's audio clock, not the wall clock.

:class:`WebMClusterTracker` is fed every chunk as it arrives and keeps just
the bytes of the current Cluster, so :meth:`join` can hand a new stream
``init segment + current Cluster so far`` and the media time it starts at.

MediaRecorder writes Clusters of *unknown* size, so a Cluster's end is only
the start of the next one. That is found by searching for the Cluster ID, and
a match counts only when a Timecode element immediately follows it: Opus
payload bytes can spell the ID by chance. The search runs over the buffered
bytes, not each chunk on its own, so an ID split across two chunks is found.

When the browser restarts its recorder on the same socket
(``useMeetingRecorder.restartAudio``), a new EBML header arrives and the new
recorder's Timecodes start again at zero. The tracker re-captures the init
segment and continues the clock from where the previous recorder stopped.
"""

from __future__ import annotations

EBML_ID = b"\x1a\x45\xdf\xa3"
CLUSTER_ID = b"\x1f\x43\xb6\x75"
TIMECODE_ID = 0xE7

#: MediaRecorder's Cluster length (two 60 ms Opus blocks), used only to carry
#: the clock across a recorder restart, where the old recorder's last Cluster
#: has no successor to measure it by.
TYPICAL_CLUSTER_S = 0.12

#: Most bytes kept while waiting for the next Cluster. A real Cluster is
#: 43 bytes to ~1 KB (120 ms of Opus); this is minutes of audio. A client
#: that never sends a Cluster (broken or hostile) would otherwise grow the
#: buffer for the whole meeting. Past it the tracker forgets the current
#: Cluster, so nothing can join until a real one arrives.
MAX_BUFFER = 1 << 20


class _NeedMore(Exception):
    """Not enough bytes buffered yet to decide."""


def _vint(b: bytes | bytearray, i: int, *, keep_marker: bool) -> tuple[int, int]:
    """EBML variable-length integer at ``i``: (value, next index).

    IDs keep their length marker; sizes drop it, and an all-ones size means
    "unknown" and is returned as -1.
    """
    if i >= len(b):
        raise _NeedMore
    first = b[i]
    n = 1
    while n <= 8 and not first & (0x80 >> (n - 1)):
        n += 1
    if n > 8:
        raise ValueError("invalid EBML length")
    if i + n > len(b):
        raise _NeedMore
    v = first if keep_marker else first & (0xFF >> n)
    for k in range(1, n):
        v = (v << 8) | b[i + k]
    if not keep_marker and v == (1 << (7 * n)) - 1:
        return -1, i + n
    return v, i + n


def cluster_timecode(b: bytes | bytearray, i: int) -> int | None:
    """Timecode (ms) of a Cluster starting at ``i``, or None if it isn't one.

    Raises :class:`_NeedMore` when the bytes stop before it can tell.
    """
    if b[i : i + 4] != CLUSTER_ID:
        return None
    try:
        _, j = _vint(b, i + 4, keep_marker=False)  # Cluster size
        eid, k = _vint(b, j, keep_marker=True)
        if eid != TIMECODE_ID:
            return None
        size, v = _vint(b, k, keep_marker=False)
    except ValueError:
        return None
    if not 1 <= size <= 8:
        return None
    if v + size > len(b):
        raise _NeedMore
    return int.from_bytes(b[v : v + size], "big")


#: An EBML header is a few dozen bytes; anything claiming more is not one.
_MAX_HEADER = 256
_DOCTYPE_ID = 0x4282


def is_webm_header(b: bytes | bytearray, i: int) -> bool:
    """Whether a WebM EBML header starts at ``i``: the ID, a known size, and
    a DocType child that reads ``webm``. Opus payload can spell the 4-byte
    ID by chance, which on its own would look like a recorder restart.

    Raises :class:`_NeedMore` when the bytes stop before it can tell.
    """
    if b[i : i + 4] != EBML_ID:
        return False
    try:
        size, j = _vint(b, i + 4, keep_marker=False)
        if not 0 < size <= _MAX_HEADER:
            return False
        end = j + size
        if end > len(b):
            raise _NeedMore
        while j < end:
            eid, k = _vint(b, j, keep_marker=True)
            n, v = _vint(b, k, keep_marker=False)
            if n < 0 or v + n > end:
                return False
            if eid == _DOCTYPE_ID:
                return bytes(b[v : v + n]) == b"webm"
            j = v + n
    except ValueError:
        return False
    return False


class WebMClusterTracker:
    """Tracks the current Cluster of a WebM stream fed chunk by chunk."""

    def __init__(self) -> None:
        # Starts at the current Cluster, or at the stream / recorder start
        # while no Cluster has been seen yet.
        self._buf = bytearray()
        self._scan = 0
        self._cluster_ms: int | None = None
        self._base_s = 0.0
        self.init_segment: bytes | None = None
        #: How many recorders this stream has carried (1 + restarts seen).
        self.recorders = 0
        #: Clusters seen so far, across recorders.
        self.clusters = 0
        #: Times the buffer hit MAX_BUFFER without a Cluster.
        self.overflows = 0
        self._partial = False  # current Cluster's start was dropped
        self._unjoinable = False  # this recorder's header was dropped

    def feed(self, chunk: bytes) -> None:
        self._buf.extend(chunk)
        # Each search's result is reused until the scan passes it or the
        # buffer is cut. Searching both again after every rejected candidate
        # would rescan to the end each time: bytes packed with fake IDs
        # would make one feed() quadratic in the buffer, on the event loop.
        c = e = -2  # -2: not searched since the buffer last changed
        while True:
            # A header inside a Cluster means a new recorder. Before the
            # first Cluster the buffer starts with this recorder's header,
            # so look past it: a later one means the recorder restarted
            # again before sending audio, and only the last header counts.
            start = self._scan if self._cluster_ms is not None else max(self._scan, 1)
            if c == -2 or 0 <= c < self._scan:
                c = self._buf.find(CLUSTER_ID, self._scan)
            if e == -2 or 0 <= e < start:
                e = self._buf.find(EBML_ID, start)
            if e >= 0 and (c < 0 or e < c):
                try:
                    real = is_webm_header(self._buf, e)
                except _NeedMore:
                    self._scan = e
                    return
                if not real:
                    self._scan = e + 1
                    continue
                if self._cluster_ms is not None:
                    self._restart(e)
                else:
                    del self._buf[:e]
                    self._unjoinable = False
                    self._scan = 4
                c = e = -2
                continue
            if c < 0:
                if len(self._buf) > MAX_BUFFER:
                    self._overflow()
                    return
                # Keep the last 3 bytes searchable: an ID may be split.
                self._scan = max(self._scan, len(self._buf) - 3)
                return
            try:
                tc = cluster_timecode(self._buf, c)
            except _NeedMore:
                self._scan = c
                return
            if tc is None:
                self._scan = c + 1
                continue
            if self._cluster_ms is None:
                self.recorders += 1
                # Only a real header can be replayed to a new stream. A
                # stream that began mid-recording (after an STT recovery)
                # has none, and the bytes before its first Cluster are the
                # tail of the previous one.
                if not self._unjoinable and self._buf.startswith(EBML_ID):
                    self.init_segment = bytes(self._buf[:c])
                else:
                    self._unjoinable = True
            del self._buf[:c]
            self._partial = False
            self._cluster_ms = tc
            self.clusters += 1
            self._scan = 4
            c = e = -2

    def _overflow(self) -> None:
        # Keep only what might be the start of a split ID. The current
        # Cluster's bytes are gone, so a join now would start mid-Cluster:
        # refuse joins until the next real Cluster, whose Timecode carries on
        # the same recorder's clock. Before the first Cluster the header is
        # gone too, so this recorder can never be joined.
        if self._cluster_ms is None:
            self._unjoinable = True
        self._partial = True
        del self._buf[:-3]
        self._scan = 0
        self.overflows += 1

    def _restart(self, at: int) -> None:
        assert self._cluster_ms is not None
        self._base_s += self._cluster_ms / 1000 + TYPICAL_CLUSTER_S
        del self._buf[:at]
        self._cluster_ms = None
        self._partial = False
        self._unjoinable = False
        self._scan = 4

    def join(self) -> tuple[bytes, float] | None:
        """Bytes a new STT stream should start with, and their media time.

        ``init segment + the current Cluster up to now``. None until the
        stream (or a restarted recorder) has delivered its first Cluster; the
        caller should then wait for the next chunk rather than join mid-way.
        """
        if (
            self._cluster_ms is None
            or self.init_segment is None
            or self._partial
            or self._unjoinable
        ):
            return None
        return self.init_segment + bytes(self._buf), self.media_s

    @property
    def media_s(self) -> float:
        """Media time (s) of the current Cluster's start."""
        return self._base_s + (self._cluster_ms or 0) / 1000
