# Implementation Plan: Review source opens under the item, not in a side drawer (no ticket)

**Status:** Approved (owner, 2026-12-15; D1 and D2 as recommended)
**Date:** 2026-12-15
**Target Environment:** GCP — Production

Development on this story may not begin until Status = Approved.

## 1. User Story

Reported by the owner while testing the review screen on 2026-12-15:

> When I click on the view source button a pane will open on the right side
> of the screen. I want instead a drop down should open under the item to be
> reviewed and it should show the text there. The user should be able to
> read it there and edit it there and save and confirm there. The right side
> pane adds extra steps in reviewing and slows down the review process, as
> there are a lot more fields to review.

Acceptance criteria:

1. "View source" on a review card opens a panel inside that card, under the
   value. No side drawer, no dimmed page, nothing to close before moving on.
2. The panel shows what the drawer shows today: the cleaned transcript with
   the source turn highlighted and scrolled into the middle of the panel.
3. With the panel open, the card's Confirm, Edit, Save and Cancel all work,
   and the source stays visible while the reviewer edits.
4. Pressing the button again closes the panel. Opening a second card's
   source does not need the first one closed.
5. The raw transcript is still never fetched or shown here.

## 2. Assumptions

1. **"Edit it there" means the field's value, not the transcript.** The
   cleaned transcript is a legal record and stays read-only. The reviewer
   edits the extracted value with the card's existing editor while reading
   the source beside it. If the owner meant editing the transcript text
   itself, this plan is wrong and must be redone.
2. No ticket id and no GitHub issue, per the standing "no new issues" rule.
3. Frontend only. `GET /onboarding/recordings/{id}/clean-transcript/`
   (PR #755) already returns everything the panel needs.
4. The card's edit, save and confirm behaviour (validation, Admin-only
   profile write, conflict candidates) is unchanged; only where the source
   is displayed changes.
5. `ProvenanceCard` is only used by `KeyFindingsReview`, and
   `ProvenanceDrawer` only by `KeyFindingsReview` (checked with grep), so the
   drawer can be deleted outright.
6. Reviewers work on a desktop-width screen; the panel is full card width
   at any width, so narrow screens also work.

## 3. Tech Stack

Next.js 15, React 19, TypeScript, Tailwind (existing frontend). No backend
change, so the Python/DRF default does not apply to this story.

## 4. Scope & Non-Goals

In scope:

