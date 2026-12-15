'use client';

import { useEffect, useRef, useState } from 'react';
import { X } from 'lucide-react';

import {
  formatTime,
  getCleanTranscript,
  type CleanTranscriptResponse,
  type FieldProvenanceRow,
} from '@/lib/onboarding-sessions';

interface ProvenanceDrawerProps {
  row: FieldProvenanceRow | null;
  onClose: () => void;
}

/**
 * "View source" for a reviewed field.
 *
 * Shows the recording's cleaned transcript, not the raw one. Raw speech-to-text
 * repeats each sentence once per microphone and keeps every filler; it is the
 * legal record and stays stored, but it is not what a reviewer reads.
 *
 * The cleaned transcript has no timestamps, so the server finds the turn the
 * field came from by its words and marks it. When it cannot tell which turn
 * that is, nothing is marked and the panel says so.
 */
export default function ProvenanceDrawer({
  row,
  onClose,
}: ProvenanceDrawerProps) {
  // What was loaded, and for which request. Keeping the request beside the
  // result lets a stale answer be ignored without resetting state in an effect.
  const [loaded, setLoaded] = useState<{
    key: string;
    transcript: CleanTranscriptResponse | null;
  } | null>(null);
  const sourceRef = useRef<HTMLLIElement | null>(null);

  const recordingId = row?.source_span?.recording_id ?? null;
  const tStart = row?.source_span?.t_start ?? null;
  const tEnd = row?.source_span?.t_end ?? null;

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

  useEffect(() => {
    if (!transcript || transcript.source_index === null) return;
    sourceRef.current?.scrollIntoView({ behavior: 'auto', block: 'center' });
  }, [transcript]);

  useEffect(() => {
    if (!row) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [row, onClose]);

  if (!row) return null;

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
    <div className="fixed inset-0 z-50 flex justify-end" role="dialog" aria-label="Source evidence">
      <div
        className="absolute inset-0 bg-black/50"
        onClick={onClose}
        aria-hidden
      />
      <div className="relative flex h-full w-full max-w-lg flex-col bg-brand-midnight shadow-xl">
        <div className="flex items-center justify-between border-b border-white/10 p-4">
          <h3 className="text-sm font-semibold text-white">
            Source evidence
          </h3>
          <button
            type="button"
            onClick={onClose}
            className="rounded p-1 text-brand-silver hover:bg-white/10 hover:text-white"
            aria-label="Close drawer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-4" data-testid="source-pane">
          {isTranscriptSource && !hasRecording && (
            <p className="text-sm text-brand-silver">
              This finding does not point at a recording, so there is no
              transcript to show.
            </p>
          )}
          {isTranscriptSource && hasRecording && (
            <>
              {loading && (
                <p className="text-sm text-brand-silver">
                  Loading transcript...
                </p>
              )}
              {error && (
                <p className="text-sm text-red-400">
                  Failed to load transcript.
                </p>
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
                            ? 'rounded border-amber-400 bg-amber-400/10 ring-1 ring-amber-400/70'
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
      </div>
    </div>
  );
}
