/**
 * #714 · picking a session in the sidebar keeps it picked.
 *
 * The API sends session ids as numbers. Before the fix, the click selected
 * session 6, pushed `?session=6`, and the URL-sync check `6 !== "6"` then
 * cleared the selection — the first click never stuck.
 *
 * What runs for real: OnboardingUnified, SessionListSidebar and
 * lib/onboarding-sessions (so the id normalisation is in the path).
 * What is stood in: `apiClient` (the network), `next/navigation` (a small
 * URL store that re-renders on push, as the app router does), and the tab
 * bodies, which fetch their own data and are not what is under test.
 */

import React, { useSyncExternalStore } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';

import { apiClient } from '@/lib/api';
import fc from 'fast-check';

import OnboardingUnified, { resolveSelection } from '@/components/onboarding/OnboardingUnified';

jest.mock('@/lib/api', () => ({
  apiClient: { get: jest.fn(), post: jest.fn(), patch: jest.fn() },
}));

// ── URL store standing in for the Next app router ──────────────────────────
let search = new URLSearchParams();
const listeners = new Set<() => void>();
const navigate = (url: string) => {
  search = new URLSearchParams(url.split('?')[1] ?? '');
  listeners.forEach((l) => l());
};
const router = { push: jest.fn(navigate), replace: jest.fn(navigate) };

jest.mock('next/navigation', () => ({
  useRouter: () => router,
  useSearchParams: () =>
    useSyncExternalStore(
      (cb: () => void) => {
        listeners.add(cb);
        return () => listeners.delete(cb);
      },
      () => search,
    ),
}));

jest.mock('@/hooks/useTenantRole', () => ({
  useTenantRole: () => ({
    role: 'owner',
    isOwner: true,
    isAdmin: true,
    canEdit: true,
    canManageTeam: true,
  }),
}));

// Tab bodies: stand-ins that expose only what the shell passes them.
jest.mock('@/components/onboarding/CalendarTab', () => ({
  __esModule: true,
  default: () => <div>calendar</div>,
}));
jest.mock('@/components/onboarding/SessionOverviewTab', () => ({
  __esModule: true,
  default: ({ sessionId }: { sessionId: string }) => (
    <div data-testid="overview-body">overview {sessionId}</div>
  ),
}));
jest.mock('@/components/onboarding/MeetingTab', () => ({
  __esModule: true,
  default: ({ onRecordingChange }: { onRecordingChange: (a: boolean) => void }) => (
    <button type="button" onClick={() => onRecordingChange(true)}>
      start recording
    </button>
  ),
}));
jest.mock('@/components/onboarding/KeyFindingsReview', () => ({
  __esModule: true,
  default: ({ sessionId }: { sessionId: string }) => (
    <div data-testid="review-body">review {sessionId}</div>
  ),
}));
jest.mock('@/components/onboarding/DescriptionTab', () => ({
  __esModule: true,
  default: () => <div>description</div>,
}));
jest.mock('@/components/onboarding/DocumentsTab', () => ({
  __esModule: true,
  default: () => <div>documents</div>,
}));

/** Session rows exactly as Django serialises them: numeric ids. */
const SESSIONS = [
  {
    id: 6,
    tenant: 11,
    company: 10,
    company_name: 'Pomodoro',
    status: 'REVIEW_PENDING',
    questionnaire: null,
    created_at: '2026-12-02T15:00:00Z',
    updated_at: '2026-12-02T18:00:00Z',
  },
  {
    id: 7,
    tenant: 11,
    company: 12,
    company_name: 'Kalyani Roasters',
    status: 'GATHERED',
    questionnaire: null,
    created_at: '2026-12-01T15:00:00Z',
    updated_at: '2026-12-01T18:00:00Z',
  },
];

function respond(body: unknown, status = 200): Response {
  return {
    ok: status < 400,
    status,
    json: async () => body,
    text: async () => JSON.stringify(body),
  } as unknown as Response;
}

const mockedGet = apiClient.get as jest.MockedFunction<typeof apiClient.get>;

beforeEach(() => {
  jest.clearAllMocks();
  search = new URLSearchParams();
  mockedGet.mockImplementation(async (path: string) =>
    path.startsWith('/onboarding/sessions/')
      ? respond({ count: SESSIONS.length, next: null, previous: null, results: SESSIONS })
      : respond({ detail: 'not found' }, 404),
  );
});

