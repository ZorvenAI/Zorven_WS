"""Start a Google stream mid-recording, as a WebM rollover does, and see where
its word clock starts.

Feeds init segment + the recording from chunk K onward to one fresh STT v2
stream (offset 0), then compares each marker's t_start with its true time
relative to chunk K. If Google's clock starts at chunk K, the error is ~0.

    python experiments/mid_join.py out/runs/short30-5.webm \
        out/runs/run-short30-5.json out/short/script.json K [K ...]
"""
import asyncio, bisect, json, re, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "onboarding-intelligence-agent-svc"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.providers.stt import GoogleSTTAdapter
from clusters import clusters

webm, runp, scriptp, *ks = sys.argv[1:]
data = Path(webm).read_bytes()
run = json.loads(Path(runp).read_text())
script = json.loads(Path(scriptp).read_text())
offs = dict(run["chunk_offsets"])
br = run["browser"]; t = {c[0]: c[1] - br["startCtx"] for c in br["chunks"]}
init = data[: clusters(data)[0][0]]
onsets = [o - br["startCtx"] for o in br["onsets"]]
cl_off = [o for o, _ in clusters(data)]

async def go(k):
    tail = data[offs[k]: offs[k] + 48000 * 6]  # ~40 s of opus
    aligned = offs[k] in set(cl_off)
    pieces = [init] + [tail[i:i+2000] for i in range(0, len(tail), 2000)]
    async def audio():
        for p in pieces:
            yield p; await asyncio.sleep(0.01)
    a = GoogleSTTAdapter(project="zorven-503517", stream_limit_s=10_000)
    errs = []
    async for r in a.stream(audio(), sample_rate=48000, codec="WEBM_OPUS"):
        if not r.is_final: continue
        m = re.search(r"\d+", r.text)
        if not m: continue
        n = int(m.group())
        if not 1 <= n <= len(script["markers"]): continue
        true = min(onsets, key=lambda o: abs(o - (script["markers"][n-1]["onset_s"] + onsets[0] - script["markers"][0]["onset_s"])))
        errs.append((n, round(r.t_start - (true - t[k]), 2)))
    first_marker_after = next(i+1 for i, m in enumerate(script["markers"]) if m["onset_s"] + onsets[0]-script["markers"][0]["onset_s"] > t[k])
    print(f"K={k} audio {t[k]:.2f}s cluster-aligned={aligned} first marker due {first_marker_after}: {errs}")

async def main():
    for k in ks: await go(int(k))
asyncio.run(main())
