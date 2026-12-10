# Implementation Plan: Picking a competing value is recorded as a typed correction (#728)

**Status:** Approved (2026-12-10) <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-10
**Target Environment:** GCP — Production (`zorven-backend`, `zorven-frontend` on Cloud Run)

> Development on this story may not begin until Status = Approved.

> **How this plan was written.** The `zorven-implementation-plan` skill's
> template and reference files are still missing. This plan uses the same
> structure as the approved #719, #723, #725 and #735 plans.

## 1. Problem

Since #725, a reviewer settles a `CONFLICT` by clicking "Use this value" on a
competing value. The card sends that value through
`POST /onboarding/provenance/{id}/edit/` (`ProvenanceCard.pickCandidate` →
`editProvenance`), so the server can't tell it from a value the reviewer typed:

1. **EVT-109** goes out with `action=EDIT` and an edit distance between the
   row's original `extracted_value` and the picked value.
2. **L-02** gets a golden-dataset candidate (`emit_golden_candidate` →
   SKL-OIA-13) with `extracted_value` = the first extraction and
   `admin_final_value` = the picked value.

Both say the first extraction was wrong. But a reviewer had already confirmed
(or edited) that value before the dispute. The pick is a choice between two
machine extractions, not a correction of one. So §17.3's
confirm-without-edit rate and the golden dataset score a value a human
accepted as an extraction error.

Verified in the code:

