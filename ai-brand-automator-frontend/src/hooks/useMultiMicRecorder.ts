'use client';

/**
 * Multi-mic recording for speaker-attributed transcripts (O-02).
 *
 * Opens one MediaRecorder per assigned mic. Each produces its own chunk
 * stream tagged with a streamIndex so downstream consumers (F-04 WebSocket,
 * F-03 GCS uploader, O-03 multi-stream protocol) know which speaker
 * produced each chunk.
 *
 * A single AudioContext drives the elapsed timer across all streams —
 * AC-3 requires the timer to be accurate regardless of how many mics
 * are active.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import {
  TIMESLICE_MS,
  SAMPLE_RATE,
  UNSUPPORTED_MESSAGE,
  BLOCKED_MESSAGE,
  supportedOpusMimeType,
  beginRestart,
  cancelRestart,
  type PendingRestart,
  type RecorderState,
} from '@/hooks/useMeetingRecorder';

export { SAMPLE_RATE, TIMESLICE_MS };

export interface StreamDevice {
  deviceId: string;
  streamIndex: number;
  label: string;
}

export interface TaggedChunk {
  blob: Blob;
  index: number;
  streamIndex: number;
}

export interface UseMultiMicRecorder {
  state: RecorderState;
  error: string | null;
  elapsedSeconds: number;
  chunksRef: React.RefObject<TaggedChunk[]>;
  chunkCount: number;
  mimeType: string | null;
  /** As `UseMeetingRecorder.start`: the mime type, or null if not recording. */
  start: () => Promise<string | null>;
  stop: () => Promise<void>;
  /**
   * Restart every mic's recorder (fresh container headers). The old ones
   * flush their last chunks first; the new ones start, and the
   * `onRestarted` listener runs, only after all of them have (#751).
   */
  restartAudio: () => void;
  /**
   * Recording time, by the audio clock, at which the MediaRecorder now
   * producing chunks started: its WebM Timecode 0. Sent in `start` as
   * `recorder_origin_s` so the server places STT times on the recording's
   * timeline across a resync or a reconnect (#738). A function, not state:
   * the resync handler calls it right after `restartAudio()`, before React
   * would re-render.
   */
  recorderOrigin: () => number;
  /**
   * Register the one listener told after every recorder restart, whether a
   * resync asked for it or a MediaRecorder error caused it. The new recorder
   * starts a new container at Timecode 0, so the server must hear its origin
   * every time; an error restart used to tell it nothing (#738).
   */
  onRestarted: (listener: (() => void) | null) => void;
}

interface StreamHandle {
  streamIndex: number;
  mediaStream: MediaStream;
  recorder: MediaRecorder;
}

