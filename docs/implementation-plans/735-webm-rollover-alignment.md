# Implementation Plan: WebM STT rollovers lose speech and mis-stamp timestamps (#735)

**Status:** Approved (2026-12-09) <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-09
**Target Environment:** GCP — Production (`oia` on Cloud Run)

> Development on this story may not begin until Status = Approved.

> **How this plan was written.** The `zorven-implementation-plan` skill's
> template and reference files are still missing. This plan uses the same
> structure as the approved #719, #723, #725 and #665 plans.

## 1. Problem

Measured by the #665 spike (`docs/spikes/O-09-audio-clock-note.md` §2.2–2.3).
WebM/Opus is the live-meeting path (Chrome and Edge, and Firefox, which also
picks `audio/webm;codecs=opus` first from `OPUS_MIME_TYPES`).

1. **Speech lost at rollover.** `GoogleSTTAdapter._stream_with_rollover`
   starts the incoming Google stream with `init_segment + <the current
   chunk>`. MediaRecorder writes a Cluster every ~120 ms (two 60 ms Opus
   blocks) and delivers a chunk every ~59 ms, so about half of all rollovers
   begin between a Cluster's two blocks. In 3 of 10 such joins Google lost
   speech: one phrase, or a whole 30 s window, and the stream's times then ran
   6.5 s early. In 20 of 20 Cluster-aligned joins nothing was lost. In a
   13-minute end-to-end run, one rollover dropped ~48 s of speech from the
   transcript.
2. **Wall-clock offsets.** Since #731, each stream's `offset_s` is when its
   first chunk *arrived*, minus when the session started. Any delay at the
   start (the first second of audio arrived 2.3–8.7 s late in every run) puts
   every later stream early by that delay for the rest of the meeting
   (measured −0.9 to −4.4 s).
3. **The Google client blocks the event loop on first use.** Measured here:
   importing `google.cloud.speech_v2` takes 3.75 s and constructing
   `SpeechAsyncClient` another 3.7 s, both synchronous inside
   `_ensure_client()`. During that time every socket on the instance stalls,
   which is one cause of the start-up burst in (2).

## 2. Scope

All in `onboarding-intelligence-agent-svc/app/providers/stt.py`, plus
`app/main.py` for warming the client.

### 2.1 Track Clusters as audio arrives (WebM only)

A small `WebMClusterTracker` that the adapter feeds every chunk:

- It keeps a byte buffer starting at the most recent Cluster start, and that
  Cluster's **Timecode** (ms, MediaRecorder's own audio clock).
- It finds Cluster starts the way `spike-audio-clock/clusters.py` does: the
  Cluster ID counts only if a Timecode element immediately follows it, and the
  search spans chunk boundaries, so an ID split across two chunks is still
  found.
- It also spots a new **EBML header** (`1A 45 DF A3`), which is what the
  stream contains when the browser's `restartAudio()` starts a new
  MediaRecorder on the same socket. It re-captures the init segment and
  carries a timecode base forward, because the new recorder's timecodes start
  again at 0.

### 2.2 Start every new stream at a Cluster boundary

On all three rollover paths (overlap start, container rollover, restart after
the time limit), the new stream is fed `init_segment + <bytes from the last
Cluster start up to now>`, not `init + current chunk`. That re-sends up to
~120 ms of audio the outgoing stream already has, which falls inside the 5 s
overlap and is removed by the existing cross-stream dedup (#731).

### 2.3 Take offsets from the audio, not the wall clock

- **WebM:** a stream's `offset_s` = base + the Timecode of the Cluster it
  starts at.
- **LINEAR16:** `offset_s` = bytes fed before the stream started ÷
  (sample_rate × 2).
- **OGG/Opus:** unchanged: it keeps #731's wall-clock offset and
  chunk-aligned join. See D-1.

`session_start` and the wall-clock offset are removed for WebM and LINEAR16.
`stream_start` stays: when to roll over is still a wall-clock decision.

### 2.4 Don't block the loop creating the client

`_ensure_client()` becomes async and builds the client with
`asyncio.to_thread` (import plus construction). An `asyncio.Lock` stops two
first streams from building two clients. `app/main.py` lifespan starts a
background warm-up, so the first meeting on a new instance usually finds the
client ready. Startup and `/health` don't wait for it (D-2).

### What this does not deliver

- **Already-stored transcripts** keep their timestamps.
- **Socket resyncs.** `ws.py`'s `stt_offset_s` (the offset carried across a
  reconnect) is still wall-clock. After a reconnect the browser may restart
  its recorder, so the server has no audio clock spanning both sockets
  without the browser sending one. Filed as a follow-up (D-3).
