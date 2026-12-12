# Implementation Plan: STT offsets across a resync are still wall-clock (#738)

**Status:** Approved <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-12
**Target Environment:** GCP: `onboarding-intelligence-agent-svc` and the frontend, both on Cloud Run

> Development on this story may not begin until Status = Approved.

> **How this plan was written.** The `zorven-implementation-plan` skill's
> template and reference files are still missing. This plan uses the same
> structure as the approved #733, #734 and #737 plans.

## 1. Problem

Within one STT stream, #735 takes timestamps from the audio itself (WebM
Cluster Timecodes). Whenever a **new MediaRecorder** starts, its Timecodes
start again at 0. The server then adds an offset to place the new stream on
the recording's timeline. That offset is wrong in two of the three ways a
`start` frame arrives.

| How `start` arrives | Offset added today (`ws.py`) | Right value |
|---|---|---|
| First `start` of the recording | 0 | ~0 ✓ |
| **Resync, same socket.** The server sends `resync`; `RecorderControl` calls `restartAudio()` (new MediaRecorder, same mic stream) and sends `start` again | wall-clock time the previous STT stream ran (`ws.py:1620-1626`) | recording time at which the new recorder started |
| **Reconnect, new socket.** `useLiveSocket` replays the cached `start` frame (#662) | **0**: `stt_state` is created per socket (`ws.py:2144`), so the accumulated offset is gone | recording time at which the *current* recorder started |

Verified in the code:

- **The resync case is off by the wall-clock gap.** The browser's start-up,
  the round trip and a stalled tab all count, but none of it is audio.
  #665 measured up to 8.7 s of start-up alone.
- **The reconnect case is worse than the issue says.** The offset is 0, so
  timestamps after a reconnect start over from the recording's beginning
  whenever the recorder was restarted, which a resync does.
- **The browser already has the right clock.** Both recorder hooks compute
  `readElapsed()` from `AudioContext.currentTime` (FR-REC-02: it stops when
  the audio stops, never wall-clock). `restartAudio()` keeps the same stream
  and `AudioContext`, so the clock carries on across restarts. Recording time
  0 is set when the first recorder starts (`useMeetingRecorder.ts:228`).

## 2. Scope

### 2.1 Protocol: the `start` frame says where its recorder begins

- `StartFrame` gets an optional `recorder_origin_s: float`: the recording
  time, by the browser's audio clock, at which the MediaRecorder now sending
  audio started (its Timecode 0). It must be `>= 0`, finite, and no more than
  24 h, so a garbage value is rejected rather than shifting a transcript.
- **Server** (`ws.py`, start handler): when it's present, use it as the
  stream's offset, for single- and multi-mic, in place of the accumulated
  wall-clock value. When it's absent (an old client during a rolling deploy),
  keep today's behaviour.
- A per-recorder value rather than "elapsed now" is what makes the
  **reconnect** case right. The cached `start` frame is replayed unchanged,
  and the recorder it describes is still the one sending audio, so its origin
  is still correct. A `resync` always sends a new `start`, which also replaces
  the cached one.

### 2.2 Frontend

- Both recorder hooks record `readElapsed()` at the moment each recorder
  starts (`media.start` / `newMedia.start`), and expose it as
  `recorderOriginSeconds`, read through a ref so it is never stale.
- `RecorderControl` adds `recorder_origin_s` to the `start` frame it sends in
  `begin()` and after `restartAudio()` in the resync handler.

### 2.3 Deploy order

`StartFrame` uses `extra="forbid"`, so **a new frontend talking to an old OIA
rejects `start`**, and live transcription doesn't start. So this ships as **two
PRs**: the server change first (it accepts the field and works without it),
then the frontend once the server is deployed (D-1).

### What this does not deliver

- **The recovery path has the same flaw.** After RECORD_ONLY, the recovery
  task restarts STT by calling `_stt_loop` with no offset (`ws.py` ~528), so
  timestamps after a recovery also start from 0. The browser doesn't restart
  its recorder there, so the right value would be its origin plus the media
  time at which the adapter joined. That needs the adapter to report its
  join point. Filed as a follow-up (D-2).
- **Whether the WebM path can resume on a reconnect without a resync.**
  A new socket never receives the recorder's init segment (A-2).

## 3. Assumptions

1. **A-1** Nothing but `RecorderControl` sends `start` with a WebM codec.
   `codec` is fixed to `audio/webm;codecs=opus` there. LINEAR16 clients (tests
   only) don't send the field and keep today's behaviour.
2. **A-2** On a reconnect, the browser's recorder is still running and its
   init segment went to the old socket. The new socket's adapter therefore has
   to wait for a resync before it can join, and that resync sends a new
   `start` with a new origin. To confirm on the live stack. If the adapter
   instead joins mid-stream, then `recorder_origin_s` plus a media-relative
   start is still right, but the adapter's first stream uses `offset_s=0.0`
   (`stt.py:391`), and that would need fixing here.
3. **A-3** The ~1–20 ms between `newMedia.start()` and the first chunk is
   within the transcript's precision.

## 4. Decisions needing your call

- **D-1 Two PRs, server first.** *Recommended.* A single PR would deploy both
  together, and dev auto-deploys each service separately (Watchtower), so the
  frontend could land first and break `start`. The alternative is
  `extra="ignore"` on `StartFrame`, but that loosens a deliberate strictness
  on all its fields.
- **D-2 Recovery-path offset: file it separately.** *Recommended.* It needs
  an adapter change (report the media time at join) and its own live test.
- **D-3 Keep the wall-clock fallback when the field is absent.**
  *Recommended, for one release.* Remove it in a later PR once the frontend
  has shipped.

## 5. Testing

No mocks: the real socket harness (`test_ws_handshake`) with `FakeSTTAdapter`
for the server, and Jest for the frontend.

### 5.1 Unit

- **Server:** `StartFrame` accepts a valid `recorder_origin_s`, and rejects a
  negative, NaN, infinite or over-24 h value.
- **Frontend (Jest):**
  - `begin()` sends `recorder_origin_s` ≈ 0;
  - a resync sends the `readElapsed()` value captured at restart;
  - the reconnect replay carries the latest origin.

### 5.2 Property

`tests/property/test_segment_ordering.py`: for any sequence of resyncs with
non-decreasing origins, emitted finals have non-decreasing `t_start`, and each
equals the origin plus its stream-relative time.

### 5.3 Integration (real socket)

- **Resync on one socket:** `start` with origin 0, audio, then `start` with
  `recorder_origin_s=42.0`. The second stream's finals in Redis are
  `fixture t + 42.0`, whatever wall-clock time passed (the test sleeps between
  the two to prove it). It fails on today's code.
- **Reconnect on a new socket:** a second socket's `start` with
  `recorder_origin_s=42.0` gives `t + 42.0`. Today: `t + 0`.
- **No field:** today's wall-clock behaviour is unchanged.

### 5.4 E2E

The live-stack `session-select` / `review-display` specs are read-only and
unaffected. A manual live check of a resync (`OIA_STT_STREAM_LIMIT_S` set low)
confirms A-2 and that post-resync segment times match the recording player.

## 6. GCP cost

None.

## 7. Git workflow

From `development_main`:
- PR 1, `fix/738-resync-audio-clock` (server): OIA service, `black>=24`,
  flake8, mypy. It doesn't use `Closes`.
- PR 2, `fix/738-frontend-audio-clock` (frontend): ESLint, `tsc`, Jest.
  `Closes #738`. Opened after PR 1 is merged and deployed.
