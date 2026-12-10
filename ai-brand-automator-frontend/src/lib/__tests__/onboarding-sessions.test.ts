/**
 * E-01 · NFR-COMPAT and the wizard deep link.
 *
 * The card puts NFR-COMPAT's assertion in `tests/e2e/test_process_to_review.py`
 * "from this story onward". That file does not exist, and it is a Python e2e
 * suite while this is a Next.js route — there is no browser-level e2e tooling
 * in this repo to put it in. Rather than claim an e2e I cannot run, the
 * guarantee is asserted here at the level the repo actually supports, and the
 * gap is stated in the PR.
 *
 * What is checked: the wizard routes still exist as their own pages, and the
 * deep link into page 1 carries what K-01 needs to send an operator back.
 */

import fs from 'node:fs';
import path from 'node:path';

import { apiClient } from '@/lib/api';
import fc from 'fast-check';

import {
  editProvenance,
  getApprovedQuestionnaire,
  getSessionDetail,
  listRecordings,
  listSessions,
  normaliseSession,
  wizardDeepLink,
} from '@/lib/onboarding-sessions';

jest.mock('@/lib/api', () => ({ apiClient: { get: jest.fn(), post: jest.fn() } }));

const mockedGet = apiClient.get as jest.MockedFunction<typeof apiClient.get>;
const mockedPost = apiClient.post as jest.MockedFunction<typeof apiClient.post>;

function responseOf(body: unknown, ok = true, status = 200): Response {
  return {
    ok,
    status,
    json: async () => body,
    text: async () => JSON.stringify(body),
  } as unknown as Response;
}

const APP = path.join(process.cwd(), 'src', 'app', 'onboarding');

describe('NFR-COMPAT · the manual wizard survives', () => {
  it.each(['step-1', 'step-2', 'step-3', 'step-4', 'step-5'])(
    'keeps %s as its own route',
    (step) => {
      /**
       * E-01 replaced /onboarding — previously a redirect into step 1 — with
       * a landing view. The wizard pages are separate routes and must be
       * untouched by that: AC-2 requires an existing bookmark to keep working
       * "with no meeting required at any point".
       */
      expect(fs.existsSync(path.join(APP, step, 'page.tsx'))).toBe(true);
    },
  );

  it('no longer redirects away from /onboarding', () => {
    /**
     * The behaviour E-01 changes, asserted so a future refactor cannot
     * quietly restore it. The old page pushed editors to step-1 and viewers
     * to /chat, which is why a Viewer could not reach onboarding at all.
     */
    const source = fs.readFileSync(path.join(APP, 'page.tsx'), 'utf8');

    expect(source).not.toMatch(/router\.push/);
    expect(source).toContain('OnboardingUnified');
  });
});

describe('wizardDeepLink', () => {
  it('carries the company and session so K-01 can return the operator', () => {
    const link = wizardDeepLink({ id: 'sess-1', company: 'company-1' });

    expect(link).toContain('/onboarding/step-1?');
    expect(link).toContain('companyId=company-1');
    expect(link).toContain('sessionId=sess-1');
  });

  it('falls back to the bare wizard when there is no session', () => {
    /**
     * The manual path has to work for someone who has never held a meeting —
     * that is the whole of NFR-COMPAT. A link that required a session id
     * would break exactly that person.
     */
    expect(wizardDeepLink(null)).toBe('/onboarding/step-1');
    expect(wizardDeepLink(undefined)).toBe('/onboarding/step-1');
  });

  it('omits the company when a session has none', () => {
    const link = wizardDeepLink({ id: 'sess-2', company: null });

    expect(link).toContain('sessionId=sess-2');
    expect(link).not.toContain('companyId');
  });
});