- A `SourcePanel` component (the drawer's content, without the overlay).
- `ProvenanceCard` owns an open/closed state and renders the panel.
- `KeyFindingsReview` drops the drawer and its state.
- `ProvenanceDrawer.tsx` and its test file are removed; the tests move.
- Jest, fast-check and live-stack Playwright tests.

Not in scope:

- Editing any transcript.
- Moving to the next card automatically after Confirm.
- Keyboard shortcuts for review.
- The recordings library player (still shows the raw transcript, by the
  earlier D2 decision).
- Any backend, OIA, Kong, compose or deploy-script change.

## 5. Detailed Design

### 5.1 Data Model / Migrations

None.

### 5.2 API Contract

None changed. The panel calls the existing
`getCleanTranscript(recordingId, span?)` only when it is opened.

### 5.3 Business Logic / Services

**`SourcePanel.tsx` (new, from `ProvenanceDrawer.tsx`).** Props: `row`,
`id`. It keeps the drawer's loading logic and every message as they are
(loading, failed, "cleaned transcript not ready", "could not be
pinpointed", media source, no recording). Differences:

- No `fixed` overlay, no backdrop, no `role="dialog"`, no Escape handler.
  It is a `role="region"` labelled "Source for <field>".
- The transcript list sits in a box with a fixed maximum height (about
  18rem) and its own scrollbar (`data-testid="source-pane"` kept).
- Centring sets the box's own `scrollTop`. It does not call
  `scrollIntoView`, which would also scroll the page and move the card
  under the reviewer's cursor.

**`ProvenanceCard.tsx`.**

- New local state `sourceOpen`. The "View source" button becomes a toggle
  with `aria-expanded` and `aria-controls`, and reads "Hide source" when
  open. Its accessible name stays "View source for <field>" / becomes
  "Hide source for <field>".
- The `onViewSource` prop is removed; the button shows whenever the row
  has a source.
- Layout, top to bottom: title and badges, value, conflict candidates,
  editor (when editing), action row, source panel. The action row stays
  where it is, so Confirm and Edit do not move when the panel opens.
- The panel stays open through Edit, Save, Cancel and Confirm. A failed
  save keeps both the editor and the panel open.

**`KeyFindingsReview.tsx`.** Removes `drawerRow`, the three
`onViewSource={setDrawerRow}` props and the `<ProvenanceDrawer>` element.
Each card keeps its own open state, so several can be open at once.

Each open panel makes one request. Two cards from the same recording make
two requests, because each asks the server to mark a different passage.

### 5.4 Async / Background Jobs

None.

## 6. Testing Strategy

No mocks of our own code. Jest tests replace only `global.fetch`, the HTTP
boundary, as the existing drawer tests do.

### 6.1 Unit Tests

`SourcePanel.test.tsx` (the 12 drawer tests, moved and adjusted):

- shows cleaned turns and marks exactly one source turn;
- requests `/clean-transcript/`, never `/transcript/`;
- unusable span: transcript shown, nothing marked, no span in the request;
- not-ready, failed, media-source and no-recording messages;
- the marked turn is centred by the box's `scrollTop`, and
  `scrollIntoView` is not called.

`ProvenanceCard.test.tsx` (added):

- panel is closed at first and no transcript request is made;
- the button opens it, sets `aria-expanded`, and reads "Hide source";
- pressing again closes it;
- no source on the row: no button;
- with the panel open: Edit opens the editor and the panel stays; Save
  calls `onEdit` with the typed value and the panel stays; a refused save
  shows the error and keeps editor and panel; Confirm calls `onConfirm`.

### 6.2 Property-Based Tests

fast-check, in `ProvenanceCard.test.tsx`: for any sequence of clicks on
the toggle, the panel is open exactly when the number of clicks is odd,
and `aria-expanded` agrees with what is rendered.

In `SourcePanel.test.tsx`: for any list of turns and any source index (or
none), the number of marked turns is 1 when an index is given and 0
otherwise, and every turn's text is rendered.

### 6.3 Integration Tests

`KeyFindingsReview.test.tsx`:

- replaces "opens provenance drawer": clicking View source shows the
  region inside that card, and no `dialog` exists on the page;
- two cards opened one after the other are both open, each with its own
  request;
- confirming a card with its source open sends the confirm request.

Backend integration: N/A, no backend code changes; the endpoint's 44
tests from PR #755 stay as they are.

### 6.4 End-to-End Tests

Live-stack Playwright, `e2e/review-display.spec.ts`, session 6, read-only
(the local stack is the production database, so nothing is saved or
confirmed):

- the existing view-source test is rewritten: the panel is inside the
  Mission Statement card, there is no dialog, exactly one turn is marked
  and centred in the panel, and only `/clean-transcript/` is requested;
- with the panel open, the card's Confirm and Edit buttons are visible
  and enabled; Edit opens the editor with the source still visible, then
  Cancel closes the editor. No write request is sent (asserted by
  recording every non-GET request during the test).

Not in CI (no backend there); run locally and reported in the PR.

## 7. GCP Cost Estimate (per month)

| GCP Service | Resource / Tier | Usage Assumption | Unit Price | Monthly Cost | Source |
|---|---|---|---|---|---|
| Cloud Run (`zorven-frontend`) | existing | same page, same request per source opened | n/a | $0.00 | No new resource; no pricing lookup needed |

**Total: $0/month**

_Estimate method: nothing is provisioned or resized, so no Billing Catalog
lookup was run._

## 8. Branching & PR Workflow

- **Branch:** `feat/review-inline-source-panel`, created from
  `development_main` (which now includes PR #755). No ticket id.
- All commits for this change happen on that branch only.
- **Pull Request:** opened from the branch, targeting `development_main`.
- The PR description links this plan and states its approval status.
- The PR shows 6.1–6.3 passing in CI and the 6.4 local run result.
- **Merge:** into `development_main` by the owner once CI is green.

Deployment: frontend only. No compose, Kong, backend or deploy-script
change. Locally the running `npm run dev` picks it up without a restart.

## 9. Risks & Open Questions

- **D1 — how much transcript the panel shows.** Recommended: the whole
  cleaned transcript in a fixed-height box, opened at the highlighted
  turn, as the drawer does today. The reviewer sees the passage at once
  and can scroll for context. The alternative is to show only the
  highlighted turn with one turn either side and a "show whole
  transcript" link: shorter, but it shows nothing useful for the findings
  whose passage could not be pinpointed.
- **D2 — one panel or many.** Recommended: each card opens and closes on
  its own, so opening the next card's source never closes or moves the
  one being read. The alternative is to close the previous panel
  automatically, which shifts the page while the reviewer is working.
- A long review list with many panels open is taller. Each panel is
  capped at about 18rem, so this is bounded.
- If assumption 1 is wrong (the owner wants to edit transcript text),
  that conflicts with the rule that transcripts are legal records.

## 10. Approval

| Role | Name | Decision | Date |
|---|---|---|---|
| Owner | Owner | Approved, with D1 and D2 as recommended | 2026-12-15 |
