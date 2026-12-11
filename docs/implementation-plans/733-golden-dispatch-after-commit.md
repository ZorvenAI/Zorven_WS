# Implementation Plan: Golden-candidate dispatch runs inside the edit transaction (#733)

**Status:** Approved <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-10
**Target Environment:** GCP — Production (`zorven-backend` on Cloud Run)

> Development on this story may not begin until Status = Approved.

> **How this plan was written.** The `zorven-implementation-plan` skill's
> template and reference files are still missing. This plan uses the same
> structure as the approved #719, #725, #735 and #728 plans.

## 1. Problem

`ProvenanceViewSet.edit` (`apps/onboarding/views.py`, now ~line 1681) calls
`emit_golden_candidate.delay(...)` inline. The action runs under
`@db_transaction.atomic` and holds a `select_for_update` lock on the row.

1. **A broker outage loses the edit.** With Redis down, `.delay()` retries the
   connection for about 20 s (the same "Retry limit exceeded while trying to
   reconnect to the Celery result store backend" as #729) with the row still
   locked, then raises. The block rolls back `final_value`, the status and the
   `Company` write (#719), and the reviewer gets a 500. The task's own
   docstring says its failure must never reach the operator.
2. **A candidate can go out for an edit that never committed.** The task is
   queued before commit. If anything after it fails, OIA (SKL-OIA-13) still
   receives a pair the reviewer never saved.

Verified in the code:

- The same file already defers work with `db_transaction.on_commit` for
  consent revocation (`views.py:480`, `:498`), and `publish_consent_revoked`
  (`commands.py`) catches broker errors and logs them.
- `emit_golden_candidate` is `@shared_task(bind=True, max_retries=3)` without
  `ignore_result`, so with the Redis result backend sending it also touches
  the result store. Nothing reads its result.
- Its only caller is `edit`.

## 2. Scope

All in `ai-brand-automator/apps/onboarding/`.

### 2.1 Dispatch after commit, and never fail the edit

- The edit builds the candidate's arguments as now, then registers
  `db_transaction.on_commit(...)` to send them. Django discards on-commit
  callbacks when the transaction rolls back, so a failed edit sends nothing.
- The send catches any exception and logs a warning
  `golden_candidate_not_queued` with the field name and the error type, never
  the values.

So a broker failure after commit leaves the edit saved and returns 200.

### 2.2 Fail fast instead of holding the request

After commit the row lock is gone, but the request would still wait out
~20 s of reconnect retries. So:

- the task is marked `ignore_result=True`, so sending it doesn't touch the
  result backend;
- ~~the send uses `apply_async(kwargs=..., retry=False)`~~ (D-1, changed
  during implementation; see the note below).

> **Implementation note (D-1 measured, then changed).** With the broker and
> the result backend both on a closed port, one send took:
>
> | send | time |
> |---|---|
> | `.delay()` (before) | 19.1 s, then the result-store `RuntimeError` |
> | `retry=False` | 19.1 s, same |
> | `ignore_result=True`, default publish retry | **0.62 s**, `OperationalError` |
> | `ignore_result=True` + `retry=False` | 6.07 s |
>
> The 20 s was all the result backend. `retry=False` doesn't avoid it, and
> with `ignore_result` it is *slower*: it skips Celery's short retry policy
> (0 / 0.2 / 0.2 s) and falls through to kombu's connect loop, which retries
> for the 4 s `broker_connection_timeout`. So the send keeps `.delay()`
> with Celery's default publish retry, and the fast failure comes from
> `ignore_result`.
>
> **Amended after review.** That holds only for a broker that *refuses*.
> One that drops packets (an unreachable Memorystore IP) left the send
> blocked on the OS connect timeout per attempt: still hung after 45 s
> against `10.255.255.1`. The pooled connection has no socket timeout. The
> send now uses its own connection with `socket_connect_timeout` and
> `socket_timeout` of 1 s and `retry_policy={"max_retries": 1}`: ~2 s
> black-holed, ~0.6 s refused. The global broker settings are unchanged,
> because the worker's long-polling reads must not time out at 1 s.

### What this does not deliver

- **A candidate lost to an outage isn't replayed**, only logged (D-2).
- **Other inline `.delay()` calls inside atomic blocks** elsewhere aren't
  changed here. I'll list any I find in the PR.

## 3. Assumptions

1. **A-1** Nothing depends on the task being queued inside the transaction
   (verified: one caller).
2. **A-2** `ignore_result=True` changes nothing observable: no code reads
   this task's `AsyncResult`.

## 4. Decisions needing your call

- **D-1 Fail fast on a broker error.** *Recommended: `retry=False`.* The
  reviewer is waiting on the click, and a dropped candidate costs one sample.
  Keeping Celery's default publish retries would keep the edit safe but add
  ~20 s to every edit during an outage. *(Measured during implementation:
  the ~20 s was the result backend, not the publish retries. Fail-fast is
  kept by `ignore_result=True` with the default retry; see §2.2.)*
- **D-2 No outbox for candidates.** *Recommended: log and drop.* A durable
  outbox (a table drained by a beat task) would survive outages, but it's a
  new table and task for data nothing consumes yet (Kafka is off). Worth
  filing once L-03/L-04 read the topic.

## 5. Testing

No mocks. Celery is pointed at a genuinely closed local port, as the issue
asks; OIA is the existing real local HTTP stub.

### 5.1 Unit (`apps/onboarding/tests/test_golden_dispatch.py`)

- **Broker down:** Celery's broker and result backend set to a closed port.
  An Admin's typed edit returns 200, the row is EDITED, `Company` has the
  value (#719), `golden_candidate_not_queued` is logged, and the request
  finishes in under 5 s (today: ~20 s, then a 500). Run against the current
  code first to show it fails.
- **Sent only on commit:** with on-commit callbacks captured but not run
  (pytest-django's `django_capture_on_commit_callbacks`), the edit returns and
  the OIA stub has received nothing; running the captured callbacks then
  delivers exactly one candidate with the same payload as today.
- **Unchanged:** a pick (#728) and a GENERATED row (#709) register no send.

### 5.2 Property

Not applicable: no input space beyond the cases above.

### 5.3 Integration

The existing golden-candidate, pick and provenance API suites still pass.

### 5.4 E2E

The live-stack `structured-field-edit.spec.ts` runs unchanged against the
local stack; its edits go through this path.

## 6. GCP cost

None.

## 7. Git workflow

Branch `fix/733-golden-dispatch-after-commit` from `development_main`, PR into
`development_main`, `Closes #733`. Backend `black==23.12.1`. Ships with the
next `zorven-backend` deploy; no migration.
