/**
 * I-03 · TranscriptView — speaker-attributed, synced, searchable transcript.
 */

import { render, screen, fireEvent, act } from '@testing-library/react';

import fc from 'fast-check';

import TranscriptView, {
  findSourceSegments,
} from '@/components/onboarding/TranscriptView';
import type { TranscriptSegment } from '@/lib/onboarding-sessions';

beforeAll(() => {
  Element.prototype.scrollIntoView = jest.fn();
});

function seg(overrides: Partial<TranscriptSegment> = {}): TranscriptSegment {
  return {
    text: 'Hello there.',
    speaker: 0,
    t_start: 0.0,
    t_end: 2.0,
    redaction_applied: false,
    ...overrides,
  };
}

const SEGMENTS: TranscriptSegment[] = [
  seg({ text: 'Welcome to the meeting.', speaker: 0, t_start: 0.0, t_end: 3.0 }),
  seg({ text: 'Thanks for having me.', speaker: 1, t_start: 3.5, t_end: 5.5 }),
  seg({
    text: 'My number is [PHONE_NUMBER].',
    speaker: 1,
    t_start: 6.0,
    t_end: 8.0,
    redaction_applied: true,
  }),
  seg({ text: 'Let us discuss the brand.', speaker: 0, t_start: 9.0, t_end: 12.0 }),
  seg({ text: 'Our brand vision is global.', speaker: 1, t_start: 13.0, t_end: 16.0 }),
];

it('renders speaker labels and timestamps (AC-1)', () => {
  render(
    <TranscriptView
      segments={SEGMENTS}
      currentTime={0}
      onSeek={jest.fn()}
    />,
  );
  const labels = screen.getAllByTestId('speaker-label');
  expect(labels.length).toBe(SEGMENTS.length);
  expect(labels[0]).toHaveTextContent('Speaker 1');
  expect(labels[1]).toHaveTextContent('Speaker 2');

  const timestamps = screen.getAllByTestId('segment-timestamp');
  expect(timestamps[0]).toHaveTextContent('0:00');
  expect(timestamps[1]).toHaveTextContent('0:03');
});

it('speakers are visually distinguished (AC-1)', () => {
  render(
    <TranscriptView
      segments={SEGMENTS}
      currentTime={0}
      onSeek={jest.fn()}
    />,
  );
  const labels = screen.getAllByTestId('speaker-label');
  const speaker0Class = labels[0].className;
  const speaker1Class = labels[1].className;
  expect(speaker0Class).not.toBe(speaker1Class);
});

it('highlights the current segment (AC-2)', () => {
  render(
    <TranscriptView
      segments={SEGMENTS}
      currentTime={4.0}
      onSeek={jest.fn()}
    />,
  );
  const items = screen.getAllByTestId('transcript-segment');
  expect(items[1].className).toContain('border-brand-electric');
  expect(items[0].className).not.toContain('border-brand-electric');
});

it('clicking a segment timestamp seeks the player (AC-2)', () => {
  const onSeek = jest.fn();
  render(
    <TranscriptView
      segments={SEGMENTS}
      currentTime={0}
      onSeek={onSeek}
    />,
  );
  const timestamps = screen.getAllByTestId('segment-timestamp');
  fireEvent.click(timestamps[2]);
  expect(onSeek).toHaveBeenCalledWith(6.0);
});

it('shows "Return to current position" after manual scroll (AC-2)', () => {
  jest.useFakeTimers();
  render(
    <TranscriptView
      segments={SEGMENTS}
      currentTime={4.0}
      onSeek={jest.fn()}
    />,
  );
  // Advance past the 300ms programmatic-scroll guard set by auto-follow
  act(() => jest.advanceTimersByTime(350));
  const list = screen.getByRole('list');
  fireEvent.scroll(list);
  expect(screen.getByTestId('return-to-current')).toBeInTheDocument();
  jest.useRealTimers();
});

