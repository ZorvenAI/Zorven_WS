/**
 * #709 follow-up · the review tab as a reviewer sees it, on the real stack.
 *
 * Runs against the local docker stack (Kong → Django → the shared Neon DB)
 * and the Next dev server, reading an existing session in place. Nothing is
 * written. It is not in CI's Playwright run: CI has no backend. Run it with
 *
 *   E2E_LIVE_STACK=1 npx playwright test e2e/review-display.spec.ts
 *
 * Sign-in: no password is typed. A JWT for the session's owner is minted in
 * the backend container exactly as POST /tenants/switch/ mints one (the
 * server takes the workspace from the token's active_tenant_id claim, not
 * from the X-Tenant-ID header), and placed where the app keeps it.
 *
 * What this adds over the Jest suites: real API payloads (not test rows),
 * and real layout. "The source line is centred in the panel" is geometry,
 * which jsdom cannot measure.
 */

import { execFileSync } from 'node:child_process';

import { expect, test, type Locator, type Page } from '@playwright/test';

const SESSION_ID = Number(process.env.E2E_REVIEW_SESSION ?? 6);
const BACKEND_CONTAINER =
  process.env.E2E_BACKEND_CONTAINER ?? 'ai-brand-automator-backend';

interface Auth {
  access: string;
  refresh: string;
  /** The session's workspace; the app sends it as X-Tenant-ID. */
  tenant: string;
}

function mintTokens(): Auth {
  const script = [
    'import json',
    'from apps.onboarding.models import OnboardingSession',
    'from brand_automator.auth_views import TenantAwareRefreshToken',
    `s = OnboardingSession.objects.get(pk=${SESSION_ID})`,
    't = TenantAwareRefreshToken.for_user(s.created_by)',
    't["active_tenant_id"] = s.tenant_id',
    'print("E2E_TOKENS=" + json.dumps({"access": str(t.access_token), "refresh": str(t), "tenant": str(s.tenant_id)}))',
  ].join('\n');
  const out = execFileSync(
    'docker',
    ['exec', BACKEND_CONTAINER, 'python', 'manage.py', 'shell', '-c', script],
    { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] },
  );
  const line = out.split('\n').find((l) => l.startsWith('E2E_TOKENS='));
  if (!line) throw new Error('could not mint a token for the review session owner');
  return JSON.parse(line.slice('E2E_TOKENS='.length)) as Auth;
}

let auth: Auth;

test.setTimeout(120_000);

test.beforeAll(() => {
  auth = mintTokens();
});

async function openReview(page: Page) {
  await page.addInitScript((a: Auth) => {
    localStorage.setItem('access_token', a.access);
    localStorage.setItem('refresh_token', a.refresh);
    // As the workspace picker does: the session lives in this tenant.
    localStorage.setItem('active_tenant_id', a.tenant);
  }, auth);
  // A ?session= link opens the session on the named tab (#716).
  await page.goto(`/onboarding?session=${SESSION_ID}&tab=review`);
  const reviewTab = page.getByRole('tab', { name: 'Review' });
  await expect(reviewTab).toHaveAttribute('aria-selected', 'true', {
    timeout: 60_000,
  });
  await expect(page.getByTestId('summary-bar')).toBeVisible({ timeout: 60_000 });
  // Secondary fields are folded away by default; open every section.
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

test('budget reads as money, sales channels as a list', async ({ page }) => {
  await openReview(page);

  const budget = card(page, 'Marketing Budget Range').getByTestId('provenance-value');
  await expect(budget).toHaveText(/^\$[\d,]+( – \$[\d,]+)? per \w+$/);

  const channels = card(page, 'Sales Channels').getByTestId('provenance-value');
  await expect(channels.getByRole('listitem').first()).toBeVisible();
  await expect(channels).not.toContainText('{');
  await expect(channels).not.toContainText('"');
});

test('an AI-generated value is formatted, not raw markdown', async ({ page }) => {
  await openReview(page);

  const generated = page
    .locator('div.rounded-lg')
    .filter({ hasText: 'AI-generated' })
    .getByTestId('provenance-value');
  await expect(generated.first()).toBeVisible();
  for (const value of await generated.all()) {
    await expect(value).not.toContainText('**');
  }
});

test('view source shows the cleaned transcript and marks the turn the mission came from', async ({ page }) => {
  await openReview(page);

  // The raw transcript repeats each sentence once per mic; it is the legal
  // record and must not be what "View source" fetches.
  const transcriptCalls: string[] = [];
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname;
    if (/\/recordings\/[^/]+\/(clean-)?transcript\/$/.test(path)) {
      transcriptCalls.push(path);
    }
  });

  await card(page, 'Mission Statement')
    .getByRole('button', { name: 'View source for Mission Statement' })
    .click();

  const drawer = page.getByRole('dialog', { name: 'Source evidence' });
  await expect(
    drawer.getByText(/Highlighted: where this was said .* in the cleaned transcript/),
  ).toBeVisible();

  // One cleaned turn is the source, not one line per microphone.
  const marked = drawer.locator('[data-source="true"]');
  await expect(marked).toHaveCount(1);
  await expect(marked.getByText('Source')).toBeVisible();

  expect(transcriptCalls.length).toBeGreaterThan(0);
  expect(transcriptCalls.every((path) => path.endsWith('/clean-transcript/'))).toBe(true);

  // Centred: the marked turn sits within the middle half of the scrolling pane.
  const pane = drawer.getByTestId('source-pane');
  const paneBox = await pane.boundingBox();
  const lineBox = await marked.first().boundingBox();
  expect(paneBox && lineBox).toBeTruthy();
  const lineMid = lineBox!.y + lineBox!.height / 2;
  expect(lineMid).toBeGreaterThan(paneBox!.y + paneBox!.height * 0.25);
  expect(lineMid).toBeLessThan(paneBox!.y + paneBox!.height * 0.75);

  // Nothing else is tinted as "now playing".
  await expect(drawer.locator('.bg-brand-electric\\/10')).toHaveCount(0);
});
