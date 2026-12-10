/**
 * #712 · editing the budget and sales channels on the review screen keeps
 * their shape, and the server refuses a wrong one.
 *
 * Runs against the local docker stack (Kong → Django → the shared Neon DB)
 * and the Next dev server. Not in CI's Playwright run (CI has no backend):
 *
 *   E2E_LIVE_STACK=1 npx playwright test e2e/structured-field-edit.spec.ts
 *
 * THIS WRITES TO THE SHARED DB: it edits the session's
 * marketing_budget_range and sales_channels review rows. beforeAll records
 * both rows' review state and afterAll restores it exactly, so the session
 * is left as it was found. The restore runs even if a test fails. It
 * refuses to start where Kafka is enabled (see assertNoDownstreamSideEffects).
 * If a run is killed before afterAll, the next run restores the rows first
 * (see PENDING_RESTORE). While it runs, anyone viewing the session sees the
 * test values for a few seconds.
 *
 * Sign-in: no password is typed. A JWT for the session's owner is minted in
 * the backend container, as POST /tenants/switch/ mints one.
 */

import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { expect, test, type Locator, type Page } from '@playwright/test';

const SESSION_ID = Number(process.env.E2E_REVIEW_SESSION ?? 6);
const BACKEND_CONTAINER =
  process.env.E2E_BACKEND_CONTAINER ?? 'ai-brand-automator-backend';
const FIELDS = ['marketing_budget_range', 'sales_channels'] as const;

interface Auth {
  access: string;
  refresh: string;
  tenant: string;
  company: string;
}

function djangoShell(script: string, marker: string): string {
  const out = execFileSync(
    'docker',
    ['exec', BACKEND_CONTAINER, 'python', 'manage.py', 'shell', '-c', script],
    { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] },
  );
  const line = out.split('\n').find((l) => l.startsWith(`${marker}=`));
  if (!line) throw new Error(`backend shell printed no ${marker}`);
  return line.slice(marker.length + 1);
}

function mintTokens(): Auth {
  return JSON.parse(
    djangoShell(
      [
        'import json',
        'from apps.onboarding.models import OnboardingSession',
        'from brand_automator.auth_views import TenantAwareRefreshToken',
        `s = OnboardingSession.objects.get(pk=${SESSION_ID})`,
        't = TenantAwareRefreshToken.for_user(s.created_by)',
        't["active_tenant_id"] = s.tenant_id',
        'company = s.company.name if s.company else "Unassigned company"',
        'print("E2E_TOKENS=" + json.dumps({"access": str(t.access_token), "refresh": str(t), "tenant": str(s.tenant_id), "company": company}))',
      ].join('\n'),
      'E2E_TOKENS',
    ),
  ) as Auth;
}

/** The two rows' review state, serialised by Django so it restores exactly. */
function snapshotRows(): string {
  return djangoShell(
    [
      'from django.core import serializers',
      'from apps.onboarding.models import FieldProvenance',
      `qs = FieldProvenance.objects.filter(session_id=${SESSION_ID}, field_name__in=${JSON.stringify([...FIELDS])})`,
      'assert qs.count() == 2, qs.count()',
      'print("E2E_SNAPSHOT=" + serializers.serialize("json", qs, fields=("status", "final_value", "reviewed_by", "reviewed_at", "conflict_candidates")))',
    ].join('\n'),
    'E2E_SNAPSHOT',
  );
}

function restoreRows(saved: string): void {
  djangoShell(
    [
      'import json',
      'from django.utils.dateparse import parse_datetime',
      'from apps.onboarding.models import FieldProvenance',
      `for obj in json.loads(${JSON.stringify(saved)}):`,
      '    f = obj["fields"]',
      '    FieldProvenance.objects.filter(pk=obj["pk"]).update(',
      '        status=f["status"], final_value=f["final_value"],',
      '        reviewed_by_id=f["reviewed_by"],',
      '        reviewed_at=parse_datetime(f["reviewed_at"]) if f["reviewed_at"] else None,',
      // A snapshot from before #728 has no candidates: none were ever set.
      '        conflict_candidates=f.get("conflict_candidates") or [],',
      '    )',
      'print("E2E_RESTORED=ok")',
    ].join('\n'),
    'E2E_RESTORED',
  );
}

