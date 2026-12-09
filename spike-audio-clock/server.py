"""Spike server: browser audio in, real Google STT v2 out, every clock logged.

Serves ``page.html`` and a WebSocket on the same port. The page sends each
MediaRecorder chunk as a binary frame ``[u32 big-endian chunk index][webm]``.
The index is measurement only: chunks are fed to ``GoogleSTTAdapter`` in the
order they *arrive*, with the prefix stripped, exactly as ``app/api/ws.py``
feeds the live socket's audio, so an out-of-order arrival reaches STT the way
it would in production.

At the end the page sends one JSON text frame with its own measurements
(per-chunk audio-clock times and energy onsets). The server writes
everything to ``out/run-<label>.json`` for ``analyze.py``.

    python server.py --label real280 --stream-limit 280 --port 8765
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from http import HTTPStatus
from pathlib import Path
from typing import AsyncIterator

import websockets

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "onboarding-intelligence-agent-svc"))

from app.providers.stt import GoogleSTTAdapter  # noqa: E402

PROJECT = "zorven-503517"


async def _audio(q: asyncio.Queue[bytes | None]) -> AsyncIterator[bytes]:
    while (chunk := await q.get()) is not None:
        yield chunk


async def _receive(ws, audio_q, arrivals, offsets, raw, record) -> None:  # type: ignore[no-untyped-def]
    t0 = record["t0"]
    async for msg in ws:
        if isinstance(msg, bytes):
            idx = int.from_bytes(msg[:4], "big")
            arrivals.append((idx, time.monotonic() - t0))
            offsets.append((idx, len(raw)))
            raw.extend(msg[4:])
            await audio_q.put(msg[4:])
        else:
            record["browser"] = json.loads(msg)
            return


async def run(args: argparse.Namespace) -> None:
    page = (HERE / "page.html").read_bytes()
    done = asyncio.Event()
    record: dict = {"label": args.label, "stream_limit_s": args.stream_limit}

    def http(conn, request):  # type: ignore[no-untyped-def]
        if request.path == "/":
            resp = conn.respond(HTTPStatus.OK, page.decode())
            resp.headers["Content-Type"] = "text/html"
            return resp
        return None

    async def handler(ws) -> None:  # type: ignore[no-untyped-def]
        audio_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        arrivals: list[tuple[int, float]] = []
        finals: list[dict] = []
        raw = bytearray()
        offsets: list[tuple[int, int]] = []
        t0 = record["t0"] = time.monotonic()
        adapter = GoogleSTTAdapter(project=PROJECT, stream_limit_s=args.stream_limit)

        async def consume() -> None:
            async for r in adapter.stream(
                _audio(audio_q), sample_rate=48000, codec="WEBM_OPUS"
            ):
                if r.is_final and r.text.strip():
                    finals.append(
                        {
                            "text": r.text,
                            "t_start": r.t_start,
                            "t_end": r.t_end,
                            "received_s": time.monotonic() - t0,
                        }
                    )
                    print(f"{r.t_start:8.2f} {r.text!r}", flush=True)

        stt = asyncio.create_task(consume())
        try:
            await _receive(ws, audio_q, arrivals, offsets, raw, record)
        finally:
            await audio_q.put(None)
            try:
                await asyncio.wait_for(stt, timeout=60)
            except Exception as exc:  # a Google error must not lose the run
                record["stt_error"] = f"{type(exc).__name__}: {exc}"
                stt.cancel()
            record["arrivals"] = arrivals
            record["finals"] = finals
            # Byte offset of each chunk in the stream, so the analysis can map
            # every Cluster in the saved WebM back to a chunk and audio time.
            record["chunk_offsets"] = offsets
            args.out.mkdir(parents=True, exist_ok=True)
            (args.out / f"{args.label}.webm").write_bytes(raw)
            out = args.out / f"run-{args.label}.json"
            out.write_text(json.dumps(record))
            print(f"wrote {out}: {len(arrivals)} chunks, {len(finals)} finals")
            done.set()

    async with websockets.serve(
        handler, "localhost", args.port, process_request=http, max_size=None
    ):
        print(f"listening on http://localhost:{args.port}/", flush=True)
        await done.wait()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--stream-limit", type=int, default=280)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--out", type=Path, default=HERE / "out")
    asyncio.run(run(ap.parse_args()))