function row(company: string) {
  return screen.getByRole('button', { name: new RegExp(`^${company}`) });
}

async function renderShell() {
  render(<OnboardingUnified />);
  await screen.findByRole('button', { name: /^Pomodoro/ });
}

it('one click on a session keeps it selected after the url updates (AC-1)', async () => {
  await renderShell();

  fireEvent.click(row('Pomodoro'));

  expect(router.push).toHaveBeenCalledWith('/onboarding?session=6&tab=overview', {
    scroll: false,
  });
  expect(search.get('session')).toBe('6');
  // The detail pane survived the URL sync that used to clear it.
  expect(await screen.findByTestId('overview-body')).toHaveTextContent('overview 6');
  expect(screen.getByRole('tab', { name: 'Overview' })).toBeInTheDocument();
  expect(screen.queryByText('Select a session to get started')).toBeNull();
});

it('a deep link highlights the matching sidebar row (AC-2)', async () => {
  search = new URLSearchParams('session=6&tab=overview');
  await renderShell();

  expect(row('Pomodoro').className).toContain('bg-brand-electric/10');
  expect(row('Kalyani Roasters').className).not.toContain('bg-brand-electric/10');
});

it('switching to another session moves the selection (AC-3)', async () => {
  await renderShell();

  fireEvent.click(row('Pomodoro'));
  expect(await screen.findByTestId('overview-body')).toHaveTextContent('overview 6');

  fireEvent.click(row('Kalyani Roasters'));
  expect(search.get('session')).toBe('7');
  await waitFor(() =>
    expect(screen.getByTestId('overview-body')).toHaveTextContent('overview 7'),
  );
  expect(row('Kalyani Roasters').className).toContain('bg-brand-electric/10');
  expect(row('Pomodoro').className).not.toContain('bg-brand-electric/10');
});

it('while recording, another session cannot be picked but the same one can (AC-4)', async () => {
  await renderShell();

  // Kalyani is GATHERED, so it has a Meeting tab.
  fireEvent.click(row('Kalyani Roasters'));
  fireEvent.click(await screen.findByRole('tab', { name: 'Meeting' }));
  fireEvent.click(await screen.findByRole('button', { name: 'start recording' }));
  router.push.mockClear();

  fireEvent.click(row('Pomodoro'));
  expect(router.push).not.toHaveBeenCalled();
  expect(search.get('session')).toBe('7');

  await act(async () => {
    fireEvent.click(row('Kalyani Roasters'));
  });
  expect(router.push).toHaveBeenCalledTimes(1);
  expect(search.get('session')).toBe('7');
});

// ── #716 · a ?session= link opens the session ──────────────────────

it('a deep link opens the session once the list loads (AC-1)', async () => {
  search = new URLSearchParams('session=6&tab=overview');
  await renderShell();

  expect(await screen.findByTestId('overview-body')).toHaveTextContent('overview 6');
  expect(screen.getByRole('tab', { name: 'Overview' })).toHaveAttribute(
    'aria-selected',
    'true',
  );
  expect(screen.queryByText('Select a session to get started')).toBeNull();
  expect(router.push).not.toHaveBeenCalled();
});

it('a deep link with tab=review opens on Review (AC-1)', async () => {
  search = new URLSearchParams('session=6&tab=review');
  await renderShell();

  expect(await screen.findByTestId('review-body')).toHaveTextContent('review 6');
});

it('a deep link without a tab opens on Overview (AC-2)', async () => {
  search = new URLSearchParams('session=7');
  await renderShell();

  expect(await screen.findByTestId('overview-body')).toHaveTextContent('overview 7');
});

it('an unknown session id falls back to the calendar and replaces the url (AC-3)', async () => {
  search = new URLSearchParams('session=999&tab=overview');
  await renderShell();

  await waitFor(() =>
    expect(router.replace).toHaveBeenCalledWith('/onboarding?tab=calendar', {
      scroll: false,
    }),
  );
  expect(router.replace).toHaveBeenCalledTimes(1);
  expect(router.push).not.toHaveBeenCalled();
  expect(screen.queryByTestId('overview-body')).toBeNull();
});