/**
 * The profile's copy of the two fields (#719: an Admin's review edit writes
 * them). JSON-encoded so it restores exactly.
 */
function snapshotCompany(): string {
  return djangoShell(
    [
      'import json',
      'from apps.onboarding.models import OnboardingSession',
      `c = OnboardingSession.objects.get(pk=${SESSION_ID}).company`,
      `print("E2E_COMPANY=" + json.dumps({"pk": c.pk, "fields": {n: getattr(c, n) for n in ${JSON.stringify([...FIELDS])}}}))`,
    ].join('\n'),
    'E2E_COMPANY',
  );
}

/**
 * Restored with save(), not update(): post_save re-queues the RAG sync, so
 * the index gets the original values back after the edit's sync.
 */
function restoreCompany(saved: string): void {
  djangoShell(
    [
      'import json',
      'from onboarding.models import Company',
      `snap = json.loads(${JSON.stringify(saved)})`,
      'c = Company.objects.get(pk=snap["pk"])',
      'for name, value in snap["fields"].items():',
      '    setattr(c, name, value)',
      'c.save(update_fields=[*snap["fields"], "updated_at"])',
      'print("E2E_RESTORED=ok")',
    ].join('\n'),
    'E2E_RESTORED',
  );
}

function profileValue(field: (typeof FIELDS)[number]): unknown {
  return JSON.parse(
    djangoShell(
      [
        'import json',
        'from apps.onboarding.models import OnboardingSession',
        `c = OnboardingSession.objects.get(pk=${SESSION_ID}).company`,
        `print("E2E_VALUE=" + json.dumps(c.${field}))`,
      ].join('\n'),
      'E2E_VALUE',
    ),
  );
}

interface Snapshot {
  rows: string;
  company: string;
}

function restoreAll(saved: Snapshot): void {
  restoreRows(saved.rows);
  restoreCompany(saved.company);
}

/** A pending file from before #719 holds only the rows' JSON array. */
function readPending(text: string): { rows: string; company: string | null } {
  const parsed: unknown = JSON.parse(text);
  if (Array.isArray(parsed)) return { rows: text, company: null };
  return parsed as Snapshot;
}

const OIA_CONTAINER =
  process.env.E2E_OIA_CONTAINER ?? 'ai-brand-automator-onboarding-intelligence';

/**
 * An accepted edit of an extracted row also emits EVT-109 and asks OIA to
 * record a golden-dataset candidate. Restoring the rows can't take those
 * back, so the spec runs only where neither can leave the stack: Django's
 * ONBOARDING_KAFKA_ENABLED off, and OIA with no Kafka bootstrap servers
 * (its producer is then absent and the candidate is dropped).
 */
function assertNoDownstreamSideEffects(): void {
  const djangoKafka = djangoShell(
    [
      'from django.conf import settings',
      'print("E2E_KAFKA=" + str(bool(settings.ONBOARDING_KAFKA_ENABLED)))',
    ].join('\n'),
    'E2E_KAFKA',
  );
  // `sh -c` so an unset variable prints nothing instead of failing.
  const oiaKafka = execFileSync(
    'docker',
    ['exec', OIA_CONTAINER, 'sh', '-c', 'echo "${OIA_KAFKA_BOOTSTRAP_SERVERS:-}"'],
    { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] },
  ).trim();
  if (djangoKafka !== 'False' || oiaKafka !== '') {
    throw new Error(
      'Refusing to run: Kafka is enabled (Django ONBOARDING_KAFKA_ENABLED=' +
        `${djangoKafka}, OIA_KAFKA_BOOTSTRAP_SERVERS=${oiaKafka ? 'set' : 'empty'}). ` +
        'Accepted edits would publish EVT-109 and golden-dataset candidates ' +
        'that restoring the rows cannot undo.',
    );
  }
}

let auth: Auth;
let snapshot: Snapshot | null = null;

test.describe.configure({ mode: 'serial' });
test.setTimeout(120_000);

/**
 * The snapshot also lives on disk until the restore has run. A run killed
 * hard (SIGKILL, a cancelled job) skips afterAll; the next run finds the
 * file and puts the rows back before taking a fresh snapshot. Outside
 * test-results/, which Playwright empties at the start of every run.
 */
