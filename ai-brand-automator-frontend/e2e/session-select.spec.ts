/**
 * #714 · one click on a sidebar session opens it, and it stays open.
 *
 * Runs against the local docker stack (Kong → Django → the shared Neon DB)
 * and the Next dev server, reading an existing session in place. Nothing is
 * written. Not in CI's Playwright run (CI has no backend). Run it with
 *
 *   E2E_LIVE_STACK=1 npx playwright test e2e/session-select.spec.ts
 *
 * Sign-in: no password is typed. A JWT for the session's owner is minted in
 * the backend container exactly as POST /tenants/switch/ mints one (the
 * server takes the workspace from the token's active_tenant_id claim).
 */

import { execFileSync } from 'node:child_process';

import { expect, test, type Page } from '@playwright/test';

const SESSION_ID = Number(process.env.E2E_REVIEW_SESSION ?? 6);
const BACKEND_CONTAINER =
  process.env.E2E_BACKEND_CONTAINER ?? 'ai-brand-automator-backend';

interface Auth {
  access: string;
  refresh: string;
  tenant: string;
  company: string;
}

function mintTokens(): Auth {
  const script = [
    'import json',
    'from apps.onboarding.models import OnboardingSession',
    'from brand_automator.auth_views import TenantAwareRefreshToken',
    `s = OnboardingSession.objects.get(pk=${SESSION_ID})`,
    't = TenantAwareRefreshToken.for_user(s.created_by)',
    't["active_tenant_id"] = s.tenant_id',
    // company is nullable; the sidebar shows 'Unassigned company' then.
    'company = s.company.name if s.company else "Unassigned company"',
    'print("E2E_TOKENS=" + json.dumps({"access": str(t.access_token), "refresh": str(t), "tenant": str(s.tenant_id), "company": company}))',
  ].join('\n');
  const out = execFileSync(
    'docker',
    ['exec', BACKEND_CONTAINER, 'python', 'manage.py', 'shell', '-c', script],
    { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] },
  );
  const line = out.split('\n').find((l) => l.startsWith('E2E_TOKENS='));
  if (!line) throw new Error('could not mint a token for the session owner');
  return JSON.parse(line.slice('E2E_TOKENS='.length)) as Auth;
}

let auth: Auth;

test.setTimeout(120_000);

test.beforeAll(() => {
  auth = mintTokens();
});

async function signIn(page: Page) {
  await page.addInitScript((a: Auth) => {
    localStorage.setItem('access_token', a.access);
    localStorage.setItem('refresh_token', a.refresh);
    localStorage.setItem('active_tenant_id', a.tenant);
  }, auth);
}

/** The sidebar row is "<company> <date> <status>"; the header's workspace
 * switcher is also named after the company, so anchor on the date. */
function sessionRow(page: Page) {
  const company = auth.company.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return page.getByRole('button', {
    name: new RegExp(`^${company} \\d+/\\d+/\\d{4}`),
  });
}

test('one click opens the session and it stays open', async ({ page }) => {
  await signIn(page);
  await page.goto('/onboarding');

  await sessionRow(page).click();
  await page.waitForURL(new RegExp(`[?&]session=${SESSION_ID}\\b`));

  const overview = page.getByRole('tab', { name: 'Overview' });
  await expect(overview).toBeVisible();
  // The old bug cleared the selection in the render that followed the URL
  // push, unmounting the overview. Wait for the overview to finish its own
  // fetch, which is only reachable if the selection survived that render,
  // rather than for a fixed time a slow dev server could outlast.
  // (The Overview tab and the overview body mount in the same render.)
  await expect(page.getByText('Loading questions…')).toHaveCount(0, {
    timeout: 30_000,
  });
  await expect(overview).toBeVisible();
  await expect(page.getByText('Select a session to get started')).toHaveCount(0);
});

test('a ?session= link highlights the row and opens the session (#716 AC-1)', async ({
  page,
}) => {
  await signIn(page);
  await page.goto(`/onboarding?session=${SESSION_ID}&tab=overview`);

  await expect(sessionRow(page)).toHaveClass(/bg-brand-electric\/10/, {
    timeout: 60_000,
  });
  await expect(page.getByRole('tab', { name: 'Overview' })).toHaveAttribute(
    'aria-selected',
    'true',
  );
  await expect(page.getByText('Select a session to get started')).toHaveCount(0);
});

test('back and forward reopen the session (#716 AC-4)', async ({ page }) => {
  await signIn(page);
  await page.goto(`/onboarding?session=${SESSION_ID}&tab=overview`);
  const overview = page.getByRole('tab', { name: 'Overview' });
  await expect(overview).toBeVisible({ timeout: 60_000 });

  // "New Session" leaves the session for the calendar, in-app (a router push).
  await page.getByRole('button', { name: 'New Session' }).click();
  await page.waitForURL(/tab=calendar-chat/);
  await expect(overview).toHaveCount(0);

  await page.goBack();
  await page.waitForURL(new RegExp(`[?&]session=${SESSION_ID}\\b`));
  await expect(overview).toBeVisible();
  await expect(sessionRow(page)).toHaveClass(/bg-brand-electric\/10/);

  await page.goForward();
  await page.waitForURL(/tab=calendar-chat/);
  await expect(overview).toHaveCount(0);
});

test('a link to an unknown session falls back to the calendar (#716 AC-3)', async ({
  page,
}) => {
  await signIn(page);
  await page.goto('/onboarding?session=99999999&tab=overview');

  await page.waitForURL(/\/onboarding\?tab=calendar$/, { timeout: 60_000 });
  await expect(page.getByRole('tab', { name: 'Overview' })).toHaveCount(0);
});
