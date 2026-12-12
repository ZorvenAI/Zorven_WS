'use client';

/**
 * RecorderControl — start and stop the meeting recording (F-02, §11).
 *
 * §11 describes this as "consent modal → getUserMedia → WebSocket streaming
 * with parallel GCS spool. Persistent recording indicator, elapsed timer, and
 * a reconnect state". F-02 delivers the first two and the indicator; the
 * streaming and the spool are F-04's and F-03's, and this component does not
 * know they exist — the hook it uses has no socket in it.
 *
 * Consent is checked before this renders as usable at all (F-01, IG-08): the
 * microphone cannot open without an active ConsentRecord, and that is enforced
 * server-side too.
 */

import { useCallback, useEffect, useMemo, useRef, useState, type MutableRefObject } from 'react';
import { CloudOff, Mic, Square, UploadCloud } from 'lucide-react';

import {
  useMeetingRecorder,
  SAMPLE_RATE,
  type UseMeetingRecorder,
} from '@/hooks/useMeetingRecorder';
import {
  useMultiMicRecorder,
  type StreamDevice,
  type UseMultiMicRecorder,
} from '@/hooks/useMultiMicRecorder';
import {
  useChunkUploader,
  type UseChunkUploader,
} from '@/hooks/useChunkUploader';
import { finaliseRecording, openRecording } from '@/lib/onboarding-sessions';
import type { MicAssignment } from '@/hooks/useAudioDevices';

export interface RecorderControlProps {
  /** F-01: false keeps the control inert and pointing at the consent modal. */
  consentGranted: boolean;
  onRecordConsent?: () => void;
  /** F-03: which session the recording attaches to. */
  sessionId?: string | null;
  /** F-04: forward binary audio to the live WebSocket for STT. */
  sendBinary?: (data: ArrayBuffer | Uint8Array) => void;
  /** F-04: send start/stop control frames to the live WebSocket. */
  sendControl?: (frame: Record<string, unknown>) => void;
  /** O-01: mic assignments from MicSetup. When present, multi-mic recording is used. */
  micAssignments?: MicAssignment[];
  /** Server requested a fresh audio container (STT stream limit). Parent stores a ref. */
  onResyncRef?: MutableRefObject<(() => void) | null>;
  /** Injected in tests; the hook is the default. */
  recorder?: UseMeetingRecorder;
  /** Injected in tests; the hook is the default. */
  uploader?: UseChunkUploader;
}

/** mm:ss. Hours are not shown: a meeting that long has other problems. */
export function formatElapsed(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(whole / 60);
  const remainder = whole % 60;
  return `${String(minutes).padStart(2, '0')}:${String(remainder).padStart(2, '0')}`;
}

