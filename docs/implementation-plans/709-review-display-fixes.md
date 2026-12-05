# Implementation Plan: OIA review screen display fixes (follow-up to #709)

**Status:** Approved (2026-12-03) <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-03
**Target Environment:** GCP — Production (frontend only, `zorven-frontend` on Cloud Run)

> Development on this story may not begin until Status = Approved.

## 1. User Story

As a reviewer on the OIA review screen, I want each field's value to read the way
a person would write it, and **View source** to show me the exact line it came
from, so that I can confirm or correct a field without decoding JSON or markdown
or searching the transcript.

Reported while testing session 6 after #711.

**Acceptance criteria**

- **AC-1 (structured values):** a `marketing_budget_range` value renders as money,
  not JSON:
  - `{min: 5000, max: 5000, period: "monthly", currency: "USD"}` reads
    **$5,000 per month**.
  - A real range reads **$2,000 – $5,000 per month**.
  - A missing `max` reads **From $2,000 per month**.

  `sales_channels` renders as a list ("Direct — Dine-in dining and corporate
  catering"). Other JSON values render as readable lists or label/value lines,
  never raw `{}`/`[]` syntax.
- **AC-2 (source highlight):** **View source** marks the exact transcript
  segment(s) whose start and end times match the field's `source_span`. They get
  a distinct outline and a "Source" tag, and the first one is scrolled to the
  centre of the panel. If no segment matches exactly, every segment fully inside
  the span is marked. If none is inside it either, the panel falls back to the
  current behaviour (the nearest segment by start time).
- **AC-3 (markdown):** text values render as formatted markdown: bold, italic,
  lists, headings and line breaks. Raw HTML in a value is shown as text, never
  executed.
- **AC-4 (no regressions):** editing still starts from the raw text of the value.
  Editing structured fields is out of scope, see #712. The AI-generated label and
  the confirm/edit buttons are unchanged.

## 2. Assumptions

1. **The data is good and the display is wrong.** Checked on session 6: all 24
   source spans match a transcript segment's `t_start`/`t_end` to within 0.05 s.
   Two of them (`desired_outcomes`, `target_audience`) match two segments, the same
   speech picked up by two microphones. So exact matching is reliable, with
   containment as a safety net.
2. **The second-microphone duplicate.** These are separate segments with
   near-identical times, and the source span points at one of them. Matching
   within 0.05 s also catches the duplicate when its times agree, which is the
   desired effect: both copies of the sentence are marked.
3. **Markdown appears only in text values.** Structured values are JSON and get
   the structured renderer, not markdown.
4. **The existing markdown library is safe here.** `react-markdown` ^10 with
   `remark-gfm` is already a dependency (used by `chat/MarkdownMessage.tsx`).
   By default it does not render raw HTML, which covers the safety part of AC-3.
   `rehype-highlight` is not needed and won't be used.
5. **Currency formatting** uses the browser's `Intl.NumberFormat` with the stored
   ISO 4217 code. An unknown code falls back to "5,000 XYZ" instead of throwing.
6. **Period words:** the backend help text only documents `monthly`. Known periods
   map to "per month", "per year", "per quarter" and "per week". Any other value is
   shown as stored ("per fortnight").
7. **Channel labels** reuse the list in `AssetUploadForm.tsx` (`online_store` →
   "Online Store", and so on). `direct` and `social` will be added there if
   missing. An unknown channel gets a title-cased label.
8. **Jest and `react-markdown`:** `react-markdown` is ESM-only, and no existing
   Jest test loads it, because the chat tests replace `MessageBubble` with a test
   double. If Jest can't load it, `transformIgnorePatterns` in `jest.config.js`
   gets the unified/remark/micromark package family added. That would be the only
   config change.

## 3. Tech Stack

The Zorven default is Python + Django REST Framework, but this change is
**frontend-only**: Next.js 15, React 19 and TypeScript strict, using libraries
already installed. No backend, API or schema change.

## 4. Scope & Non-Goals

**In scope**

- A display formatter for structured values, used by `ProvenanceCard`.
- Markdown rendering of text values in `ProvenanceCard`.
- Exact-segment highlighting and centring in `ProvenanceDrawer` /
  `TranscriptView`.

**Not in scope**

- Editing structured values with proper forms, and backend type checks for edits
  (#712).
- Changing what the extraction or generation prompts produce. Markdown stays in
  the stored value; we only render it.
- Audio playback in the source panel (still a no-op, as in K-01).
- Highlighting the exact *words* within a segment. Spans are segment-level, and
  word-level spans would need backend work.
- The wizard forms, and other screens that show these fields.

## 5. Detailed Design

### 5.1 Data Model / Migrations

N/A: no model or migration change.

### 5.2 API Contract

N/A: unchanged. The panel already receives `source_span`
(`{recording_id, t_start, t_end}`) and the transcript endpoint's `segments`.

### 5.3 Business Logic / Services

**New `src/lib/provenance-format.ts`** holds pure functions with no React:

- `formatBudget(v)` → `string | null`. Returns null if `v` isn't a budget-shaped
  object, so the generic path takes over.
- `formatChannels(v)` → `{label, notes}[] | null`.
- `describeValue(fieldName, value)` → a tagged result:
  - `{kind: 'empty'}`
  - `{kind: 'text', text}`: strings, numbers and booleans
  - `{kind: 'budget', text}`
  - `{kind: 'items', items: {label?, text}[]}`: channels, lists of objects
    (products, customer_proof) and lists of strings (`audience_languages`)
  - `{kind: 'pairs', pairs: [label, text][]}`: flat objects such as
    `digital_presence`
  - `{kind: 'json', text}`: the last resort for deeply nested values only

  The field name chooses budget or channel formatting first. Otherwise the shape
  of the value decides.

**New `src/components/onboarding/ProvenanceValue.tsx`** renders that result:

- `text` → `ReviewMarkdown`.
- `budget` → a single line.
- `items` → a `<ul>`.
- `pairs` → a `<dl>`.
- `json` → `<pre>`.

**New `ReviewMarkdown`**, in the same file, is a small wrapper around
`ReactMarkdown` + `remarkGfm` with the review card's type scale. It uses the same
Digital Twilight classes as `MarkdownMessage`, but is compact (no copy button, no
syntax highlighting). Links open in a new tab with
`rel="noopener noreferrer"`. `MarkdownMessage` stays as it is: it is chat-specific
and is not reused.

**`ProvenanceCard.tsx`** replaces the
`<p className="whitespace-pre-wrap">{displayValue(...)}</p>` block with
`<ProvenanceValue field={row.field_name} value={row.extracted_value} />`.
`displayValue` stays for the edit textarea, so editing is unchanged (AC-4).

**`TranscriptView.tsx`** gains an optional prop
`sourceSpan?: {t_start: number; t_end: number}`.

- `findSourceSegments(segments, span, eps = 0.05)` (exported, pure) returns
  segment indices:
  - first, segments whose start and end times both match the span;
  - else, segments that lie fully inside the span;
  - else, `[]`.
- Marked segments get:
  - the classes `ring-1 ring-amber-400/70 bg-amber-400/10`;
  - a small "Source" tag;
  - `data-source="true"` and `aria-current="true"`.
- On mount, the first marked segment is scrolled to `block: 'center'`. This
  replaces the `initialTime` lookup when a span is given.
- An effect sets `autoFollow` to false when a span is present, so the "now
  playing" tint doesn't sit on another line. With no playback in the panel, that
  tint is the misleading one.
- When `sourceSpan` is absent or no segment matches, the behaviour is exactly as
  today. The meeting tab doesn't pass the prop, so it is unaffected.

**`ProvenanceDrawer.tsx`** passes `sourceSpan={row.source_span}` and shows a
one-line hint above the transcript: "Highlighted: where this was said
(mm:ss–mm:ss)".

### 5.4 Async / Background Jobs

N/A.

## 6. Testing Strategy

No mocks or test doubles of our own code. Unit tests render the real components
with real `react-markdown`. Integration and end-to-end tests use the real Django
backend and the real Neon database.

### 6.1 Unit Tests

- **Scope:** the formatter functions, `findSourceSegments`, and component
  rendering of `ProvenanceValue` and `TranscriptView` with `sourceSpan`.
- **Tools:** Jest + React Testing Library (jsdom).
- **Runs in CI at:** the frontend `npm test` job.
- **Example cases:**
  - `formats an equal min and max budget as one amount per period`: $5,000 per
    month.
  - `formats a range, an open-ended max, and an unknown currency without
    throwing`.
  - `labels known channels and title-cases unknown ones`.
  - `renders bold, numbered lists and line breaks from markdown`: no `**` left
    in the text.
  - `shows raw html in a value as text, not markup`: `<img onerror>` is not in
    the DOM as an element.
  - `marks the exactly matching segment and its duplicate microphone copy`.
  - `falls back to segments contained in the span, then to today's behaviour`.
  - `scrolls the first source segment to the centre`: asserts the
    `scrollIntoView` call on the real element (jsdom's no-op is spied on, not
    replaced).
  - `editing a markdown value still starts from the raw text` (AC-4).
  - The existing `ProvenanceCard` origin tests stay green.

### 6.2 Property-Based Tests

- **Scope:** two real invariants:
  - `describeValue` never throws and never returns output containing `[object
    Object]`, for any JSON value.
  - `findSourceSegments` only returns indices that are inside the span or match
    it within eps. When some segment matches exactly, it returns no merely
    contained segment.
- **Tools:** `fast-check`, a **new dev dependency** (decision Q1; the frontend
  has no property-testing library today).
- **Runs in CI at:** the same `npm test` job (`numRuns: 200`).
- **Example cases:**
  - `describeValue is total over arbitrary JSON`.
  - `findSourceSegments returns only qualifying segments and prefers exact
    matches`.

### 6.3 Integration Tests

- **Scope:** the panel and the card running against **real backend responses**.
  - A Jest test feeds `ProvenanceDrawer` and `ProvenanceCard` a fixture captured
    once from the live endpoints for session 6: the review list and
    `GET /onboarding/recordings/85/transcript/`, saved to
    `src/components/onboarding/__tests__/fixtures/`.
  - It asserts that `mission_statement`'s source marks segment 124, not the sales
    line 118 above it, which is today's bug.
  - Capturing real payloads means the test fails if the API shape drifts from
    what the component expects.
- **Tools:** Jest + RTL. Fixture capture uses a one-off script run through the
  backend container's Django shell with `APIClient`. It is checked in, reads
  only, and writes nothing to the database.
- **Runs in CI at:** the frontend `npm test` job.
- **Example cases:**
  - `session 6 mission statement source highlights the matching segment`.
  - `session 6 budget and sales channels render without json syntax`.

### 6.4 End-to-End Tests

- **Scope:** the real browser, the Next.js dev server, Kong, Django and the shared
  Neon database, driven through the review tab of a real session.
- **Tools:** Playwright (`e2e/review-display.spec.ts`).
- **Setup:**
  - A global setup step mints a JWT for an existing user through the backend
    container's Django shell and puts it in `localStorage`. No password is
    entered.
  - It reads the session in place. Nothing is written, so it is safe on the
    shared database.
  - Decision Q2 covers which session and user.
- **Runs in CI at:** not in CI. The existing Playwright specs are local-only, and
  CI has no backend stack. This spec runs locally before the PR, and the PR
  states its result.
- **Example cases:**
  - `budget card reads "$5,000 per month"`.
  - `ai-generated value shows formatted list, no asterisks`.
  - `view source on mission statement highlights and centres the source line`:
    asserts the highlighted element is inside the drawer's viewport, by
    bounding-box geometry jsdom cannot give.

## 7. GCP Cost Estimate (per month)

| GCP Service | Resource / Tier | Usage Assumption | Unit Price | Monthly Cost | Source |
|---|---|---|---|---|---|
| Cloud Run (`zorven-frontend`) | Existing service, unchanged sizing | Same request volume; the bundle grows by about 0 KB because `react-markdown` and `remark-gfm` are already shipped for chat | n/a | $0.00 incremental | No new resources |
| Artifact Registry | Existing frontend image | One more image version per deploy, already the norm | n/a | $0.00 incremental | No new resources |

**Total: $0.00/month incremental**

_Estimate method: nothing is provisioned and nothing consumes metered APIs, so no
lookup was needed. Not verified with the gcloud Billing Catalog, because there is
no new SKU to price._

## 8. Branching & PR Workflow

- **Branch:** `fix/709-review-display`, created from `development_main`. The
  ticket is #709, the issue whose testing found these bugs. Q3 offers a new issue
  instead.
- All commits for this work happen on that branch only. No direct commits to
  `development_main`.
- **Pull request:** from the branch into `development_main`.
  - The description links this plan and states its approval status.
  - It shows all four test layers passing: 6.1–6.3 in CI, and 6.4 run locally
    with its result included.
  - It says "Part #709", not "Closes".
- **Merge:** by the user, into `development_main`, once review and CI are green.
  `main` only after OIA testing.
- **Deploy:** the frontend redeploys through the normal `docker-publish.yml` →
  `deploy-gcp.yml` path. Nothing new to register.

## 9. Risks & Open Questions

**Risks**

- **R1: Jest can't load the ESM markdown library.** Mitigation: Assumption 8, a
  `transformIgnorePatterns` entry. Checked first, before any other work.
- **R2: Markdown changes how plain extracted text looks.** A transcript-derived
  value containing `*` or a leading `1.` would now be formatted. On session 6 no
  extracted value contains markdown characters. The risk is small, and the
  rendered result is still the same words.
- **R3: A future span from a different segmentation won't match exactly.** The
  containment fallback, then today's behaviour, covers it.

**Decisions needed**

- **Q1: add `fast-check` as a dev dependency for 6.2?** *Recommendation: yes.* It
  is the standard JS property-testing library, dev-only and not shipped.
- **Q2: which session and user should the end-to-end test read?**
  *Recommendation: session 6 and its owner, read-only*, minting a token in the
  Django shell. The alternative is a dedicated e2e session seeded and torn down
  on the shared Neon database, which is more isolated but writes to the
  production database.
- **Q3: ticket.** *Recommendation: use #709 with "Part #709"*, since these are
  #709 test findings. Otherwise I file a new issue and branch from that.

## 10. Approval

| Role | Name | Decision | Date |
|---|---|---|---|
| Reviewer | Project owner | Approved; Q1–Q3 taken as recommended (fast-check yes; e2e reads session 6 read-only; Part #709) | 2026-12-03 |

**Development may not begin until Status = Approved.**