it('search finds and counts matches (AC-3)', () => {
  render(
    <TranscriptView
      segments={SEGMENTS}
      currentTime={0}
      onSeek={jest.fn()}
    />,
  );
  fireEvent.click(screen.getByLabelText('Toggle search'));
  const input = screen.getByTestId('transcript-search-input');
  fireEvent.change(input, { target: { value: 'brand' } });

  const count = screen.getByTestId('search-match-count');
  expect(count).toHaveTextContent('1/2');
});

it('search navigation seeks the player (AC-3)', () => {
  const onSeek = jest.fn();
  render(
    <TranscriptView
      segments={SEGMENTS}
      currentTime={0}
      onSeek={onSeek}
    />,
  );
  fireEvent.click(screen.getByLabelText('Toggle search'));
  const input = screen.getByTestId('transcript-search-input');
  fireEvent.change(input, { target: { value: 'brand' } });

  fireEvent.click(screen.getByLabelText('Next match'));
  expect(onSeek).toHaveBeenCalledWith(13.0);
});

it('redacted segments show placeholder and shield icon (AC-4)', () => {
  render(
    <TranscriptView
      segments={SEGMENTS}
      currentTime={0}
      onSeek={jest.fn()}
    />,
  );
  expect(screen.getByText(/\[PHONE_NUMBER\]/)).toBeInTheDocument();
  expect(
    screen.getByText(/Transcript has been processed for privacy/),
  ).toBeInTheDocument();
});

it('shows empty state when no segments', () => {
  render(
    <TranscriptView
      segments={[]}
      currentTime={0}
      onSeek={jest.fn()}
    />,
  );
  expect(screen.getByText(/No transcript available/)).toBeInTheDocument();
});

it('O-06 AC-4: shows speaker_name when available', () => {
  const namedSegments: TranscriptSegment[] = [
    seg({ text: 'Hello.', speaker: 0, speaker_name: 'John Smith' }),
    seg({ text: 'Hi.', speaker: 1, speaker_name: 'Mario Rossi', t_start: 2.0 }),
    seg({ text: 'Bye.', speaker: 2, t_start: 4.0 }),
  ];
  render(
    <TranscriptView
      segments={namedSegments}
      currentTime={0}
      onSeek={jest.fn()}
    />,
  );
  const labels = screen.getAllByTestId('speaker-label');
  expect(labels[0]).toHaveTextContent('John Smith');
  expect(labels[1]).toHaveTextContent('Mario Rossi');
  expect(labels[2]).toHaveTextContent('Speaker 3');
});

it('deep link scrolls to segment at initialTime', () => {
  const scrollSpy = Element.prototype.scrollIntoView as jest.Mock;
  scrollSpy.mockClear();

  render(
    <TranscriptView
      segments={SEGMENTS}
      currentTime={0}
      onSeek={jest.fn()}
      initialTime={7.0}
    />,
  );
  expect(scrollSpy).toHaveBeenCalled();
});

// ── #709 follow-up · View source marks the line a field came from ──────────

/**
 * The shape session 6 showed: two microphones, so a long segment from the
 * other mic (index 1) already covers the moment the source starts, and the
 * source sentence itself (index 3) has a near-twin from the second mic (4).
 * Before the fix, the panel centred index 1 and tinted the wrong line.
 */
const TWO_MIC: TranscriptSegment[] = [
  seg({ text: 'What is your mission statement?', speaker: 0, t_start: 366.94, t_end: 370.74 }),
  seg({ text: 'Our objective is dine-in reservations.', speaker: 1, t_start: 367.02, t_end: 375.72 }),
  seg({ text: 'Okay, thank you.', speaker: 0, t_start: 371.46, t_end: 375.06 }),
  seg({ text: 'To enrich our community through quality.', speaker: 1, t_start: 373.35, t_end: 382.05 }),
  seg({ text: 'to enrich our community through quality', speaker: 0, t_start: 373.37, t_end: 382.03 }),
  seg({ text: 'What hooks can we run?', speaker: 0, t_start: 374.73, t_end: 377.83 }),
];
const MISSION_SPAN = { t_start: 373.3485, t_end: 382.0485 };

