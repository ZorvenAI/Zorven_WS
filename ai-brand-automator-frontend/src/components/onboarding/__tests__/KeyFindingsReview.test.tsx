/**
 * K-01 + K-02 — KeyFindingsReview component tests.
 */

import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';

import KeyFindingsReview from '@/components/onboarding/KeyFindingsReview';
import type {
  FieldProvenanceRow,
  ProcessSummary,
  ProvenanceGroup,
  SessionDetail,
  RecordingItem,
  RecordingDetail,
} from '@/lib/onboarding-sessions';

beforeAll(() => {
  Element.prototype.scrollIntoView = jest.fn();
});

jest.mock('next/navigation', () => ({
  useParams: () => ({ sessionId: 'sess-1' }),
  useRouter: () => ({ push: jest.fn() }),
}));

jest.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({}),
}));

let mockRole: { isAdmin: boolean; canEdit: boolean; isOwner: boolean; role: string; canManageTeam: boolean; canManageBilling: boolean } = { isAdmin: true, canEdit: true, isOwner: false, role: 'admin', canManageTeam: true, canManageBilling: false };
jest.mock('@/hooks/useTenantRole', () => ({
  useTenantRole: () => mockRole,
}));

jest.mock('@/lib/onboarding-sessions', () => ({
  getSessionDetail: jest.fn(),
  getSessionProvenance: jest.fn(),
  listSessionRecordings: jest.fn(),
  getRecordingDetail: jest.fn(),
  getRecordingTranscript: jest.fn(),
  getCleanTranscript: jest.fn(),
  confirmProvenance: jest.fn(),
  editProvenance: jest.fn(),
  submitReview: jest.fn(),
  formatTime: (seconds: number) => {
    const m = Math.floor(seconds / 60);
    const s = Math.floor(seconds % 60);
    return `${m}:${s.toString().padStart(2, '0')}`;
  },
}));

const mockApi = jest.requireMock('@/lib/onboarding-sessions');

function makeRow(overrides: Partial<FieldProvenanceRow> = {}): FieldProvenanceRow {
  return {
    id: 1,
    session: 1,
    model_name: 'Company',
    field_name: 'company_name',
    extracted_value: 'Acme Corp',
    final_value: null,
    classification: 'KEY',
    confidence: 0.92,
    source_recording: 10,
    source_span: { recording_id: '10', t_start: 12.5, t_end: 18.0 },
    source_media: null,
    status: 'PENDING',
    reviewed_by: null,
    reviewed_at: null,
    wizard_page: 1,
    wizard_page_label: 'Company Info',
    created_at: '2026-08-01T00:00:00Z',
    updated_at: '2026-08-01T00:00:00Z',
    ...overrides,
  };
}

const baseSummary: ProcessSummary = {
  fields_written: 34,
  conflicts: [],
  dropped_ungrounded: 6,
  coverage: { WF1: 0.94, WF2: 0.88, WF3: 1.0 },
  generated: ['brand_strategy', 'brand_identity'],
};

function makeSession(overrides: Partial<ProcessSummary> = {}, extras: Partial<SessionDetail> = {}): SessionDetail {
  return {
    id: 'sess-1',
    company: 'comp-1',
    company_name: 'comp-1',
    status: 'REVIEW_PENDING',
    questionnaire: null,
    created_at: '2026-08-01T00:00:00Z',
    updated_at: '2026-08-01T00:00:00Z',
    legal_next_states: ['CONFIRMED'],
    evidence_manifest_hash: '',
    process_job_id: 'job-1',
    process_summary: { ...baseSummary, ...overrides } as Record<string, unknown>,
    consent: { granted: true, granted_at: null, method: null, scope: null },
    ...extras,
  };
}

function makeGroups(rows: FieldProvenanceRow[]): { session: number; groups: ProvenanceGroup[] } {
  const buckets: Record<number, FieldProvenanceRow[]> = {};
  for (const r of rows) {
    const p = r.wizard_page ?? -1;
    (buckets[p] ??= []).push(r);
  }
  return {
    session: 1,
    groups: Object.entries(buckets).map(([p, fields]) => ({
      page: Number(p),
      label: fields[0]?.wizard_page_label ?? 'Unmapped',
      fields,
    })),
  };
}

