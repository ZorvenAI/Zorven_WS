# Implementation Plan: Editing structured review fields keeps their shape (#712)

**Status:** Approved (2026-12-04) <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-04
**Target Environment:** GCP — Production (`zorven-backend` + `zorven-frontend` on Cloud Run)

> Development on this story may not begin until Status = Approved.

## 1. User Story

As a reviewer on the OIA Key Findings screen, when I edit the marketing budget
or the sales channels, I use proper inputs, and what I save keeps the shape the
profile uses. The server refuses an edit of the wrong shape.

**Acceptance criteria**

- **AC-1 Budget:** editing `marketing_budget_range` shows currency, min, max and
  period inputs, pre-filled from the current value. Save sends
  `{currency, min, max?, period}` as an object, never a string.
- **AC-2 Sales channels:** editing `sales_channels` shows one row per channel (a
  picker of the six allowed channels, plus notes), with add and remove. Save
  sends `[{channel, notes?}]` as a list.
- **AC-3 Other structured fields:** `competitors`, `products_services`,
  `digital_presence`, `customer_proof` and `audience_languages` keep a text box
  holding JSON. Save parses it and sends the parsed value. Invalid JSON is
  refused in the card with a message, and nothing is sent.
- **AC-4 Text fields:** unchanged. A text box, sent as a string.
- **AC-5 Server check:** `POST /onboarding/provenance/{id}/edit/` validates
  `final_value` against the field's shape, using the rules the company profile
  already uses (`OnboardingFieldShapesMixin`). A wrong shape returns 400 with the
  reason, and the row is unchanged: no status change, no EVT-109, no golden
  candidate.
- **AC-6 Errors stay with the field:** a refused edit keeps the editor open with
  the server's reason under it. Today the editor closes and a raw
  `Error: API 400: {...}` string appears at the top of the page.

## 2. Assumptions

1. **The shape rules already exist.** `onboarding/serializers.py` has
   `MarketingBudgetSerializer` (ISO 4217 currency, `min ≥ 0`, optional
   `max ≥ min`, period monthly/quarterly/annual), `SalesChannelSerializer` (six
   channels, optional notes) and validators for the other five JSON fields,
   gathered in `OnboardingFieldShapesMixin`. The edit endpoint reuses them rather
   than restating them, so the review screen and the wizard can't disagree about
   what is valid.
2. **Which fields are structured** comes from the `Company` model. Its seven
   `JSONField`s are `competitors`, `products_services`, `marketing_budget_range`,
   `digital_presence`, `customer_proof`, `sales_channels` and
   `audience_languages`. Every other `Company` field on the review screen is
   text.
3. **Text fields get a type check too:** a `Company` text field must receive a
   string. Today nothing stops a client sending an object for
   `mission_statement`.
4. **Null stays allowed** for structured fields, as the existing validators allow.
   The #709 plan treats an empty edit as the way to discard a value.
5. **Rows whose `model_name` isn't `Company`** are left as today. None appear on
   the review screen now, so there is nothing to validate them against.
6. **The edit endpoint has two callers, and only one is broken:**
   - `ProvenanceCard` (the review screen) sends the text box's string. This is
     the bug.
   - The wizard pages (`useWizardProvenance.editField`, used by `CompanyForm`,
     `BrandForm`, `TargetAudienceForm`, `AssetUploadForm`) first `PATCH
     /companies/{id}/`, which runs the same shape validators, and only then
     record the already-serialised value on the review row. Their values already
     pass AC-5's check, so the wizard is unaffected.
7. **The wizard's inputs are reused.** `AssetUploadForm.tsx` (wizard page 4)
   already has budget and channel inputs, with `parseBudget`, `serializeBudget`,
   `parseSalesChannels` and `serializeSalesChannels`. These move to a shared
   module so the review editor and the wizard parse and serialise identically.
   The wizard's behaviour doesn't change.

### Finding outside this story: edits on the review screen don't reach the profile

An edit made **in the wizard** updates the company profile and the review row.
An edit made **on the review screen** updates only the review row
(`final_value`, `apps/onboarding/views.py:1568`). Nothing later copies it to the
`Company` row, and confirming the session (`PATCH status=CONFIRMED`) only checks
for conflicts. So after a review-screen edit, the review record and the
onboarding PDF show the new value, but the profile that the wizard, generation
and the rest of the product read still has the old one.

The backlog's wizard story asks for "one write path, two entry points", which
suggests both surfaces should end in the same place. This plan doesn't change
that. It makes review-screen edits keep their shape, which any write-back needs
first. See Decision D-1.

## 3. Tech Stack

