# Implementation Plan: An open CONFLICT stays open across runs (#723)

**Status:** Approved (2026-12-07) <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-07
**Target Environment:** GCP — Production (`zorven-backend` and `oia` on Cloud Run)

> Development on this story may not begin until Status = Approved.

> **How this plan was written.** The `zorven-implementation-plan` skill's
> template and reference files are still missing. This plan uses the same
> structure as the approved #719 plan. Sections 7 and 8 reuse #719's
> wording, not the missing `gcp-cost-estimation.md` and `git-workflow.md`.

## 1. User Story

As a reviewer, when a field is in CONFLICT, a later processing run leaves the
dispute open for me to decide. It doesn't reset it to PENDING or overwrite the
values I'm comparing, and the review still refuses to submit until I resolve
it.

**Acceptance criteria**

- **AC-1 OIA treats CONFLICT as settled:** `_build_protected_set` includes
  `CONFLICT`. A new value for a CONFLICT field is not written. It is reported
  in `fields_skipped` with `reason: "conflict_open"`, and no new conflict is
  raised for it (see D-1).
- **AC-2 The run summary names open disputes:** the callback summary gains
  `open_conflicts`, a sorted list of field names (names only, no values,
  like `fields_rejected`).
- **AC-3 The bulk endpoint never reopens a dispute:** in
  `create_provenance_bulk`, a record for a field whose row is `CONFLICT` is
  skipped, whatever its incoming status. The row's `status`,
  `extracted_value`, source and confidence don't change. It is listed in
  `skipped` with `reason: "conflict_open"`.
- **AC-4 Existing marking still works:** an incoming `CONFLICT` record for a
  `CONFIRMED`/`EDITED` row still marks that row `CONFLICT` (J-05, the current
  `test_..._marks_existing_protected` behaviour).
- **AC-5 Submit still blocks:** after a re-run over an open conflict,
  `POST /onboarding/sessions/{id}/transition/` to `CONFIRMED` still returns
  409 `UNRESOLVED_CONFLICTS`.
- **AC-6 Resolution still works:** confirming or editing the CONFLICT row
  (the existing review actions) clears it, and the next run treats the field
  as protected `CONFIRMED`/`EDITED`, the same as today.

## 2. Findings from the code

1. **OIA's protected set holds only CONFIRMED/EDITED.**
   (`field_extractor.py`, `_build_protected_set`). A CONFLICT field counts as
   writable. On a re-run, OIA plans the write, Django's #722 guard drops it
   into `protected_fields`, and OIA records nothing. So the row survives on
   the normal path, but only by accident, and the run summary says nothing
   about it.
2. **If OIA only added CONFLICT to the set, things would get worse.**
   `_check_protected` turns every protected hit into a new conflict.
   `_handle_conflicts` would then:
   - send a `status: "CONFLICT"` record to the bulk endpoint;
   - publish another FIELD_CONFLICT escalation;
   - emit another EVT-007.

   The bulk endpoint's "update existing" branch (CONFLICT isn't in
   `PROTECTED_STATUSES`) would then overwrite `extracted_value` and **reset
   the row to PENDING**. That is the exact bug, triggered every run. So the
   OIA change and the Django guard must ship together, and OIA must not
   re-raise an open conflict.
3. **The bulk endpoint has no CONFLICT guard of its own.** Any caller that
   sends a record for a CONFLICT field resets it to PENDING
   (`views.py`, `create_provenance_bulk`, the `if existing:` branch).
4. **The challenging value is never stored.** When J-05 marks a row
   CONFLICT, Django keeps the existing values and stores the new one nowhere.
   It exists only in the FIELD_CONFLICT escalation on Kafka, and Kafka is off
   in every deployed environment. The review card (`ProvenanceCard.tsx`)
   shows only the row's own value. So today a reviewer sees "Conflict" but
   not what it conflicts with. This is outside #723 but drives D-1.
5. **The read endpoint already returns CONFLICT rows.** `get_session_provenance`
   returns every row with its status, so OIA needs no new data.
6. **Stale-row cleanup is unaffected.** `_remove_stale_provenance` only
   removes PENDING `EXTRACTED` rows, and a CONFLICT field now counts as
   "kept" (it is in `fields_skipped`).

## 3. Tech Stack

- OIA: FastAPI service `onboarding-intelligence-agent-svc` (Python 3.12,
  `black>=24`).
- Django: `apps.onboarding` (label `onboarding_sessions`, `black==23.12.1`).

No migration, no frontend change, no new dependency.

## 4. Scope & Non-Goals

**In scope**

- OIA: CONFLICT in the protected set, with no re-escalation, a
  `conflict_open` skip reason and an `open_conflicts` entry in the summary.
- Django: a CONFLICT guard in `create_provenance_bulk`.
- Tests on both sides (section 6).

**Not in scope**

- Storing the challenging value or every candidate on the row, and showing
  them on the review card (2.4). This needs a migration and UI work. Filed as
  a follow-up if D-1 is approved as recommended.
- Changes to the review actions themselves.

## 5. Detailed Design

### 5.1 Data Model / Migrations

N/A.

### 5.2 API Contract

- `POST /onboarding/internal/sessions/{pk}/provenance/bulk/` (OIA only):
  request unchanged. A record for a CONFLICT row comes back in `skipped` as
  `{"field_name", "reason": "conflict_open", "status": "CONFLICT"}`, and the
  row isn't counted in `updated`.
- OIA job callback summary: adds `open_conflicts: list[str]`. Django stores
  the summary as JSON, so the extra key needs no Django change (to be
  confirmed in implementation by reading the callback handler).