function setupMocks(
  summary: Partial<ProcessSummary> = {},
  rows: FieldProvenanceRow[] = [makeRow()],
  recordings: RecordingItem[] = [],
) {
  mockApi.getSessionDetail.mockResolvedValue(makeSession(summary));
  mockApi.getSessionProvenance.mockResolvedValue(makeGroups(rows));
  mockApi.listSessionRecordings.mockResolvedValue(recordings);
  mockApi.getRecordingDetail.mockResolvedValue({
    id: '1',
    session: 'sess-1',
    modality: 'AUDIO',
    status: 'SUMMARIZED',
    duration_s: 120,
    audio_asset: null,
    has_transcript: true,
    // #662 · the API always sends these; a fixture without
    // them would not match the response it stands in for.
    transcript_complete: null,
    transcript_missing_s: null,
    has_summary: true,
    started_at: '2026-08-01T00:00:00Z',
    stopped_at: '2026-08-01T00:02:00Z',
    summary: { text: 'Test summary', key_moments: [] },
  } as RecordingDetail);
  mockApi.getRecordingTranscript.mockResolvedValue({
    recording_id: 'rec-1',
    duration_s: 120,
    segments: [
      { text: 'Hello', speaker: 0, t_start: 0, t_end: 2, redaction_applied: false },
    ],
  });
  mockApi.getCleanTranscript.mockResolvedValue({
    recording_id: 'rec-1',
    available: true,
    turns: [{ speaker: 'Asha', text: 'Hello', is_source: true }],
    source_index: 0,
  });
  mockApi.confirmProvenance.mockResolvedValue(makeRow({ status: 'CONFIRMED' }));
  mockApi.editProvenance.mockResolvedValue(makeRow({ status: 'EDITED' }));
  mockApi.submitReview.mockResolvedValue(makeSession());
}

beforeEach(() => {
  jest.clearAllMocks();
  mockRole = { isAdmin: true, canEdit: true, isOwner: false, role: 'admin', canManageTeam: true, canManageBilling: false };
});

// ── K-01 tests ───────────────────────────────────────────────────────

it('renders summary bar with fields_written and dropped_ungrounded', async () => {
  setupMocks();
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByTestId('summary-bar')).toBeInTheDocument();
  });
  expect(screen.getByTestId('dropped-count')).toHaveTextContent('6');
  expect(screen.getByText('34')).toBeInTheDocument();
});

it('shows conflicts section above provenance groups (AC-4)', async () => {
  const conflictRow = makeRow({
    id: 99,
    field_name: 'industry',
    status: 'CONFLICT',
    classification: 'KEY',
  });
  const normalRow = makeRow({ id: 100, field_name: 'company_name' });
  setupMocks(
    { conflicts: [{ field_name: 'industry', existing_status: 'CONFIRMED' }] },
    [conflictRow, normalRow],
  );

  const { container } = render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByTestId('conflicts-section')).toBeInTheDocument();
  });

  const conflictsSection = container.querySelector('[data-testid="conflicts-section"]');
  const keyFields = container.querySelector('[data-testid="key-fields"]');
  expect(conflictsSection).toBeTruthy();
  expect(keyFields).toBeTruthy();

  const all = Array.from(container.querySelectorAll('[data-testid]'));
  const conflictsIdx = all.indexOf(conflictsSection!);
  const keyIdx = all.indexOf(keyFields!);
  expect(conflictsIdx).toBeLessThan(keyIdx);
});

it('counts a dispute a later run skipped as open (#723)', async () => {
  // The last run raised nothing new, but the row is still in CONFLICT.
  setupMocks({ conflicts: [], open_conflicts: ['industry'] }, [
    makeRow({ id: 99, field_name: 'industry', status: 'CONFLICT' }),
    makeRow({ id: 100, field_name: 'company_name' }),
  ]);
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByTestId('conflicts-count')).toHaveTextContent('1');
  });
  expect(screen.getByText('Unresolved conflicts (1)')).toBeInTheDocument();
});