- `edit` (`apps/onboarding/views.py:1580`) takes only `final_value`
  (`ProvenanceEditSerializer`), and always emits `ACTION_EDIT` and the golden
  candidate (except for GENERATED rows, #709).
- `ACTION_CONFIRM`/`ACTION_EDIT` are used only in `views.py`. **No EVT-109
  consumer exists**: Kafka is off in every deployed service, and nothing in
  the repo reads the topic. So a new `action` value breaks no reader.
- Design §12 lists EVT-109's action as `CONFIRM/EDIT`. A third value is a
  documented deviation (D-1).
- SKL-OIA-13 already drops candidates with `edit_distance <= 0`.

## 2. Scope

### 2.1 The edit request says when it is a pick

`ProvenanceEditSerializer` gains an optional boolean `from_candidate`
(default `false`). When `true`, the server checks that `final_value` **equals
one of the row's stored `conflict_candidates` values** (JSON equality, the
same comparison #725 uses to de-duplicate them). If none matches, the server
returns **409** with `{"final_value": "That competing value is no longer
offered. Reload the field."}` and writes nothing.

So a client can't label an arbitrary value a "pick" to keep it out of the
metrics. Matching by value rather than by index (the issue's suggestion) also
survives the list changing under the reviewer: a new candidate arriving, the
oldest dropping out at the cap of 5, or another reviewer settling the dispute
first. In each of those cases an index could point at a different value
(D-3).

### 2.2 What a pick records

Everything #712 and #719 do stays the same: shape checks, the KEY-field Admin
rule, the profile write for Admins, `status=EDITED`, `final_value`, cleared
candidates, and `extracted_value` untouched (K-02 AC-2).

What changes, for a pick only:

- **EVT-109:** `action=PICK`, `edit_distance=0`. The picked value is itself
  an extraction, accepted as it stands. The payload keeps exactly the same
  four keys and carries no values, so `build_payload`'s key-set test still
  holds (D-1).
- **Golden dataset:** no candidate is dispatched (D-2).

A typed edit, including one made while the row is in `CONFLICT`, is
unchanged.

### 2.3 The card sends it

- `editProvenance(rowId, finalValue, { fromCandidate })` sends
  `from_candidate: true` when asked.
- `ProvenanceCard.pickCandidate` passes it through `onEdit`.
  `KeyFindingsReview`'s two edit callbacks forward it.
  `useWizardProvenance` (the wizard) never sends it.
- On a 409 the card shows the server's message in the existing `pickError`
  slot and reloads the row, so the reviewer sees the current candidates.

### What this does not deliver

- **Already recorded picks.** EVT-109 was never published (Kafka off), so
  there is nothing to correct there. Golden candidates queued from picks
  since #725 (merged 2026-12-08) stay in the topic. With Kafka off, SKL-OIA-13
  routes them to its DLQ, and nothing consumes either today.
- **"Keep current value"** already goes through `confirm`
  (`action=CONFIRM`, distance 0). Not changed.
- **#733** (the golden dispatch runs inside the edit transaction) is
  separate. This change only skips that dispatch for picks, so the two don't
  conflict; whichever merges second rebases trivially.

## 3. Assumptions

1. **A-1** Nothing reads EVT-109's `action` today (verified: no consumer in
   the repo, `ONBOARDING_KAFKA_ENABLED=false` everywhere). If one exists
   outside this repo, it would see a new value `PICK`.
2. **A-2** Candidate values are stored exactly as the bulk record sent them,
   and the card sends `c.value` back unchanged, so equality holds for strings
   and for the seven structured JSON fields alike.
3. **A-3** You own the L-02 decision (D-2). The issue asks for it to be made
   with L-02's owner.

## 4. Decisions needing your call

- **D-1 How EVT-109 records a pick.** *Recommended: a new action `PICK`
  with `edit_distance=0`.* It keeps §17.3's two numbers honest:
  confirm-without-edit stays about values a reviewer accepted, and the mean
  edit distance isn't raised by choices between extractions. The alternative,
  `action=EDIT` with the distance measured against the picked candidate (that
  is, 0), stays inside §12's `CONFIRM/EDIT` but makes "an edit of distance 0"
  mean two different things. Either way §12 gets a note; with `PICK` I'll add
  it to the ERRATA file.
- **D-2 Should picks feed the golden dataset?** *Recommended: no, skip them.*
  L-02 AC-2 says candidates come from a final value that differs from the
  extraction, as a correction. A pick holds no human-written value, only a
  preference between two model outputs, and the first output had already been
  accepted by a human. The alternative, sending it with a `candidate_type` of
  `conflict_pick` so L-03/L-04 can filter it, keeps data that might be useful
  later, but adds a type that SKL-OIA-13 and its consumers must learn.
- **D-3 Pick identified by value, not index.** *Recommended: value plus a
  `from_candidate` flag* (§2.1), for the reasons there. This changes the
  issue's suggested `candidate_index` shape.

## 5. Testing

No mocks. Django tests use the real test database, as the existing
provenance API tests do.

### 5.1 Unit

Added to `apps/onboarding/tests/test_provenance_api.py`. Each test sets up a
row reviewed, then put into `CONFLICT` with a challenger:

- Picking the challenger: `status=EDITED`, `final_value` = challenger,
  `extracted_value` unchanged, candidates cleared; the EVT-109 payload is
  `{action: PICK, edit_distance: 0}` with the same four keys; **no** golden
  candidate is dispatched (checked through the task's `CELERY_TASK_ALWAYS_EAGER`
  path with a real local HTTP listener standing in for OIA, the way
  `test_golden_candidate_task.py` already runs it).
- `from_candidate: true` with a value that isn't a candidate returns 409 and
  changes nothing: the row, the profile, no event.
- `from_candidate: true` on a row with no open dispute returns 409.
- A typed edit on a `CONFLICT` row is unchanged: `EDIT`, distance against
  `extracted_value`, golden candidate sent.
- An Admin pick still writes `Company` (#719). An Editor pick doesn't.
- A KEY-field pick by an Editor is still refused (the KEY rule).
- A structured field (e.g. budget) pick matches by JSON equality.

Frontend (`ProvenanceCard.test.tsx`, `onboarding-sessions` tests):
"Use this value" sends `from_candidate: true`. Typed edits don't send it. A
409 shows the message and reloads the row.

### 5.2 Property (Hypothesis)

For any list of up to 5 candidates and any submitted value,
`from_candidate=true` succeeds **iff** the value equals a stored candidate.
On success the event is `PICK`/0, and on failure nothing changes.

### 5.3 Integration

The live-stack Playwright spec `structured-field-edit.spec.ts` gets one
case: put a field into `CONFLICT` with a challenger through the bulk
endpoint, click "Use this value", then check the row and the profile. It
follows the spec's existing rules for the production DB: snapshot and
restore, and refuse to run with Kafka on.

### 5.4 E2E

The same spec, run once against the local stack before merge (it is not in
CI, as before).

## 6. GCP cost

None. No new infrastructure, and no change to Cloud Run usage.

## 7. Git workflow

Branch `fix/728-candidate-pick` from `development_main`, PR into
`development_main`, `Closes #728`. The backend uses `black==23.12.1`.
Ships with the next `zorven-backend` and `zorven-frontend` deploys. No
migration: the change is to the request body and event only.