it('back and forward switch the open session (AC-4)', async () => {
  await renderShell();
  fireEvent.click(row('Pomodoro'));
  expect(await screen.findByTestId('overview-body')).toHaveTextContent('overview 6');
  fireEvent.click(row('Kalyani Roasters'));
  await waitFor(() =>
    expect(screen.getByTestId('overview-body')).toHaveTextContent('overview 7'),
  );

  // Browser back: the URL changes with no click.
  act(() => navigate('/onboarding?session=6&tab=overview'));
  await waitFor(() =>
    expect(screen.getByTestId('overview-body')).toHaveTextContent('overview 6'),
  );
  expect(row('Pomodoro').className).toContain('bg-brand-electric/10');

  // Forward again.
  act(() => navigate('/onboarding?session=7&tab=overview'));
  await waitFor(() =>
    expect(screen.getByTestId('overview-body')).toHaveTextContent('overview 7'),
  );
});

it('after a link opens a session, a click on another still sticks (R1)', async () => {
  search = new URLSearchParams('session=6&tab=overview');
  await renderShell();
  expect(await screen.findByTestId('overview-body')).toHaveTextContent('overview 6');

  fireEvent.click(row('Kalyani Roasters'));

  await waitFor(() =>
    expect(screen.getByTestId('overview-body')).toHaveTextContent('overview 7'),
  );
  expect(search.get('session')).toBe('7');
  expect(row('Kalyani Roasters').className).toContain('bg-brand-electric/10');
});

describe('resolveSelection (property)', () => {
  const ids = fc.uniqueArray(fc.integer({ min: 1, max: 10_000 }).map(String), {
    maxLength: 20,
  });
  const asSessions = (list: string[]) =>
    list.map((id) => ({ ...SESSIONS[0], id })) as never;

  it('finds the session whose id is the param, and only reports missing when it is absent', () => {
    fc.assert(
      fc.property(ids, fc.option(fc.integer({ min: 1, max: 10_000 }).map(String)), (list, param) => {
        const result = resolveSelection(asSessions(list), param);
        if (param === null) {
          expect(result).toEqual({ session: null, missing: false });
        } else if (list.includes(param)) {
          expect(result.session?.id).toBe(param);
          expect(result.missing).toBe(false);
        } else {
          expect(result).toEqual({ session: null, missing: true });
        }
      }),
      { numRuns: 200 },
    );
  });

  it('never reports missing before the list has loaded', () => {
    fc.assert(
      fc.property(fc.option(fc.string()), (param) => {
        expect(resolveSelection(null, param)).toEqual({ session: null, missing: false });
      }),
      { numRuns: 200 },
    );
  });
});

// ── #718 review ─────────────────────────────────────────────────────

it('back/forward to another session while recording keeps the recording session (AC-5)', async () => {
  await renderShell();
  fireEvent.click(row('Kalyani Roasters'));
  fireEvent.click(await screen.findByRole('tab', { name: 'Meeting' }));
  fireEvent.click(await screen.findByRole('button', { name: 'start recording' }));
  router.replace.mockClear();

  // Browser back to session 6 — no click, so handleSelectSession never runs.
  act(() => navigate('/onboarding?session=6&tab=overview'));

  await waitFor(() =>
    expect(router.replace).toHaveBeenCalledWith('/onboarding?session=7&tab=meeting', {
      scroll: false,
    }),
  );
  expect(search.get('session')).toBe('7');
  // The recorder stayed mounted throughout.
  expect(screen.getByRole('button', { name: 'start recording' })).toBeInTheDocument();
  expect(screen.queryByTestId('overview-body')).toBeNull();
});

it('a link to a session newer than the loaded list opens it after one refetch', async () => {
  const NEWER = { ...SESSIONS[1], id: 8, company_name: 'Third Wave' };
  let calls = 0;
  mockedGet.mockImplementation(async (path: string) => {
    if (!path.startsWith('/onboarding/sessions/')) return respond({}, 404);
    calls += 1;
    const results = calls === 1 ? SESSIONS : [...SESSIONS, NEWER];
    return respond({ count: results.length, next: null, previous: null, results });
  });
  search = new URLSearchParams('session=8&tab=overview');
  await renderShell();

  expect(await screen.findByTestId('overview-body')).toHaveTextContent('overview 8');
  expect(router.replace).not.toHaveBeenCalled();
});
