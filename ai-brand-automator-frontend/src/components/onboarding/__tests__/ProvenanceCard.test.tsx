/**
 * #709 · ProvenanceCard marks AI-generated values so a reviewer knows the
 * text was not said in the meeting.
 */

import { render, screen } from '@testing-library/react';

import ProvenanceCard from '@/components/onboarding/ProvenanceCard';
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
