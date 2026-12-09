# Implementation Plan: Settle the audio clock before O-09's energy gate (#665)

**Status:** Approved (2026-12-08); Part A done (#731, PR #732); Part B done (spike PR) <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-08
**Target Environment:** Spike: local machine plus the real Google STT v2 API (project `zorven-503517`). The fix in Part A ships to `oia` on Cloud Run.

> Development on this story may not begin until Status = Approved.

> **How this plan was written.** The `zorven-implementation-plan` skill's
> template and reference files are still missing. This plan uses the same
> structure as the approved #719, #723 and #725 plans.

## 1. What #665 asks, and what has changed since it was filed

#665 (filed 2026-10-02) asks one question before O-09 (energy-gated speaker
detection) is built again: **when one STT stream carries audio from several
mics, how do we know which mic was open when a given word was spoken?** It
names two defects that make this unanswerable. I checked both against
`development_main` at `0331718c`:

| #665 says | Today | Consequence |
|---|---|---|
| **Defect 1:** `offset_s` does not accumulate across STT rollovers (`app/providers/stt.py`) | **Still there.** `GoogleSTTAdapter` passes `offset_s=elapsed`, where `elapsed` is measured from `stream_start`, and `stream_start` is reset at every rollover (`stt.py:295`, `:351`). The third stream gets ≈280 s again instead of ≈560 s. No test covers rollover offsets. | **This is a production bug today, independent of O-09.** See §2. |
| **Defect 2:** transitions stamped with arrival time (`app/api/ws.py:1809`) | **Not on `development_main`.** That code was in #663's branch. PR #663 was closed unmerged, so `audio_epoch`, `speaker_timeline.py` and `energy-gate.ts` don't exist on the main line. They can still be retrieved from #663's head commit `0185c992`. | Not a live bug. It stays a question for the spike's design. |

Today each mic gets its own STT stream (O-03's `stream_index` routing in
`ws.py`), so speaker attribution needs no clock comparison yet. The clock
question only arises once O-09 puts several mics into one stream.

## 2. Why Part A (the offset fix) can't wait for the spike

Past the second rollover (about 9½ minutes into a meeting at
`stream_limit_s=280`), every transcript line gets a `t_start`/`t_end` that is
about 280 s too early, and the error grows by 280 s at each later rollover.
Those timestamps are used in several places:

- **T2/T3 transcripts**, which are legal records for contracts. Their line
  times are wrong after about ten minutes.
- **Evidence references** on extracted fields (`evidence_assembler.py:472-489`,
  `conflict_helpers.py:19`): "jump to source" lands minutes before the quote.
- **Evidence matching** (`field_extractor.py:797-800`) picks the transcript
  line nearest the model's cited `t_start`. Once lines from different streams
  share overlapping times, two different moments can look equally near, so a
  citation can attach to the wrong line.

The spike also depends on this fix. Its main measurement (how far `t_start`
drifts from an audio-derived clock across rollovers) means nothing while
`t_start` jumps back by 280 s at each rollover.

## 3. Scope

### Part A — fix (`fix/665-stt-cumulative-offset`, ships)

- `GoogleSTTAdapter.stream` keeps a running `base_offset_s`. When a rollover
  completes, it adds the elapsed time since the outgoing stream started.
  Every `_stream_worker` gets `offset_s=base_offset_s + elapsed`. This
  applies to both rollover paths: overlap (raw codecs and container) and
  restart-after-time-limit (`stt.py:279-296`).
- The clock stays wall-clock time since the stream started, as today. Whether
  an audio-derived clock is better is the spike's question (Part B), not this
  fix's.
- The deduplication `seen` set (keyed on `(t, text)`) must keep working
  across the 5 s overlap. With correct offsets, both streams' results land at
  the same absolute time, which is what dedup expects. The tests check this.

### Part B — spike (`spike/665-audio-clock`, not deployed)

1. **Harness.** Playwright with Chromium's fake capture device (as
   `e2e/recorder.spec.ts` already does) plays a scripted WAV with known speech
   on known channels at known times into the real recorder. That audio goes
   to a local `oia` with real Google STT. The harness lives in
   `spike-audio-clock/` next to `spike-stt-v2/`, outside CI and deploys.
2. **Measurement.** At least one run long enough to cross two rollovers at
   the real `stream_limit_s=280` (≥ 12 min), plus repeated short runs with
   `stream_limit_s` lowered (e.g. 30 s) to get more rollovers per minute. For
   each scripted utterance, record:
   - the ground-truth time;
   - Google's `t_start` (with the Part A fix);
   - a chunk-counter clock (`n × TIMESLICE_MS`);
   - arrival wall-clock time.

   Report the drift and spread of each clock against ground truth, and
   whether they stay within the 300 ms hold.
3. **Decision**, with the measurements behind it, between #665's three
   options:
   - a cumulative offset plus a chunk-counter clock;
   - carrying the speaker index inside the audio stream, so no clock
     comparison is needed;
   - keeping one STT stream per mic and fixing starvation another way.
4. **Multi-channel hardware verdict:** whether `getUserMedia({channelCount: N})`
   works on real hardware (Scarlett 2i2, Zoom H6). This needs the physical
   devices. See D-2.

The output is `docs/spikes/O-09-audio-clock-note.md`, in the A-01/A-02 format
(environment, question, results table, verdict), plus the harness code.

### What this does not deliver