const PENDING_RESTORE = join(tmpdir(), `zorven-e2e-712-session-${SESSION_ID}.json`);

test.beforeAll(() => {
  assertNoDownstreamSideEffects();
  if (existsSync(PENDING_RESTORE)) {
    const pending = readPending(readFileSync(PENDING_RESTORE, 'utf8'));
    restoreRows(pending.rows);
    if (pending.company) restoreCompany(pending.company);
    rmSync(PENDING_RESTORE);
  }
  auth = mintTokens();
  snapshot = { rows: snapshotRows(), company: snapshotCompany() };
  writeFileSync(PENDING_RESTORE, JSON.stringify(snapshot));
});

// Each test starts from the rows (and profile) as found: an EDITED row has no
// Edit button (ProvenanceCard allows editing PENDING, CONFIRMED and CONFLICT
// only), so a test after the budget edit would otherwise have nothing to click.
test.beforeEach(() => {
  if (snapshot) restoreAll(snapshot);
});

test.afterAll(() => {
  if (snapshot) {
    restoreAll(snapshot);
    rmSync(PENDING_RESTORE, { force: true });
  }
});

async function openReview(page: Page) {
  await page.addInitScript((a: Auth) => {
    localStorage.setItem('access_token', a.access);
    localStorage.setItem('refresh_token', a.refresh);
    localStorage.setItem('active_tenant_id', a.tenant);
  }, auth);
  await page.goto('/onboarding');
  const company = auth.company.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  await page
    .getByRole('button', { name: new RegExp(`^${company} \\d+/\\d+/\\d{4}`) })
    .click();
  const reviewTab = page.getByRole('tab', { name: 'Review' });
  await expect(reviewTab).toBeVisible();
  await reviewTab.click();
  await expect(page.getByTestId('summary-bar')).toBeVisible({ timeout: 60_000 });
  const toggles = page.getByRole('button', { name: /Auto-filled fields/ });
  for (let i = 0; i < (await toggles.count()); i++) {
    await toggles.nth(i).click();
  }
}

function card(page: Page, title: string): Locator {
  return page
    .locator('div.rounded-lg')
    .filter({ has: page.getByRole('heading', { name: title, exact: true }) });
}

test('a budget edited with inputs is saved and shown as money (AC-1)', async ({ page }) => {
  await openReview(page);
  const budget = card(page, 'Marketing Budget Range');

  await budget.getByRole('button', { name: 'Edit' }).click();
  await budget.getByLabel('Currency').selectOption('USD');
  await budget.getByLabel('Minimum').fill('3100');
  await budget.getByLabel('Maximum').fill('4700');
  await budget.getByLabel('Period').selectOption('quarterly');
  await budget.getByRole('button', { name: 'Save' }).click();

  await expect(budget.getByTestId('provenance-value')).toHaveText(
    /^\$3,100 – \$4,700 per quarter/,
  );
  await expect(budget.getByText('EDITED', { exact: true })).toBeVisible();

  // #719: the reviewer is the tenant owner, so the edit reaches the profile.
  const stored = profileValue('marketing_budget_range') as Record<string, unknown>;
  expect(stored.currency).toBe('USD');
  expect(Number(stored.min)).toBe(3100);
  expect(Number(stored.max)).toBe(4700);
  expect(stored.period).toBe('quarterly');
});

test('sales channels edited by adding and removing are saved as a list (AC-2)', async ({
  page,
}) => {
  await openReview(page);
  const channels = card(page, 'Sales Channels');

  await channels.getByRole('button', { name: 'Edit' }).click();
  const boxes = channels.getByRole('checkbox');
  // Untick everything that was there, then pick exactly two.
  for (let i = 0; i < (await boxes.count()); i++) {
    if (await boxes.nth(i).isChecked()) await boxes.nth(i).uncheck();
  }
  await channels.getByRole('checkbox', { name: 'Wholesale' }).check();
  await channels.getByLabel('Notes for Wholesale').fill('cafés');
  await channels.getByRole('checkbox', { name: 'Retail' }).check();
  await channels.getByRole('button', { name: 'Save' }).click();

  const value = channels.getByTestId('provenance-value');
  await expect(value.getByRole('listitem')).toHaveCount(2);
  await expect(value).toContainText('Wholesale');
  await expect(value).toContainText('cafés');
  await expect(value).not.toContainText('{');

  // #719: the list reached the profile too.
  const stored = profileValue('sales_channels') as { channel: string; notes?: string }[];
  expect(stored.map((c) => c.channel).sort()).toEqual(['retail', 'wholesale']);
  expect(stored.find((c) => c.channel === 'wholesale')?.notes).toBe('cafés');
});

