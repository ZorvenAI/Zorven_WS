# O-09 — Audio clock measurement note (#665)

**Date**: 2026-12-09
**Spike**: #665, settle the audio clock before O-09's energy gate is built again
**Status**: Complete, except the hardware check (§4, waiting on the owner)
**Plan**: `docs/implementation-plans/665-audio-clock-spike.md` (approved 2026-12-08)
**Harness**: `spike-audio-clock/` (not deployed, not in CI)

## Question

When one STT stream carries audio from several mics, how do we know which mic
was open when a given transcript word was spoken? Answering it means
comparing two clocks: the one an energy gate stamps a speaker change with,
and the one Google stamps a word with. #665 asked which clock can stand that
comparison against the gate's 300 ms hold, across STT rollovers.

## Environment

- macOS Darwin 25.3.0, Chromium from the frontend's Playwright,
  `--use-file-for-fake-audio-capture`
- Google STT v2, project `zorven-503517`, `global`, recognizer `_`, WebM/Opus
  at 48 kHz: the live-meeting path
- `GoogleSTTAdapter` from `development_main` after #731 (`b9bfd565`)
- Network: loopback only. Production network jitter is **not** measured (§5)

## Method

1. `make_script.py` writes a WAV of "marker N" phrases every 4 s, in two
   alternating voices. It records each phrase's **true onset**, measured from
   the samples rather than from where the phrase was placed.
2. `page.html` copies the production recorder where timing matters:
   `getUserMedia({sampleRate: 48000, channelCount: 1})`, `MediaRecorder` opus
   with `TIMESLICE_MS = 20`, and the `blob.arrayBuffer().then(send)` flush.
   An AudioWorklet on the same `AudioContext` records energy onsets in
   AudioContext frames: the clock a gate deciding on the signal would use.
   Each binary frame carries a 4-byte chunk index; the server strips it.
3. `server.py` feeds the chunks, in arrival order, to the real
   `GoogleSTTAdapter`, as `ws.py` does, and logs every arrival and every final.
4. `analyze.py` matches each marker across all the clocks. `clusters.py` walks
   the WebM EBML structure. `experiments/` start fresh STT streams at chosen
   byte positions of a saved recording.

Runs: one 13-minute run at the real `stream_limit_s=280` (2 rollovers), and
five 4-minute runs at `stream_limit_s=30` (6 rollovers each), per D-4.
Then a controlled join experiment: 20 join points, two fresh STT streams each. Results are in
`spike-audio-clock/results/`.

## 1. Clocks, measured

T = true onset, B = AudioWorklet onset (audio clock), C = chunk counter
(`index × 20 ms`), A = server arrival, G = Google `t_start`.

| Clock | vs | Result | Usable against a 300 ms hold? |
|---|---|---|---|
| **Audio clock** (AudioWorklet frames) | true onset | spread ≤ 21 ms, no drift over 13 min. (The constant between the two is fitted away, so the mean says nothing; in these runs onsets were stamped at the end of a 1,024-frame block, so up to 21 ms late. `page.html` now stamps 960-frame blocks at their start.) | **Yes.** It is the reference |
| **WebM Cluster timecode** | audio clock | constant +0.06 s offset, 120 ms granularity, no drift | **Yes.** An in-band audio clock the server already receives |
| **Chunk counter** `n × 20 ms` | audio clock | drifts **−40 s per minute**. MediaRecorder honours a 20 ms timeslice with a chunk every **59 ms** (median; p95 69, max 96) | **No.** #665 expected this to be "far more faithful"; it runs at a third of real speed |
| **Arrival time** | audio clock | markers after the first 10 s: sd 17–18 ms, range ≤ 81 ms, no drift. At start-up: the first 1–2 markers arrive 0.3–7.3 s late | Locally yes after start-up; not over a real network (unmeasured) and not at the start |
| **Google `t_start`**, within one stream | audio clock | constant ≈ −0.2 s (word onset vs energy onset); after removing each stream's own constant, **97.0 % within 300 ms** (422/435 markers, six runs). The misses are first phrases after a rollover and the stream that lost speech (2.2) | **Yes, within a stream** |
| **Google `t_start`**, across streams | audio clock | each stream after the first is off by its own constant: −0.9 to −58.5 s | **No.** See findings 2.2 and 2.3 |

## 2. Findings

### 2.1 The chunk counter is not a clock

At `TIMESLICE_MS = 20`, Chromium delivers a chunk about every 59 ms (13,000
chunks for 780 s of audio). Any code that turns a chunk index into time with
`× TIMESLICE_MS` is wrong by a factor of three. Nothing on `development_main`
does this today (checked); #663's design proposed it.

### 2.2 WebM rollovers join mid-Cluster and can lose speech (production bug, #735)

MediaRecorder writes a Cluster every ~120 ms (two 60 ms Opus blocks) and
delivers a chunk every ~59 ms, so chunk boundaries alternate between just
before a Cluster and between its two blocks. The adapter starts a new stream
with `init + the current chunk`, so about half of all rollovers begin partway
into a Cluster.

