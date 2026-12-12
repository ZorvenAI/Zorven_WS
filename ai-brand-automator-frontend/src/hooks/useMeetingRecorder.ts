'use client';

/**
 * Microphone capture for the meeting view (F-02, Design §4.3, §11).
 *
 * Knows nothing about sockets, uploads or Django. The card is firm about that:
 * "Keep the recorder in a hook with no knowledge of the socket. F-03 and F-04
 * both consume its output queue, and the seam is what makes F-06's record-only
 * mode possible without a rewrite." So this produces chunks and state, and
 * somebody else decides where they go.
 *
 * Deliberately **not** built on `useVoiceInput`. That hook is hold-to-talk
 * dictation for the chat box: it posts a whole blob to Django and falls back
 * across `audio/webm` → `webm;codecs=opus` → `ogg;codecs=opus`, taking whatever
 * the browser offers. AC-2 rules that out — "recording is refused with a named,
 * testable error rather than silently falling back to a codec the adapter
 * cannot read". Sharing the hook would import the exact behaviour the criterion
 * forbids.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

export type RecorderState =
  | 'idle'
  | 'requesting'
  | 'recording'
  | 'stopping'
  | 'blocked'
  | 'unsupported';

/**
 * Opus, in whichever container the browser packages it in.
 *
 * Chromium produces WebM, Firefox produces Ogg; both carry an opus stream,
 * which is what §4.3's STT adapter reads. Choosing between *containers* is not
 * the fallback AC-2 forbids — that is falling back to a different **codec**,
 * which is why nothing without `codecs=opus` appears here and why the list
 * ending is a refusal rather than a default.
 */
export const OPUS_MIME_TYPES = [
  'audio/webm;codecs=opus',
  'audio/ogg;codecs=opus',
] as const;

/**
 * §4.3's expectation, and F-03's dependency.
 *
 * The MediaRecorder default fires `ondataavailable` once, at stop — a
 * forty-five minute meeting would arrive as a single blob with nothing to
 * stream. The technical note is explicit that F-03's chunking depends on a
 * predictable cadence.
 */
export const TIMESLICE_MS = 20;

export const SAMPLE_RATE = 48000;

export const UNSUPPORTED_MESSAGE =
  'This browser cannot record opus audio, which the transcription service ' +
  'requires. Try Chrome, Edge or Firefox.';

export const BLOCKED_MESSAGE =
  "Microphone blocked. Enable it in your browser's site settings and press " +
  'record again';

export interface RecordedChunk {
  blob: Blob;
  /** Position in the queue. F-03 drains in this order and must not reorder. */
  index: number;
}

