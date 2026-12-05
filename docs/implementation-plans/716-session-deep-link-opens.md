# Implementation Plan: A `?session=` link opens the session (#716)

**Status:** Approved (2026-12-04) <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-04
**Target Environment:** GCP — Production (frontend only, `zorven-frontend` on Cloud Run)

> Development on this story may not begin until Status = Approved.

## 1. User Story

As a user of `/onboarding`, when I open a link to a session (shared link,
bookmark, page refresh, or browser back/forward), that session opens with its
tabs, without my having to click it in the sidebar.

**Acceptance criteria**

- **AC-1:** loading `/onboarding?session=<id>&tab=<tab>` opens that session once
  the session list has loaded: tab bar shown, `<tab>` active, sidebar row
  highlighted.
- **AC-2:** loading `/onboarding?session=<id>` with no `tab` opens it on Overview.
- **AC-3:** if `<id>` isn't in the list (deleted, or in another workspace), the
  page shows the normal empty state and the URL is replaced with the calendar
  view (`?tab=calendar`), so a refresh doesn't repeat the miss.
- **AC-4:** browser back/forward between two sessions switches the open session.
  Today it clears the selection and shows the empty state.
- **AC-5:** #714's behaviour is unchanged: one click opens a session, switching
  sessions works, and a recording still blocks switching to another session.

## 2. Assumptions

1. **Cause, confirmed in code** (`OnboardingUnified.tsx`):
   - `selectedSession` starts as `null` (line 64), and the only thing that sets
     it is a sidebar click (`handleSelectSession`).
   - When `?session=` changes to a different id (back/forward), the render-time
     adjustment (lines 74–83) sets it to `null` and nothing re-selects.
   - The sidebar row is highlighted only through the fallback
     `selectedSession?.id ?? sessionParam` (line 189). The tab bar and bodies
     need `selectedSession`.
2. **The list is already loaded** by `SessionListSidebar` (`listSessions()`,
   lines 88–105). The shell can reuse it through a callback instead of fetching
   it a second time, or fetching the one session's detail separately.
3. **The list holds every session the user can open.** `listSessions` reads all
   pages through `getList`. A session missing from it is not openable from this
   page (AC-3).
4. **No recording can be active on page load**, so AC-1 needs no recording
   check. Back/forward during a recording is already constrained by the
   recording guard and is not changed.

## 3. Tech Stack

Frontend only: Next.js 15, React 19, TypeScript strict. No backend change.

## 4. Scope & Non-Goals

**In scope**

- `SessionListSidebar`: report the loaded list to its parent.
- `OnboardingUnified`: keep the reported list, and resolve the session for
  `?session=` from it on load and whenever the param changes.