- Backend: Django 4.2 / DRF, existing app `apps.onboarding` (label
  `onboarding_sessions`). No migration.
- Frontend: Next.js 15, React 19, TypeScript strict, Tailwind v4.

## 4. Scope & Non-Goals

**In scope**

- Backend: shape validation of `final_value` in the edit endpoint.
- Frontend: budget and sales-channel editors in `ProvenanceCard`; JSON parsing for
  the other five structured fields; error handling that keeps the editor open.
- Moving the budget and channel helpers out of `AssetUploadForm.tsx` into a
  shared module, without behaviour change.

**Not in scope**

- Writing review-screen edits into the `Company` row (Decision D-1).
- Proper editors for the other five structured fields. They keep a JSON text box,
  now parsed and validated (Decision D-2).
- Repairing rows already saved as strings. A read-only count is part of 6.4. If
  any exist I report them and ask before changing anything.

## 5. Detailed Design

### 5.1 Data Model / Migrations

N/A: no model change.

### 5.2 API Contract

`POST /onboarding/provenance/{id}/edit/`, body `{"final_value": <json>}`.

- Success: unchanged, 200 with the row.
- New: 400 when the shape is wrong, before anything is written. Examples:

```json
{ "final_value": { "max": ["max must be greater than or equal to min."] } }
{ "final_value": ["sales_channels must be a list."] }
{ "final_value": ["mission_statement must be text."] }
```

### 5.3 Business Logic / Services

**Backend** (`onboarding/serializers.py`):

```python
def validate_company_field(field_name: str, value):
    """Check *value* against the Company field's shape, as the profile does.

    Raises serializers.ValidationError; returns value unchanged otherwise.
    """
```

- Structured field: calls the matching `OnboardingFieldShapesMixin.validate_<field>`.
- Text field: requires a `str`.
- Unknown field: no check (Assumption 5).

`ProvenanceViewSet.edit` (`apps/onboarding/views.py`) calls it after
`ProvenanceEditSerializer` validates and before the row changes, when
`row.model_name == "Company"`. A failure raises inside the atomic block, so
nothing is written and no event is emitted.

**Frontend:**

- `src/lib/structured-fields.ts` (new) holds:
  - `BudgetRange`, `SalesChannel`, `parseBudget`, `serializeBudget`,
    `parseSalesChannels` and `serializeSalesChannels`, moved from
    `AssetUploadForm.tsx`;
  - `STRUCTURED_FIELDS`, the seven field names.

  `AssetUploadForm.tsx` imports them.
- `src/components/onboarding/StructuredFieldEditors.tsx` (new): `BudgetEditor`
  and `SalesChannelsEditor`. These are controlled components using the same
  inputs as wizard page 4 and `SALES_CHANNEL_OPTIONS`.
- `ProvenanceCard.tsx` chooses the editor by `row.field_name`:
  - budget → `BudgetEditor`, save sends `serializeBudget(...)`;
  - sales channels → `SalesChannelsEditor`, save sends
    `serializeSalesChannels(...)`;
  - other structured fields → a text box with pretty JSON. Save runs
    `JSON.parse` and shows "Not valid JSON" in the card if parsing fails;
  - text fields → today's text box.
- Errors (AC-6): `KeyFindingsReview.handleEdit` rethrows after recording the
  error. `ProvenanceCard.saveEdit` then keeps the editor open and shows the
  server's message, read from the 400 body, under the inputs.

### 5.4 Async / Background Jobs

N/A. The golden-candidate task is unchanged; a refused edit just never reaches it.

## 6. Testing Strategy

No mocks. Backend tests use the real test database through DRF's `APIClient`.
Frontend tests replace only `apiClient` (the network), as the existing onboarding
suites do. Real-stack coverage is in 6.4.

### 6.1 Unit Tests

- **Backend** (`apps/onboarding/tests/test_provenance_edit_shapes.py`, pytest):
  - `test_budget_edit_accepts_object`, `_rejects_string`,
    `_rejects_max_below_min`, `_rejects_bad_currency`.
  - `test_sales_channels_edit_accepts_list`, `_rejects_string`,
    `_rejects_unknown_channel`.
  - `test_text_field_rejects_object`.
  - `test_refused_edit_changes_nothing`: status, `final_value` and
    `reviewed_by` are unchanged; EVT-109 is not emitted; the golden-candidate
    task is not queued.
  - `test_null_edit_still_allowed_for_structured_field`.
  - `test_wizard_shaped_values_still_accepted`: the exact payloads the four
    wizard pages send are accepted (Assumption 6).