export interface UseMeetingRecorder {
  state: RecorderState;
  /** Set when state is `blocked` or `unsupported`; null otherwise. */
  error: string | null;
  /** Seconds of audio recorded, from the audio timeline. */
  elapsedSeconds: number;
  /** Stable ref to the chunk array. Read by index; never replaced. */
  chunksRef: React.RefObject<RecordedChunk[]>;
  /** Increments when a new chunk arrives — use as a dependency trigger. */
  chunkCount: number;
  mimeType: string | null;
  /**
   * The mime type now recording, or null if recording didn't start (refused
   * codec, denied microphone). A caller must not announce a recording to
   * the server on null (#751); the type is what it sends as the codec (#750).
   */
  start: () => Promise<string | null>;
  stop: () => Promise<void>;
  /**
   * Restart the MediaRecorder on the same stream (fresh container header).
   * The old recorder flushes its last chunk first; the new one starts, and
   * the `onRestarted` listener runs, only after that (#751).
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

/** How long a restart waits for a stop event before going ahead anyway. */
export const RESTART_FLUSH_TIMEOUT_MS = 2000;

export interface PendingRestart {
  flushed: Promise<void>;
  cancelled: boolean;
}

/**
 * Run `next` once the old recorder(s) have stopped: when `whenStopped` is
 * called, or after RESTART_FLUSH_TIMEOUT_MS if a stop event never comes, so
 * one lost event can't disable every later restart. Not if cancelled.
 */
export function beginRestart(
  slot: { current: PendingRestart | null },
  next: () => void,
): () => void {
  let resolveFlushed: () => void = () => {};
  const pending: PendingRestart = {
    flushed: new Promise<void>((resolve) => {
      resolveFlushed = resolve;
    }),
    cancelled: false,
  };
  slot.current = pending;
  let done = false;
  const finish = () => {
    if (done) return;
    done = true;
    clearTimeout(fallback);
    if (slot.current === pending) slot.current = null;
    resolveFlushed();
    if (!pending.cancelled) next();
  };
  const fallback = setTimeout(finish, RESTART_FLUSH_TIMEOUT_MS);
  return finish;
}

/** Cancel a pending restart, if any: its new recorder(s) never start. */
export function cancelRestart(slot: { current: PendingRestart | null }): void {
  if (slot.current) slot.current.cancelled = true;
  slot.current = null;
}

/** The first opus type this browser will actually produce, or null. */
export function supportedOpusMimeType(): string | null {
  if (typeof MediaRecorder === 'undefined') return null;
  if (typeof MediaRecorder.isTypeSupported !== 'function') return null;
  return OPUS_MIME_TYPES.find((type) => MediaRecorder.isTypeSupported(type)) ?? null;
}

export function useMeetingRecorder(): UseMeetingRecorder {
  const [state, setState] = useState<RecorderState>('idle');
  const [error, setError] = useState<string | null>(null);
  const [elapsedSeconds, setElapsed] = useState(0);
  const chunksRef = useRef<RecordedChunk[]>([]);
  const [chunkCount, setChunkCount] = useState(0);
  const [mimeType, setMimeType] = useState<string | null>(null);

  const recorder = useRef<MediaRecorder | null>(null);
  const stream = useRef<MediaStream | null>(null);
  const audioContext = useRef<AudioContext | null>(null);
  const startedAt = useRef(0);
  const originRef = useRef(0);
  const restartedRef = useRef<(() => void) | null>(null);
  const ticker = useRef<ReturnType<typeof setInterval> | null>(null);
  const nextIndex = useRef(0);
  const generationRef = useRef(0);
  const restartRef = useRef<(() => void) | null>(null);
  /**
   * A restart waiting for the old recorder(s) to flush their last chunk.
   * `stop()` awaits `flushed` rather than tearing down under it, and sets
   * `cancelled` so no new recorder starts after the stop (#751 review).
   */
  const pendingRestart = useRef<PendingRestart | null>(null);

  /**
   * Elapsed comes from the audio clock, never from Date.now().
   *
   * FR-REC-02: "a stalled tab does not report phantom duration". An
   * AudioContext's currentTime advances with the audio hardware and stalls when
   * the audio does, so a machine that sleeps mid-meeting reports the length of
   * the audio rather than the length of the nap — which is also what B-08
   * established `duration_s` to mean. Wall-clock would disagree with the asset
   * by exactly the sleep.
   */
  const readElapsed = useCallback(() => {
    const context = audioContext.current;
    if (!context) return 0;
    return Math.max(0, context.currentTime - startedAt.current);
  }, []);

  /**
   * Resume the audio clock whenever the browser suspends it mid-recording
   * (#751): a suspended context's currentTime stops, so elapsed time and the
   * next `recorder_origin_s` would fall behind the audio. Safari also uses
   * `interrupted`, for a call or another app taking the audio session.
   */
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

  const teardown = useCallback(() => {
    if (ticker.current) {
      clearInterval(ticker.current);
      ticker.current = null;
    }
    stream.current?.getTracks().forEach((track) => track.stop());
    stream.current = null;
    void audioContext.current?.close?.();
    audioContext.current = null;
    recorder.current = null;
    cancelRestart(pendingRestart);
  }, []);

  const start = useCallback(async () => {
    setError(null);

    const type = supportedOpusMimeType();
    if (!type) {
      // Refused, loudly. Recording in a codec §4.3's adapter cannot read would
      // produce a meeting's worth of audio that fails at transcription, an
      // hour after the operator could have done anything about it.
      setState('unsupported');
      setError(UNSUPPORTED_MESSAGE);
      return null;
    }

    setState('requesting');
    let granted: MediaStream;
    try {
      granted = await navigator.mediaDevices.getUserMedia({
        audio: { sampleRate: SAMPLE_RATE, channelCount: 1 },
      });
    } catch {
      // AC-1: an explicit state, and the control back to ready. Not a spinner —
      // a spinner after a denied prompt is a dead end the operator cannot
      // even retry from, and the prompt will not reappear on its own.
      setState('blocked');
      setError(BLOCKED_MESSAGE);
      return null;
    }

    stream.current = granted;
    const context = new AudioContext({ sampleRate: SAMPLE_RATE });
    audioContext.current = context;

    /*
     * Resume before reading the clock, and before recording starts.
     *
     * A fresh AudioContext is not necessarily running: under an autoplay
     * policy it begins `suspended`, and a suspended context's currentTime does
     * not advance at all — a whole meeting would report a duration near zero.
     * Even when it does start, there is a startup gap before the clock moves.
     *
     * Measured in Chromium: reading currentTime immediately after construction
     * and again after an 800 ms recording gave 0.54 s, a 260 ms shortfall the
     * jsdom tests could not see because their clock is a number the test sets.
     * Over 45 minutes that is inside FR-REC-02's one-second budget by luck
     * rather than by design, and the suspended case is not inside it at all.
     */
    if (context.state === 'suspended') {
      await context.resume();
    }
    startedAt.current = context.currentTime;
    keepRunning(context);

    const media = new MediaRecorder(granted, { mimeType: type });
    recorder.current = media;
    setMimeType(type);

    generationRef.current += 1;
    const gen = generationRef.current;
    media.ondataavailable = (event: BlobEvent) => {
      if (!event.data || event.data.size === 0) return;
      if (generationRef.current !== gen) return;
      const index = nextIndex.current;
      nextIndex.current += 1;
      chunksRef.current.push({ blob: event.data, index });
      setChunkCount((n) => n + 1);
    };

    media.onerror = () => {
      const tracks = granted.getTracks();
      const hasLiveTrack = tracks.some((t) => t.readyState === 'live');
      if (hasLiveTrack && restartRef.current) {
        restartRef.current();
      } else {
        setError('Recording interrupted — microphone became unavailable.');
        setState('idle');
        teardown();
      }
    };

    for (const track of granted.getTracks()) {
      track.onended = () => {
        // Also mid-restart, when the old recorder is already inactive.
        if (recorder.current?.state === 'recording' || pendingRestart.current) {
          setError('Microphone disconnected.');
          setState('idle');
          teardown();
        }
      };
    }

    originRef.current = readElapsed();
    media.start(TIMESLICE_MS);
    setState('recording');
    setElapsed(0);
    ticker.current = setInterval(() => setElapsed(readElapsed()), 200);
    return type;
  }, [readElapsed, teardown, keepRunning]);

  const stop = useCallback(async () => {
    const pending = pendingRestart.current;
    if (pending) {
      // Mid-restart: the old recorder is stopping and its last chunk is on
      // its way. Wait for it rather than tearing down under it, and start no
      // new recorder.
      pending.cancelled = true;
      setState('stopping');
      await pending.flushed;
      setElapsed(readElapsed());
      setState('idle');
      teardown();
      return;
    }
    const media = recorder.current;
    if (!media || media.state === 'inactive') {
      setState('idle');
      teardown();
      return;
    }

    setState('stopping');
    // The last partial buffer only arrives on stop; without requestData a
    // recording ends a timeslice short, which is a truncated final word.
    await new Promise<void>((resolve) => {
      media.onstop = () => resolve();
      media.stop();
    });

    // Read before teardown closes the context: currentTime is meaningless
    // afterwards, and this is the value B-08's duration_s comes from.
    setElapsed(readElapsed());
    setState('idle');
    teardown();
  }, [readElapsed, teardown]);

  /**
   * AC-3: "the browser tab title reflects the recording state so a backgrounded
   * tab is still obvious". The one place a recording indicator survives the
   * operator switching away, which is when forgetting is most likely.
   */
  useEffect(() => {
    if (state !== 'recording') return;
    const previous = document.title;
    document.title = `● Recording — ${previous}`;
    return () => {
      document.title = previous;
    };
  }, [state]);

  /**
   * AC-4: a tab close during recording is confirmed, "naming what is at risk".
   *
   * Registered only while recording. A permanently installed handler would
   * warn on every navigation away from a meeting that was never recording,
   * which is how operators learn to click through the dialog without reading.
   *
   * Browsers ignore custom text now, but returnValue is still what triggers
   * the prompt at all.
   */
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
    const currentStream = stream.current;
    if (!currentStream || state !== 'recording' || pendingRestart.current) return;

    const type = mimeType ?? supportedOpusMimeType();
    if (!type) return;

    const fail = () => {
      setError('Recording interrupted — microphone became unavailable.');
      setState('idle');
      teardown();
    };

    const next = () => {
      // Stopped, or unmounted, while the old recorder flushed.
      if (stream.current !== currentStream) return;
      // Unplugged while the old recorder flushed: onended was ignored then.
      if (!currentStream.getTracks().some((t) => t.readyState !== 'ended')) {
        fail();
        return;
      }

      // Only now: the old recorder's last chunk is already in the queue.
      generationRef.current += 1;
      const gen = generationRef.current;

      let newMedia: MediaRecorder;
      try {
        newMedia = new MediaRecorder(currentStream, { mimeType: type });
        newMedia.ondataavailable = (event: BlobEvent) => {
          if (!event.data || event.data.size === 0) return;
          if (generationRef.current !== gen) return;
          const index = nextIndex.current;
          nextIndex.current += 1;
          chunksRef.current.push({ blob: event.data, index });
          setChunkCount((n) => n + 1);
        };
        newMedia.onerror = () => {
          const tracks = currentStream.getTracks();
          const hasLiveTrack = tracks.some((t) => t.readyState === 'live');
          if (hasLiveTrack && restartRef.current) {
            restartRef.current();
          } else {
            fail();
          }
        };
        originRef.current = readElapsed();
        newMedia.start(TIMESLICE_MS);
      } catch {
        fail();
        return;
      }
      recorder.current = newMedia;
      // In the same task as start(): no chunk of the new recorder can reach
      // the queue before the listener has queued its `start` frame.
      restartedRef.current?.();
    };

    const finish = beginRestart(pendingRestart, next);
    const media = recorder.current;
    if (media && media.state !== 'inactive') {
      // A recorder's last chunk arrives just before its `stop` event. It used
      // to be dropped, because the generation moved on before it arrived; and
      // a chunk that did arrive late would reach the server after the new
      // `start`, as the first bytes of a stream that must begin with a WebM
      // header (#751). So the next recorder waits for the stop.
      media.onstop = finish;
      try {
        media.stop();
      } catch {
        finish();
      }
    } else {
      // Already stopped (a MediaRecorder error): its final chunk, if the
      // browser sends one, is dropped by the generation guard rather than
      // arriving after the new `start`.
      finish();
    }
  }, [state, mimeType, teardown, readElapsed]);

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