it('stops counting a conflict once it is resolved (#723)', async () => {
  // The run raised a conflict, and the reviewer has since confirmed it.
  setupMocks(
    { conflicts: [{ field_name: 'industry', existing_status: 'CONFIRMED' }] },
    [makeRow({ id: 99, field_name: 'industry', status: 'CONFIRMED' })],
  );
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByTestId('conflicts-count')).toHaveTextContent('0');
  });
});

it('renders dropped_ungrounded count visibly (AC-1)', async () => {
  setupMocks({ dropped_ungrounded: 12 });
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByTestId('dropped-count')).toHaveTextContent('12');
  });
});

it('opens the source inside the card, not in a drawer (AC-2)', async () => {
  setupMocks();
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText('Company Name')).toBeInTheDocument();
  });

  fireEvent.click(screen.getByLabelText(/View source for Company Name/));

  const region = await screen.findByRole('region', { name: 'Source for Company Name' });
  expect(await within(region).findByText('Hello')).toBeInTheDocument();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  // The panel belongs to the card it was opened from.
  const card = screen.getByText('Company Name').closest('div.rounded-lg');
  expect(card).toContainElement(region);
  expect(mockApi.getCleanTranscript).toHaveBeenCalledWith('10', { t_start: 12.5, t_end: 18 });
});

it('keeps one card’s source open when another is opened', async () => {
  setupMocks({}, [
    makeRow(),
    makeRow({
      id: 2,
      field_name: 'brand_voice',
      source_span: { recording_id: '10', t_start: 40, t_end: 44 },
    }),
  ]);
  mockApi.getCleanTranscript.mockClear();
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText('Brand Voice')).toBeInTheDocument();
  });

  fireEvent.click(screen.getByLabelText(/View source for Company Name/));
  fireEvent.click(screen.getByLabelText(/View source for Brand Voice/));

  expect(await screen.findByRole('region', { name: 'Source for Company Name' })).toBeInTheDocument();
  expect(await screen.findByRole('region', { name: 'Source for Brand Voice' })).toBeInTheDocument();
  // One request each: each asks for a different passage to be marked.
  await waitFor(() => expect(mockApi.getCleanTranscript).toHaveBeenCalledTimes(2));
  expect(mockApi.getCleanTranscript).toHaveBeenCalledWith('10', { t_start: 40, t_end: 44 });
});

it('confirms a field while its source is open', async () => {
  setupMocks();
  mockApi.confirmProvenance.mockClear();
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText('Company Name')).toBeInTheDocument();
  });

  fireEvent.click(screen.getByLabelText(/View source for Company Name/));
  await screen.findByRole('region', { name: 'Source for Company Name' });
  fireEvent.click(screen.getByText('Confirm'));

  await waitFor(() => {
    expect(mockApi.confirmProvenance).toHaveBeenCalledWith(1);
  });
});

it('renders KEY fields prominently (not collapsed)', async () => {
  setupMocks({}, [makeRow({ classification: 'KEY', field_name: 'brand_voice' })]);
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText('Brand Voice')).toBeInTheDocument();
  });
  expect(screen.getByText('Acme Corp')).toBeInTheDocument();
});

it('renders SECONDARY fields collapsed by default', async () => {
  const sec = makeRow({
    id: 2,
    classification: 'SECONDARY',
    field_name: 'phone_number',
    extracted_value: '555-1234',
  });
  setupMocks({}, [makeRow(), sec]);
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText(/Auto-filled fields/)).toBeInTheDocument();
  });
  expect(screen.queryByText('555-1234')).not.toBeInTheDocument();

  fireEvent.click(screen.getByText(/Auto-filled fields/));
  expect(screen.getByText('555-1234')).toBeInTheDocument();
});

it('shows coverage shortfall with consequences (AC-3)', async () => {
  setupMocks({ coverage: { WF1: 0.5, WF2: 1.0, WF3: 0.3 } });
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByTestId('coverage-section')).toBeInTheDocument();
  });
  expect(screen.getByText(/Discovery & Research/)).toBeInTheDocument();
  expect(screen.getByText(/50% covered/)).toBeInTheDocument();
  expect(screen.getByText(/Schedule follow-up/)).toBeInTheDocument();
});

it('shows generated items list', async () => {
  setupMocks({ generated: ['brand_strategy', 'brand_identity'] });
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByTestId('generated-list')).toHaveTextContent(
      'brand strategy, brand identity',
    );
  });
});

