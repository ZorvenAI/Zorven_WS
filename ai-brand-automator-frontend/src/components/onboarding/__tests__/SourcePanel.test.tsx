/**
 * "View source" shows the cleaned transcript, never the raw one.
 *
 * The component, `getCleanTranscript` and `apiClient` all run for real. jsdom
 * has no network, so the one stand-in is `fetch`: it records the URLs asked
 * for and answers as the endpoint does.
 */

import { render, screen, waitFor, within } from '@testing-library/react';

import SourcePanel from '@/components/onboarding/SourcePanel';
import type { FieldProvenanceRow } from '@/lib/onboarding-sessions';

const ROW: FieldProvenanceRow = {
  id: 1,
  session: 1,
  model_name: 'Company',
  field_name: 'budget',
  extracted_value: '50000 per quarter',
  final_value: null,
  classification: 'KEY',
  confidence: 0.92,
  source_recording: 85,
  source_span: { recording_id: '85', t_start: 70.5, t_end: 76 },
  source_media: null,
  status: 'PENDING',
  reviewed_by: null,
  reviewed_at: null,
  wizard_page: 1,
  wizard_page_label: 'Company Info',
  created_at: '2026-08-01T00:00:00Z',
  updated_at: '2026-08-01T00:00:00Z',
} as FieldProvenanceRow;

const CLEAN = {
  recording_id: '85',
  available: true,
  turns: [
    { speaker: 'Asha Kalyani (Mic 1)', text: 'Welcome everyone.', is_source: false },
    {
      speaker: 'Ravi Menon (Mic 2)',
      text: 'Our budget is around fifty thousand dollars per quarter.',
      is_source: true,
    },
    { speaker: '', text: 'A line with no speaker.', is_source: false },
  ],
  source_index: 1,
};

let requested: string[];
let scrolled: Array<{ text: string | null; arg: unknown }>;
const realFetch = global.fetch;
const realScroll = Element.prototype.scrollIntoView;

function serve(body: unknown, status = 200) {
  requested = [];
  global.fetch = (async (input: RequestInfo | URL) => {
    requested.push(String(input));
    return {
      ok: status >= 200 && status < 300,
      status,
      headers: new Headers(),
      json: async () => body,
      text: async () => JSON.stringify(body),
    } as Response;
  }) as typeof fetch;
}

beforeEach(() => {
  scrolled = [];
  Element.prototype.scrollIntoView = function (this: Element, arg?: unknown) {
    scrolled.push({ text: this.textContent, arg });
  };
});

afterEach(() => {
  global.fetch = realFetch;
  Element.prototype.scrollIntoView = realScroll;
});

it('asks for the cleaned transcript with the field’s span, and never the raw one', async () => {
  serve(CLEAN);

  render(<SourcePanel row={ROW} id="src" label="Source for Budget" />);
  await screen.findByText('Welcome everyone.');

  expect(requested).toHaveLength(1);
  expect(requested[0]).toContain(
    '/onboarding/recordings/85/clean-transcript/?t_start=70.5&t_end=76',
  );
  expect(requested.some((url) => /\/transcript\/(\?|$)/.test(url))).toBe(false);
});

it('shows every cleaned turn and marks the one the field came from', async () => {
  serve(CLEAN);

  render(<SourcePanel row={ROW} id="src" label="Source for Budget" />);

  const list = await screen.findByRole('list', { name: 'Transcript' });
  const turns = within(list).getAllByTestId('transcript-turn');
  expect(turns.map((t) => t.getAttribute('data-source'))).toEqual([null, 'true', null]);
  expect(within(turns[1]).getByText('Source')).toBeInTheDocument();
  expect(within(turns[1]).getByText('Ravi Menon (Mic 2)')).toBeInTheDocument();
  expect(turns[1]).toHaveTextContent(
    'Our budget is around fifty thousand dollars per quarter.',
  );
  expect(turns[2]).toHaveTextContent(/^A line with no speaker\.$/);
  expect(
    screen.getByText(/Highlighted: where this was said \(1:10–1:16\), in the cleaned transcript/),
  ).toBeInTheDocument();
});

/**
 * jsdom lays nothing out, so give the pane and the source turn positions:
 * a 200px pane at y=100, and a source turn 400px into its content.
 */
async function scrollTopFor(sourceHeight: number): Promise<number> {
  const realRect = Element.prototype.getBoundingClientRect;
  const realHeight = Object.getOwnPropertyDescriptor(Element.prototype, 'clientHeight');
  Element.prototype.getBoundingClientRect = function (this: Element) {
    const isPane = this.getAttribute('data-testid') === 'source-pane';
    const isSource = this.getAttribute('data-source') === 'true';
    const top = isPane ? 100 : isSource ? 500 : 0;
    const height = isPane ? 200 : isSource ? sourceHeight : 0;
    return { top, height, bottom: top + height, left: 0, right: 0, width: 0, x: 0, y: top, toJSON: () => ({}) } as DOMRect;
  };
  Object.defineProperty(Element.prototype, 'clientHeight', {
    configurable: true,
    get(this: Element) {
      return this.getAttribute('data-testid') === 'source-pane' ? 200 : 0;
    },
  });
  try {
    render(<SourcePanel row={ROW} id="src" label="Source for Budget" />);
    await screen.findByText('Welcome everyone.');
    await waitFor(() => expect(screen.getByTestId('source-pane').scrollTop).not.toBe(0));
    return screen.getByTestId('source-pane').scrollTop;
  } finally {
    Element.prototype.getBoundingClientRect = realRect;
    if (realHeight) Object.defineProperty(Element.prototype, 'clientHeight', realHeight);
  }
}