- **Frontend** (Jest + RTL):
  - `structured-fields.test.ts`: parse/serialise round-trips, including an
    open-ended budget (no max).
  - `ProvenanceCard.test.tsx`:
    - a budget edit sends an object (AC-1);
    - a channels edit adds and removes rows and sends a list (AC-2);
    - invalid JSON is refused without calling `onEdit` (AC-3);
    - text fields are unchanged (AC-4);
    - a refused save keeps the editor open with the message (AC-6).
  - The existing `AssetUploadForm` tests still pass after the helper move.
- **Runs in CI at:** `backend-tests` and `frontend-tests`.

### 6.2 Property-Based Tests

- **Backend** (Hypothesis, `-m property`):
  - For generated budgets (any ISO currency, `min ≥ 0`, `max` absent or
    `≥ min`, any period), the edit is accepted and stored unchanged.
  - For generated budgets with `min > max`, the edit is refused and the row is
    untouched.
- **Frontend** (fast-check): for any valid `BudgetRange` or channel list,
  `parse(serialize(x))` equals `x`. So opening an editor and saving without
  changes never alters the value.
- **Runs in CI at:** `backend-property-tests` and `frontend-tests`.

### 6.3 Integration Tests

- **Backend** (`@pytest.mark.integration`, real DB):
  1. Edit a budget row through the endpoint, render the session's onboarding
     PDF, and check the budget comes from the edited object.
  2. Post a string, and check the response is 400 and the PDF is unchanged.
- **Runs in CI at:** `backend-tests`.

### 6.4 End-to-End Tests

- **Scope:** in a real browser, on the local stack and the shared Neon DB, signed
  in with a server-minted token as in #713's spec:
  1. Edit session 6's budget through the new inputs and save. It is shown as
     money, with status EDITED.
  2. Edit sales channels (add one, remove one) and save. The list is shown.
  3. Enter a max below the min and save. The server's message appears and the
     editor stays open.
- **This writes to the shared production DB** (session 6's two review rows).
  Before running, I'll record both rows' current `final_value`, `status`,
  `reviewed_by` and `reviewed_at`, and restore them afterwards. I'll ask you
  before the first run.
- **Also, read-only:** a count of review rows for these two fields whose
  `final_value` is a string, reported in the PR.
- **Tools:** Playwright, `e2e/structured-field-edit.spec.ts`, behind
  `E2E_LIVE_STACK=1`.
- **Runs in CI at:** not in CI, which has no backend. Run locally before the PR;
  the PR states the result.

## 7. GCP Cost Estimate (per month)

| GCP Service | Resource / Tier | Usage Assumption | Unit Price | Monthly Cost | Source |
|---|---|---|---|---|---|
| Cloud Run (`zorven-backend`) | Existing, unchanged | One in-process validation per edit | n/a | $0.00 incremental | No new resources |
| Cloud Run (`zorven-frontend`) | Existing, unchanged | A few KB of JS | n/a | $0.00 incremental | No new resources |

**Total: $0.00/month incremental**

_Estimate method: nothing is provisioned or metered, so there is no SKU to look
up with gcloud._

## 8. Branching & PR Workflow

- **Branch:** `fix/712-structured-field-edit`, created from `development_main`.
- All commits for this work happen on that branch only. No direct commits to
  `development_main`.
- **Pull request:** into `development_main`. The description:
  - links this plan and states its approval status;
  - shows 6.1–6.3 passing in CI and 6.4's local result;
  - says "Closes #712".
- **Merge:** by the user, once review and CI are green.
- Backend formatting: `black==23.12.1` and `flake8`.

## 9. Risks & Open Questions

- **R1: the new server check refuses a legitimate caller.** There are two callers
  (Assumption 6). The review screen changes in this PR. The wizard sends values
  that have already passed the same validators, and
  `test_wizard_shaped_values_still_accepted` holds that.
- **R2: the stricter text check refuses a legitimate value.** Every `Company`
  text field holds a string, and both callers send strings for them.
- **R3: the helper move breaks the wizard.** Covered by the existing
  `AssetUploadForm` tests and the round-trip property test.

**Decisions needed**

- **D-1: review-screen edits reaching the profile.** Recommendation: file a
  separate issue and plan it after this one. It needs its own decisions: whether
  to write on edit or on submit, and how that interacts with PG-06.
- **D-2: proper editors for the other five structured fields.** Recommendation:
  not now. JSON with validation is safe, and the two fields you hit get real
  inputs.

## 10. Approval

| Role | Name | Decision | Date |
|---|---|---|---|
| Reviewer | Project owner | Approved | 2026-12-04 |

**Development may not begin until Status = Approved.**