it('shows recording summaries when available', async () => {
  const rec: RecordingItem = {
    id: 'rec-1',
    session: 'sess-1',
    modality: 'AUDIO',
    status: 'SUMMARIZED' as RecordingItem['status'],
    duration_s: 120,
    audio_asset: null,
    has_transcript: true,
    // #662 · the API always sends these; a fixture without
    // them would not match the response it stands in for.
    transcript_complete: null,
    transcript_missing_s: null,
    has_summary: true,
    started_at: '2026-08-01T00:00:00Z',
    stopped_at: '2026-08-01T00:02:00Z',
  };
  setupMocks({}, [makeRow()], [rec]);
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText('Test summary')).toBeInTheDocument();
  });
});

// ── K-02 tests ───────────────────────────────────────────────────────

it('confirm button calls confirmProvenance API (K-02 AC-1)', async () => {
  setupMocks();
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText('Company Name')).toBeInTheDocument();
  });

  const confirmBtn = screen.getByText('Confirm');
  fireEvent.click(confirmBtn);

  await waitFor(() => {
    expect(mockApi.confirmProvenance).toHaveBeenCalledWith(1);
  });
});

it('edit inline saves value via editProvenance API (K-02 AC-2)', async () => {
  setupMocks();
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText('Company Name')).toBeInTheDocument();
  });

  const editBtn = screen.getByText('Edit');
  fireEvent.click(editBtn);

  const textarea = screen.getByLabelText(/Edit value for Company Name/);
  fireEvent.change(textarea, { target: { value: 'Acme Inc' } });

  const saveBtn = screen.getByText('Save');
  fireEvent.click(saveBtn);

  await waitFor(() => {
    // A typed value carries no pick flag (#728).
    expect(mockApi.editProvenance).toHaveBeenCalledWith(1, 'Acme Inc', undefined);
  });
});

describe('#728 · picking a competing value', () => {
  const disputed = () =>
    makeRow({
      id: 7,
      field_name: 'company_name',
      status: 'CONFLICT',
      conflict_candidates: [
        {
          value: 'Acme Holdings',
          confidence: 0.8,
          classification: 'KEY',
          source_span: null,
          added_at: '2026-12-10T00:00:00Z',
        },
      ],
    });

  it('sends the pick as a pick', async () => {
    setupMocks({}, [disputed()]);
    render(<KeyFindingsReview sessionId="sess-1" />);

    fireEvent.click(await screen.findByRole('button', { name: /Use competing value 1/ }));

    await waitFor(() =>
      expect(mockApi.editProvenance).toHaveBeenCalledWith(7, 'Acme Holdings', {
        fromCandidate: true,
      }),
    );
  });

  it('says why when another reviewer settled the dispute first', async () => {
    // The reload brings the row back EDITED: it leaves the conflicts section
    // and its card remounts, so the reason must survive outside the card.
    setupMocks({}, [disputed()]);
    mockApi.editProvenance.mockRejectedValue(
      new Error(
        'API 409: {"final_value":"That competing value is no longer offered. The field now shows its current values."}',
      ),
    );
    render(<KeyFindingsReview sessionId="sess-1" />);
    await screen.findByRole('button', { name: /Use competing value 1/ });
    const loadsBefore = mockApi.getSessionProvenance.mock.calls.length;
    mockApi.getSessionProvenance.mockResolvedValue(
      makeGroups([
        makeRow({
          id: 7,
          field_name: 'company_name',
          status: 'EDITED',
          final_value: 'Acme Holdings',
        }),
      ]),
    );

    fireEvent.click(screen.getByRole('button', { name: /Use competing value 1/ }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'That competing value is no longer offered.',
    );
    expect(mockApi.getSessionProvenance.mock.calls.length).toBeGreaterThan(loadsBefore);
    expect(screen.queryByRole('button', { name: /Use competing value/ })).toBeNull();
  });

  it('does not reload for a pick that failed for another reason', async () => {
    setupMocks({}, [disputed()]);
    mockApi.editProvenance.mockRejectedValue(new TypeError('Failed to fetch'));
    render(<KeyFindingsReview sessionId="sess-1" />);
    await screen.findByRole('button', { name: /Use competing value 1/ });
    const loadsBefore = mockApi.getSessionProvenance.mock.calls.length;

    fireEvent.click(screen.getByRole('button', { name: /Use competing value 1/ }));

    // The card reports it, beside the value; nothing else is reloaded.
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not reach the server');
    expect(mockApi.getSessionProvenance.mock.calls.length).toBe(loadsBefore);
  });
});

it('KEY field has no confirm/edit for editor role (K-02 AC-3)', async () => {
  mockRole = { isAdmin: false, canEdit: true, isOwner: false, role: 'editor', canManageTeam: false, canManageBilling: false };
  setupMocks({}, [makeRow({ classification: 'KEY', field_name: 'company_name' })]);
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText('Company Name')).toBeInTheDocument();
  });

  expect(screen.queryByText('Confirm')).not.toBeInTheDocument();
  expect(screen.queryByText('Edit')).not.toBeInTheDocument();
});