export function useMultiMicRecorder(
  devices: StreamDevice[],
): UseMultiMicRecorder {
  const [state, setState] = useState<RecorderState>('idle');
  const [error, setError] = useState<string | null>(null);
  const [elapsedSeconds, setElapsed] = useState(0);
  const chunksRef = useRef<TaggedChunk[]>([]);
  const [chunkCount, setChunkCount] = useState(0);
  const [mimeType, setMimeType] = useState<string | null>(null);

  const handles = useRef<StreamHandle[]>([]);
  const audioContext = useRef<AudioContext | null>(null);
  const startedAt = useRef(0);
  const originRef = useRef(0);
  const restartedRef = useRef<(() => void) | null>(null);
  const ticker = useRef<ReturnType<typeof setInterval> | null>(null);
  const nextIndex = useRef(0);
  const restartRef = useRef<(() => void) | null>(null);
  /** Chunks from any other generation of recorders are dropped. */
  const generationRef = useRef(0);
  /**
   * A restart waiting for the old recorder(s) to flush their last chunk.
   * `stop()` awaits `flushed` rather than tearing down under it, and sets
   * `cancelled` so no new recorder starts after the stop (#751 review).
   */
  const pendingRestart = useRef<PendingRestart | null>(null);

  const readElapsed = useCallback(() => {
    const context = audioContext.current;
    if (!context) return 0;
    return Math.max(0, context.currentTime - startedAt.current);
  }, []);

  /** As in useMeetingRecorder: keep the audio clock running (#751). */
  const keepRunning = useCallback((context: AudioContext) => {
    context.onstatechange = () => {
      const now = context.state as string;
      if (audioContext.current !== context) return;
      if (now === 'suspended' || now === 'interrupted') {
        context.resume().catch(() => {
          // Not allowed without a user gesture: the ticker shows the stall.
        });
      }
    };
  }, []);

  /** Push this recorder's chunks, tagged, while its generation is current. */
  const collect = useCallback(
    (recorder: MediaRecorder, streamIndex: number, gen: number) => {
      recorder.ondataavailable = (event: BlobEvent) => {
        if (!event.data || event.data.size === 0) return;
        if (generationRef.current !== gen) return;
        const index = nextIndex.current;
        nextIndex.current += 1;
        chunksRef.current.push({ blob: event.data, index, streamIndex });
        setChunkCount((n) => n + 1);
      };
    },
    [],
  );

  const teardown = useCallback(() => {
    if (ticker.current) {
      clearInterval(ticker.current);
      ticker.current = null;
    }
    for (const h of handles.current) {
      if (h.recorder.state !== 'inactive') {
        try { h.recorder.stop(); } catch { /* already stopped */ }
      }
      h.mediaStream.getTracks().forEach((t) => t.stop());
    }
    handles.current = [];
    void audioContext.current?.close?.();
    audioContext.current = null;
    cancelRestart(pendingRestart);
  }, []);

  const start = useCallback(async () => {
    setError(null);

    const type = supportedOpusMimeType();
    if (!type) {
      setState('unsupported');
      setError(UNSUPPORTED_MESSAGE);
      return null;
    }

    if (devices.length === 0) {
      setState('unsupported');
      setError('No microphones assigned. Set up microphones first.');
      return null;
    }

    setState('requesting');

    generationRef.current += 1;
    const gen = generationRef.current;
    const opened: StreamHandle[] = [];
    for (const dev of devices) {
      let mediaStream: MediaStream;
      try {
        mediaStream = await navigator.mediaDevices.getUserMedia({
          audio: { deviceId: { exact: dev.deviceId }, sampleRate: SAMPLE_RATE, channelCount: 1 },
        });
      } catch {
        for (const h of opened) {
          h.mediaStream.getTracks().forEach((t) => t.stop());
        }
        setState('blocked');
        setError(BLOCKED_MESSAGE);
        return null;
      }

      const recorder = new MediaRecorder(mediaStream, { mimeType: type });
      const streamIndex = dev.streamIndex;
      collect(recorder, streamIndex, gen);

      recorder.onerror = () => {
        const hasLiveTrack = mediaStream.getTracks().some((t) => t.readyState === 'live');
        if (hasLiveTrack && restartRef.current) {
          restartRef.current();
        } else {
          setError('Recording interrupted — microphone became unavailable.');
          setState('idle');
          teardown();
        }
      };

      for (const track of mediaStream.getTracks()) {
        track.onended = () => {
          const anyRecording = handles.current.some((h) => h.recorder.state === 'recording');
          // Also mid-restart, when every old recorder is already inactive.
          if (anyRecording || pendingRestart.current) {
            setError('A microphone disconnected.');
            setState('idle');
            teardown();
          }
        };
      }

      opened.push({ streamIndex, mediaStream, recorder });
    }

    const context = new AudioContext({ sampleRate: SAMPLE_RATE });
    if (context.state === 'suspended') {
      await context.resume();
    }
    audioContext.current = context;
    startedAt.current = context.currentTime;
    keepRunning(context);

    handles.current = opened;
    setMimeType(type);

    originRef.current = readElapsed();
    for (const h of opened) {
      h.recorder.start(TIMESLICE_MS);
    }

    setState('recording');
    setElapsed(0);
    ticker.current = setInterval(() => setElapsed(readElapsed()), 200);
    return type;
  }, [devices, readElapsed, collect, keepRunning, teardown]);

  const stop = useCallback(async () => {
    const pending = pendingRestart.current;
    if (pending) {
      // Mid-restart: wait for the old recorders' last chunks, start nothing new.
      pending.cancelled = true;
      setState('stopping');
      await pending.flushed;
      setElapsed(readElapsed());
      setState('idle');
      teardown();
      return;
    }
    const active = handles.current.filter((h) => h.recorder.state !== 'inactive');
    if (active.length === 0) {
      setState('idle');
      teardown();
      return;
    }

    setState('stopping');

    await Promise.all(
      active.map(
        (h) =>
          new Promise<void>((resolve) => {
            h.recorder.onstop = () => resolve();
            h.recorder.stop();
          }),
      ),
    );

    setElapsed(readElapsed());
    setState('idle');
    teardown();
  }, [readElapsed, teardown]);

  useEffect(() => {
    if (state !== 'recording') return;
    const previous = document.title;
    document.title = `● Recording — ${previous}`;
    return () => {
      document.title = previous;
    };
  }, [state]);

  useEffect(() => {
    if (state !== 'recording') return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue =
        'Recording is still running. Closing this tab loses the audio ' +
        'captured so far.';
      return event.returnValue;
    };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [state]);

  useEffect(() => teardown, [teardown]);

  const restartAudio = useCallback(() => {
    if (state !== 'recording' || pendingRestart.current) return;
    const type = mimeType ?? supportedOpusMimeType();
    if (!type) return;

    const fail = () => {
      setError('Recording interrupted — microphone became unavailable.');
      setState('idle');
      teardown();
    };

    const old = handles.current;
    const next = () => {
      // Stopped, or unmounted, while the old recorders flushed.
      if (handles.current !== old) return;
      // A mic unplugged while they flushed: onended was ignored then.
      const unplugged = old.some(
        (h) => !h.mediaStream.getTracks().some((t) => t.readyState !== 'ended'),
      );
      if (unplugged) {
        fail();
        return;
      }

      // Only now: every old recorder's last chunk is already in the queue.
      generationRef.current += 1;
      const gen = generationRef.current;
      const replaced: StreamHandle[] = [];
      try {
        originRef.current = readElapsed();
        for (const h of old) {
          const newRec = new MediaRecorder(h.mediaStream, { mimeType: type });
          const { streamIndex } = h;
          collect(newRec, streamIndex, gen);
          newRec.onerror = () => {
            const hasLiveTrack = h.mediaStream.getTracks().some((t) => t.readyState === 'live');
            if (hasLiveTrack && restartRef.current) {
              restartRef.current();
            } else {
              fail();
            }
          };
          newRec.start(TIMESLICE_MS);
          replaced.push({ streamIndex, mediaStream: h.mediaStream, recorder: newRec });
        }
      } catch {
        handles.current = [...replaced, ...old.slice(replaced.length)];
        fail();
        return;
      }
      handles.current = replaced;
      // In the same task as the start() calls: no chunk of a new recorder
      // can reach the queue before the listener has queued its `start`.
      restartedRef.current?.();
    };

    // Each old recorder's last chunk arrives just before its `stop` event.
    // Without waiting, it reached the server after the new `start`, as the
    // first bytes of a stream that must begin with a WebM header (#751).
    const finish = beginRestart(pendingRestart, next);
    const active = old.filter((h) => h.recorder.state !== 'inactive');
    let remaining = active.length;
    if (remaining === 0) {
      finish();
      return;
    }
    const stopped = () => {
      remaining -= 1;
      if (remaining === 0) finish();
    };
    for (const h of active) {
      h.recorder.onstop = stopped;
      try {
        h.recorder.stop();
      } catch {
        // Already stopping: its stop event may never come.
        h.recorder.onstop = null;
        stopped();
      }
    }
  }, [state, mimeType, teardown, readElapsed, collect]);

  useEffect(() => {
    restartRef.current = restartAudio;
  }, [restartAudio]);

  const recorderOrigin = useCallback(() => originRef.current, []);
  const onRestarted = useCallback((listener: (() => void) | null) => {
    restartedRef.current = listener;
  }, []);

  return {
    state,
    error,
    elapsedSeconds,
    chunksRef,
    chunkCount,
    mimeType,
    start,
    stop,
    restartAudio,
    recorderOrigin,
    onRestarted,
  };
}
