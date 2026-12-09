"""Does starting an STT stream partway into a WebM Cluster lose speech or shift
the stream's clock, and does starting at a Cluster boundary avoid it? (#665)

One reference for every stream: Google itself. A control stream decodes the
whole recording from its first Cluster, giving each marker a time on the
recording's own media clock (``ref``). A stream joined at byte ``b`` is fed
``init + data[b:]`` and its words are stamped ``t_start + media(b)``, where
``media(b)`` is the media time of the first complete SimpleBlock at or after
``b`` (the first audio Google can decode). A clean join then matches the
control to within Google's own jitter, for both join kinds, so the two rows of
the result are comparable.

For each join point, two streams:
  chunk_join    at the chunk boundary, as GoogleSTTAdapter's rollover does
  cluster_join  at the next Cluster start

Reported per stream: markers expected in the window (heard by the control),
markers missing, and the median clock error over the markers it did hear.

    python experiments/join_alignment.py out/runs/short30-5.webm \
        out/runs/run-short30-5.json 10 [chunk_parity]
"""

from __future__ import annotations

import asyncio
import bisect
import json
import re
import statistics as st
import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "onboarding-intelligence-agent-svc")
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.providers.stt import GoogleSTTAdapter  # noqa: E402
from clusters import CLUSTER_ID, TIMECODE, _vint, clusters  # noqa: E402

SIMPLEBLOCK = 0xA3
WINDOW_S = 30.0
FEED = 1500  # bytes per piece; faster than real time is fine, offsets are media time
TOP = 10_000  # highest marker number accepted from a final


def blocks(data: bytes) -> list[tuple[int, float]]:
    """(byte offset, media time s) of every SimpleBlock."""
    out = []
    cl = clusters(data)
    ends = [o for o, _ in cl[1:]] + [len(data)]
    for (start, tc), end in zip(cl, ends):
        _, i = _vint(data, start + len(CLUSTER_ID), False)
        while i < end - 4:
            eid, a = _vint(data, i, True)
            size, b = _vint(data, a, False)
            if size < 0:
                break
            if eid == SIMPLEBLOCK:
                _, c = _vint(data, b, False)  # track number
                rel = int.from_bytes(data[c : c + 2], "big", signed=True)
                out.append((i, (tc + rel) / 1000))
            i = b + size
    return out


def numbers(text: str) -> set[int]:
    """Every marker number in a final, not just the first: finals can merge
    several phrases, and a misheard number outside the script is ignored."""
    return {n for n in map(int, re.findall(r"\d+", text)) if 1 <= n <= TOP}


async def transcribe(init: bytes, body: bytes, base: float) -> dict[int, float]:
    """First t_start (media time) of each marker number heard."""
    pieces = [init] + [body[i : i + FEED] for i in range(0, len(body), FEED)]

    async def audio():  # type: ignore[no-untyped-def]
        for p in pieces:
            yield p
            await asyncio.sleep(0.01)

    adapter = GoogleSTTAdapter(project="zorven-503517", stream_limit_s=10_000)
    heard: dict[int, float] = {}
    async for r in adapter.stream(audio(), sample_rate=48000, codec="WEBM_OPUS"):
        if r.is_final:
            for n in numbers(r.text):
                heard.setdefault(n, r.t_start + base)
    return heard


async def main() -> None:
    webm, runp, n_points, *rest = sys.argv[1:]
    parity = int(rest[0]) if rest else 0
    data = Path(webm).read_bytes()
    run = json.loads(Path(runp).read_text())
    cl = clusters(data)
    cl_off = [o for o, _ in cl]
    init = data[: cl_off[0]]
    blk = blocks(data)
    blk_off = [o for o, _ in blk]

    def media(b: int) -> float:
        return blk[bisect.bisect_left(blk_off, b)][1]

    ref = await transcribe(init, data[cl_off[0] :], 0.0)
    print(json.dumps({"control_heard": sorted(ref)}), flush=True)

    chunk_offsets = [o for _, o in sorted(run["chunk_offsets"])]
    span = len(chunk_offsets)
    for j in range(int(n_points)):
        k = int((j + 0.5) * span / int(n_points))
        k += (k + parity) % 2  # even chunks (parity 0) or odd (parity 1)
        row: dict = {"chunk": k}
        cb = cl_off[bisect.bisect_left(cl_off, chunk_offsets[k])]
        for name, b in (("chunk_join", chunk_offsets[k]), ("cluster_join", cb)):
            t0 = media(b)
            heard = await transcribe(init, data[b:], t0)
            due = [m for m, t in ref.items() if t0 + 0.3 < t < t0 + WINDOW_S - 3]
            missing = sorted(m for m in due if m not in heard)
            errs = [heard[m] - ref[m] for m in due if m in heard]
            row[name] = {
                "media_s": round(t0, 2),
                "cluster_aligned": b in cl_off,
                "due": len(due),
                "missing": missing,
                "err_median_s": round(st.median(errs), 2) if errs else None,
            }
        print(json.dumps(row), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
