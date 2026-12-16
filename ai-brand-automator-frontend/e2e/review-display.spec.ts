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

test('view source opens under the field, with the cleaned transcript and the mission turn marked', async ({ page }) => {
  await openReview(page);

  // The raw transcript repeats each sentence once per mic; it is the legal
  // record and must not be what "View source" fetches.
  const transcriptCalls: string[] = [];
  // This spec is read-only: the local stack is the production database.
  const writes: string[] = [];
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname;
    if (/\/recordings\/[^/]+\/(clean-)?transcript\/$/.test(path)) {
      transcriptCalls.push(path);
    }
    if (!['GET', 'HEAD', 'OPTIONS'].includes(request.method()) && path.includes('/onboarding/')) {
      writes.push(`${request.method()} ${path}`);
    }
  });

  const mission = card(page, 'Mission Statement');
  const scrollBefore = await page.evaluate(() => window.scrollY);
  await mission.getByRole('button', { name: 'View source for Mission Statement' }).click();

  // Inside the card: no drawer, no dialog over the page.
  const panel = mission.getByRole('region', { name: 'Source for Mission Statement' });
  await expect(
    panel.getByText(/Highlighted: where this was said .* in the cleaned transcript/),
  ).toBeVisible();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(
    mission.getByRole('button', { name: 'Hide source for Mission Statement' }),
  ).toHaveAttribute('aria-expanded', 'true');

  // One cleaned turn is the source, not one line per microphone.
  const marked = panel.locator('[data-source="true"]');
  await expect(marked).toHaveCount(1);
  await expect(marked.getByText('Source')).toBeVisible();

  expect(transcriptCalls.length).toBeGreaterThan(0);
  expect(transcriptCalls.every((path) => path.endsWith('/clean-transcript/'))).toBe(true);

  // Centred: the marked turn sits within the middle half of the scrolling pane.
  const pane = panel.getByTestId('source-pane');
  const paneBox = await pane.boundingBox();
  const lineBox = await marked.first().boundingBox();
  expect(paneBox && lineBox).toBeTruthy();
  const lineMid = lineBox!.y + lineBox!.height / 2;
  expect(lineMid).toBeGreaterThan(paneBox!.y + paneBox!.height * 0.25);
  expect(lineMid).toBeLessThan(paneBox!.y + paneBox!.height * 0.75);
  // Centring scrolled the pane, not the page under the reviewer.
  expect(await page.evaluate(() => window.scrollY)).toBe(scrollBefore);

  // The value can be edited with the source still in view. Cancel, never Save.
  const edit = mission.getByRole('button', { name: 'Edit', exact: true });
  await expect(edit).toBeEnabled();
  await edit.click();
  await expect(mission.getByRole('textbox')).toBeVisible();
  // The edit box shows the whole value: nothing is left to scroll to.
  const box = mission.getByRole('textbox');
  expect(await box.inputValue()).not.toBe('');
  expect(
    await box.evaluate((el) => el.scrollHeight - el.clientHeight),
  ).toBeLessThanOrEqual(0);
  await expect(mission.getByRole('button', { name: 'Save' })).toBeEnabled();
  await expect(marked).toBeVisible();
  await mission.getByRole('button', { name: 'Cancel' }).click();
  await expect(mission.getByRole('textbox')).toHaveCount(0);
  await expect(panel).toBeVisible();

  // A second field's source opens without closing the first.
  const other = page
    .getByRole('button', { name: /^View source for (?!Mission Statement)/ })
    .first();
  await other.click();
  await expect(page.getByRole('region', { name: /^Source for / })).toHaveCount(2);

  // Pressing the button again closes it.
  await mission.getByRole('button', { name: 'Hide source for Mission Statement' }).click();
  await expect(panel).toHaveCount(0);

  expect(writes).toEqual([]);
});

test('the edit box shows the whole value, however long', async ({ page }) => {
  await openReview(page);

  // Read-only: every editor is opened and cancelled, never saved.
  const writes: string[] = [];
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname;
    if (!['GET', 'HEAD', 'OPTIONS'].includes(request.method()) && path.includes('/onboarding/')) {
      writes.push(`${request.method()} ${path}`);
    }
  });

  // Name the cards first: a card's Edit button goes away while it is edited,
  // so a locator built on that button would stop matching mid-loop.
  const titles = await page
    .locator('div.rounded-lg')
    .filter({ has: page.getByRole('button', { name: 'Edit', exact: true }) })
    .locator('h4')
    .allTextContents();
  expect(titles.length).toBeGreaterThan(0);

  let checked = 0;
  let tallest = 0;
  for (const title of [...new Set(titles)]) {
    const cardEl = card(page, title).first();
    await cardEl.getByRole('button', { name: 'Edit', exact: true }).click();
    const boxes = cardEl.locator('textarea');
    if ((await boxes.count()) > 0) {
      const size = await boxes.first().evaluate((el) => ({
        hidden: el.scrollHeight - el.clientHeight,
        height: el.clientHeight,
      }));
      expect(size.hidden, title).toBeLessThanOrEqual(0);
      tallest = Math.max(tallest, size.height);
      checked += 1;
    }
    await cardEl.getByRole('button', { name: 'Cancel' }).click();
  }

  expect(checked).toBeGreaterThan(0);
  // At least one value needs more than the old three-row box (76px), so
  // this run did exercise a value that used to be cut off.
  expect(tallest).toBeGreaterThan(76);
  expect(writes).toEqual([]);
});