test('a max below the min is refused with the reason, editor kept open (AC-5, AC-6)', async ({
  page,
}) => {
  await openReview(page);
  const budget = card(page, 'Marketing Budget Range');
  const before = (await budget.getByTestId('provenance-value').textContent()) ?? '';

  await budget.getByRole('button', { name: 'Edit' }).click();
  await budget.getByLabel('Minimum').fill('9000');
  await budget.getByLabel('Maximum').fill('100');
  await budget.getByRole('button', { name: 'Save' }).click();

  await expect(budget.getByRole('alert')).toHaveText(
    'max must be greater than or equal to min.',
  );
  await expect(budget.getByLabel('Minimum')).toHaveValue('9000');
  await expect(budget.getByTestId('provenance-value')).toHaveText(before);
  // #719: a refused edit leaves the profile as found.
  expect(profileValue('marketing_budget_range')).toEqual(
    (JSON.parse(snapshot!.company) as { fields: Record<string, unknown> }).fields
      .marketing_budget_range,
  );
});

/** Put the budget row into dispute with one competing value, as J-05 does. */
function disputeBudget(challenger: Record<string, unknown>): void {
  djangoShell(
    [
      'import json',
      'from apps.onboarding.models import FieldProvenance',
      `FieldProvenance.objects.filter(session_id=${SESSION_ID}, field_name="marketing_budget_range").update(`,
      '    status="CONFLICT",',
      `    conflict_candidates=[{"value": json.loads(${JSON.stringify(JSON.stringify(challenger))}), "confidence": 0.8, "classification": "SECONDARY", "source_span": None, "added_at": "2026-12-10T00:00:00+00:00"}],`,
      ')',
      'print("E2E_DISPUTED=ok")',
    ].join('\n'),
    'E2E_DISPUTED',
  );
}

const CHALLENGER = { currency: 'USD', min: 1200, max: 2600, period: 'monthly' };

test('picking a competing value is sent as a pick and settles the dispute (#728)', async ({
  page,
}) => {
  disputeBudget(CHALLENGER);
  await openReview(page);
  const budget = card(page, 'Marketing Budget Range');

  const sent = page.waitForRequest(
    (r) => r.method() === 'POST' && /\/provenance\/\d+\/edit\/$/.test(r.url()),
  );
  await budget.getByRole('button', { name: /Use competing value 1/ }).click();
  expect((await sent).postDataJSON()).toEqual({
    final_value: CHALLENGER,
    from_candidate: true,
  });

  await expect(budget.getByText('EDITED', { exact: true })).toBeVisible();
  await expect(budget.getByTestId('provenance-value')).toHaveText(
    /^\$1,200 – \$2,600 per month/,
  );
  // #719 still applies to a pick: the owner's choice reaches the profile.
  const stored = profileValue('marketing_budget_range') as Record<string, unknown>;
  expect(Number(stored.min)).toBe(1200);
  expect(Number(stored.max)).toBe(2600);
});

test('a pick the server no longer offers is refused and the card reloads (#728)', async ({
  page,
}) => {
  disputeBudget(CHALLENGER);
  await openReview(page);
  const budget = card(page, 'Marketing Budget Range');
  await expect(budget.getByRole('button', { name: /Use competing value 1/ })).toBeVisible();

  // Another run replaced the competing value while this card was open.
  disputeBudget({ ...CHALLENGER, max: 9900 });
  await budget.getByRole('button', { name: /Use competing value 1/ }).click();

  // Reported at page level: the reload can remount the card (#728 review).
  await expect(
    page.getByRole('alert').filter({ hasText: 'That competing value is no longer offered.' }),
  ).toBeVisible();
  // Reloaded: the card now offers the current competing value.
  await expect(budget).toContainText('$9,900');
  expect(profileValue('marketing_budget_range')).toEqual(
    (JSON.parse(snapshot!.company) as { fields: Record<string, unknown> }).fields
      .marketing_budget_range,
  );
});
