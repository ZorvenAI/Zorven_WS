# Implementation Plan: A failing WebM STT stream is restarted on every audio chunk (#734)

**Status:** Approved <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-10
**Target Environment:** GCP — Production (`onboarding-intelligence-agent-svc` on Cloud Run)

> Development on this story may not begin until Status = Approved.

> **How this plan was written.** The `zorven-implementation-plan` skill's
> template and reference files are still missing. This plan uses the same
> structure as the approved #733 plan.

## 1. Problem

`GoogleSTTAdapter._stream_with_rollover` (`app/providers/stt.py:408-418`)
handles a dead worker on a container codec (WebM, OGG) by opening a new
Google stream on the next chunk that has a clean join point:

```python
if container:
    first = opening(chunk, arrived)
    if first is not None:
        logger.info("stt_container_rollover_recovery", ...)
        current_feed, task = start_worker(*first)
        continue
```

That branch exists for a stream Google ended at its time limit, which
recovers. Nothing checks whether the *last* restart got anywhere. When every
new stream fails at once (expired ADC: `ServiceUnavailable: Reauthentication
needed`), each chunk finds the previous worker dead and starts another:

- one new gRPC `streaming_recognize` call per chunk, ~50/s at the browser's
  20 ms timeslice;
- `webm.join()` succeeds on almost every chunk once the init segment is seen,
  so nothing gates it;
- the stale-stream watchdog (`stt.py:480-489`) never fires, because it needs a
  5 s audio gap and the meeting's audio keeps flowing;
- the breaker never sees a failure: `stream()` only records one when
  `_stream_with_rollover` raises, and this branch `continue`s.

So the loop runs for the rest of the meeting, hammering STT and the logs.

Verified in the code:

- `stream()` (`stt.py:247-261`) records a breaker failure for any
  `STTUnavailable` or other exception that escapes the rollover loop. The STT
  breaker opens at 5 failures in 30 s (`config/circuit_breakers.yaml`).
- `_stt_loop` (`app/api/ws.py:390-417`) handles the raise in three ways:
  - `resync=True`: logs and returns, and the browser restarts its recorder;
  - auth failure (`"Reauthentication"` or `"credentials"` in the cause):
    logs at info and stops, with **no** banner and no recovery task;
  - anything else: sets RECORD_ONLY, sends ERR-07, and starts the 60 s
    recovery probe.
- The LINEAR16 path is not affected: a dead worker there raises `resync`
  straight away (`stt.py:437`).

## 2. Scope

### 2.1 A restart budget for container recovery

Add a small `_RecoveryBudget` in `stt.py`. It is a pure object with no I/O,
which is what makes it property-testable. The rollover loop asks it what to
do each time it finds a dead worker:

- **A failed restart** is a worker that died less than `RECOVERY_MIN_LIFE_S`
  (10 s) after it started *and* produced no result. A worker that lived longer
  or transcribed something resets the count. That keeps today's behaviour for
  the case the branch was written for: a stream that ran for minutes and then
  ended.
- **Backoff.** After a failed restart, the next attempt waits 0.5 s, then 1 s,
  then 2 s. Chunks that arrive while it waits are dropped, as the join-wait
  branch already does (`current_feed = asyncio.Queue()`). They were never
  going to be transcribed by a dead stream, and the audio itself is still
  recorded: STT only sees a copy.
- **Give up.** After `MAX_FAILED_RECOVERIES` (3) consecutive failed restarts,
  raise `STTUnavailable("Live transcription interrupted. Recording
  continues.")` **without** `resync`, chained `from` the worker's exception.
  `stream()` then records a breaker failure, and `_stt_loop` takes its
  existing RECORD_ONLY + ERR-07 + recovery-probe path. So with Google down,
  the adapter makes at most 4 calls over about 3.5 s, not ~50 a second.
- One `stt_container_recovery_gave_up` warning carrying the attempt count and
  the error type, never its message. Each restart keeps its existing info line.

The overlap hand-over branch (`stt.py:388-406`) is unchanged. It promotes an
already-running stream and opens nothing new.

### What this does not deliver