### 5.3 Business Logic

**OIA, `field_extractor.py`:**

```python
_PROTECTED = ("CONFIRMED", "EDITED", "CONFLICT")

# _check_protected: an existing CONFLICT row is skipped, not re-raised
if existing["status"] == "CONFLICT":
    skipped.append({"field_name": f.field_name,
                    "reason": "conflict_open", "status": "CONFLICT"})
    continue
# CONFIRMED / EDITED: unchanged (new conflict + "protected" skip)
```

- `ExtractionResult.open_conflicts()` returns the sorted names of the
  `conflict_open` skips.
- `process_executor` adds it to the summary as `open_conflicts`.

**Django, `create_provenance_bulk`:** before the PROTECTED branch:

```python
if existing and existing.status == ProvenanceStatus.CONFLICT:
    skipped.append({"field_name": field_name,
                    "reason": "conflict_open", "status": existing.status})
    continue
```

### 5.4 Ordering and compatibility

- The two halves can deploy in either order.
  - Django first: the guard covers OIA's current behaviour. OIA never sends
    a CONFLICT field today on the normal path (2.1), so nothing changes.
  - OIA first: OIA stops planning writes for CONFLICT fields, so it never
    triggers 2.2.

  One PR still carries both, so the pair is reviewed together.

## 6. Testing

No mocks: real PostgreSQL through DRF's `APIClient` on the Django side.
OIA's `_check_protected` and `_build_protected_set` are pure functions,
tested directly.

### 6.1 Unit

- OIA `tests/test_field_extractor.py`:
  - `test_conflict_row_is_protected`
  - `test_conflict_row_is_not_re_raised`: no entry in `conflicts`, one skip
    with `conflict_open`
  - `test_confirmed_row_still_raises_conflict` (regression)
  - `test_open_conflicts_lists_names_only`
- Django `apps/onboarding/tests/test_conflict_stays_open.py`:
  - `test_bulk_pending_record_leaves_conflict_row` (AC-3): status and
    values unchanged, `conflict_open` skip
  - `test_bulk_conflict_record_leaves_conflict_row` (AC-3)
  - `test_bulk_conflict_record_still_marks_confirmed_row` (AC-4)
  - `test_resolved_conflict_is_protected_again` (AC-6)

Runs in CI at `backend-tests` and the OIA service job.

### 6.2 Property-based

- OIA, Hypothesis: for any list of existing rows (any status) and any
  candidate field, a field whose existing status is CONFIRMED, EDITED or
  CONFLICT never appears in `writable`. A CONFLICT field never appears in
  `conflicts`.
- Django, Hypothesis `-m property`: for any sequence of bulk records
  (PENDING or CONFLICT, any value) sent after a row becomes CONFLICT, the row
  stays CONFLICT with its original `extracted_value`.

### 6.3 Integration

Django `@pytest.mark.integration`, real DB, run the whole sequence:

1. a bulk PENDING record;
2. a reviewer confirms it;
3. an OIA-shaped CONFLICT record marks the row;
4. a second run's OIA-shaped records, including a PENDING and a CONFLICT for
   the same field;
5. `transition` to `CONFIRMED` returns 409 `UNRESOLVED_CONFLICTS` (AC-5).

Then resolve the conflict by editing the row, and check that a third run's
record is skipped as `protected`. OIA's existing PROCESS integration tests
are re-run unchanged.

### 6.4 End-to-end

**Not run on the live stack. Recommendation: skip it.** Doing so would
mean a PROCESS run against the production Neon DB with a real Gemini call,
plus a forced CONFLICT on session 6. The snapshot/restore harness covers
`FieldProvenance` and `Company`, but not EVT-007/escalations, and the run's
GCS artefacts can't be restored. The integration test in 6.3 drives the same
Django endpoints with OIA-shaped payloads. See D-2.

## 7. GCP Cost Estimate (per month)

| GCP Service | Resource | Usage | Monthly Cost |
|---|---|---|---|
| Cloud Run (`zorven-backend`, `oia`) | Existing | One extra status comparison per record | $0.00 incremental |

**Total: $0.00/month incremental.** Fewer escalations and bulk writes, if
anything.

## 8. Branching & PR Workflow

- Branch `fix/723-conflict-stays-protected` from `development_main` (created).
- PR into `development_main`. It links this plan, shows 6.1–6.3 green in CI,
  and says "Closes #723".

## 9. Risks & Decisions

**Assumptions**

1. An open CONFLICT is a pending human decision, so no machine run should
   change it (PG-06's intent, as with #719).
2. A field leaves CONFLICT only through a review action (confirm or edit).

**Risks**

- **R1: A genuinely new third value is lost.** With D-1 as recommended, a
  third candidate is dropped (logged as `conflict_open`, named in
  `open_conflicts`). Since even the second value isn't shown today (2.4), the
  reviewer loses nothing they could see.

**Decisions needed**

- **D-1: A third value for a field already in CONFLICT: drop it or record
  it?** **Recommendation: drop it** (skip with `conflict_open`, no new
  escalation). Recording it needs somewhere to store candidates, and today
  even the second value isn't stored (2.4). Do both properly in one
  follow-up issue: store the candidates on the row and show them on the
  review card.
- **D-2: End-to-end on the live stack?** **Recommendation: no** (6.4).

## 10. Approval

| Role | Name | Decision | Date |
|---|---|---|---|
| Reviewer | Project owner | Approved, with recommendations D-1 and D-2 | 2026-12-07 |

**Development may not begin until Status = Approved.**