- **O-09 itself.** No energy gate and no speaker timeline land on the main
  line. The spike recommends a design; O-09's re-implementation is a separate
  story.
- **Defect 2 is not fixed**, because it isn't on `development_main`.
- **The #663 energy-gate hold-starvation bug** (review finding 4) is not
  fixed. If the spike reuses `energy-gate.ts`, it fixes it in the spike copy
  only.
- **Already-stored transcripts are not corrected.** Meetings longer than
  about 9½ minutes that were already processed keep their wrong timestamps.
  See A-4.

## 4. Assumptions

1. **A-1** Google STT v2 word offsets restart at 0 for each new streaming
   request, so the adapter has to supply the base. This is what the existing
   `_timestamps(result, alt, offset_s)` already assumes. Part A's integration
   test confirms it against the live API.
2. **A-2** Wall-clock time since a stream started is close to its audio time,
   because the browser sends audio in real time. The error that is left is
   what the spike measures. The fix doesn't make it worse.
3. **A-3** Application Default Credentials on this machine can call STT v2 in
   `zorven-503517`. A-01 did this from the same machine, and the ADC file is
   present.
4. **A-4** Only rollover boundaries are affected. A meeting shorter than
   about 9½ minutes has correct timestamps today. I haven't counted how many
   stored sessions are longer. That would need a read-only query against the
   production DB; I'll only run it if you ask.

## 5. Decisions needing your call

- **D-1 Split the fix from the spike.** *Recommended: yes.* File Part A as its
  own bug issue, fix it on its own branch and PR first, then do the spike on
  the fixed code. It's a production timestamp bug in legal records and
  shouldn't wait behind a timeboxed spike. The alternative is to fix it inside
  the spike branch, which would ship nothing until the spike ends.
- **D-2 The hardware verdict (step 4).** *Recommended: you run it.* I can't
  plug in a Scarlett 2i2 or Zoom H6. I'll write a one-page browser check (open
  the device with `channelCount: N`, report the delivered `channelCount` and
  per-channel RMS), and you run it on whichever devices you have. If you have
  neither, the note records step 4 as not run, and AC-1 and AC-2 of O-09 stay
  blocked.
- **D-3 Timebox.** *Recommended: 2 working days* for Part B after Part A
  merges. If the measurement isn't conclusive by then, the note records what
  was measured and what's still open, rather than the spike running on.
- **D-4 Shortened rollovers for repeat runs.** *Recommended: yes*, as long as
  at least one run uses the real 280 s limit. The short runs exercise the same
  code path more often for less STT spend. The real-limit run guards against
  Google behaving differently near its ~300 s cap.

## 6. Testing

### 6.1 Unit (Part A)

None on their own. The offset logic only matters against a real stream, and
under the no-mocks rule a fake STT client would test the fake. The
arithmetic is covered by 6.3.

### 6.2 Property (Part A)

None. Hypothesis has nothing to generate here that 6.3's real runs don't
already cover.

### 6.3 Integration (Part A), `@pytest.mark.integration`, real Google STT v2

- **Three streams, rising offsets:** drive `GoogleSTTAdapter` with
  `stream_limit_s=10` on the A-01 TTS fixture (69.6 s, 16 kHz LINEAR16) for at
  least three rollovers. Assert that final results' `t_start` never decreases
  by more than the overlap, and that the last result sits within a few
  seconds of the fixture's audio length. This fails on `development_main`
  today, so the test is written before the fix.
- **Container codec:** the same check with a WebM/Opus encoding of the
  fixture, because the container rollover path re-sends the init segment and
  has its own `offset_s` site.
- **No duplicates across the overlap:** no `(text, t_start)` pair is emitted
  twice around a rollover.
- These tests skip when ADC is absent. They fail rather than skip when
  `OIA_TEST_GOOGLE_STT` is set, the same pattern as `OIA_TEST_KAFKA`.

Whether CI can run them depends on CI having STT credentials. I'll check the
workflow, and if it doesn't have them I'll say so in the PR rather than leave
a test that silently never runs.

### 6.4 E2E

- **Part A:** none beyond 6.3. The fix sits below the socket layer.
- **Part B:** the harness *is* an e2e run (real browser, real recorder, real
  `oia`, real STT), but it's spike tooling and stays out of CI.

## 7. GCP cost

No new infrastructure. Google STT v2 is billed per minute of audio, about
$0.016/min for the standard model. That's from memory, not checked with
`gcloud`, because the skill's cost reference is missing; I'll confirm on the
pricing page before running.

| Item | Audio | Estimate |
|---|---|---|
| Part A integration tests (per run, both codecs) | ~2.5 min | ~$0.04 |
| Part B: one real-limit run (≥ 12 min) | 12–15 min | ~$0.25 |
| Part B: ~20 short repeat runs | ~25 min | ~$0.40 |
| **Total, including reruns** | | **< $5** |

Part A doesn't change the `oia` Cloud Run cost.

## 8. Git workflow

- **Part A:** branch `fix/<new-issue>-stt-cumulative-offset` from
  `development_main`, PR into `development_main`, `Closes` the new issue and
  references #665. The service uses `black>=24`.
- **Part B:** branch `spike/665-audio-clock` from `development_main` after
  Part A merges. PR into `development_main` contains only
  `spike-audio-clock/` and `docs/spikes/O-09-audio-clock-note.md`, and
  `Closes #665`.
- **Deploy:** Part A ships with the next `oia` deploy. No migration and no
  config change. Part B doesn't deploy.