test('editing a long value near the end of the list keeps the view still and survives a narrower window', async ({ page }) => {
  await openReview(page);

  // Read-only: text is typed into the editor and then cancelled.
  const writes: string[] = [];
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname;
    if (!['GET', 'HEAD', 'OPTIONS'].includes(request.method()) && path.includes('/onboarding/')) {
      writes.push(`${request.method()} ${path}`);
    }
  });

  // The last card whose editor is a text box taller than the old three rows.
  const titles = await page
    .locator('div.rounded-lg')
    .filter({ has: page.getByRole('button', { name: 'Edit', exact: true }) })
    .locator('h4')
    .allTextContents();
  let target: Locator | null = null;
  for (const title of [...new Set(titles)].reverse()) {
    const cardEl = card(page, title).first();
    await cardEl.getByRole('button', { name: 'Edit', exact: true }).click();
    const boxes = cardEl.locator('textarea');
    if ((await boxes.count()) > 0 && (await boxes.first().evaluate((el) => el.clientHeight)) > 76) {
      target = cardEl;
      break;
    }
    await cardEl.getByRole('button', { name: 'Cancel' }).click();
  }
  expect(target).not.toBeNull();
  const box = target!.locator('textarea').first();

  // Scroll every scrolling ancestor (and the page) as far down as it goes,
  // which is where a shrinking page would pull the view up.
  const scrollState = () =>
    box.evaluate((el) => {
      const tops: number[] = [window.scrollY];
      for (let node = el.parentElement; node; node = node.parentElement) {
        if (node.scrollHeight > node.clientHeight + 1) tops.push(node.scrollTop);
      }
      return tops;
    });
  await box.evaluate((el) => {
    for (let node = el.parentElement; node; node = node.parentElement) {
      if (node.scrollHeight > node.clientHeight + 1) node.scrollTop = node.scrollHeight;
    }
    window.scrollTo(0, document.body.scrollHeight);
  });
  expect(Math.max(...(await scrollState()))).toBeGreaterThan(0);

  // The first key lets the browser bring the caret into view, which is its
  // own scrolling. From there on, typing must not move anything.
  await box.focus();
  await page.keyboard.type('x');
  const before = await scrollState();
  expect(Math.max(...before)).toBeGreaterThan(0);
  await page.keyboard.type('yz and some more words');
  expect(await scrollState()).toEqual(before);
  expect(await box.evaluate((el) => el.scrollHeight - el.clientHeight)).toBeLessThanOrEqual(0);

  // Narrower window: the text wraps onto more lines and the box follows.
  const heightWide = await box.evaluate((el) => el.clientHeight);
  const viewport = page.viewportSize()!;
  await page.setViewportSize({ width: 700, height: viewport.height });
  await expect
    .poll(() => box.evaluate((el) => el.scrollHeight - el.clientHeight))
    .toBeLessThanOrEqual(0);
  expect(await box.evaluate((el) => el.clientHeight)).toBeGreaterThanOrEqual(heightWide);
  await page.setViewportSize(viewport);

  await target!.getByRole('button', { name: 'Cancel' }).click();
  expect(writes).toEqual([]);
});

test('a field that was already edited can be edited again', async ({ page }) => {
  await openReview(page);

  // Read-only: the editor is opened and cancelled, never saved.
  const writes: string[] = [];
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname;
    if (!['GET', 'HEAD', 'OPTIONS'].includes(request.method()) && path.includes('/onboarding/')) {
      writes.push(`${request.method()} ${path}`);
    }
  });

  const edited = page
    .locator('div.rounded-lg')
    .filter({ has: page.getByRole('heading', { level: 4 }) })
    .filter({ has: page.getByText('EDITED', { exact: true }) });
  test.skip((await edited.count()) === 0, 'this session has no edited field to check');

  const first = edited.first();
  const editButton = first.getByRole('button', { name: 'Edit', exact: true });
  await expect(editButton).toBeEnabled();
  await editButton.click();
  await expect(first.getByRole('button', { name: 'Save' })).toBeEnabled();
  await first.getByRole('button', { name: 'Cancel' }).click();

  expect(writes).toEqual([]);
});
