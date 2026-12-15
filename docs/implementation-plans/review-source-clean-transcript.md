# Implementation Plan: "View source" shows the cleaned transcript (no ticket)

**Status:** Approved (owner, 2026-12-14; D1 and D2 as recommended)
**Date:** 2026-12-14
**Target Environment:** GCP — Production

Development on this story may not begin until Status = Approved.

## 1. User Story

Reported by the owner while testing the review screen (Key Findings):

> When I review the transcript and press "View source", you show me the
> original source transcript, which is not cleaned up and shows repetitions
> from both mics. I want the cleaned transcript shown as the source. The
> original we use only in the case of legal issues. So just store it.

Acceptance criteria (derived; confirm on approval):

1. "View source" on a reviewed field shows the recording's **cleaned**
   transcript (T2, `MeetingRecording.transcript_clean`).
2. The passage the field was taken from is still highlighted and scrolled
   into view.
3. The raw transcript (T1, `MeetingRecording.transcript`) is not sent to the
   browser by "View source".
4. The raw transcript stays stored, unchanged.

## 2. Assumptions

1. **No ticket.** The "no new issues until the next test cycle" rule is still
   in force, so this plan has no issue number and the branch has no ticket id.
2. **Cause, verified in code.** `ProvenanceDrawer.tsx` calls
   `GET /onboarding/recordings/{id}/transcript/`, which returns
   `recording.transcript` (T1). With two mics the same speech is two segments,
   which is the repetition seen. The three-tier transcript plan (line 496)
   already said this drawer should use T2; that part was never built.
3. **T2 is plain text with no timestamps**, verified on recording 85
   (session 6): 163 lines, 82 speaker turns of the form
   `Name (mic label): text`, none carrying a time. The model field also allows
   a list of segments; none is stored today, but the code must accept one.
4. **Evidence is a time span on T1.** `FieldProvenance.source_span` is
   `{recording_id, t_start, t_end}`. So the highlight cannot be done by time
   on T2; it must be found by text.
5. **Text matching works on real data.** Measured read-only on session 6: for
   all 24 evidence spans, the cleaned turn sharing the most words with the raw
   span was a clear winner (best overlap 0.47–1.00, runner-up 0.14–0.55,
   margin never below 0.19).
6. Only the review drawer is in scope. The recordings library player also
   reads T1 (it needs timestamps to seek audio); see §9.
7. No traffic or data-volume change: one extra read of a row already loaded.

## 3. Tech Stack

- Python 3.12 + Django REST Framework (backend), Next.js 15 + TypeScript
  (frontend). No deviation.

## 4. Scope & Non-Goals

In scope:
- A new read-only endpoint that returns the cleaned transcript as speaker
  turns, with the source turn marked.
- `ProvenanceDrawer` uses it and renders turns, not timed segments.

Not in scope:
- Any change to how T1 is captured, stored or retained.
- Any change to the T2 cleaner in OIA (no timestamps added to T2).
- The recordings library player and the signed meeting record.
- Editing transcripts. T2 stays read-only.

## 5. Detailed Design

### 5.1 Data Model / Migrations

None. No migration.

### 5.2 API Contract

`GET /onboarding/recordings/{id}/clean-transcript/?t_start=<float>&t_end=<float>`

Same viewset, queryset and permissions as the existing `transcript` action, so
tenant scoping is unchanged. `t_start`/`t_end` are optional; invalid values
return 400.

```json
{
  "recording_id": "85",
  "available": true,
  "turns": [
    {"speaker": "Name (mic label)", "text": "…", "is_source": false},
    {"speaker": "Name (mic label)", "text": "…", "is_source": true}
  ],
  "source_index": 1
}
```

- `available: false` with `turns: []` when the recording has no cleaned
  transcript. The raw transcript is **not** returned as a fallback (§9, D1).
- `source_index` is `null` when no span was given or no turn matched well
  enough. The response never contains T1 text.

### 5.3 Business Logic / Services

New pure module `apps/onboarding/clean_transcript.py`:

- `split_turns(transcript_clean)` — a string is split on blank lines; each
  turn's speaker is the text before the first `": "` when that prefix is short
  (≤ 80 chars), otherwise the speaker is empty. A list of segment dicts maps
  `speaker_name`/`text` directly.
- `find_source_turn(turns, raw_segments, t_start, t_end)` — takes the T1
  segments inside the span (same ±0.05 s rule the frontend uses today), and
  scores each turn by the share of the span's words (lower-cased, longer than
  3 letters) it contains. Returns the best turn's index when its score is
  ≥ 0.4 and beats the runner-up by ≥ 0.1; otherwise `None`. A wrong highlight
  is worse than none, so ambiguity returns `None`.

Frontend:
- `getCleanTranscript(recordingId, span)` in `src/lib/onboarding-sessions.ts`.
- `ProvenanceDrawer` renders the turns in a small list (speaker, text), marks
  the source turn "Source" with the existing amber style and scrolls it into
  view. The line above the transcript keeps the time range, reworded to say
  the text is the cleaned transcript. When `source_index` is null it says the
  passage could not be pinpointed. When `available` is false it says the
  cleaned transcript is not ready and to run Process.