export default function RecorderControl({
  consentGranted,
  onRecordConsent,
  sessionId,
  sendBinary,
  sendControl,
  micAssignments = [],
  onResyncRef,
  recorder,
  uploader: injectedUploader,
}: RecorderControlProps) {
  const multiDevices: StreamDevice[] = useMemo(
    () =>
      micAssignments.map((a) => ({
        deviceId: a.deviceId,
        streamIndex: a.streamIndex,
        label: a.label,
      })),
    [micAssignments],
  );
  const useMulti = micAssignments.length > 0;

  const singleMic = useMeetingRecorder();
  const multiMic = useMultiMicRecorder(multiDevices);
  const live: UseMeetingRecorder | UseMultiMicRecorder = recorder ?? (useMulti ? multiMic : singleMic);

  const {
    state,
    error,
    elapsedSeconds,
    chunksRef,
    chunkCount,
    start,
    stop,
    restartAudio,
    recorderOrigin,
    onRestarted,
  } = live;
  const recording = state === 'recording';
  const busy = state === 'requesting' || state === 'stopping';

  const [recordingId, setRecordingId] = useState<string | null>(null);
  /** The container actually recording: WebM in Chromium, Ogg in Firefox (#750). */
  const codecRef = useRef<string | null>(null);
  const elapsedAtStop = useRef(0);
  const sentChunkIndex = useRef(0);
  /** Set below, so the bound handler can reach `end` without a cycle. */
  const endRef = useRef<(() => Promise<void>) | null>(null);

  /**
   * Audio, and the `start` sent after a recorder restart, leave through one
   * queue, in order (#751). Reading a blob is asynchronous, so sending each
   * chunk as its read finished let a chunk from the old recorder reach the
   * server after the new `start`. The server needs a new stream's first
   * bytes to be a WebM header, and asks for a resync if they aren't (#746):
   * an out-of-order chunk there would restart the recorder again, and again.
   */
  const sendQueue = useRef<Promise<void>>(Promise.resolve());
  const enqueue = useCallback((send: () => void | Promise<void>) => {
    sendQueue.current = sendQueue.current.then(send).catch((err: unknown) => {
      // Blob backing store evicted by Chrome under memory pressure, or a
      // socket gone away. The next send still goes; this one is logged, so a
      // lost `start` behind a resync loop leaves a trace.
      console.warn('recorder_send_failed', err instanceof Error ? err.name : 'unknown');
    });
  }, []);

  /** Queue every chunk not yet queued. Reads the chunk array, not state. */
  const forwardChunks = useCallback(() => {
    if (!sendBinary) return;
    const chunks = chunksRef.current;
    while (sentChunkIndex.current < chunks.length) {
      const chunk = chunks[sentChunkIndex.current];
      const blob = chunk.blob;
      if (blob) {
        const streamIdx = 'streamIndex' in chunk ? (chunk as { streamIndex: number }).streamIndex : -1;
        enqueue(async () => {
          const audio = new Uint8Array(await blob.arrayBuffer());
          if (streamIdx >= 0) {
            const prefixed = new Uint8Array(1 + audio.length);
            prefixed[0] = streamIdx;
            prefixed.set(audio, 1);
            sendBinary(prefixed);
          } else {
            sendBinary(audio);
          }
        });
      }
      sentChunkIndex.current += 1;
    }
  }, [sendBinary, chunksRef, enqueue]);

  useEffect(() => {
    if (!recording || !sendBinary) return;
    forwardChunks();
  }, [recording, chunkCount, sendBinary, chunksRef, forwardChunks]);

  const ownUploader = useChunkUploader({
    recordingId,
    chunksRef,
    chunkCount,
    recording,
    // O-07: one upload session per mic. Omitted when there are no
    // assignments, which keeps the single-mic upload exactly as it was.
    streams: useMulti ? multiDevices : undefined,
    // AC-3: the local bound stops the recording rather than discarding audio.
    //
    // `endRef`, not `stop`: stopping the recorder alone left the held audio
    // unflushed and the recording row in RECORDING with no BrandAsset, while
    // the operator was told ten minutes were "waiting to upload". Going through
    // the same path as the stop button is what makes that message true. A ref
    // because `end` is declared below and closes over this uploader.
    onBoundReached: () => void endRef.current?.(),
  });
  const uploader = injectedUploader ?? ownUploader;

  // Release blob references both consumers are done with. Declared after
  // useChunkUploader on purpose: effects run in declaration order, and when
  // this ran in the socket effect above it nulled every chunk before the
  // uploader's absorb() saw it, so nothing reached GCS while the socket was
  // connected. Nulling the blob, not splicing the array, keeps indices
  // stable for the uploader's consumed cursor; the send queue holds its own
  // reference until the chunk is sent.
  useEffect(() => {
    if (!sendBinary) return;
    const chunks = chunksRef.current;
    for (let i = 0; i < sentChunkIndex.current; i++) {
      if (chunks[i] && chunks[i].blob) {
        (chunks[i] as { blob: Blob | null }).blob = null!;
      }
    }
  }, [chunkCount, sendBinary, chunksRef]);

  const begin = useCallback(async () => {
    sentChunkIndex.current = 0;
    let rid: string | null = null;
    try {
      const opened = await openRecording(String(sessionId));
      rid = opened.recording_id;
      setRecordingId(rid);
    } catch {
      setRecordingId(null);
    }
    const codec = await start();
    // Refused codec or denied microphone: nothing is recording, so the server
    // must not be told to expect audio (#751).
    if (!codec) {
      setRecordingId(null);
      return;
    }
    codecRef.current = codec;
    if (sendControl && rid) {
      const frame: Record<string, unknown> = {
        type: 'start',
        recording_id: rid,
        codec,
        sample_rate: SAMPLE_RATE,
        // Where this recorder sits on the recording's timeline (#738).
        recorder_origin_s: recorderOrigin(),
      };
      if (micAssignments.length > 0) {
        frame.streams = micAssignments.map((a) => ({
          stream_index: a.streamIndex,
          speaker_name: a.label,
          speaker_role: a.role,
        }));
      }
      enqueue(() => sendControl(frame));
    }
  }, [sessionId, start, sendControl, micAssignments, recorderOrigin, enqueue]);

  const end = useCallback(async () => {
    elapsedAtStop.current = elapsedSeconds;
    await stop();
    // The recorder's last chunk arrives during stop(), when `recording` is
    // already false and the socket effect no longer forwards. Send it, then
    // `stop`, through the same queue, so `stop` can't overtake audio or a
    // restart's `start` still waiting to go.
    forwardChunks();
    if (sendControl) {
      enqueue(() => sendControl({ type: 'stop' }));
    }
    await uploader.finalise();
    if (recordingId) {
      try {
        await finaliseRecording(recordingId, elapsedAtStop.current);
      } catch {
        // Retried by the operator pressing stop again, and idempotent when
        // they do. Throwing here would leave the UI stuck mid-stop.
      }
    }
  }, [elapsedSeconds, stop, uploader, recordingId, sendControl, forwardChunks, enqueue]);

  // In an effect, not during render: the bound handler only fires from a
  // timer, so it never needs a value newer than the last commit.
  useEffect(() => {
    endRef.current = end;
  }, [end]);

  // Tell the server about every new recorder, however it came about: a resync
  // the server asked for, or a MediaRecorder error the hook recovered from.
  // Each starts a new container at Timecode 0, so the server needs its origin
  // (#738); an error restart used to send nothing, leaving the server, and the
  // start frame useLiveSocket replays, on the previous recorder's origin.
  useEffect(() => {
    onRestarted(() => {
      if (!sendControl || !recordingId) return;
      // The old recorders' last chunks first: they belong to the streams the
      // server is about to end, not to the new ones (#751). The hook calls
      // this after they arrived and before any new recorder's first chunk.
      forwardChunks();
      const frame: Record<string, unknown> = {
        type: 'start',
        recording_id: recordingId,
        codec: codecRef.current ?? 'audio/webm;codecs=opus',
        sample_rate: SAMPLE_RATE,
        recorder_origin_s: recorderOrigin(),
      };
      if (micAssignments.length > 0) {
        frame.streams = micAssignments.map((a) => ({
          stream_index: a.streamIndex,
          speaker_name: a.label,
          speaker_role: a.role,
        }));
      }
      enqueue(() => sendControl(frame));
    });
    return () => onRestarted(null);
  }, [onRestarted, recorderOrigin, sendControl, recordingId, micAssignments, forwardChunks, enqueue]);

  // A resync only restarts the recorder; the restart listener above sends start.
  useEffect(() => {
    if (!onResyncRef) return;
    onResyncRef.current = () => {
      if (!recording || !restartAudio) return;
      restartAudio();
    };
    return () => { onResyncRef.current = null; };
  }, [onResyncRef, recording, restartAudio]);

  if (!consentGranted) {
    return (
      <div className="space-y-2">
        {/*
          F-01 AC-1: visible, inert, reason stated inline, and clicking it
          opens the consent modal. aria-disabled rather than disabled, because
          a disabled button cannot be clicked and the criterion requires that
          it can.
        */}
        <button
          type="button"
          aria-disabled="true"
          onClick={onRecordConsent}
          className="flex w-full items-center gap-2 rounded border border-brand-electric/40 px-3 py-2 text-sm text-white"
        >
          <Mic aria-hidden="true" className="h-4 w-4 shrink-0" />
          Start recording
        </button>
        <p className="text-xs text-amber-300">Record consent to enable recording</p>
      </div>
    );
  }

  return (
    <div className="space-y-2">
      <button
        type="button"
        onClick={recording ? end : begin}
        disabled={busy}
        className={`flex w-full items-center gap-2 rounded border px-3 py-2 text-sm disabled:opacity-60 ${
          recording
            ? 'border-rose-400/50 bg-rose-500/15 text-white'
            : 'border-white/15 text-white'
        }`}
      >
        {recording ? (
          <Square aria-hidden="true" className="h-4 w-4 shrink-0" />
        ) : (
          <Mic aria-hidden="true" className="h-4 w-4 shrink-0" />
        )}
        {recording ? 'Stop recording' : busy ? 'Starting…' : 'Start recording'}
      </button>

      {recording && (
        /*
          AC-3: "an unmistakable recording indicator with a running elapsed
          timer". role=status rather than alert — it is a persistent state, and
          an alert would re-announce itself to a screen reader every second.
        */
        <div
          role="status"
          className="flex items-center gap-2 rounded border border-rose-400/40 bg-rose-500/10 px-3 py-2 text-sm text-rose-100"
        >
          <span
            aria-hidden="true"
            className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-rose-400"
          />
          <span className="font-medium">Recording</span>
          {/* tabular-nums so the row does not jitter as digits change. */}
          <span className="ml-auto tabular-nums" data-testid="elapsed">
            {formatElapsed(elapsedSeconds)}
          </span>
        </div>
      )}

      {/*
        AC-2: "the operator sees a transient 'Saving delayed' indicator, not an
        error". Distinct from the degraded state below, which is the breaker's
        message and means uploads have been failing for a while.
      */}
      {uploader.status === 'delayed' && (
        <p role="status" className="flex items-center gap-2 text-xs text-brand-silver">
          <UploadCloud aria-hidden="true" className="h-3 w-3 shrink-0" />
          Saving delayed
        </p>
      )}

      {(uploader.status === 'degraded' || uploader.status === 'stopped') &&
        uploader.message && (
          <p
            role="alert"
            className="flex items-start gap-2 text-xs text-amber-300"
          >
            <CloudOff aria-hidden="true" className="mt-0.5 h-3 w-3 shrink-0" />
            {uploader.message}
          </p>
        )}

      {error && (
        <p role="alert" className="text-xs text-amber-300">
          {error}
        </p>
      )}
    </div>
  );
}
