# Implementation Plan: OIA close-out (#744, #746, #748, #750, #751)

**Status:** Approved <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-12
**Target Environment:** GCP: `onboarding-intelligence-agent-svc` and the frontend, both on Cloud Run

> Development may not begin until Status = Approved.

> **How this plan was written.** The `zorven-implementation-plan` skill's
> template and reference files are still missing. Structure as the approved
> #733–#738 plans. **Close-out rule:** no new issues. Review findings are fixed
> in the same PR, or listed in its description.

## 1. Scope: the last five open OIA issues, in two PRs

| PR | Issues | Area |
|---|---|---|
| **A · OIA service** | #746, #748, #744, plus the flaky property test | `app/providers/stt.py`, `app/api/ws.py`, `app/logic/watchdog.py`, tests |
| **B · frontend** | #750, #751 | recorder hooks, `RecorderControl` |

The two PRs are independent: either can merge first. B sends the recorder's
real codec, which the server already accepts.

## 2. PR A: OIA service

### 2.1 #746: times restart at 0 after recovery, and the reconnect join

**Verified:** after a RECORD_ONLY recovery, `_stt_loop` restarts STT on the
recorder's audio **mid-stream**, without its WebM init segment. So does a
reconnected socket. Today the adapter's first worker sends those headerless
bytes to Google anyway. What happens next depends on Google: an error, or no
results and a 30 s stall.

**Fix:** in `_stream_with_rollover`, for WebM only, if the first bytes are not
an EBML header (`webm.EBML_ID`), don't open a stream. Raise
`STTUnavailable(resync=True)` straight away. `ws.py` now sends `resync` (#747),
the browser restarts its recorder, and the new `start` carries the right
origin (#749). That handles both recovery and reconnect, gives correct times,
and doesn't depend on how Google reacts to bad input. No join-point
arithmetic is needed. LINEAR16 is unchanged.

### 2.2 #748: multi-mic resync when only one stream ended

**Verified:** `ws.py` ~1630: a `start` arriving while *any* stream task is
still running is ignored (`all_done` is False). But the browser's
`restartAudio()` restarted **every** recorder.

**Fix:** a `start` that arrives while streams exist and **at least one has
ended** stops the rest (end-of-audio, then cancel), cleans up, and goes ahead
with the new origin for every stream. A `start` while **all** are still
running is still ignored as a duplicate, as now.

### 2.3 #744: watchdog tests

- `_scan_and_close` gains `pattern: str = SESSION_PATTERN`, so production
  behaviour is unchanged. The tests pass `oia:v1:<their-tenant>:session:*`, so
  a sweep can no longer touch another tenant's session on a shared Redis.
- **No mocks:** a real `BackendClient` against a local HTTP stub (the
  `django_stub` pattern from `test_ws_handshake.py`), and a real
  `EventEmitter` on a Kafka-disabled producer (as `app/main.py` builds it).
  Assertions are on the requests the stub actually received.

### 2.4 Flaky property test

`tests/property/test_video_invariants.py::test_reduction_ratio_bounds` failed
in 2 of about 10 full runs and passes on its own. It has no `deadline=None`.
Hypothesis's default 200 ms deadline under a loaded suite is the likely cause.
**Fix:** `deadline=None`. Confirmed by 10 full-suite-order runs, not 1.

## 3. PR B: frontend

### 3.1 #750: the codec sent in `start`

`RecorderControl` sends the hook's actual `mimeType` instead of hard-coded
WebM, in both the first start and the restart listener.

### 3.2 #751: recorder robustness

1. **`start` after a failed record:** `start()` returns whether it reached
   `recording`, and `begin()` sends `start` only if it did.
2. **The last chunk on restart:**
   - single-mic: bump `generationRef` in the old recorder's `onstop`, after
     its final flush, not before;
   - multi-mic: add the same generation guard, so the old recorders' final
     chunks are pushed **before** the restart listener sends `start`. The
     listener fires after the old recorders have stopped and flushed.
3. **The audio clock stalls:** resume the `AudioContext` on
   `onstatechange` → `suspended`/`interrupted` while recording.

## 4. Assumptions

1. **A-1** MediaRecorder's first chunk always starts with the EBML header.
   This is true of the fixture, and #735 relied on it.
2. **A-2** For WebM, a mid-stream join without a resync is never wanted,
   since times would be off by the unknown media position.

## 5. Decisions needing your call

- **D-1 Two PRs (service and frontend) rather than five.** *Recommended.*
- **D-2 One code-review round per PR.** Findings are fixed in the same PR or
  listed in its description; no new issues. *Recommended.*

## 6. Testing (no mocks)

- **#746:** real socket. Headerless WebM after a recovery or reconnect
  produces a `resync` frame within 1 s, with no Google stream opened.
  This fails today.
- **#748:** real socket, two streams. End one, send `start` with origin 42.
  Both streams restart, and their finals land at +42. Fails today, because
  the `start` is ignored.
- **#744:** watchdog tests against the HTTP stub. A session from another
  tenant present in Redis is untouched afterwards.
- **#750 / #751:** Jest with the existing platform fakes. Ogg is sent as Ogg;
  a denied mic sends no `start`; the old recorder's last chunk is kept, and
  precedes the new `start`; a suspended context is resumed.
- **Whole service:** full OIA suite and full Jest, with only the 8 known spaCy
  failures allowed.
- **Then the manual live check you run** (§5.4 of the #738 plan). It's the
  only test of the browser recorder path, and the last step before
  `development_main` goes to `main`.

## 7. GCP cost

None.

## 8. Git workflow

PR A on `fix/oia-closeout`, and PR B on `fix/oia-closeout-frontend`, both from
`development_main`. They close #744/#746/#748 and #750/#751 respectively.

## 9. Implementation notes (after approval)

- **#746, where the check sits.** In `GoogleSTTAdapter.stream()`, ahead of
  `before_call()`, not inside `_stream_with_rollover`: a mid-recorder join
  isn't Google's failure, so it must neither count against the breaker nor
  use up a half-open trial. WebM audio that ends before any byte opens no
  stream at all (a #748 teardown ends idle streams that way).
- **PR B, ordering made strict.** With #746 the server needs a new stream's
  first bytes to be a WebM header. The browser sent each chunk when its
  asynchronous `blob.arrayBuffer()` finished, and the restart's `start`
  synchronously, so an old chunk could follow the new `start` and trigger
  another resync, in a loop. `RecorderControl` now sends audio and `start`
  through one ordered queue; the hooks start the new recorders only after
  the old ones' `stop` events (their last chunks queued) and call the
  restart listener in the same task as the new `start()` calls.
- **Property test:** `deadline=None` on all four tests in the file; they all
  encode the same PNG frames.
