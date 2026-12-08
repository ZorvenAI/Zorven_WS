# Implementation Plan: A CONFLICT card shows what it conflicts with (#725)

**Status:** Approved (2026-12-08) <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-08
**Target Environment:** GCP — Production (`zorven-backend`, `oia` and the frontend on Cloud Run)

> Development on this story may not begin until Status = Approved.

> **How this plan was written.** The `zorven-implementation-plan` skill's
> template and reference files are still missing. This plan uses the same
> structure as the approved #719 and #723 plans.

## 1. User Story

As a reviewer, when a field is in CONFLICT, the card shows both the current
value and each value the meeting evidence proposed instead, with its
confidence and where it came from. I can keep the current value, pick a
competing one, or type my own.

**Acceptance criteria**

- **AC-1 The challenger is stored:** when the bulk endpoint marks a
  `CONFIRMED`/`EDITED` row `CONFLICT` (J-05), the incoming value, confidence,
  classification and source are saved on the row as its first candidate.
  `extracted_value` and `final_value` are unchanged.
- **AC-2 Later values are added, not dropped:** a `CONFLICT` record for a row
  that's already in `CONFLICT` adds a candidate. A value equal to the current
  value or an existing candidate isn't added again. The row's status and
  values still don't change (#723's guarantee holds). Candidates are capped
  at 5 per row; past that, the newest replaces the oldest.
- **AC-3 OIA sends later values:** for a field already in CONFLICT, OIA sends
  its new value as a `CONFLICT` record. It still doesn't publish another
  escalation or EVT-007, and the field still isn't written to `Company`.
- **AC-4 A new dispute starts clean:** when a row that was resolved becomes
  `CONFLICT` again, the old candidates are replaced, not added to.
- **AC-5 The card shows them:** a `CONFLICT` card lists "Current value" and
  each "Competing value", with confidence and recording time where known.
- **AC-6 Picking one resolves the dispute:** "Use this value" on a candidate
  calls the existing `edit` endpoint with that value. So #712's shape checks,
  the KEY-field Admin rule and #719's profile write all apply as for a typed
  edit. "Confirm" still keeps the current value.
- **AC-7 Read access only:** candidates are returned by the provenance API
  to the same roles that can already read `extracted_value`. No candidate
  value goes into EVT-109, logs or the run summary.

## 2. Findings from the code

1. **OIA already sends the challenger.** `_handle_conflicts`
   (`process_executor.py`) posts a `status: "CONFLICT"` record with the new
   value, confidence, classification and first evidence span. Django's J-05
   branch reads it but stores only the status change. So the first half of
   AC-1 is a Django-only change.
2. **Later values never reach Django.** Since #723, OIA skips a CONFLICT
   field as `conflict_open` and records only its name, not its value. AC-3
   needs OIA to keep the value and send it.