- **#734** (the reconnect loop when Google refuses a stream) is separate,
  though it touches the same loop. Not fixed here.
- **O-09** stays blocked on its hardware check (#665 D-2).

## 3. Assumptions

1. **A-1** MediaRecorder's Cluster Timecodes are on the recording's audio
   clock. Measured in #665: a constant 0.06 s from the AudioContext clock,
   no drift over 13 min.
2. **A-2** Google's word offsets in a stream that starts at a Cluster are
   relative to that Cluster's first block. Measured in #665: 20/20 aligned
   joins scored −0.08 to +0.02 s against a control stream.
3. **A-3** `restartAudio()` sends its new recorder's bytes over the same
   socket, starting with a fresh EBML header. I'll confirm this in
   `RecorderControl.tsx` before relying on it; if it doesn't, §2.1's header
   handling is harmless.
4. **A-4** The ~7 s client start-up cost measured on this Mac is about the
   same on Cloud Run. Not measured there.

## 4. Decisions needing your call

- **D-1 OGG/Opus.** *Recommended: leave it on today's behaviour.* OGG has no
  Clusters (it has pages with granule positions). The recorder only falls
  back to OGG when WebM isn't supported, which no current desktop browser
  does. Supporting it properly is a separate parser; I'll note it in the code
  and the PR.
- **D-2 Client warm-up.** *Recommended: warm in the background at startup,
  without blocking startup or `/health`.* The alternative, blocking startup
  until the client is built, adds ~7 s to every cold start, and the health
  probe has a 2 s budget (service CLAUDE.md).
- **D-3 Resync offsets.** *Recommended: file a follow-up issue* rather than
  widen this one. A correct fix needs the browser to send its audio clock with
  `start`, which is a frontend and protocol change.

## 5. Testing

### 5.1 Unit (no network)

`WebMClusterTracker`, fed real WebM bytes made by ffmpeg from the existing
two-speaker WAV fixture with `-cluster_time_limit 120` and cut into chunks
that split Clusters, as MediaRecorder's do:

- finds every Cluster and its Timecode, matching a whole-file EBML walk;
- finds a Cluster ID split across two chunks;
- ignores Cluster-ID bytes inside an Opus payload (a synthetic block carrying
  the ID with no Timecode after it);
- after a second EBML header, re-captures the init segment and keeps
  timecodes rising;
- `join_bytes()` always starts at a Cluster ID.

### 5.2 Property (Hypothesis)

For any way of cutting the fixture's bytes into chunks (random cut points,
1 to 2,000 bytes), the tracker reports the same Clusters and Timecodes as a
whole-file walk. This is the chunk-boundary invariant the bug lived in.

### 5.3 Integration (real Google STT v2; local only, CI has no credentials)

Added to `tests/integration/test_stt_rollover_live.py`:

- **No speech lost at rollover:** the WebM fixture, cut so that rollovers
  land mid-Cluster, with `stream_limit_s=10` (four or more rollovers). Every
  phrase a single control stream hears must also be heard by the rolling
  adapter. On `development_main` this should fail on some cuts, so I'll run
  it there first to prove it can fail.
- **Offsets come from the audio:** each `stt_worker_stream_opened` offset
  equals the Timecode of a Cluster to within 1 ms. Then, with an artificial
  3 s stall before the first chunk (the start-up burst), the last line still
  ends within 1 s of the recording's end. This fails with wall-clock offsets.
- **Client warm-up:** the first `stream()` call no longer blocks the loop. A
  concurrent `asyncio.sleep(0.05)` ticker keeps ticking within 200 ms while
  the client is built in a fresh process.
- The existing LINEAR16 and WebM timeline tests and the dedup test stay and
  must still pass.

### 5.4 E2E

The #665 harness (`spike-audio-clock/run_all.sh`) re-run against the fix: one
13-minute run at 280 s and five 4-minute runs at 30 s. Pass if no run loses a
phrase the control hears, and per-stream offsets agree within 0.3 s of each
other. It stays out of CI, as in #665.

## 6. GCP cost

No new infrastructure. Test STT audio: the integration tests use about
2 minutes per run; the e2e re-run about 35 minutes. Under $2 at the rate used
for #665. The `oia` Cloud Run cost doesn't change; the warm-up moves work
earlier rather than adding any.

## 7. Git workflow

Branch `fix/735-webm-rollover-alignment` from `development_main`, PR into
`development_main`, `Closes #735`. The service uses `black>=24`. Ships with
the next `oia` deploy: no migration, no config change.
