"""How often does a mid-stream WebM join lose audio, and does starting at a
Cluster boundary fix it?

For N join points spread over the recording, start one fresh STT v2 stream at
(a) the chunk boundary there, as GoogleSTTAdapter's rollover does today, and
(b) the start of the next Cluster, and report each stream's clock error:
first marker's t_start minus its true time relative to the join point, and
whether that marker was transcribed at all.

    python experiments/join_alignment.py out/runs/short30-5.webm \
        out/runs/run-short30-5.json out/short/script.json 8
"""
import asyncio, bisect, json, re, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "onboarding-intelligence-agent-svc"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.providers.stt import GoogleSTTAdapter
from clusters import clusters

webm, runp, scriptp, n, *rest = sys.argv[1:]
OFFSET = int(rest[0]) if rest else 0
data = Path(webm).read_bytes()
run = json.loads(Path(runp).read_text())
script = json.loads(Path(scriptp).read_text())
br = run["browser"]; start = br["startCtx"]
onsets = sorted(o - start for o in br["onsets"])
shift = onsets[0] - script["markers"][0]["onset_s"]
marker_t = [m["onset_s"] + shift for m in script["markers"]]
cls = clusters(data)            # (byte, timecode ms)
init = data[: cls[0][0]]
# audio time of a byte position: chunk that carried it
c_idx = [i for i, _ in run["chunk_offsets"]]; c_off = [o for _, o in run["chunk_offsets"]]
c_t = {c[0]: c[1] - start for c in br["chunks"]}
# Cluster timecode -> audio time: constant offset, fitted on the first cluster.
tc0 = cls[0][1] / 1000 - c_t[c_idx[bisect.bisect_right(c_off, cls[0][0]) - 1]]

async def stream_from(byte, t0):
    tail = data[byte: byte + 48000 * 4]
    pieces = [init] + [tail[i:i+1500] for i in range(0, len(tail), 1500)]
    async def audio():
        for p in pieces:
            yield p; await asyncio.sleep(0.01)
    a = GoogleSTTAdapter(project="zorven-503517", stream_limit_s=10_000)
    due = next(i for i, mt in enumerate(marker_t) if mt > t0 + 0.3)
    async for r in a.stream(audio(), sample_rate=48000, codec="WEBM_OPUS"):
        if not r.is_final: continue
        m = re.search(r"\d+", r.text)
        if m and int(m.group()) - 1 >= due:
            k = int(m.group()) - 1
            return {"first_heard": k + 1, "due": due + 1,
                    "err_s": round(r.t_start - (marker_t[k] - t0), 2)}
    return {"first_heard": None, "due": due + 1}

async def main():
    N = int(n)
    span = len(run["chunk_offsets"])
    for j in range(N):
        k = int((j + 0.5) * span / N) + OFFSET
        byte = c_off[k]; t_chunk = c_t[c_idx[k]]
        ci = bisect.bisect_left([o for o, _ in cls], byte)
        cbyte, ctc = cls[ci]
        t_cluster = ctc / 1000 - tc0
        a = await stream_from(byte, t_chunk)
        b = await stream_from(cbyte, t_cluster)
        print(json.dumps({"chunk": k, "chunk_join": a, "cluster_join": b,
                          "cluster_tc_minus_audio": round(t_cluster - c_t[c_idx[bisect.bisect_right(c_off, cbyte) - 1]], 3)}), flush=True)

asyncio.run(main())
