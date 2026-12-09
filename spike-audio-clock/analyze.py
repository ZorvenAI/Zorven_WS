"""Compare the clocks an energy gate could stamp speaker transitions with
against the clock STT stamps words with (#665).

For every scripted marker this finds:

    T  true onset in the WAV (make_script.py), shifted by one constant so it
       lines up with the recording (the fake device starts playing before the
       recorder starts; only a *constant* offset is removed, never a trend)
    B  the onset an AudioWorklet saw, on the audio clock (AudioContext frames)
       - what a gate deciding on the signal would know
    C  the chunk-counter clock: index of the next MediaRecorder chunk x 20 ms
    A  the arrival clock: when that chunk reached the server, from the first
    G  Google's t_start for the marker's words (GoogleSTTAdapter, #731 fix)

Attribution compares G with whatever clock stamps the transition, against
the gate's 300 ms hold. So the headline numbers are G-B, G-C and G-A: their
spread (does a phrase land on the right side of a boundary?) and their drift
across the run and across rollovers (does it stay right after ten minutes?).

    python analyze.py out/script.json out/run-real280.json [...more runs]
"""

from __future__ import annotations

import json
import re
import statistics as st
import sys
from pathlib import Path

TIMESLICE_S = 0.020
HOLD_S = 0.300
WORDS = {
    w: i
    for i, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve "
        "thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}


def _number(text: str) -> int | None:
    m = re.search(r"\d+", text)
    if m:
        return int(m.group())
    for w in re.findall(r"[a-z]+", text.lower()):
        if w in WORDS:
            return WORDS[w]
    return None


def _stats(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    a = sorted(abs(x) for x in xs)
    return {
        "n": len(xs),
        "mean": st.mean(xs),
        "sd": st.pstdev(xs),
        "min": min(xs),
        "max": max(xs),
        "p95_abs": a[min(len(a) - 1, int(0.95 * len(a)))],
        "within_hold": sum(1 for x in a if x <= HOLD_S) / len(a),
    }


def _slope(xs: list[float], ys: list[float]) -> float:
    """Least-squares slope, in seconds of error per minute of meeting."""
    if len(xs) < 2:
        return float("nan")
    mx, my = st.mean(xs), st.mean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    return 60 * sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def analyze(script: dict, run: dict) -> dict:
    br = run["browser"]
    start = br["startCtx"]
    chunks = br["chunks"]  # [idx, ctxTime, perfNow, size]
    chunk_t = [c[1] - start for c in chunks]
    arrival = dict(run["arrivals"])
    a0 = arrival[0]

    # Chunk pacing: does the counter track audio time?
    gaps = [b - a for a, b in zip(chunk_t, chunk_t[1:])]
    last_idx, last_t = chunks[-1][0], chunk_t[-1]
    order = [i for i, _ in run["arrivals"]]
    out_of_order = sum(1 for a, b in zip(order, order[1:]) if b < a)

    onsets = [t - start for t in br["onsets"]]
    truth = script["markers"]
    # The constant between WAV time and recording time. Don't assume the first
    # onset is marker 1 (the worklet can miss it if playback started first):
    # try each early onset against each early marker, keep the shift that
    # lines up the most onsets.
    def _fit(sh: float) -> int:
        return sum(
            1 for m in truth if any(abs(o - m["onset_s"] - sh) < 0.1 for o in onsets)
        )

    shift = max(
        (o - m["onset_s"] for o in onsets[:4] for m in truth[:4]), key=_fit
    )
    rows = []
    # A number can be misheard as another marker's ("69" -> "169"), so among
    # finals naming a marker take the one nearest that marker in time.
    finals: dict[int, list[dict]] = {}
    for f in run["finals"]:
        n = _number(f["text"])
        if n is not None:
            finals.setdefault(n, []).append(f)
    for m in truth:
        t = m["onset_s"] + shift
        b = min(onsets, key=lambda o: abs(o - t), default=None)
        if b is None or abs(b - t) > 1.0 or m["n"] not in finals:
            continue
        k = next((i for i, ct in enumerate(chunk_t) if ct >= b), None)
        if k is None:
            continue
        idx = chunks[k][0]
        rows.append(
            {
                "n": m["n"],
                "T": t,
                "B": b,
                "C": idx * TIMESLICE_S,
                "A": arrival.get(idx, float("nan")) - a0,
                "G": min(
                    (f["t_start"] for f in finals[m["n"]]), key=lambda g: abs(g - b)
                ),
            }
        )

    # Re-fit the constant on all matched markers (median B-T). This makes the
    # B-T *mean* zero by construction; only its spread and drift are evidence.
    shift_fit = st.median(r["B"] - r["T"] for r in rows) if rows else 0.0
    for r in rows:
        r["T"] += shift_fit

    def diff(a: str, b: str) -> list[float]:
        return [r[a] - r[b] for r in rows]

    when = [r["B"] for r in rows]
    report = {
        "label": run["label"],
        "stream_limit_s": run["stream_limit_s"],
        "mime": br["mimeType"],
        "duration_s": br["ctxEnd"] - start,
        "chunks": {
            "count": len(chunks),
            "median_gap_ms": 1000 * st.median(gaps),
            "p95_gap_ms": 1000 * sorted(gaps)[int(0.95 * len(gaps))],
            "max_gap_ms": 1000 * max(gaps),
            "counter_at_end_s": last_idx * TIMESLICE_S,
            "audio_at_end_s": last_t,
            "out_of_order_arrivals": out_of_order,
        },
        "markers": {"scripted": len(truth), "matched": len(rows)},
        "offsets": {
            k: {**_stats(diff(*k.split("-"))), "drift_s_per_min": _slope(
                when, diff(*k.split("-"))
            )}
            for k in ("B-T", "G-B", "C-B", "A-B")
        },
        "rows": rows,
    }
    report["per_stream"] = _per_stream(rows, run.get("stream_offsets", []))
    # Arrival after start-up: drop markers in the first 10 s of audio, where
    # the first second of chunks arrives as one burst.
    late = [r["A"] - r["B"] for r in rows if r["B"] > 10.0]
    if late:
        med = st.median(late)
        report["arrival_after_startup"] = {
            "n": len(late),
            "sd_s": st.pstdev(late),
            "range_s": max(late) - min(late),
            "max_abs_dev_s": max(abs(x - med) for x in late),
        }
    return report


def _per_stream(rows: list[dict], offsets: list[float]) -> dict:
    """Google's error per STT stream, and what is left within each stream.

    A stream is identified by its ``offset_s`` from the adapter's log: a word
    belongs to the last stream that opened at or before its t_start. Within a
    stream the constant (the stream's own offset error) is removed by
    subtracting that stream's median G-B; the residual is what attribution
    against a 300 ms hold has to live with once offsets come from the audio.
    """
    if not offsets:
        return {}
    by: dict[int, list[float]] = {}
    for r in rows:
        k = max(i for i, o in enumerate(offsets) if o <= r["G"] + 0.5)
        by.setdefault(k, []).append(r["G"] - r["B"])
    medians = {k: st.median(v) for k, v in sorted(by.items())}
    resid = [e - medians[k] for k, v in by.items() for e in v]
    a = sorted(abs(x) for x in resid)
    return {
        "median_g_minus_b_s": [round(m, 2) for m in medians.values()],
        "residual": {
            "n": len(resid),
            "sd_s": st.pstdev(resid),
            "p95_abs_s": a[min(len(a) - 1, int(0.95 * len(a)))],
            "max_abs_s": a[-1],
            "within_hold": sum(1 for x in a if x <= HOLD_S) / len(a),
        },
    }


def _fmt(r: dict) -> str:
    c = r["chunks"]
    lines = [
        f"## {r['label']}  (stream_limit_s={r['stream_limit_s']}, "
        f"{r['duration_s']:.0f} s, {r['mime']})",
        f"chunks: {c['count']}, gap median {c['median_gap_ms']:.0f} ms / "
        f"p95 {c['p95_gap_ms']:.0f} / max {c['max_gap_ms']:.0f}; counter says "
        f"{c['counter_at_end_s']:.1f} s at end vs audio {c['audio_at_end_s']:.1f}"
        f" s; out-of-order arrivals {c['out_of_order_arrivals']}",
        f"markers matched {r['markers']['matched']}/{r['markers']['scripted']}",
        "| pair | mean s | sd s | min | max | p95 |abs| | within 300 ms | "
        "drift s/min |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for k, s in r["offsets"].items():
        if not s.get("n"):
            continue
        lines.append(
            f"| {k} | {s['mean']:+.3f} | {s['sd']:.3f} | {s['min']:+.3f} | "
            f"{s['max']:+.3f} | {s['p95_abs']:.3f} | {100 * s['within_hold']:.0f}% "
            f"| {s['drift_s_per_min']:+.4f} |"
        )
    ps = r.get("per_stream")
    if ps:
        res = ps["residual"]
        lines.append(
            f"per-stream G-B medians {ps['median_g_minus_b_s']}; within-stream "
            f"residual n={res['n']} sd {res['sd_s']:.3f} p95 {res['p95_abs_s']:.3f}"
            f" max {res['max_abs_s']:.2f} within 300 ms "
            f"{100 * res['within_hold']:.1f}%"
        )
    a = r.get("arrival_after_startup")
    if a:
        lines.append(
            f"arrival after start-up: n={a['n']} sd {a['sd_s']:.3f} range "
            f"{a['range_s']:.3f} max dev {a['max_abs_dev_s']:.3f}"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    script = json.loads(Path(sys.argv[1]).read_text())
    pooled: list[dict] = []
    for p in sys.argv[2:]:
        run = json.loads(Path(p).read_text())
        # Stream offsets come from the adapter's log next to the run.
        log = Path(p).with_name(f"{run['label']}.server.log")
        if log.exists():
            run["stream_offsets"] = [
                float(x) for x in re.findall(r"offset_s=([\d.]+)", log.read_text())
            ]
        rep = analyze(script, run)
        pooled.append(rep)
        Path(p).with_suffix(".report.json").write_text(json.dumps(rep, indent=1))
        print(_fmt(rep), "\n")
    # Pooled within-stream residual across every run given: the figure the
    # note quotes for "Google t_start within one stream".
    ns = [r["per_stream"]["residual"] for r in pooled if r.get("per_stream")]
    if len(ns) > 1:
        n = sum(x["n"] for x in ns)
        ok = sum(round(x["within_hold"] * x["n"]) for x in ns)
        print(f"pooled within-stream residual: {ok}/{n} within 300 ms "
              f"({100 * ok / n:.1f}%) over {len(ns)} runs")