- Removing the second-click fallback in `e2e/review-display.spec.ts`, which this
  makes unnecessary (noted in #713, #715 and #716).

**Not in scope**

- Refreshing an open session's status when the sidebar list reloads. The open
  session keeps the summary it was opened with, as today.
- Any backend change.

## 5. Detailed Design

### 5.1 Data Model / Migrations

N/A.

### 5.2 API Contract

N/A: no new requests. The page makes the same `GET /onboarding/sessions/` as now.

### 5.3 Business Logic / Services

**`SessionListSidebar.tsx`:** a new optional prop
`onSessionsLoaded?: (sessions: OnboardingSessionSummary[]) => void`, called after
each successful `listSessions()`.

**`OnboardingUnified.tsx`:**

- `const [sessions, setSessions] = useState<OnboardingSessionSummary[] | null>(null)`;
  `null` means "not loaded yet".
- A pure helper, exported for tests:

  ```ts
  export function resolveSelection(
    sessions: OnboardingSessionSummary[] | null,
    sessionParam: string | null,
  ): { session: OnboardingSessionSummary | null; missing: boolean }
  ```

  - No param → `{ session: null, missing: false }`.
  - List not loaded → `{ session: null, missing: false }`, so the page waits.
  - Found → `{ session, missing: false }`.
  - Loaded but not found → `{ session: null, missing: true }`.
- `handleSessionsLoaded(list)`: stores `list`. If nothing is selected and
  `sessionParam` is set, it applies `resolveSelection`: select the found
  session, or, if `missing`, `updateUrl(null, 'calendar', { replace: true })`.
- In the existing render-time adjustment, when the param changes to a different
  id, select `resolveSelection(sessions, sessionParam).session` instead of
  `null` (AC-4). If that lookup is `missing`, the URL replace runs in an effect,
  because a navigation can't happen during render.
- `handleSelectSession` and the recording guard are unchanged (AC-5).

**`e2e/review-display.spec.ts`:** delete the "click again if the tabs aren't
visible" fallback, and open the session directly by link, which is now the
simplest route.

### 5.4 Async / Background Jobs

N/A.

## 6. Testing Strategy

### 6.1 Unit Tests

- **Scope:** `resolveSelection`, and `OnboardingUnified` with the real sidebar,
  in `OnboardingUnified.test.tsx`, which already exists from #715. Only
  `apiClient` (the network), `next/navigation` and the tab bodies are stood in,
  as that suite already does.
- **Tools:** Jest + RTL.
- **Example cases:**
  - `a deep link opens the session once the list loads` (AC-1): the Overview
    tab and body are shown with no click.
  - `a deep link with tab=review opens on Review` (AC-1).
  - `a deep link without tab opens on Overview` (AC-2).
  - `an unknown session id falls back to the calendar and replaces the url`
    (AC-3): `router.replace` is called with `?tab=calendar`, and `push` is not.
  - `back and forward switch the open session` (AC-4): the URL store moves
    6 → 7 → 6 and the body follows.
  - The four #715 tests stay as they are (AC-5).
- **Runs in CI at:** `frontend-tests`.

### 6.2 Property-Based Tests

- **Scope:** `resolveSelection`, using fast-check for random session lists and
  params:
  - it returns the session whose id equals the param, if one exists;
  - `missing` is true exactly when the list is loaded, the param is set and no
    id matches;
  - it never returns a session when the param is null.
- **Tools:** `fast-check`, already a dev dependency.
- **Runs in CI at:** `frontend-tests`, 200 runs.

### 6.3 Integration Tests

- **Scope:** the component path from the list request to the open session:
  `listSessions` → sidebar → `onSessionsLoaded` → shell → tab bar. It runs with
  the session payload exactly as Django returns it (numeric ids, as in #715), so
  the id normalisation is in the path. This is the deep-link case in 6.1,
  written against the real response shape, so it is listed once there rather
  than duplicated.
- **Runs in CI at:** `frontend-tests`.

### 6.4 End-to-End Tests

- **Scope:** in a real browser, on the local stack and the shared Neon DB, signed
  in with a server-minted token (no password), read-only:
  1. `session-select.spec.ts`: the existing link test is extended. Opening
     `/onboarding?session=6&tab=overview` now shows the Overview tab, not just
     the highlight.
  2. A new case: going back from session 6 to the calendar and forward again
     reopens session 6.
  3. `review-display.spec.ts` without its fallback: its three tests still pass.
- **Tools:** Playwright, behind `E2E_LIVE_STACK=1`.
- **Runs in CI at:** not in CI, which has no backend. Run locally before the PR;
  the PR states the result. Each new assertion is also run once with the fix
  reverted, to show it fails.

## 7. GCP Cost Estimate (per month)

| GCP Service | Resource / Tier | Usage Assumption | Unit Price | Monthly Cost | Source |
|---|---|---|---|---|---|
| Cloud Run (`zorven-frontend`) | Existing, unchanged | Same traffic; no new requests | n/a | $0.00 incremental | No new resources |

**Total: $0.00/month incremental**

_Estimate method: nothing is provisioned or metered, so there is no SKU to look
up with gcloud._

## 8. Branching & PR Workflow

- **Branch:** `fix/716-session-deep-link`, created from `development_main`.
- All commits for this work happen on that branch only. No direct commits to
  `development_main`.
- **Pull request:** into `development_main`. The description:
  - links this plan and states its approval status;
  - shows 6.1–6.3 passing in CI and 6.4's local result;
  - says "Closes #716".
- **Merge:** by the user, once review and CI are green.

## 9. Risks & Open Questions

- **R1: a late list response overrides a click.** If the user clicks a session
  before the list arrives, `handleSessionsLoaded` sees a selection already made
  and leaves it alone. A unit test covers this.
- **R2: a redirect loop on a missing id.** The fallback uses `replace` to a URL
  with no `session`, and `resolveSelection` with no param never reports
  `missing`, so it runs at most once.
- **R3: it overlaps with #712's PR.** No shared files. #712 touches the review
  card, the wizard's page 4 helpers and the backend; this touches the onboarding
  shell, the sidebar and two e2e specs. Neither changes `package.json`.

**Decisions needed:** none. The one choice, reusing the sidebar's list rather
than fetching the session's detail separately, is explained in Assumption 2. Say
if you'd prefer otherwise.

## 10. Approval

| Role | Name | Decision | Date |
|---|---|---|---|
| Reviewer | Project owner | Approved | 2026-12-04 |

**Development may not begin until Status = Approved.**