describe('the list clients actually read the response', () => {
  /**
   * These exist because review found two bugs that made every call return an
   * empty list, and nothing caught them: the component tests mocked
   * `listSessions` and `listRecordings` themselves, which is to say they
   * mocked the two functions that contained the bugs.
   *
   * Mocking `apiClient` instead leaves the code under test in the path.
   */
  beforeEach(() => jest.clearAllMocks());

  it('parses the body rather than returning the Response', async () => {
    // apiClient.get resolves to a Response. Passing it straight to a parser
    // that expects a body matched nothing and yielded [] on every call.
    mockedGet.mockResolvedValue(responseOf([{ id: 'sess-1' }]));

    await expect(listSessions()).resolves.toHaveLength(1);
  });

  it('unwraps a paginated body too', async () => {
    mockedGet.mockResolvedValue(responseOf({ count: 1, results: [{ id: 'sess-1' }] }));

    await expect(listSessions()).resolves.toHaveLength(1);
  });

  it('does not double-prefix the api version', async () => {
    // env.getApiUrl already prepends /api/v1, so a full path produced
    // /api/v1/api/v1/onboarding/... — a 404 that surfaced as an empty list.
    mockedGet.mockResolvedValue(responseOf([]));

    await listSessions();
    await listRecordings();

    for (const [path] of mockedGet.mock.calls) {
      expect(path).not.toContain('/api/v1');
      expect(path).toMatch(/^\/onboarding\//);
    }
  });

  it('throws on a non-ok response instead of reporting no sessions', async () => {
    // A 500 that returns [] is indistinguishable from a tenant with none.
    mockedGet.mockResolvedValue(responseOf({ detail: 'boom' }, false, 500));

    await expect(listSessions()).rejects.toThrow('API 500');
  });
});


describe('getApprovedQuestionnaire', () => {
  beforeEach(() => jest.clearAllMocks());

  it('asks the server for one session\'s approved set', () => {
    /**
     * Filtered server-side. Fetching everything and picking in the browser is
     * correct only until the list paginates, and then it silently shows
     * nothing — a failure indistinguishable from "not approved yet".
     */
    mockedGet.mockResolvedValue(responseOf([]));

    return getApprovedQuestionnaire('sess-1').then(() => {
      const [path] = mockedGet.mock.calls[0];
      expect(path).toContain('session=sess-1');
      expect(path).toContain('status=APPROVED');
    });
  });

  it('returns the newest version when a session has been re-approved', async () => {
    // C-04 AC-3 supersedes rather than replacing, so more than one approved
    // row can exist over a session's life. The operator means the last one.
    mockedGet.mockResolvedValue(
      responseOf([
        { id: 'q-v1', version: 1, questions: [] },
        { id: 'q-v3', version: 3, questions: [] },
        { id: 'q-v2', version: 2, questions: [] },
      ]),
    );

    await expect(getApprovedQuestionnaire('sess-1')).resolves.toMatchObject({
      id: 'q-v3',
    });
  });

  it('returns null when nothing is approved, rather than throwing', async () => {
    // An unapproved session is an ordinary state with its own empty view
    // (AC-2), not an error.
    mockedGet.mockResolvedValue(responseOf([]));

    await expect(getApprovedQuestionnaire('sess-1')).resolves.toBeNull();
  });

  it('escapes the session id', async () => {
    mockedGet.mockResolvedValue(responseOf([]));

    await getApprovedQuestionnaire('a b&c');

    expect(mockedGet.mock.calls[0][0]).toContain('session=a%20b%26c');
  });
});

// ── #714 · session ids are strings once inside the frontend ────────────────

/** Exactly what Django returned for session 6 on 2026-12-03 (ids numeric). */
const DJANGO_SESSION = {
  id: 6,
  tenant: 11,
  company: 10,
  company_name: 'Pomodoro',
  status: 'REVIEW_PENDING',
  escalated_from: null,
  questionnaire: null,
  created_at: '2026-12-02T15:00:00Z',
  updated_at: '2026-12-02T18:00:00Z',
};

describe('session ids (#714)', () => {
  beforeEach(() => jest.clearAllMocks());

  it('listSessions returns string ids when the api sends numbers', async () => {
    mockedGet.mockResolvedValue(
      responseOf({ count: 1, next: null, previous: null, results: [DJANGO_SESSION] }),
    );

    const [session] = await listSessions();

    expect(session.id).toBe('6');
    // The comparison that deselected a freshly clicked session.
    expect(session.id === new URLSearchParams('session=6').get('session')).toBe(true);
    expect(session.company_name).toBe('Pomodoro');
  });

  it('getSessionDetail returns a string id too', async () => {
    mockedGet.mockResolvedValue(responseOf({ ...DJANGO_SESSION, legal_next_states: [] }));

    await expect(getSessionDetail('6')).resolves.toMatchObject({ id: '6' });
  });

  it('a normalised id always survives the trip through the url', () => {
    fc.assert(
      fc.property(
        fc.oneof(fc.nat(), fc.stringMatching(/^[0-9]{1,12}$/)),
        (id) => {
          const normalised = normaliseSession({ id }).id;
          expect(normalised).toBe(String(id));
          const fromUrl = new URLSearchParams({ session: normalised }).get('session');
          expect(fromUrl === normalised).toBe(true);
        },
      ),
      { numRuns: 200 },
    );
  });
});

describe('editProvenance (#728)', () => {
  it('marks a picked competing value, and only that', async () => {
    mockedPost.mockResolvedValue(responseOf({ id: 3 }));

    await editProvenance(3, 'theirs', { fromCandidate: true });
    await editProvenance(3, 'mine');

    expect(mockedPost.mock.calls[0][1]).toEqual({
      final_value: 'theirs',
      from_candidate: true,
    });
    // A typed value sends the same body as before #728.
    expect(mockedPost.mock.calls[1][1]).toEqual({ final_value: 'mine' });
  });
});