Controlled test on one recording: a control stream decodes the whole file
and gives every phrase a time on the recording's media clock. Each join point
then gets two fresh streams, one at the chunk boundary (what the adapter
does) and one at the next Cluster start. Both are scored against the same
control, so the rows below are comparable.

| Join at | Joins | Joins that lost speech | Clock error of the rest |
|---|---|---|---|
| chunk boundary just before a Cluster | 10 | 0 | 0.00 s |
| chunk boundary between a Cluster's blocks | 10 | **3**: one phrase each in two (stream clock then **−6.5 s**), all 7 phrases in the window in the third | −0.1 to −0.2 s |
| next Cluster start | 20 | 0 | −0.08 to +0.02 s |

End to end, the 13-minute run's first rollover **dropped 12 consecutive
phrases (~48 s) from the transcript** and stamped the rest of that stream
58.5 s early. The short runs show the same pattern: 50–60 of 60 phrases
transcribed, with per-stream jumps of −10 and −11 s.

### 2.3 Wall-clock stream offsets carry a per-session start-up error (production bug, #735)

#731 stamps each new stream with `arrival of its first chunk − session_start`.
In every run, the first second of audio reached the adapter as one burst,
2.3–8.7 s after it was recorded. One cause is in production code:
`GoogleSTTAdapter._ensure_client()` blocks the event loop for about 3 s the
first time a process uses it. Every stream after the first is then early by
roughly that delay, for the rest of the session. Measured, excluding the
mid-Cluster losses: per-stream errors of −0.9, −1.1, −1.6, −2.3 and −4.4 s,
each constant within its session.

#731 still fixed what it set out to fix: the 280 s jump per rollover is gone.
But a wall clock is the wrong base, and this spike can't say how large the
start-up error is in production.

## 3. Decision

#665 offered three options:

1. **A cumulative offset plus a chunk-counter clock.** **Rejected as stated.**
   The counter isn't a clock (2.1). Replace both halves with the audio clock
   the stream already carries.
2. **Carry the speaker index in-band**, so no clock comparison is needed.
   **Not needed.** With one STT stream, Google returns words, not chunks, so a
   word can only be tied to an in-band marker through time, which is a clock
   comparison anyway.
3. **Keep one STT stream per mic** and solve starvation another way. Still
   possible, but it pays STT per mic and doesn't remove the rollover defects,
   which affect every stream.

**Recommendation: option 1 with the audio clock throughout.**

- **STT side (#735, needed regardless of O-09):**
  - Start every new WebM stream at a Cluster boundary.
  - Take its `offset_s` from that Cluster's Timecode (LINEAR16: bytes fed ÷
    (rate × 2)).
  - Create the Google client off the event loop.

  Google's `t_start` is then on the audio clock to within ~0.2 s, a constant
  that can be calibrated out.
- **Gate side (O-09):** stamp speaker transitions in AudioContext time
  (`currentFrame / sampleRate`) from the same `AudioContext` the recorder
  uses. That is the clock the Cluster timecodes follow (constant 0.06 s).
  Send transitions as control frames carrying that audio time, never their
  arrival time.
- **Attribution:** compare `t_start` with transitions on that one clock.
  Within a stream, 97.0 % of words land within 300 ms after a constant
  offset. Calibrate the ≈0.2 s word-vs-energy offset as a constant, and
  measure it again on real voices before relying on it.

**O-09 should wait for #735.** Until a stream's offset comes from the audio,
any attribution can be off by whole seconds after the first rollover, whatever
the gate does.

## 4. Multi-channel hardware (D-2)

**Not run yet.** It needs a Scarlett 2i2 or Zoom H6.
`spike-audio-clock/channels.html` is a one-page check: pick the device, ask
for N channels, speak into one mic at a time, and screenshot the per-channel
meters. Until it runs, O-09's AC-1 and AC-2 stay blocked, as #665 says.

## 5. What this spike did not settle

- **Production network jitter.** Everything here ran over loopback. With the
  recommendation, arrival time no longer matters for attribution, so jitter
  only delays decisions; it doesn't move them.
- **Real voices and real rooms.** The markers are TTS in silence. The
  ≈0.2 s word-vs-energy offset and the RMS threshold need checking on real
  speech with cross-talk and bleed. #663's hold-starvation bug (#665 review
  finding 4) is about bleed and isn't exercised here.
- **The first-stream start-up stall in production** (`_ensure_client`, ~3 s)
  was measured in isolation, not on Cloud Run.

## 6. Cost

About 50 minutes of STT v2 audio in total (runs and joins), well under the
plan's < $5.

## Reproduce

```bash
cd spike-audio-clock && source ../.venv/bin/activate
python make_script.py --minutes 13 --out out/long
python make_script.py --minutes 4  --out out/short
./run_all.sh 5                       # ~35 min of real-time audio
python analyze.py out/long/script.json out/runs/run-real280.json   # needs the
python analyze.py out/short/script.json out/runs/run-short30-*.json # .server.log files
python clusters.py out/runs/short30-5.webm out/runs/run-short30-5.json
python experiments/join_alignment.py out/runs/short30-5.webm \
    out/runs/run-short30-5.json 10 0    # 0 = even chunks, 1 = odd
```