describe('source span', () => {
  it('marks the matching segment and its second-microphone copy', () => {
    render(
      <TranscriptView
        segments={TWO_MIC}
        currentTime={MISSION_SPAN.t_start}
        onSeek={jest.fn()}
        initialTime={MISSION_SPAN.t_start}
        sourceSpan={MISSION_SPAN}
      />,
    );

    const rows = screen.getAllByTestId('transcript-segment');
    const marked = rows.filter((r) => r.dataset.source === 'true');
    expect(marked).toEqual([rows[3], rows[4]]);
    expect(marked[0]).toHaveAttribute('aria-current', 'true');
    expect(screen.getAllByText('Source')).toHaveLength(2);
    // The playing-position tint is off: nothing else is highlighted.
    expect(rows[1].className).not.toContain('bg-brand-electric/10');
  });

  it('centres the first source segment, not the earlier overlapping one', () => {
    const scrollSpy = Element.prototype.scrollIntoView as jest.Mock;
    scrollSpy.mockClear();

    render(
      <TranscriptView
        segments={TWO_MIC}
        currentTime={MISSION_SPAN.t_start}
        onSeek={jest.fn()}
        initialTime={MISSION_SPAN.t_start}
        sourceSpan={MISSION_SPAN}
      />,
    );

    const rows = screen.getAllByTestId('transcript-segment');
    expect(scrollSpy).toHaveBeenCalledTimes(1);
    expect(scrollSpy.mock.contexts[0]).toBe(rows[3]);
    expect(scrollSpy.mock.calls[0][0]).toEqual({ behavior: 'auto', block: 'center' });
  });

  it('falls back to segments inside the span when none match exactly', () => {
    expect(findSourceSegments(TWO_MIC, { t_start: 366.9, t_end: 376.0 })).toEqual([0, 1, 2]);
  });

  it('keeps the time-based behaviour when nothing matches', () => {
    const scrollSpy = Element.prototype.scrollIntoView as jest.Mock;
    scrollSpy.mockClear();
    const span = { t_start: 900, t_end: 905 };
    expect(findSourceSegments(TWO_MIC, span)).toEqual([]);

    render(
      <TranscriptView
        segments={TWO_MIC}
        currentTime={368}
        onSeek={jest.fn()}
        initialTime={368}
        sourceSpan={span}
      />,
    );

    expect(screen.queryByText('Source')).toBeNull();
    expect(scrollSpy).toHaveBeenCalled();
  });

  it('only ever marks qualifying segments, preferring exact matches', () => {
    const segArb = fc
      .tuple(fc.integer({ min: 0, max: 600 }), fc.integer({ min: 1, max: 30 }))
      .map(([start, len]) => seg({ t_start: start / 2, t_end: (start + len) / 2 }));
    fc.assert(
      fc.property(
        fc.array(segArb, { maxLength: 25 }),
        fc.integer({ min: 0, max: 600 }),
        fc.integer({ min: 1, max: 40 }),
        (segs, a, len) => {
          const span = { t_start: a / 2, t_end: (a + len) / 2 };
          const eps = 0.05;
          const exact = (s: TranscriptSegment) =>
            Math.abs(s.t_start - span.t_start) <= eps &&
            Math.abs(s.t_end - span.t_end) <= eps;
          const inside = (s: TranscriptSegment) =>
            s.t_start >= span.t_start - eps && s.t_end <= span.t_end + eps;

          const got = findSourceSegments(segs, span);
          const anyExact = segs.some(exact);
          for (const i of got) {
            expect(anyExact ? exact(segs[i]) : inside(segs[i])).toBe(true);
          }
          const expected = segs
            .map((s, i) => [s, i] as const)
            .filter(([s]) => (anyExact ? exact(s) : inside(s)))
            .map(([, i]) => i);
          expect(got).toEqual(expected);
        },
      ),
      { numRuns: 200 },
    );
  });
});
