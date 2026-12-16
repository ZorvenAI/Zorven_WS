/**
 * #709 · ProvenanceCard marks AI-generated values so a reviewer knows the
 * text was not said in the meeting.
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';

import ProvenanceCard, {
  editErrorMessage,
  editorKind,
} from '@/components/onboarding/ProvenanceCard';

// jest.setup.js stands react-markdown in for every suite; this one checks
// what the reviewer actually sees, so it needs the real renderer.
jest.unmock('react-markdown');
jest.unmock('remark-gfm');
import type { FieldProvenanceRow } from '@/lib/onboarding-sessions';

function row(overrides: Partial<FieldProvenanceRow> = {}): FieldProvenanceRow {
  return {
    id: 1,
    session: 6,
    model_name: 'Company',
    field_name: 'vision_statement',
    extracted_value: 'To be the town’s living room',
    final_value: null,
    classification: 'KEY',
    origin: 'EXTRACTED',
    confidence: 0.9,
    source_recording: 3,
    source_span: { recording_id: '3', t_start: 10, t_end: 14 },
    source_media: null,
    status: 'PENDING',
    reviewed_by: null,
    reviewed_at: null,
    wizard_page: 2,
    wizard_page_label: 'Brand Voice',
    created_at: '2026-12-02T00:00:00Z',
    updated_at: '2026-12-02T00:00:00Z',
    ...overrides,
  };
}

describe('ProvenanceCard origin', () => {
  it('labels a generated value and offers no source', () => {
    render(
      <ProvenanceCard
        row={row({
          origin: 'GENERATED',
          confidence: null,
          source_recording: null,
          source_span: null,
        })}
      />,
    );

    expect(screen.getByText('AI-generated')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /source/i })).toBeNull();
  });

  it('does not label an extracted value', () => {
    render(<ProvenanceCard row={row()} />);

    expect(screen.queryByText('AI-generated')).toBeNull();
  });

  it('treats a row from an older backend as extracted', () => {
    const legacy: FieldProvenanceRow = { ...row() };
    delete legacy.origin;
    render(<ProvenanceCard row={legacy} />);

    expect(screen.queryByText('AI-generated')).toBeNull();
  });
});

describe('ProvenanceCard value display', () => {
  const GENERATED_VALUES =
    '1. **Scratch-Made Integrity**  \n   We believe true flavor cannot be shortcut.\n' +
    '2. **Heartfelt Hospitality**  \n   Every guest is family.';

  it('renders markdown as formatting, not symbols', () => {
    render(
      <ProvenanceCard
        row={row({ field_name: 'values', origin: 'GENERATED', extracted_value: GENERATED_VALUES })}
      />,
    );

    const value = screen.getByTestId('provenance-value');
    expect(value.textContent).not.toContain('**');
    expect(within(value).getAllByRole('listitem')).toHaveLength(2);
    expect(within(value).getByText('Scratch-Made Integrity').tagName).toBe('STRONG');
  });

  it('shows raw html in a value as text, never as markup', () => {
    render(
      <ProvenanceCard
        row={row({ extracted_value: 'Hi <img src=x onerror="alert(1)"> <script>x()</script>' })}
      />,
    );

    const value = screen.getByTestId('provenance-value');
    expect(value.querySelector('img')).toBeNull();
    expect(value.querySelector('script')).toBeNull();
  });

  it('shows the budget as money per period', () => {
    render(
      <ProvenanceCard
        row={row({
          field_name: 'marketing_budget_range',
          extracted_value: { max: 5000, min: 5000, period: 'monthly', currency: 'USD' },
        })}
      />,
    );

    expect(screen.getByTestId('provenance-value')).toHaveTextContent(/^\$5,000 per month$/);
  });

  it('shows sales channels as a labelled list without json syntax', () => {
    render(
      <ProvenanceCard
        row={row({
          field_name: 'sales_channels',
          extracted_value: [
            { notes: 'Dine-in dining and corporate catering', channel: 'direct' },
            { notes: 'Online ordering for takeout', channel: 'online_store' },
          ],
        })}
      />,
    );

    const value = screen.getByTestId('provenance-value');
    expect(value.textContent).not.toMatch(/[{}[\]"]/);
    const items = within(value).getAllByRole('listitem');
    expect(items[0]).toHaveTextContent('Direct Sales: Dine-in dining and corporate catering');
    expect(items[1]).toHaveTextContent('Online Store: Online ordering for takeout');
  });

  it('starts an edit from the raw text, markdown included', () => {
    render(
      <ProvenanceCard
        row={row({ field_name: 'values', extracted_value: GENERATED_VALUES })}
        onEdit={async () => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    expect(screen.getByRole('textbox')).toHaveValue(GENERATED_VALUES);
  });
});

// ── #712 · structured fields are edited and saved in their own shape ──

const BUDGET = { currency: 'USD', min: 2000, max: 5000, period: 'monthly' };
const CHANNELS = [{ channel: 'online_store', notes: 'Shopify' }];

describe('ProvenanceCard structured edit (#712)', () => {
  it('edits a budget with inputs and saves an object (AC-1)', async () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    render(
      <ProvenanceCard
        row={row({ field_name: 'marketing_budget_range', extracted_value: BUDGET })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    expect(screen.getByLabelText('Minimum')).toHaveValue(2000);
    fireEvent.change(screen.getByLabelText('Maximum'), { target: { value: '8000' } });
    fireEvent.change(screen.getByLabelText('Period'), { target: { value: 'quarterly' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit.mock.calls[0][1]).toEqual({
      currency: 'USD',
      min: 2000,
      max: 8000,
      period: 'quarterly',
    });
  });

  it('refuses a budget with no minimum without sending', () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    render(
      <ProvenanceCard
        row={row({ field_name: 'marketing_budget_range', extracted_value: BUDGET })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.change(screen.getByLabelText('Minimum'), { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    expect(onEdit).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent('Enter a minimum amount.');
  });

  it('edits sales channels by adding and removing, and saves a list (AC-2)', async () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    render(
      <ProvenanceCard
        row={row({ field_name: 'sales_channels', extracted_value: CHANNELS })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Online Store' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Wholesale' }));
    fireEvent.change(screen.getByLabelText('Notes for Wholesale'), {
      target: { value: 'cafés' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit.mock.calls[0][1]).toEqual([{ channel: 'wholesale', notes: 'cafés' }]);
  });

  it('saves no channels as an empty list, not null', async () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    render(
      <ProvenanceCard
        row={row({ field_name: 'sales_channels', extracted_value: CHANNELS })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Online Store' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit.mock.calls[0][1]).toEqual([]);
  });

  it('parses json for other structured fields and refuses invalid json (AC-3)', async () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    render(
      <ProvenanceCard
        row={row({ field_name: 'competitors', extracted_value: [{ name: 'Blue Tokai' }] })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    const box = screen.getByRole('textbox');
    fireEvent.change(box, { target: { value: '[{"name": "Blue Tokai"' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(onEdit).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent('Not valid JSON');

    fireEvent.change(box, { target: { value: '[{"name": "Third Wave"}]' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit.mock.calls[0][1]).toEqual([{ name: 'Third Wave' }]);
  });

  it('still sends text fields as text (AC-4)', async () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    render(<ProvenanceCard row={row()} onEdit={onEdit} />);

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'A new vision' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onEdit).toHaveBeenCalledWith(expect.anything(), 'A new vision'));
  });

  it('keeps the editor open with the server reason when refused (AC-6)', async () => {
    const onEdit = jest.fn(async () => {
      throw new Error(
        'API 400: {"final_value":{"max":["max must be greater than or equal to min."]}}',
      );
    });
    render(
      <ProvenanceCard
        row={row({ field_name: 'marketing_budget_range', extracted_value: BUDGET })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'max must be greater than or equal to min.',
    );
    expect(screen.getByLabelText('Minimum')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled();
  });

  it('shows and edits the reviewed value once there is one', () => {
    render(
      <ProvenanceCard
        row={row({
          field_name: 'marketing_budget_range',
          extracted_value: BUDGET,
          final_value: { ...BUDGET, min: 7000, max: 9000 },
          status: 'EDITED',
        })}
        onEdit={async () => {}}
      />,
    );

    expect(screen.getByTestId('provenance-value')).toHaveTextContent('$7,000');
  });
});

describe('ProvenanceCard values outside the known options (#712 review)', () => {
  it('maps "annually" to annual so a budget edit can be saved', async () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    render(
      <ProvenanceCard
        row={row({
          field_name: 'marketing_budget_range',
          extracted_value: { currency: 'USD', min: 2000, period: 'annually' },
        })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    expect(screen.getByLabelText('Period')).toHaveValue('annual');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit.mock.calls[0][1]).toMatchObject({ period: 'annual' });
  });

  it('shows an unsupported period instead of masking it as Monthly', () => {
    render(
      <ProvenanceCard
        row={row({
          field_name: 'marketing_budget_range',
          extracted_value: { currency: 'USD', min: 2000, period: 'weekly' },
        })}
        onEdit={async () => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    const period = screen.getByLabelText('Period');
    expect(period).toHaveValue('weekly');
    expect(within(period).getByRole('option', { name: /weekly \(choose another\)/ })).toBeInTheDocument();
  });

  it('lists an unknown channel so it can be removed before saving', async () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    render(
      <ProvenanceCard
        row={row({
          field_name: 'sales_channels',
          extracted_value: [{ channel: 'b2b' }, { channel: 'retail' }],
        })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    expect(screen.getByText('b2b')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Remove b2b' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit.mock.calls[0][1]).toEqual([{ channel: 'retail' }]);
  });
});

describe('ProvenanceCard #717 review', () => {
  it('keeps budget keys the editor does not show', async () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    render(
      <ProvenanceCard
        row={row({
          field_name: 'marketing_budget_range',
          extracted_value: { currency: 'INR', min: 50000, period: 'monthly', note: 'flexible' },
        })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.change(screen.getByLabelText('Period'), { target: { value: 'quarterly' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit.mock.calls[0][1]).toEqual({
      currency: 'INR',
      min: 50000,
      period: 'quarterly',
      note: 'flexible',
    });
  });

  it('keeps channel keys the editor does not show', async () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    render(
      <ProvenanceCard
        row={row({
          field_name: 'sales_channels',
          extracted_value: [{ channel: 'retail', share: 0.4 }],
        })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit.mock.calls[0][1]).toEqual([{ channel: 'retail', share: 0.4 }]);
  });

  it('opens a json field stored as plain text with an empty list and a hint', () => {
    render(
      <ProvenanceCard
        row={row({ field_name: 'audience_languages', extracted_value: 'English, Hindi' })}
        onEdit={async () => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    expect(screen.getByRole('textbox')).toHaveValue('[]');
    expect(screen.getByRole('alert')).toHaveTextContent('saved as plain text');
  });

  it('opens digital presence stored as text with an empty object', () => {
    render(
      <ProvenanceCard
        row={row({ field_name: 'digital_presence', extracted_value: 'acme.com' })}
        onEdit={async () => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    expect(screen.getByRole('textbox')).toHaveValue('{}');
  });
});

describe('editErrorMessage', () => {
  it('tells a server error apart from no connection', () => {
    expect(editErrorMessage(new Error('API 500: <html>oops</html>'))).toMatch(
      /^The server hit an error saving this value/,
    );
    expect(editErrorMessage(new Error('API 502: Bad Gateway'))).toMatch(
      /^The server hit an error/,
    );
    expect(editErrorMessage(new TypeError('Failed to fetch'))).toBe(
      'Could not reach the server. Your changes are still here; try Save again.',
    );
  });

  it('uses a plain sentence for a 4xx without a json reason', () => {
    expect(editErrorMessage(new Error('API 400: bad'))).toBe(
      'Could not save this value. Please check it and try again.',
    );
  });

  it('flattens nested field errors', () => {
    expect(
      editErrorMessage(new Error('API 400: {"final_value":["sales_channels must be a list."]}')),
    ).toBe('sales_channels must be a list.');
  });
});

describe('editorKind', () => {
  it.each([
    ['marketing_budget_range', 'budget'],
    ['sales_channels', 'channels'],
    ['competitors', 'json'],
    ['audience_languages', 'json'],
    ['mission_statement', 'text'],
  ])('%s → %s', (field, kind) => {
    expect(editorKind(field)).toBe(kind);
  });
});

describe('ProvenanceCard conflict candidates (#725)', () => {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const fc = require('fast-check') as typeof import('fast-check');

  const candidate = (value: unknown, t_start = 75) => ({
    value,
    confidence: 0.82,
    classification: 'KEY' as const,
    source_span: { recording_id: '3', t_start, t_end: t_start + 4 },
    added_at: '2026-12-08T10:00:00Z',
  });

  it('shows the current value and each competing value on a CONFLICT card', () => {
    render(
      <ProvenanceCard
        row={row({
          status: 'CONFLICT',
          conflict_candidates: [candidate('A café for everyone'), candidate('The town square', 130)],
        })}
        onEdit={jest.fn()}
      />,
    );

    expect(screen.getByText('Current value')).toBeInTheDocument();
    expect(screen.getByText('To be the town’s living room')).toBeInTheDocument();
    const list = screen.getByTestId('conflict-candidates');
    expect(within(list).getAllByText(/Competing value/)).toHaveLength(2);
    expect(within(list).getByText('A café for everyone')).toBeInTheDocument();
    expect(within(list).getAllByText(/82%/, { selector: 'span' })).toHaveLength(2);
    expect(within(list).getByText(/at 2:10/)).toBeInTheDocument();
  });

  it('hides candidates once the dispute is resolved', () => {
    render(
      <ProvenanceCard
        row={row({ status: 'EDITED', conflict_candidates: [candidate('old challenger')] })}
        onEdit={jest.fn()}
      />,
    );
    expect(screen.queryByTestId('conflict-candidates')).toBeNull();
    expect(screen.queryByText('Current value')).toBeNull();
  });

  it('treats a row without the field as having no candidates', () => {
    render(<ProvenanceCard row={row({ status: 'CONFLICT' })} onEdit={jest.fn()} />);
    expect(screen.queryByTestId('conflict-candidates')).toBeNull();
  });

  it('"Use this value" sends that candidate through edit', async () => {
    const onEdit = jest.fn().mockResolvedValue(undefined);
    const r = row({
      status: 'CONFLICT',
      conflict_candidates: [candidate('first'), candidate('second')],
    });
    render(<ProvenanceCard row={r} onEdit={onEdit} />);

    fireEvent.click(screen.getByRole('button', { name: /Use competing value 2/ }));
    // #728: marked as a pick, so the server doesn't record a correction.
    await waitFor(() =>
      expect(onEdit).toHaveBeenCalledWith(r, 'second', { fromCandidate: true }),
    );
  });

  it('a typed value on a disputed row is not marked as a pick', async () => {
    const onEdit = jest.fn().mockResolvedValue(undefined);
    render(
      <ProvenanceCard
        row={row({ status: 'CONFLICT', conflict_candidates: [candidate('theirs')] })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.change(screen.getByLabelText(/Edit value for/), {
      target: { value: 'my own words' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit.mock.calls[0][1]).toBe('my own words');
    expect(onEdit.mock.calls[0][2]?.fromCandidate).toBeFalsy();
  });

  it('shows why a stale pick was refused', async () => {
    const onEdit = jest
      .fn()
      .mockRejectedValue(
        new Error(
          'API 409: {"final_value":"That competing value is no longer offered. Reload the field."}',
        ),
      );
    render(
      <ProvenanceCard
        row={row({ status: 'CONFLICT', conflict_candidates: [candidate('gone')] })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Use competing value 1/ }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'That competing value is no longer offered.',
    );
  });

  it('shows why a picked value was refused', async () => {
    const onEdit = jest
      .fn()
      .mockRejectedValue(new Error('API 400: {"final_value":["Enter a valid budget."]}'));
    render(
      <ProvenanceCard
        row={row({ status: 'CONFLICT', conflict_candidates: [candidate('lots')] })}
        onEdit={onEdit}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Use competing value 1/ }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Enter a valid budget.');
  });

  it('blocks other actions while a pick is in flight', async () => {
    let finish: () => void = () => {};
    const onEdit = jest.fn(
      () => new Promise<void>((resolve) => { finish = resolve; }),
    );
    render(
      <ProvenanceCard
        row={row({ status: 'CONFLICT', conflict_candidates: [candidate('a'), candidate('b')] })}
        onEdit={onEdit}
        onConfirm={jest.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Use competing value 1/ }));

    expect(screen.getByRole('button', { name: /Use competing value 2/ })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Confirm' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Edit' })).toBeDisabled();
    finish();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Confirm' })).toBeEnabled());
    expect(onEdit).toHaveBeenCalledTimes(1);
  });

  it('renders any JSON candidate value without throwing', () => {
    fc.assert(
      fc.property(fc.jsonValue(), (value) => {
        const { unmount } = render(
          <ProvenanceCard
            row={row({ status: 'CONFLICT', conflict_candidates: [candidate(value)] })}
            onEdit={jest.fn()}
          />,
        );
        expect(screen.getByTestId('conflict-candidates')).toBeInTheDocument();
        unmount();
      }),
      { numRuns: 50 },
    );
  });
});

describe('ProvenanceCard source panel', () => {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const fc = require('fast-check') as typeof import('fast-check');

  // The card, the panel, `getCleanTranscript` and `apiClient` all run for
  // real; jsdom has no network, so `fetch` is the one stand-in.
  const CLEAN = {
    recording_id: '3',
    available: true,
    turns: [
      { speaker: 'Asha', text: 'Welcome everyone.', is_source: false },
      { speaker: 'Ravi', text: 'We want to be the town’s living room.', is_source: true },
    ],
    source_index: 1,
  };
  const realFetch = global.fetch;
  let requested: string[];

  beforeEach(() => {
    requested = [];
    global.fetch = (async (input: RequestInfo | URL) => {
      requested.push(String(input));
      return {
        ok: true,
        status: 200,
        headers: new Headers(),
        json: async () => CLEAN,
        text: async () => JSON.stringify(CLEAN),
      } as Response;
    }) as typeof fetch;
  });
  afterEach(() => {
    global.fetch = realFetch;
  });

  const toggle = () => screen.getByRole('button', { name: /source for Vision Statement/ });
  const panel = () => screen.queryByRole('region', { name: 'Source for Vision Statement' });

  it('starts closed and asks for nothing', () => {
    render(<ProvenanceCard row={row()} />);

    expect(toggle()).toHaveAttribute('aria-expanded', 'false');
    expect(toggle()).toHaveTextContent('View source');
    expect(panel()).toBeNull();
    expect(requested).toEqual([]);
  });

  it('opens under the value, and closes again', async () => {
    render(<ProvenanceCard row={row()} />);

    fireEvent.click(toggle());

    expect(await screen.findByText('Welcome everyone.')).toBeInTheDocument();
    const region = panel();
    expect(region).not.toBeNull();
    expect(toggle()).toHaveAttribute('aria-expanded', 'true');
    expect(toggle()).toHaveAttribute('aria-controls', region!.id);
    expect(toggle()).toHaveTextContent('Hide source');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(requested).toHaveLength(1);
    expect(requested[0]).toContain('/onboarding/recordings/3/clean-transcript/?t_start=10&t_end=14');

    fireEvent.click(toggle());

    expect(panel()).toBeNull();
    expect(toggle()).toHaveTextContent('View source');
  });

  it('offers the source without any callback from the page', () => {
    render(<ProvenanceCard row={row({ source_span: null, source_media: 7 })} />);

    fireEvent.click(screen.getByRole('button', { name: /View source/ }));

    expect(screen.getByText('Media source #7')).toBeInTheDocument();
    expect(requested).toEqual([]);
  });

  it('keeps the source in view through edit and save', async () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    render(<ProvenanceCard row={row()} onEdit={onEdit} />);
    fireEvent.click(toggle());
    await screen.findByText('Welcome everyone.');

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    expect(panel()).not.toBeNull();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'The town’s living room' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(onEdit).toHaveBeenCalledWith(expect.anything(), 'The town’s living room'),
    );
    await waitFor(() => expect(screen.queryByRole('textbox')).toBeNull());
    expect(panel()).not.toBeNull();
    expect(screen.getByText('Welcome everyone.')).toBeInTheDocument();
    // The transcript was not fetched again for the edit.
    expect(requested).toHaveLength(1);
  });

  it('keeps the editor and the source when a save is refused', async () => {
    const onEdit = jest.fn(async () => {
      throw new Error('API 400: {"final_value":["Too long."]}');
    });
    render(<ProvenanceCard row={row()} onEdit={onEdit} />);
    fireEvent.click(toggle());
    await screen.findByText('Welcome everyone.');

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('Too long.');
    expect(screen.getByRole('textbox')).toBeInTheDocument();
    expect(panel()).not.toBeNull();
  });

  it('cancelling an edit leaves the source open', async () => {
    render(<ProvenanceCard row={row()} onEdit={jest.fn(async () => {})} />);
    fireEvent.click(toggle());
    await screen.findByText('Welcome everyone.');

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByRole('textbox')).toBeNull();
    expect(panel()).not.toBeNull();
  });

  it('confirms with the source open', async () => {
    const onConfirm = jest.fn<Promise<void>, [FieldProvenanceRow]>(async () => {});
    render(<ProvenanceCard row={row()} onConfirm={onConfirm} />);
    fireEvent.click(toggle());
    await screen.findByText('Welcome everyone.');

    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }));

    await waitFor(() => expect(onConfirm).toHaveBeenCalledTimes(1));
    expect(panel()).not.toBeNull();
  });

  it('is open exactly after an odd number of presses', () => {
    fc.assert(
      fc.property(fc.integer({ min: 0, max: 12 }), (presses) => {
        const view = render(<ProvenanceCard row={row()} />);
        try {
          for (let i = 0; i < presses; i += 1) fireEvent.click(toggle());
          const open = presses % 2 === 1;
          expect(panel() !== null).toBe(open);
          expect(toggle()).toHaveAttribute('aria-expanded', String(open));
        } finally {
          view.unmount();
        }
      }),
      { numRuns: 30 },
    );
  });
});

describe('ProvenanceCard edit box height', () => {
  // jsdom lays nothing out, so give the text box a content height that
  // follows its text: 20px a line, plus a 1px border top and bottom.
  const realScroll = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollHeight');
  const realClient = Object.getOwnPropertyDescriptor(Element.prototype, 'clientHeight');
  const realOffset = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'offsetHeight');
  const lines = (el: Element) => (el as HTMLTextAreaElement).value.split('\n').length;

  beforeEach(() => {
    Object.defineProperty(Element.prototype, 'scrollHeight', {
      configurable: true,
      get(this: Element) {
        return this.tagName === 'TEXTAREA' ? lines(this) * 20 : 0;
      },
    });
    Object.defineProperty(Element.prototype, 'clientHeight', {
      configurable: true,
      get(this: Element) {
        return this.tagName === 'TEXTAREA' ? 60 : 0;
      },
    });
    Object.defineProperty(HTMLElement.prototype, 'offsetHeight', {
      configurable: true,
      get(this: HTMLElement) {
        return this.tagName === 'TEXTAREA' ? 62 : 0;
      },
    });
  });
  afterEach(() => {
    if (realScroll) Object.defineProperty(Element.prototype, 'scrollHeight', realScroll);
    if (realClient) Object.defineProperty(Element.prototype, 'clientHeight', realClient);
    if (realOffset) Object.defineProperty(HTMLElement.prototype, 'offsetHeight', realOffset);
  });

  const LONG = Array.from({ length: 12 }, (_, i) => `Line ${i + 1} of the value.`).join('\n');

  it('opens tall enough to show a long value in full', () => {
    render(<ProvenanceCard row={row({ extracted_value: LONG })} onEdit={jest.fn(async () => {})} />);

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));

    const box = screen.getByRole('textbox') as HTMLTextAreaElement;
    expect(box.value).toBe(LONG);
    // 12 lines at 20px, plus the two 1px borders.
    expect(box.style.height).toBe('242px');
  });

  it('grows and shrinks with what is typed', () => {
    render(<ProvenanceCard row={row()} onEdit={jest.fn(async () => {})} />);
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    const box = screen.getByRole('textbox') as HTMLTextAreaElement;
    expect(box.style.height).toBe('22px');

    fireEvent.change(box, { target: { value: 'one\ntwo\nthree\nfour\nfive' } });
    expect(box.style.height).toBe('102px');

    fireEvent.change(box, { target: { value: 'one\ntwo' } });
    expect(box.style.height).toBe('42px');
  });

  it('fits again when the box gets narrower and the text re-wraps', () => {
    // jsdom has no ResizeObserver; this stands in for the browser's, and
    // lets the test say "the width changed".
    const observers: Array<() => void> = [];
    const realObserver = (global as { ResizeObserver?: unknown }).ResizeObserver;
    (global as { ResizeObserver?: unknown }).ResizeObserver = class {
      constructor(private readonly callback: () => void) {}
      observe() {
        observers.push(this.callback);
      }
      disconnect() {}
    };
    let width = 600;
    let perLine = 20;
    const realWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'offsetWidth');
    Object.defineProperty(HTMLElement.prototype, 'offsetWidth', {
      configurable: true,
      get: () => width,
    });
    Object.defineProperty(Element.prototype, 'scrollHeight', {
      configurable: true,
      get(this: Element) {
        return this.tagName === 'TEXTAREA' ? lines(this) * perLine : 0;
      },
    });

    try {
      render(<ProvenanceCard row={row({ extracted_value: LONG })} onEdit={jest.fn(async () => {})} />);
      fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
      const box = screen.getByRole('textbox') as HTMLTextAreaElement;
      expect(box.style.height).toBe('242px');

      // Half the width: each line now wraps onto two.
      width = 300;
      perLine = 40;
      observers.forEach((notify) => notify());

      expect(box.style.height).toBe('482px');
      // Nothing is left held on the wrapper after a fit.
      expect(box.parentElement?.style.minHeight).toBe('');
    } finally {
      (global as { ResizeObserver?: unknown }).ResizeObserver = realObserver;
      if (realWidth) Object.defineProperty(HTMLElement.prototype, 'offsetWidth', realWidth);
    }
  });

  it('sizes the JSON editor to its text too', () => {
    const competitors = Array.from({ length: 4 }, (_, i) => ({ name: `Rival ${i}` }));
    render(
      <ProvenanceCard
        row={row({ field_name: 'competitors', extracted_value: competitors })}
        onEdit={jest.fn(async () => {})}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));

    const box = screen.getByRole('textbox') as HTMLTextAreaElement;
    expect(box.value.split('\n').length).toBeGreaterThan(6);
    expect(box.style.height).toBe(`${box.value.split('\n').length * 20 + 2}px`);
  });
});

describe('ProvenanceCard edit again', () => {
  const STATUSES = ['PENDING', 'CONFIRMED', 'EDITED', 'CONFLICT'] as const;

  it.each(STATUSES)('offers Edit on a %s field', (status) => {
    render(<ProvenanceCard row={row({ status })} onEdit={jest.fn(async () => {})} />);

    expect(screen.getByRole('button', { name: 'Edit' })).toBeEnabled();
  });

  it.each(STATUSES)('offers no Edit on a %s field the reviewer may not edit', (status) => {
    render(<ProvenanceCard row={row({ status })} />);

    expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull();
  });

  it('edits an already edited value, starting from the reviewer’s last value', async () => {
    const onEdit = jest.fn<Promise<void>, [FieldProvenanceRow, unknown]>(async () => {});
    const edited = row({ status: 'EDITED', final_value: 'To be the town’s livng room' });
    const view = render(<ProvenanceCard row={edited} onEdit={onEdit} />);

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    const box = screen.getByRole('textbox') as HTMLTextAreaElement;
    expect(box.value).toBe('To be the town’s livng room');
    fireEvent.change(box, { target: { value: 'To be the town’s living room' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(onEdit).toHaveBeenLastCalledWith(expect.anything(), 'To be the town’s living room'),
    );

    // The page reloads the row after a save; Edit is there again, any number of times.
    view.rerender(
      <ProvenanceCard
        row={{ ...edited, final_value: 'To be the town’s living room' }}
        onEdit={onEdit}
      />,
    );
    await waitFor(() => expect(screen.queryByRole('textbox')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Third version' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(onEdit).toHaveBeenLastCalledWith(expect.anything(), 'Third version'));
    expect(onEdit).toHaveBeenCalledTimes(2);
  });

  it('still offers Confirm only where there is something to confirm', () => {
    render(
      <ProvenanceCard
        row={row({ status: 'EDITED' })}
        onEdit={jest.fn(async () => {})}
        onConfirm={jest.fn(async () => {})}
      />,
    );

    expect(screen.queryByRole('button', { name: 'Confirm' })).toBeNull();
  });
});
