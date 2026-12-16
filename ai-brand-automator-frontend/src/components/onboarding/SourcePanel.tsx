'use client';

import { useEffect, useRef, useState } from 'react';

import {
  formatTime,
  getCleanTranscript,
  type CleanTranscriptResponse,
  type FieldProvenanceRow,
} from '@/lib/onboarding-sessions';

interface SourcePanelProps {
  row: FieldProvenanceRow;
  /** The element id the card's "View source" button points at. */
  id: string;
  /** Names the region, e.g. "Source for Mission Statement". */
  label: string;
}

/**
 * Where a reviewed field came from, shown inside its review card.
 *
 * It sits under the value so the reviewer reads the source and confirms or
 * edits in one place; a side drawer covered the card and had to be closed
 * for every field.
 *
 * Shows the recording's cleaned transcript, not the raw one. Raw speech-to-text
 * repeats each sentence once per microphone and keeps every filler; it is the
 * legal record and stays stored, but it is not what a reviewer reads.
 *
 * The cleaned transcript has no timestamps, so the server finds the turn the
 * field came from by its words and marks it. When it cannot tell which turn
 * that is, nothing is marked and the panel says so.
 */
export default function SourcePanel({ row, id, label }: SourcePanelProps) {
  // What was loaded, and for which request. Keeping the request beside the
  // result lets a stale answer be ignored without resetting state in an effect.
  const [loaded, setLoaded] = useState<{
    key: string;
    transcript: CleanTranscriptResponse | null;
  } | null>(null);
  const paneRef = useRef<HTMLDivElement | null>(null);
  const sourceRef = useRef<HTMLLIElement | null>(null);

  const recordingId = row.source_span?.recording_id ?? null;
  const tStart = row.source_span?.t_start ?? null;
  const tEnd = row.source_span?.t_end ?? null;

  // The times only say which turn to highlight. A stored span can lack them,
  // or hold a range the server would refuse (written by a model, never
  // validated); the transcript is still worth showing, just unmarked.
  const spanUsable =
    typeof tStart === 'number' &&
    typeof tEnd === 'number' &&
    Number.isFinite(tStart) &&
    Number.isFinite(tEnd) &&
    tStart >= 0 &&
    tEnd >= tStart;
  const requestKey =
    recordingId === null || recordingId === undefined
      ? null
      : spanUsable
        ? `${recordingId}:${tStart}:${tEnd}`
        : `${recordingId}`;

  useEffect(() => {
    if (requestKey === null || recordingId === null || recordingId === undefined) {
      return;
    }
    let cancelled = false;
    getCleanTranscript(
      recordingId,
      spanUsable ? { t_start: tStart as number, t_end: tEnd as number } : null,
    )
      .then((resp) => {
        if (!cancelled) setLoaded({ key: requestKey, transcript: resp });
      })
      .catch(() => {
        if (!cancelled) setLoaded({ key: requestKey, transcript: null });
      });
    return () => {
      cancelled = true;
    };
  }, [requestKey, recordingId, spanUsable, tStart, tEnd]);

  const current = loaded !== null && loaded.key === requestKey ? loaded : null;
  const transcript = current?.transcript ?? null;
  const error = current !== null && current.transcript === null;

  // Centre the source turn by scrolling the pane itself. scrollIntoView would
  // scroll the page as well and move the card under the reviewer's cursor.
  useEffect(() => {
    const pane = paneRef.current;
    const source = sourceRef.current;
    if (!transcript || transcript.source_index === null || !pane || !source) {
      return;
    }
    const paneBox = pane.getBoundingClientRect();
    const sourceBox = source.getBoundingClientRect();
    const offsetInPane = sourceBox.top - paneBox.top + pane.scrollTop;
    // A turn taller than the pane has no free space to share out: show it
    // from its first line, so the speaker and the start are not cut off.
    const freeSpace = Math.max(0, pane.clientHeight - sourceBox.height);
    pane.scrollTop = Math.max(0, offsetInPane - freeSpace / 2);
  }, [transcript]);

  const span = row.source_span;
  const isTranscriptSource = span !== null;
  const isMediaSource = !isTranscriptSource && row.source_media !== null;
  const hasRecording = requestKey !== null;
  const loading = hasRecording && !transcript && !error;
  const range =
    span && spanUsable
      ? `${formatTime(span.t_start)}–${formatTime(span.t_end)}`
      : '';

  return (
    <div
      id={id}
      role="region"
      aria-label={label}
      className="mt-3 rounded border border-white/10 bg-black/20 p-3"
    >
      {isTranscriptSource && !hasRecording && (
        <p className="text-sm text-brand-silver">
          This finding does not point at a recording, so there is no
          transcript to show.
        </p>
      )}
      {isTranscriptSource && hasRecording && (
        <>
          {loading && (
            <p className="text-sm text-brand-silver">Loading transcript...</p>
          )}
          {error && (
            <p className="text-sm text-red-400">Failed to load transcript.</p>
          )}
          {transcript && !transcript.available && (
            <p className="text-sm text-brand-silver">
              The cleaned transcript for this recording is not ready yet.
              Run Process on the session, then open the source again.
            </p>
          )}
          {transcript && transcript.available && (
            <>
              {transcript.source_index !== null ? (
                <p className="mb-2 text-xs text-brand-silver">
                  <span className="mr-1.5 inline-block h-2 w-2 rounded-sm bg-amber-400" aria-hidden />
                  Highlighted: where this was said ({range}), in the
                  cleaned transcript
                </p>
              ) : (
                <p className="mb-2 text-xs text-brand-silver">
                  Cleaned transcript.{' '}
                  {range
                    ? `This was said at ${range}, but the exact passage could not be pinpointed.`
                    : 'The passage this came from could not be pinpointed.'}
                </p>
              )}
              <div
                ref={paneRef}
                data-testid="source-pane"
                className="max-h-72 overflow-y-auto pr-1"
              >
                <ol aria-label="Transcript" className="space-y-1">
                  {transcript.turns.map((turn, i) => (
                    <li
                      key={i}
                      ref={turn.is_source ? sourceRef : undefined}
                      data-testid="transcript-turn"
                      data-source={turn.is_source ? 'true' : undefined}
                      aria-current={turn.is_source ? 'true' : undefined}
                      className={`border-l-2 px-2 py-1.5 text-sm ${
                        turn.is_source
                          ? 'rounded border-amber-400 bg-amber-400/10 ring-1 ring-inset ring-amber-400/70'
                          : 'border-transparent'
                      }`}
                    >
                      {turn.is_source && (
                        <span className="mb-0.5 block text-[10px] font-semibold uppercase tracking-wide text-amber-300">
                          Source
                        </span>
                      )}
                      {turn.speaker && (
                        <span className="mr-1.5 text-xs font-medium text-brand-electric">
                          {turn.speaker}
                        </span>
                      )}
                      <span className="text-white/90">{turn.text}</span>
                    </li>
                  ))}
                </ol>
              </div>
            </>
          )}
        </>
      )}
      {isMediaSource && (
        <p className="text-sm text-brand-silver">
          Media source #{row.source_media}
        </p>
      )}
      {!isTranscriptSource && !isMediaSource && (
        <p className="text-sm text-brand-silver">
          No source evidence available.
        </p>
      )}
    </div>
  );
}
