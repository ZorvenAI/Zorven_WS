# Implementation Plan: First click on a sidebar session sticks (#714)

**Status:** Approved (2026-12-03) <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-03
**Target Environment:** GCP — Production (frontend only, `zorven-frontend` on Cloud Run)

> Development on this story may not begin until Status = Approved.

## 1. User Story

As a user of `/onboarding`, when I click a session in the sidebar, it opens and
stays open, so I don't have to click twice.

**Acceptance criteria**

- **AC-1:** one click on a sidebar session opens its detail pane and tabs, and
  they stay open after the URL updates to `?session=<id>`.
- **AC-2:** opening `/onboarding?session=<id>` directly highlights that session's
  row in the sidebar. Today `"6" === 6` is false, so the row isn't highlighted.
- **AC-3:** switching from one session to another still clears the old selection
  first. That is the behaviour the faulty check was meant to provide.
- **AC-4:** while a meeting is recording, clicking a different session is still
  refused, and clicking the recording session still works.

## 2. Assumptions

1. **The cause, confirmed in a real browser on 2026-12-03 (while writing the
   #713 e2e test):**
   - `GET /onboarding/sessions/` returns `"id": 6`, a number.
   - `OnboardingSessionSummary.id` is typed `string`, and the URL param is the
     string `"6"`.
   - So in `OnboardingUnified.tsx:80`, `selectedSession.id !== sessionParam` is
     true right after the click's own URL push, and the selection is cleared.
2. **The same mismatch also breaks:**
   - the sidebar highlight (`SessionListSidebar.tsx:125,186`, where
     `selectedSessionId === session.id` compares the URL string with a number);
   - the recording guard (`OnboardingUnified.tsx:103`).

   One fix at the source covers all three.
3. **Where to fix it:** normalise `id` to a string where session JSON enters the
   frontend, in `lib/onboarding-sessions.ts`: `listSessions`, `getSessionDetail`
   and `submitReview`. That makes the declared `id: string` type true. Patching
   only line 80 would leave the other two bugs.

   Session ids are only ever compared, or put into URLs and API paths. Nothing
   does arithmetic on them, so a string is safe everywhere. Checked with a
   repo-wide search: no other onboarding comparison relies on a numeric id.
4. **Out of scope:** other id fields in the same file (`recording_id`,
   `session_id` on other types). They aren't involved in this bug and get no
   change.

## 3. Tech Stack

Frontend only: Next.js 15, React 19, TypeScript strict. No backend change. The API
keeps returning a number, and the frontend adapts at its boundary.

## 4. Scope & Non-Goals

**In scope**

- Normalising the session id in the three API functions above.
- A comment on `OnboardingSessionSummary.id` saying the id is normalised on the
  way in.

**Not in scope**

- Changing the Django serializer to return a string id. Other clients (OIA,
  tests) may rely on the number.
- Removing the second-click workaround in `e2e/review-display.spec.ts`. It lives
  in #713, which isn't merged yet, and it is conditional: it only clicks again if
  the tabs aren't showing. So it is harmless once this fix lands. A follow-up
  after both merge will delete it.

## 5. Detailed Design

### 5.1 Data Model / Migrations

N/A.

### 5.2 API Contract

N/A: unchanged on the wire.

### 5.3 Business Logic / Services

In `lib/onboarding-sessions.ts`:

```ts
function normaliseSession<T extends { id: string | number }>(s: T): T & { id: string } {
  return { ...s, id: String(s.id) };
}
```

- `listSessions` maps its results through `normaliseSession`.
- `getSessionDetail` and `submitReview` return `normaliseSession(json)`.

The components themselves don't change.

### 5.4 Async / Background Jobs

N/A.

## 6. Testing Strategy

### 6.1 Unit Tests

- **Scope:** the boundary functions, and `OnboardingUnified` with the sidebar.
- **Tools:** Jest + RTL.
- **Runs in CI at:** `frontend-tests`.
- **Example cases:**
  - `listSessions returns string ids when the api sends numbers`.
  - `one click on a session keeps it selected after the url updates` (AC-1):
    - Renders `OnboardingUnified` with the API returning `id: 6`.
    - The router updates the search params the way Next does.
    - Asserts the Overview tab is still present after the push.
    - This test fails on today's code.
  - `deep link highlights the matching sidebar row` (AC-2).
  - `switching sessions clears the previous selection` (AC-3).
  - `recording blocks switching to another session` (AC-4).

  These follow the existing onboarding test pattern of replacing `apiClient`
  and `next/navigation` with test doubles, a unit-level isolation the
  testing-strategy reference allows. Real-stack coverage is in 6.4.

### 6.2 Property-Based Tests

- **Scope:** for any id (a positive integer, or a string of digits), the
  normalised session id equals `String(id)`, and comparing it to the
  URL-encoded param round-trips: `new URLSearchParams({session: id}).get('session')
  === normalised.id`.
- **Tools:** `fast-check` (added by #713; if #713 hasn't merged yet, this branch
  adds the same dev dependency).
- **Runs in CI at:** `frontend-tests`, 200 runs.

### 6.3 Integration Tests

- **Scope:** `listSessions` against the real API response shape.
  `lib/__tests__/onboarding-sessions.test.ts` already exercises `listSessions`
  through `apiClient`. A case is added there that feeds the payload exactly as
  Django returns it (`"id": 6`, `"tenant": 11`, …) and asserts a string id.
- **Runs in CI at:** `frontend-tests`.

### 6.4 End-to-End Tests

- **Scope:** in a real browser, on the local stack and the shared Neon DB, signed
  in with a server-minted token (no password), read-only:
  1. On `/onboarding`, **one** click on session 6's row shows the session tabs,
     and they are still there 2 seconds later.
  2. Opening `/onboarding?session=6` highlights the row.
- **Tools:** Playwright, `e2e/session-select.spec.ts`, behind `E2E_LIVE_STACK=1`
  like #713's spec.
- **Runs in CI at:** not in CI (no backend there). It is run locally before the
  PR, and the PR states the result.

## 7. GCP Cost Estimate (per month)

| GCP Service | Resource / Tier | Usage Assumption | Unit Price | Monthly Cost | Source |
|---|---|---|---|---|---|
| Cloud Run (`zorven-frontend`) | Existing, unchanged | Same traffic; a few bytes of JS | n/a | $0.00 incremental | No new resources |

**Total: $0.00/month incremental**

_Estimate method: nothing is provisioned or metered, so there is no SKU to look up
with gcloud._

## 8. Branching & PR Workflow

- **Branch:** `fix/714-session-select`, created from `development_main`.
- All commits for this work happen on that branch only. No direct commits to
  `development_main`.
- **Pull request:** into `development_main`. The description links this plan and
  states its approval status, shows 6.1–6.3 passing in CI and 6.4's local result,
  and says "Closes #714".
- **Merge:** by the user, once review and CI are green.

## 9. Risks & Open Questions

- **R1: something depends on the id being a number.** The search found none in
  onboarding, but a numeric id could flow into a `===` comparison against another
  number elsewhere. Mitigation: the full Jest suite and `tsc`. The type already
  says `string`, so any code assuming a number is already wrong by its own types.
- **R2: two open PRs touch onboarding tests.** #713 and this branch touch
  different files except possibly `package.json` (`fast-check`). Whichever merges
  second will need a trivial lockfile rebase.

**Decisions needed:** none. The fix location (normalise at the API boundary,
rather than patching line 80 or changing the backend) is recommended in
Assumption 3. Say so if you'd prefer otherwise.

## 10. Approval

| Role | Name | Decision | Date |
|---|---|---|---|
| Reviewer | Project owner | Approved | 2026-12-03 |

**Development may not begin until Status = Approved.**