it('SECONDARY field has confirm/edit for editor role (K-02 AC-3)', async () => {
  mockRole = { isAdmin: false, canEdit: true, isOwner: false, role: 'editor', canManageTeam: false, canManageBilling: false };
  setupMocks({}, [makeRow({ classification: 'SECONDARY', field_name: 'phone_number' })]);
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText(/Auto-filled fields/)).toBeInTheDocument();
  });

  fireEvent.click(screen.getByText(/Auto-filled fields/));
  expect(screen.getByText('Phone Number')).toBeInTheDocument();
  expect(screen.getByText('Confirm')).toBeInTheDocument();
  expect(screen.getByText('Edit')).toBeInTheDocument();
});

it('submit button disabled when conflicts exist (K-02 AC-5)', async () => {
  const conflictRow = makeRow({
    id: 99,
    field_name: 'industry',
    status: 'CONFLICT',
    classification: 'KEY',
  });
  setupMocks(
    { conflicts: [{ field_name: 'industry', existing_status: 'CONFIRMED' }] },
    [conflictRow, makeRow()],
  );
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByTestId('submit-button')).toBeInTheDocument();
  });

  const submitBtn = screen.getByTestId('submit-button');
  expect(submitBtn).toBeDisabled();
  expect(screen.getByText(/Resolve all 1 conflict/)).toBeInTheDocument();
});

it('submit button enabled when no conflicts (K-02 AC-5)', async () => {
  setupMocks();
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByTestId('submit-button')).toBeInTheDocument();
  });

  const submitBtn = screen.getByTestId('submit-button');
  expect(submitBtn).not.toBeDisabled();
});

it('delegated editor sees KEY confirm/edit buttons (K-02 AC-4)', async () => {
  mockRole = { isAdmin: false, canEdit: true, isOwner: false, role: 'editor', canManageTeam: false, canManageBilling: false };
  setupMocks({}, [makeRow({ classification: 'KEY', field_name: 'company_name' })]);
  mockApi.getSessionDetail.mockResolvedValue(
    makeSession({}, { is_key_delegate: true }),
  );
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText('Company Name')).toBeInTheDocument();
  });

  expect(screen.getByText('Confirm')).toBeInTheDocument();
  expect(screen.getByText('Edit')).toBeInTheDocument();
});

it('shows error banner when confirm fails (K-02 error handling)', async () => {
  mockApi.confirmProvenance.mockRejectedValue(new Error('API 403: Forbidden'));
  setupMocks();
  mockApi.confirmProvenance.mockRejectedValue(new Error('API 403: Forbidden'));
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText('Company Name')).toBeInTheDocument();
  });

  const confirmBtn = screen.getByText('Confirm');
  fireEvent.click(confirmBtn);

  await waitFor(() => {
    expect(screen.getByText(/API 403: Forbidden/)).toBeInTheDocument();
  });
});

it('shows Review submitted when session status is CONFIRMED (K-02)', async () => {
  setupMocks();
  mockApi.getSessionDetail.mockResolvedValue(
    makeSession({}, { status: 'CONFIRMED', legal_next_states: [] }),
  );
  render(<KeyFindingsReview sessionId="sess-1" />);
  await waitFor(() => {
    expect(screen.getByText('Review submitted')).toBeInTheDocument();
  });
});
