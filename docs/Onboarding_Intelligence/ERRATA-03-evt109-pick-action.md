# ERRATA-03 — EVT-109 records a picked competing value as `PICK`

**Supersedes**: the EVT-109 row of §12 in
`Onboarding_Intelligence_Agent_Design_Document_v2_2.docx` (action
`CONFIRM/EDIT`), and narrows L-02 AC-2 in
`Onboarding_Intelligence_Agent_User_Story_Backlog_v2_1.docx`.

**Authoritative source**: `ai-brand-automator/apps/onboarding/events.py`
(`ACTION_CONFIRM`, `ACTION_EDIT`, `ACTION_PICK`) and the `edit` action in
`apps/onboarding/views.py`.

**Decided**: #728, plan `docs/implementation-plans/728-candidate-pick-not-a-correction.md`
(approved 2026-12-10).

---

## 1. EVT-109 action values

| Action | When | `edit_distance` |
|--------|------|-----------------|
| `CONFIRM` | Reviewer accepts the extracted value | 0 |
| `EDIT` | Reviewer types a value | Levenshtein(extracted, final) |
| `PICK` | Reviewer settles a `CONFLICT` by choosing one of the competing values (#725) | 0 |

The payload keys don't change: `event_ref, field_name, action,
edit_distance, classification`. It still carries no values.

**Why a third action.** A `CONFLICT` only opens on a row a reviewer had
already confirmed or edited (J-05). Picking a competing value is a choice
between two machine extractions, not a correction of one. Recorded as `EDIT`
with the distance from the first extraction, it lowered §17.3's
confirm-without-edit rate and raised the mean edit distance for a value a
human had accepted.

## 2. Golden-dataset candidates (L-02 AC-2)

A `PICK` emits **no** golden-dataset candidate. L-02 AC-2 says a candidate is
emitted "when the final value differs from `extracted_value`"; that now holds
for `EDIT` only. A pick holds no human-written value, so it has nothing to
teach the extraction prompt, and scoring it would mark an accepted
extraction as wrong.

## 3. Guard

`POST /onboarding/provenance/{id}/edit/` takes `from_candidate: true` only
when the row is in `CONFLICT` and `final_value` equals one of its stored
`conflict_candidates`, compared as sorted-key JSON so that type matters
(`1200` is not `1200.0`, `1` is not `true`). The row then stores the
candidate's own value.
Otherwise it returns 409 and writes nothing, so a client can't record a
typed correction as a pick to keep it out of these metrics.
