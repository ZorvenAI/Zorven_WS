/**
 * #709 · ProvenanceCard marks AI-generated values so a reviewer knows the
 * text was not said in the meeting.
 */

import { fireEvent, render, screen, within } from '@testing-library/react';

import ProvenanceCard from '@/components/onboarding/ProvenanceCard';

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
        onViewSource={jest.fn()}
      />,
    );

    expect(screen.getByText('AI-generated')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /source/i })).toBeNull();
  });

  it('does not label an extracted value', () => {
    render(<ProvenanceCard row={row()} onViewSource={jest.fn()} />);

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