it('centres the source turn inside the panel without scrolling the page', async () => {
  serve(CLEAN);

  // 400 into the content, minus half the free space (200 - 40) / 2.
  expect(await scrollTopFor(40)).toBe(320);
  expect(scrolled).toEqual([]);
});

it('shows a source turn taller than the panel from its first line', async () => {
  serve(CLEAN);

  // A 300px turn cannot be centred in a 200px pane; its top goes to the top.
  expect(await scrollTopFor(300)).toBe(400);
});

it('says so when the passage could not be pinpointed, and marks nothing', async () => {
  serve({
    ...CLEAN,
    turns: CLEAN.turns.map((t) => ({ ...t, is_source: false })),
    source_index: null,
  });

  render(<SourcePanel row={ROW} id="src" label="Source for Budget" />);

  expect(
    await screen.findByText(/said at 1:10–1:16, but the exact passage could not be pinpointed/),
  ).toBeInTheDocument();
  expect(screen.getAllByTestId('transcript-turn')).toHaveLength(3);
  expect(screen.queryByText('Source')).not.toBeInTheDocument();
  expect(scrolled).toEqual([]);
});

it('says the cleaned transcript is not ready when there is none', async () => {
  serve({ recording_id: '85', available: false, turns: [], source_index: null });

  render(<SourcePanel row={ROW} id="src" label="Source for Budget" />);

  expect(
    await screen.findByText(/cleaned transcript for this recording is not ready yet/),
  ).toBeInTheDocument();
  expect(screen.queryByRole('list', { name: 'Transcript' })).not.toBeInTheDocument();
});

it('reports a failed load', async () => {
  serve({ detail: 'boom' }, 500);

  render(<SourcePanel row={ROW} id="src" label="Source for Budget" />);

  expect(await screen.findByText('Failed to load transcript.')).toBeInTheDocument();
});

it.each([
  ['reversed', { recording_id: '85', t_start: 95, t_end: 90 }],
  ['negative', { recording_id: '85', t_start: -1, t_end: 4 }],
  ['missing times', { recording_id: '85' }],
])('still shows the transcript, unmarked, for a %s span', async (_name, span) => {
  serve({
    ...CLEAN,
    turns: CLEAN.turns.map((t) => ({ ...t, is_source: false })),
    source_index: null,
  });

  render(
    <SourcePanel
      row={{ ...ROW, source_span: span } as unknown as FieldProvenanceRow}
      id="src"
      label="Source for Budget"
    />,
  );

  expect(await screen.findByText('Welcome everyone.')).toBeInTheDocument();
  expect(requested).toHaveLength(1);
  expect(requested[0]).toMatch(/\/recordings\/85\/clean-transcript\/$/);
  expect(
    screen.getByText(/The passage this came from could not be pinpointed/),
  ).toBeInTheDocument();
});

it('does not load forever when the span names no recording', () => {
  serve(CLEAN);

  render(
    <SourcePanel
      row={{ ...ROW, source_span: { media_id: 'm-1' } } as unknown as FieldProvenanceRow}
      id="src"
      label="Source for Budget"
    />,
  );

  expect(
    screen.getByText(/does not point at a recording, so there is no transcript to show/),
  ).toBeInTheDocument();
  expect(screen.queryByText('Loading transcript...')).not.toBeInTheDocument();
  expect(requested).toEqual([]);
});

it('makes no request for a field with no transcript source', () => {
  serve(CLEAN);

  render(
    <SourcePanel
      row={{ ...ROW, source_span: null, source_media: 7 } as FieldProvenanceRow}
      id="src"
      label="Source for Budget"
    />,
  );

  expect(screen.getByText('Media source #7')).toBeInTheDocument();
  expect(requested).toEqual([]);
});

it('is a labelled region, not a dialog', async () => {
  serve(CLEAN);

  render(<SourcePanel row={ROW} id="src" label="Source for Budget" />);

  const region = screen.getByRole('region', { name: 'Source for Budget' });
  expect(region).toHaveAttribute('id', 'src');
  expect(await within(region).findByText('Welcome everyone.')).toBeInTheDocument();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
});

describe('properties', () => {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const fc = require('fast-check') as typeof import('fast-check');

  it('marks one turn when the server names a source, none otherwise, and shows every turn', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.array(fc.stringMatching(/^[a-z]{3,12}( [a-z]{3,12}){0,5}$/), { minLength: 1, maxLength: 8 }),
        fc.option(fc.nat(), { nil: null }),
        async (texts, pick) => {
          const sourceIndex = pick === null ? null : pick % texts.length;
          serve({
            recording_id: '85',
            available: true,
            turns: texts.map((text, i) => ({ speaker: '', text, is_source: i === sourceIndex })),
            source_index: sourceIndex,
          });

          const view = render(<SourcePanel row={ROW} id="src" label="Source for Budget" />);
          try {
            const turns = await view.findAllByTestId('transcript-turn');
            expect(turns.map((t) => t.querySelector('span:last-child')?.textContent)).toEqual(texts);
            expect(turns.filter((t) => t.getAttribute('data-source') === 'true')).toHaveLength(
              sourceIndex === null ? 0 : 1,
            );
          } finally {
            view.unmount();
          }
        },
      ),
      { numRuns: 25 },
    );
  });
});