- `TranscriptView` is unchanged; the recordings player still uses it.

### 5.4 Async / Background Jobs

None.

## 6. Testing Strategy

No mocks: real database, real HTTP through DRF's test client, real rendering.

### 6.1 Unit Tests
- **Scope:** `split_turns`, `find_source_turn`; `ProvenanceDrawer` rendering.
- **Tools:** pytest; Jest + Testing Library.
- **Runs in CI at:** `backend-tests`, `frontend-tests`.
- **Example cases:** two-mic duplicate raw segments map to one cleaned turn;
  a turn with a colon inside its text keeps its speaker; list-shaped T2;
  ambiguous match returns `None`; drawer shows "Source" on the marked turn and
  the not-ready message when `available` is false.

### 6.2 Property-Based Tests
- **Scope:** `find_source_turn` and `split_turns`.
- **Tools:** Hypothesis.
- **Runs in CI at:** `backend-property-tests`.
- **Example cases:** the result is `None` or a valid index; joining the turns
  loses no non-blank text of the input; a turn built from the span's own words
  is always the one chosen.

### 6.3 Integration Tests
- **Scope:** the endpoint against the test database.
- **Tools:** pytest-django, `APIClient` with `SERVER_NAME=localhost`.
- **Runs in CI at:** `backend-tests`.
- **Example cases:** response contains cleaned text and no raw-only text;
  another tenant's recording is 404; no T2 gives `available: false`; bad
  `t_start` is 400.

### 6.4 End-to-End Tests
- **Scope:** open "View source" on session 6 and check the drawer shows one
  highlighted cleaned turn and makes no call to `/transcript/`.
- **Tools:** Playwright, added to the read-only `review-display.spec.ts`.
- **Runs in CI at:** not in CI (live-stack specs need the local stack); run
  locally with `E2E_LIVE_STACK=1` before merge and reported in the PR.

## 7. GCP Cost Estimate (per month)

| GCP Service | Resource / Tier | Usage Assumption | Unit Price | Monthly Cost | Source |
|---|---|---|---|---|---|
| Cloud Run (`zorven-backend`) | existing | one extra small read per drawer open | n/a | $0.00 | No new resource; no pricing lookup needed |

**Total: $0/month**

_Estimate method: nothing is provisioned or resized, so no Billing Catalog
lookup was run._

## 8. Branching & PR Workflow

- **Branch:** `fix/review-source-clean-transcript`, created from
  `development_main`. No ticket id, because no issue is being filed (§2.1).
- All commits for this change happen on that branch only.
- **Pull Request:** opened from the branch, targeting `development_main`.
- PR description links this plan and states its approval status.
- PR shows 6.1–6.3 passing in CI and the 6.4 local run result before merge.
- **Merge:** into `development_main` by the owner once CI is green.

Deployment: backend and frontend only; no compose, Kong or deploy-script
change. Locally, restart the four Django containers after merge.

## 9. Risks & Open Questions

- **D1 — recording with no cleaned transcript.** Recommended: show "cleaned
  transcript not ready", never fall back to raw. The alternative is falling
  back to raw with a warning label.
- **D2 — recordings library player.** It still shows the raw transcript,
  because clicking a line seeks the audio and only raw has times. Recommended:
  leave it for this change. Hiding raw there too needs timestamps on T2, which
  is a cleaner (OIA) change.
- **R1 — the highlight is a text match, not a stored link.** On session 6 it
  was unambiguous for 24 of 24 spans; where it is not, no turn is highlighted
  and the drawer says so.
- **R2 — T2 is model-written.** The reviewer now checks a value against text
  an LLM cleaned, not against what STT heard. The raw record stays stored for
  disputes, as requested.

## 10. Approval

| Role | Name | Decision | Date |
|---|---|---|---|
| Reviewer | | | |

**Development may not begin until Status = Approved.**

## 11. Implementation Notes (2026-12-14)

- `split_turns` reuses `transcript_lines` (`apps/onboarding/records/snapshot.py`),
  the helper the signed meeting record numbers its lines with, instead of its
  own blank-line split (§5.3). The review screen and the record therefore show
  the same statements.
- A span cut inside one raw segment falls back to the segments it overlaps.
- Session 6, read-only: all 24 findings with a transcript source get a
  highlighted turn through the shipped code.
- §6.4 ran locally: `E2E_LIVE_STACK=1 npx playwright test e2e/review-display.spec.ts`,
  3 passed.

### Review fixes (2026-12-14, same PR)

- The action is gated on a tenant role like `transcript` (commit security review).
- A speaker prefix is accepted only when it names an attendee, is "Speaker N",
  or opens two or more lines; a colon in prose is no longer read as a speaker.
  A device-name label containing a colon ("… (8087:1024)") is one label.
  Segment-form T2 takes the speaker from the segment's fields.
- A long turn is scored on its best 40-word stretch, so length alone cannot
  win the match.
- The drawer sends the span only when it is usable; an unusable or timeless
  span shows the transcript unmarked, and a span with no recording says so
  rather than loading forever.
- Session 6 after these: 82 of 82 turns have a speaker label, 24 of 24
  findings highlighted.