3. **Resolving needs no new endpoint.** `edit` already accepts any value
   for a `CONFLICT` row, validates it (#712), writes the profile for
   Admins (#719) and leaves `extracted_value` alone. `confirm` keeps the
   current value. The card only needs a button that calls `edit` with the
   candidate's value.
4. **No existing data to backfill.** A read-only count on the shared DB
   found **0** `CONFLICT` rows.
5. **The migration reaches production when the backend deploys.** The local
   stack uses the production Neon DB, so I won't run `migrate_schemas`
   locally. The test DB gets the migration through pytest.
6. **The deployed backend must survive the new column.** Django 4.2's
   `AddField` drops the default after filling rows. An old backend instance
   inserting a row during the rollout would then fail on `NOT NULL`. This
   happened before and was fixed by 0029. The new migration sets a
   database default of `'[]'` in the same way.

## 3. Tech Stack

- Django: `apps.onboarding`, one migration (`0030`).
- OIA: `field_extractor.py`, `process_executor.py`.
- Frontend: `ProvenanceCard.tsx`, `onboarding-sessions.ts`.

## 4. Scope & Non-Goals

**In scope:** AC-1 to AC-7.

**Not in scope**

- Opening a candidate's source in the provenance drawer. The card shows the
  recording time; the drawer still opens the row's own source.
- Re-publishing escalations for disputes that have no candidate stored.
  With 0 CONFLICT rows today, there's nothing to recover.
- Changing what happens on Kafka.

## 5. Detailed Design

### 5.1 Data Model / Migrations

`FieldProvenance.conflict_candidates = JSONField(default=list, blank=True)`.
Each entry:

```json
{"value": ..., "confidence": 0.82, "classification": "KEY",
 "source_span": {"recording_id": "10", "t_start": 12.5, "t_end": 18.0},
 "added_at": "2026-12-08T10:00:00Z"}
```

Migration `0030_provenance_conflict_candidates`:

- `AddField`;
- `RunSQL` `ALTER COLUMN conflict_candidates SET DEFAULT '[]'::jsonb`, with
  a reverse that drops the default.

### 5.2 API Contract

- `GET` provenance (review API): rows gain `conflict_candidates`. The field is
  read-only; `edit` and `confirm` take the same input as today.
- `POST …/provenance/bulk/`:
  - a `CONFLICT` record for a `CONFIRMED`/`EDITED` row marks it (as today)
    and stores the first candidate;
  - a `CONFLICT` record for a `CONFLICT` row adds a candidate and is
    reported in a new `candidates_added` list;
  - a non-`CONFLICT` record for a `CONFLICT` row is still skipped as
    `conflict_open`.

### 5.3 Business Logic

**Django, `create_provenance_bulk`** (under the row lock added in #723):

```python
def _candidate(record): ...          # value, confidence, classification,
                                     # source_span, added_at
def _add_candidate(row, cand) -> bool:
    # skip if equal to the current value or any stored candidate;
    # append; keep the newest 5
```

- J-05 marking: `row.conflict_candidates = [_candidate(record)]` (AC-4),
  then `save(update_fields=["status", "conflict_candidates", "updated_at"])`.
- Existing `CONFLICT` row with an incoming `CONFLICT` record: `_add_candidate`,
  then save only `conflict_candidates`. The status stays `CONFLICT`.

**OIA, `_check_protected`:** the `conflict_open` skip keeps a private
`_candidate` entry (value, confidence, classification, first evidence span).
`process_executor` posts those as `status: "CONFLICT"` records in one bulk
call. It doesn't call `_handle_conflicts`, so no escalation or EVT-007 is
sent. Before the summary is built, the entries are stripped from
`fields_skipped`, so values never reach the callback (AC-7).

**Frontend, `ProvenanceCard`:** for a `CONFLICT` row with candidates, show:

- "Current value": the existing value, as rendered today;
- one row per candidate: the value (through `ProvenanceValue`), its
  confidence, `at mm:ss` when `source_span.t_start` is set, and a
  "Use this value" button. The button calls `onEdit(row, candidate.value)`,
  so the same error banner covers a refused value.

Candidates aren't shown once the row leaves `CONFLICT`.

### 5.4 Ordering and compatibility

Deploy Django first (migration and storage), then OIA, then the frontend.

- If OIA deploys first, its extra `CONFLICT` records hit the #723 guard. An
  old backend skips them as `conflict_open`, so nothing breaks.
- The frontend treats a missing `conflict_candidates` as `[]`.

## 6. Testing

No mocks: real PostgreSQL through DRF's `APIClient`. OIA's
`_check_protected` is tested directly as a pure function.

### 6.1 Unit

- Django `test_conflict_candidates.py`:
  - the marking stores the first candidate (AC-1);
  - a second value is added; duplicates of the current value or a stored
    candidate are not (AC-2);
  - the cap keeps the newest 5 (AC-2);
  - re-marking a resolved row replaces the candidates (AC-4);
  - a PENDING record is still skipped and adds nothing;
  - the serializer returns candidates (AC-7);
  - picking a candidate through `edit` resolves the row and, for an Admin,
    writes `Company` (AC-6).
- Migration test: the column has a DB default of `[]`, so an insert that
  omits it succeeds.
- OIA: the `conflict_open` skip carries the value, no escalation is built
  for it, and the summary's `fields_skipped` has no values (AC-3, AC-7).
- Jest `ProvenanceCard.test.tsx`:
  - candidates render on a CONFLICT card and are hidden otherwise;
  - "Use this value" calls `onEdit` with the candidate's value;
  - a refused value shows the error.

### 6.2 Property-based

- Django, Hypothesis: for any sequence of `CONFLICT` records, the row has at
  most 5 candidates and no duplicates, none equal the current value, and
  `status`, `extracted_value` and `final_value` are unchanged.
- fast-check: the card renders any JSON candidate value without throwing.

### 6.3 Integration

Django `@pytest.mark.integration`, real DB, run the whole sequence:

1. record a value and have the reviewer confirm it;
2. a run disagrees, and the row is marked with one candidate;
3. a later run sends another value, giving two candidates;
4. the review can't be submitted (409);
5. an Admin picks the second candidate.

At the end the row is `EDITED`, `Company` holds the picked value, and the
submit succeeds.

### 6.4 End-to-end

**Not on the live stack before deploy. Recommendation: skip it** (D-2). The
column doesn't exist in the production DB until the backend deploys, and the
local stack reads that DB, so the spec can't run before then. Covered by
6.1–6.3 and the Jest card tests.

## 7. GCP Cost Estimate (per month)

| GCP Service | Resource | Usage | Monthly Cost |
|---|---|---|---|
| Neon PostgreSQL | Existing | One small JSON column; ≤5 entries on CONFLICT rows only | $0.00 incremental |
| Cloud Run | Existing | One extra bulk call per run with open disputes | $0.00 incremental |

**Total: $0.00/month incremental.**

## 8. Branching & PR Workflow

- Branch `fix/725-conflict-candidates` from `development_main` (created).
- PR into `development_main`. It links this plan, shows 6.1–6.3 green in CI,
  and says "Closes #725".
- The PR description lists the deploy order from 5.4.

## 9. Risks & Decisions

**Assumptions**

1. A reviewer wants every distinct competing value, not only the latest.
2. Five candidates are enough. A field with more distinct values across
   runs is better re-asked than compared.

**Risks**

- **R1: A candidate fails the field's shape rules.** The model may propose
  a budget as text, for example. Picking it is refused with 400 by #712's
  checks and the card shows the error, so the reviewer can type a corrected
  value instead.
- **R2: The migration runs against the shared production DB on deploy.** It
  only adds a column with a default, so it's fast and old code keeps working
  (2.6).

**Decisions needed**

- **D-1: Store later values (AC-2, AC-3), or only the first challenger?**
  **Recommendation: store them**, up to 5 and without duplicates. Storing
  only the first would leave #723's drop in place, and the extra OIA change
  is small.
- **D-2: Live-stack e2e?** **Recommendation: no** (6.4). A follow-up e2e
  check can run after the backend deploys, if you want one.

## 10. Approval

| Role | Name | Decision | Date |
|---|---|---|---|
| Reviewer | Project owner | Approved, with recommendations D-1 and D-2 | 2026-12-08 |

**Development may not begin until Status = Approved.**