- **Expired credentials still show no banner.** The adapter stops hammering,
  but `_stt_loop` still treats an auth cause as "log and stop", so the
  operator gets no ERR-07. Whether it should is D-3.
- **A socket-level resync loop is not addressed.** If something raises
  `resync` repeatedly, the browser restarts its recorder each time. That is
  outside this adapter and is not what #734 reports.
- **#738** (wall-clock offsets across a resync) is separate.

## 3. Assumptions

1. **A-1** A worker that fails on auth dies in well under 10 s. The issue
   measured ~10 restarts a second in its test. To confirm during
   implementation.
2. **A-2** A bogus service-account key passed as `credentials_path` makes
   real Google calls fail inside the worker (token refresh → `invalid_grant`),
   not in `_ensure_client`. Building the credentials object needs no network.
   To confirm during implementation; if it's wrong, the tests in §5.3 need
   another way to get a genuine failure, and I'll come back to you.
3. **A-3** Nothing relies on the recovery branch retrying without limit
   (verified: it is the only caller of `start_worker` outside the scheduled
   rollover).

## 4. Decisions needing your call

- **D-1 The limits.** *Recommended: 3 failed restarts, 0.5 / 1 / 2 s backoff,
  "failed" meaning it died within 10 s with no result.* That rides out about
  3.5 s of a Google blip without dropping the session to RECORD_ONLY, then
  gives up. Without backoff, all three attempts would be spent in about 60 ms
  of chunks.
- **D-2 How to give up.** *Recommended: a non-resync `STTUnavailable`.* It is
  what engages the breaker, the banner and the 60 s recovery probe. A
  `resync` instead would have the browser restart its recorder and open a
  fresh stream, which is the same loop one level up.
- **D-3 Auth failures and the banner.** *Recommended: leave `ws.py` as it is
  in this PR and file a follow-up.* The silent auth branch came with #696
  without a stated reason, and changing what operators see is a separate
  decision from stopping the hammering. If you'd rather have expired
  credentials show ERR-07 too, it's a two-line change here.

## 5. Testing

No mocks. A genuine Google failure comes from a bogus service-account key
(A-2); WebM comes from the existing `tests/fixtures/mediarecorder_20s.webm`,
so ffmpeg is not needed.

### 5.1 Unit (`tests/test_stt_recovery_budget.py`)

`_RecoveryBudget` on its own, with explicit timestamps:

- three quick deaths with no result → backoff 0.5, 1, 2, then give up;
- a death after 10 s, or after a result, resets the count;
- a restart asked for before the backoff has passed is refused.

### 5.2 Property (same file, hypothesis)

For any sequence of worker lifetimes and result flags:

- the number of restarts between two resets never exceeds
  `MAX_FAILED_RECOVERIES`;
- the budget gives up exactly when the last `MAX_FAILED_RECOVERIES + 1`
  workers all died quickly with no result.

### 5.3 Integration (`tests/integration/test_stt_recovery_live.py`)

Real Google, real gRPC, with the bogus key:

- **Bounded:** stream the WebM fixture paced at 20 ms per chunk.
  `stream()` raises `STTUnavailable` with `resync=False` within 5 s, after at
  most 4 worker starts, and the breaker has one recorded failure. Run it
  against the current code first to show it fails: today it restarts on every
  chunk until the audio ends.
- **Unchanged:** with real ADC, the existing
  `test_webm_opus_timestamps_keep_rising_across_rollovers` still passes, so
  real rollovers recover as before. It skips without ADC, and fails if
  `OIA_TEST_GOOGLE_STT` is set and ADC is missing.

### 5.4 E2E

Not applicable as a new test. The WebSocket RECORD_ONLY path this raise
feeds is already covered by the existing degraded-mode socket tests (F-06),
which must still pass.

## 6. GCP cost

None. It reduces STT calls during an outage.

## 7. Git workflow

Branch `fix/734-stt-restart-backoff` from `development_main`, PR into
`development_main`, `Closes #734`. Service `black>=24`, `flake8`, `mypy app/`.
Ships with the next `onboarding-intelligence-agent-svc` deploy; no config or
schema change.
