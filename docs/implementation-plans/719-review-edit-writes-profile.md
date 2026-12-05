# Implementation Plan: Review-screen edits reach the company profile (#719)

**Status:** Approved (2026-12-05) <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-05
**Target Environment:** GCP — Production (`zorven-backend` on Cloud Run)

> Development on this story may not begin until Status = Approved.

> **How this plan was written.** The `zorven-implementation-plan` skill's
> template and reference files are still missing. This plan follows the
> structure of the approved #712 plan instead. Sections 7 and 8 use #712's
> wording, not the missing `gcp-cost-estimation.md` and `git-workflow.md`.

## 1. User Story

As a reviewer on the OIA Key Findings screen, when I correct a value, the
company profile changes too. The wizard, content generation and everything
else that reads the profile then use my correction, just as they would if I
had made it in the wizard.

**Acceptance criteria**

- **AC-1 Edit writes the profile:** a successful
  `POST /onboarding/provenance/{id}/edit/` on a `Company` row sets that field
  on the session's `Company` to `final_value`. The write happens in the same
  transaction as the row update, so either both change or neither does.
  *Added during implementation (security review):* only when the reviewer is
  a tenant Admin, the role `PATCH /companies/` requires. An Editor (or KEY
  delegate) may still edit the review row, but that edit doesn't reach the
  profile; otherwise the review screen would let Editors change the profile.
  Written-only contract fields (`signatory_email`, `billing_contact_email`,
  `registration_number`) are never written, the same as for extraction.
- **AC-2 Refused edits write nothing:** a 400 (bad shape, #712) or 403 (KEY
  field without an admin) leaves `Company` unchanged.
- **AC-3 Extraction can't overwrite a reviewed value:** a later PROCESS run
  never writes `Company` fields whose row is `EDITED`, `CONFIRMED` or
  `CONFLICT`. Django enforces this, not only OIA (see 2.4).
- **AC-4 Generation can't overwrite it either:** already true
  (`_generation_gaps` treats those rows as settled). A test holds it.
- **AC-5 Wizard unchanged:** wizard edits still work and give the same result.
  The second write of an identical value is harmless.
- **AC-6 Downstream sees it:** saving `Company` fires the existing
  `sync_company_to_rag` signal, so RAG gets the corrected value.

## 2. Findings from the code

1. **Edit writes only the review row.** `FieldProvenanceViewSet.edit`
   (`apps/onboarding/views.py:1569`) sets `final_value`, `status=EDITED` and
   the reviewer fields, emits EVT-109 and queues a golden candidate. It never
   touches `Company`. Confirming the session only checks for conflicts.
2. **Confirm needs no write.** Every value that reaches review is already in
   `Company`:
   - extraction PATCHes `Company` first and records provenance only for the
     fields Django stored (`process_executor._write_back`);
   - generation writes `Company` and its PENDING row in one transaction (#709).

   So confirming a PENDING row confirms what's already in the profile.
   Confirming a CONFLICT row keeps the existing value, which is also what the
   profile holds, because OIA skipped writing the new one.
3. **The wizard already writes both.** It PATCHes `/companies/{id}/` and then
   calls the same edit endpoint (`useWizardProvenance.editField`). After this
   change that second call writes the same value again, which is harmless.
4. **PG-06 is enforced only in OIA, before a slow model call.**
   `field_extractor._check_protected` reads the protected set (`CONFIRMED`,
   `EDITED`) at the start of a run. `patch_company_fields` in Django has no
   check. If a reviewer edits during a run, the sequence is:
   1. OIA reads the field as PENDING;
   2. the reviewer's edit writes `Company` (with this change);
   3. OIA PATCHes the extracted value over it;
   4. the bulk-provenance write skips the now-EDITED row.

   The profile ends up holding the machine's value while review shows the
   reviewer's. Today this race only affects the review row. Once edits write
   the profile, it overwrites a human decision, so Django must enforce it too
   (AC-3).
5. **CONFLICT rows aren't protected from extraction.** OIA's set and
   `PROTECTED_STATUSES` hold only `CONFIRMED`/`EDITED`. On a later run, a
   CONFLICT field's value is written to `Company`, and the bulk endpoint resets
   the row to PENDING. That loses the dispute and the reviewer's value with it.
   `_generation_gaps` already treats CONFLICT as settled. I'll do the same in
   the new Django check. Changing OIA and the bulk endpoint is D-3.
6. **Stale-row cleanup is safe.** `_remove_stale_provenance` only touches
   PENDING `EXTRACTED` rows, under lock.
7. **Data today:** a read-only count on the shared DB found **0** `EDITED`
   `Company` rows, so no existing value needs repairing.

## 3. Tech Stack

Django 4.2 / DRF, app `apps.onboarding` (label `onboarding_sessions`). No
migration, no frontend change, no OIA change.

## 4. Scope & Non-Goals

**In scope**

- Edit endpoint writes `Company` (AC-1, AC-2).
- `patch_company_fields` skips reviewed and conflicted fields (AC-3).
- Tests for AC-1 to AC-6.

**Not in scope**

- Writing on confirm (2.2: nothing to write).
- Changing OIA's protected set or the bulk endpoint's CONFLICT handling (D-3).
- Frontend: the review card already shows `final_value`. Nothing in the UI
  reads `Company` back on that screen.
- Rows whose `model_name` isn't `Company`: none exist on the review screen.

## 5. Detailed Design

### 5.1 Data Model / Migrations

N/A.

### 5.2 API Contract

- `POST /onboarding/provenance/{id}/edit/`: request and response unchanged.
  Side effect added: the `Company` field is updated.
- `PATCH /onboarding/internal/companies/{pk}/fields/` (OIA only): fields with a
  reviewed or conflicted row are left out of `fields_written` and listed in a
  new `protected_fields` key. OIA already treats anything outside
  `fields_written` as not stored, and records no provenance for it, so OIA
  needs no change.

### 5.3 Business Logic

In `apps/onboarding/views.py`:

```python
def _write_reviewed_value(row) -> None:
    """Put a reviewer's edit into the profile (#719).

    Called inside edit()'s transaction, after validate_company_field (#712).
    Locks the company row, sets the one field and saves it with
    update_fields, so a concurrent wizard save of another field isn't
    clobbered and post_save still fires the RAG sync.
    """
```

- Runs only for `row.model_name == "Company"`, and only for fields in
  `all_mapped_fields()`, the same allow-list extraction uses.
- Sets the value with `setattr` and `save(update_fields=[field,
  "updated_at"])`, not `CompanyUpdateSerializer`. The value has already passed
  the #712 field rules, and the serializer would add checks unrelated to this
  field.
- `null` never reaches the write. *Correction made during implementation:*
  `ProvenanceEditSerializer` has always refused `null` (#712's
  `test_null_edit_is_still_refused`), and a discard is sent as the field's own
  empty value (`[]`, `""`), which is stored as-is.

`patch_company_fields`: before validating, drop any field with a row on this
company's sessions whose status is in `(*PROTECTED_STATUSES, CONFLICT)`. This
is the same query `_generation_gaps` uses. Lock the company row with
`select_for_update` for the whole write, so a reviewer's edit and an
extraction write are serialised. Whichever runs second sees the other's
result.

### 5.4 Ordering and races

- **Edit, then extraction:** extraction sees EDITED and skips the field.
- **Extraction, then edit:** the edit overwrites, which is correct (the human
  wins).
- **Concurrent:** both lock the company row. The edit locks the provenance row
  first, then the company row. Extraction locks only the company row and then
  reads provenance, so the lock order can't deadlock.

## 6. Testing

No mocks: real PostgreSQL in tests, real API calls through DRF's `APIClient`.

### 6.1 Unit

`apps/onboarding/tests/test_review_edit_writes_company.py`:

- `test_edit_text_field_updates_company` (AC-1)
- `test_edit_structured_field_updates_company`: budget and sales channels
  stored as objects/lists
- `test_refused_shape_edit_leaves_company` and
  `test_key_edit_without_admin_leaves_company` (AC-2)
- `test_wizard_patch_then_edit_same_result` (AC-5)
- `test_edit_saves_only_that_field`: another field changed meanwhile is kept
- `test_company_save_fires_post_save` (AC-6): a real `post_save` receiver
  sees the save; that signal is what queues the RAG sync
- `test_patch_company_fields_skips_edited_confirmed_conflict` (AC-3), and
  `protected_fields` is returned
- `test_generation_skips_edited_field` (AC-4)

Runs in CI at `backend-tests`.

### 6.2 Property-based

Hypothesis, `-m property`: for any valid value of each `Company` field
(reusing #712's generators), an accepted edit leaves `Company.<field>` equal to
`final_value`. A later `patch_company_fields` with any value for that field
leaves it unchanged. Runs in CI at `backend-property-tests`.

### 6.3 Integration

`@pytest.mark.integration`, real DB: run the whole sequence. OIA-shaped
extraction PATCH, then a bulk provenance write, then a review edit, then a
second extraction PATCH with a different value, then the session confirm.
The profile ends with the reviewer's value, the row is EDITED, and the second
run reports the field in `protected_fields`. Runs in CI at `backend-tests`.

### 6.4 End-to-end

Live stack, `E2E_LIVE_STACK=1`. Extend `structured-field-edit.spec.ts`: after
saving the edit, read `/companies/{id}/` and assert the new value. This writes
to the shared production DB (session 6's rows **and now its Company fields**).
The spec's snapshot/restore must cover the touched `Company` fields as well. I
will ask you before the first run. Not in CI.

## 7. GCP Cost Estimate (per month)

| GCP Service | Resource | Usage | Monthly Cost |
|---|---|---|---|
| Cloud Run (`zorven-backend`) | Existing | One extra single-column UPDATE per review edit | $0.00 incremental |

**Total: $0.00/month incremental.** Nothing new is provisioned.

## 8. Branching & PR Workflow

- Branch `fix/719-review-edit-writes-profile` from `development_main`.
- PR into `development_main`. It links this plan, shows 6.1–6.3 green in CI and
  the local 6.4 result, and says "Closes #719".

## 9. Risks & Decisions

**Assumptions**

1. Each session's `company` FK is the profile the review is about (non-null
   FK).
2. A reviewer's value should win over any later machine value until a person
   changes it (PG-06's intent).

**Risks**

- **R1: An extraction-time conflict is missed in the race window.** If a
  reviewer edits during a run, Django now drops that field. OIA's
  conflict-detection pass already ran, so no CONFLICT is raised. The
  reviewer's value is kept (the safe side). The next run raises the conflict
  normally.
- **R2: The extra save triggers a RAG re-sync per edit.** The save is debounced
  by the signal's 5-second countdown, and edits are human-paced.

**Decisions needed**

- **D-1: When to write.** On each edit, or only when the review is submitted
  (`CONFIRMED`)? **Recommendation: on each edit.** That matches the wizard
  ("one write path, two entry points"), keeps the profile and review from
  disagreeing in the meantime, and generation already treats EDITED as settled.
  Writing at submit would mean replaying every edit at once, and an abandoned
  review would leave the profile stale.
- **D-2: Confirm writes too?** **Recommendation: no.** Section 2.2 shows the
  profile already holds the confirmed value on every path, including #709's
  generated rows.
- **D-3: CONFLICT rows on re-run (2.5).** **Recommendation:** the Django-side
  check in this PR already keeps the profile safe. File a separate issue to
  make OIA and the bulk endpoint stop resetting CONFLICT rows to PENDING. That
  touches the OIA service and its own tests.

## 10. Approval

| Role | Name | Decision | Date |
|---|---|---|---|
| Reviewer | Project owner | Approved, with recommendations D-1 to D-3 | 2026-12-05 |

**Development may not begin until Status = Approved.**
