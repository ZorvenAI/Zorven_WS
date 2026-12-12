/**
 * F-02 · microphone capture.
 *
 * The card names `test_permission_denied_returns_to_ready`,
 * `test_unsupported_codec_refuses_loudly` and `test_elapsed_from_audio_timeline`.
 *
 * jsdom implements none of MediaRecorder, getUserMedia or AudioContext, so
 * they are supplied here. That is substituting the *platform*, which is the
 * same move as pointing the Google client at a local HTTP server — the code
 * under test is the hook, and it runs for real. What a substitute cannot
 * settle is whether Chromium actually produces opus at the cadence we asked
 * for; `e2e/recorder.spec.ts` answers that in a real browser with a fake
 * capture device, because a jsdom assertion there would only confirm that I
 * passed the arguments I meant to pass.
 */

import { act, render, renderHook, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import RecorderControl, {
  formatElapsed,
} from '@/components/onboarding/RecorderControl';
import {
  BOUND_REACHED_MESSAGE,
  type UseChunkUploader,
} from '@/hooks/useChunkUploader';
import type { UseMeetingRecorder } from '@/hooks/useMeetingRecorder';
import { useMultiMicRecorder } from '@/hooks/useMultiMicRecorder';
import {
  BLOCKED_MESSAGE,
  RESTART_FLUSH_TIMEOUT_MS,
  TIMESLICE_MS,
  UNSUPPORTED_MESSAGE,
  useMeetingRecorder,
} from '@/hooks/useMeetingRecorder';

// Only the recording row the start frame names: there is no backend under
// Jest. The same module is mocked this way in five other onboarding suites.
jest.mock('@/lib/onboarding-sessions', () => ({
  ...jest.requireActual('@/lib/onboarding-sessions'),
  openRecording: async () => ({ recording_id: 'rec-738' }),
}));

/** A MediaRecorder that behaves like one, so the hook's logic runs unchanged. */
class FakeMediaRecorder {
  static supported: string[] = ['audio/webm;codecs=opus'];
  static instances: FakeMediaRecorder[] = [];

  static isTypeSupported(type: string) {
    return FakeMediaRecorder.supported.includes(type);
  }

  state: 'inactive' | 'recording' = 'inactive';
  ondataavailable: ((event: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;
  timeslice: number | null = null;

  constructor(
    public stream: unknown,
    public options: { mimeType: string },
  ) {
    FakeMediaRecorder.instances.push(this);
  }

  start(timeslice?: number) {
    this.timeslice = timeslice ?? null;
    this.state = 'recording';
  }

  /**
   * Bytes in the last chunk, which a real recorder delivers on stop, just
   * before its `stop` event and after the call returns. 0: no last chunk.
   */
  static finalBytes = 0;
  /** A browser that never delivers the stop event. */
  static swallowStop = false;

  stop() {
    this.state = 'inactive';
    if (FakeMediaRecorder.swallowStop) return;
    // A promise, not queueMicrotask: Jest's fake timers fake that one.
    void Promise.resolve().then(() => {
      if (FakeMediaRecorder.finalBytes > 0) this.emit(FakeMediaRecorder.finalBytes);
      this.onstop?.();
    });
  }

  /** What the browser does every `timeslice` ms. */
  emit(bytes = 8) {
    this.ondataavailable?.({ data: new Blob([new Uint8Array(bytes)]) });
  }
}

/** An audio clock the test drives, independent of Date.now(). */
class FakeAudioContext {
  static now = 0;
  static closed = 0;
  static instances: FakeAudioContext[] = [];
  state: string = 'running';
  resumed = 0;
  onstatechange: (() => void) | null = null;
  constructor() {
    FakeAudioContext.instances.push(this);
  }
  get currentTime() {
    return FakeAudioContext.now;
  }
  resume() {
    this.resumed += 1;
    this.state = 'running';
    return Promise.resolve();
  }
  /** What the browser does when it suspends the context on its own. */
  suspendBy(state: 'suspended' | 'interrupted') {
    this.state = state;
    this.onstatechange?.();
  }
  close() {
    FakeAudioContext.closed += 1;
    return Promise.resolve();
  }
}

let grant: () => Promise<unknown>;

// jsdom's Blob has no arrayBuffer(), which RecorderControl reads every chunk
// with. Supplied through FileReader, which jsdom does have, so each read
// still completes in a later task, as in a browser: the ordering tests
// below depend on reads finishing out of step with the sends.
if (typeof Blob.prototype.arrayBuffer !== 'function') {
  Blob.prototype.arrayBuffer = function arrayBuffer(this: Blob) {
    return new Promise<ArrayBuffer>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result as ArrayBuffer);
      reader.onerror = () => reject(reader.error);
      reader.readAsArrayBuffer(this);
    });
  };
}

beforeEach(() => {
  FakeMediaRecorder.supported = ['audio/webm;codecs=opus'];
  FakeMediaRecorder.instances = [];
  FakeMediaRecorder.finalBytes = 0;
  FakeMediaRecorder.swallowStop = false;
  FakeAudioContext.now = 0;
  FakeAudioContext.instances = [];
  FakeAudioContext.closed = 0;

  grant = async () => ({
    getTracks: () => [{ stop: () => {} }],
  });

  Object.defineProperty(globalThis, 'MediaRecorder', {
    configurable: true,
    writable: true,
    value: FakeMediaRecorder,
  });
  Object.defineProperty(globalThis, 'AudioContext', {
    configurable: true,
    writable: true,
    value: FakeAudioContext,
  });
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    writable: true,
    value: { getUserMedia: () => grant() },
  });
});

const latest = () => FakeMediaRecorder.instances.at(-1)!;

/** A recorder in a chosen state, for the upload-indicator tests. */
const recorderStub = (over: Partial<UseMeetingRecorder> = {}): UseMeetingRecorder => ({
  state: 'idle',
  error: null,
  elapsedSeconds: 0,
  chunksRef: { current: [] },
  chunkCount: 0,
  mimeType: null,
  start: async () => null,
  stop: async () => {},
  restartAudio: () => {},
  recorderOrigin: () => 0,
  onRestarted: () => {},
  ...over,
});

// ── AC-1 · permission ────────────────────────────────────────────────

describe('AC-1 · permission is requested once and handled honestly', () => {
  it('test_permission_denied_returns_to_ready', async () => {
    /**
     * The card's named case, and the trap it names: "with the record control
     * returned to its ready state, not a spinner". A denied prompt does not
     * reappear on its own, so a control stuck mid-request is a dead end the
     * operator cannot even retry from — they would have to reload the page to
     * discover that is what happened.
     */
    grant = async () => {
      throw Object.assign(new Error('Permission denied'), {
        name: 'NotAllowedError',
      });
    };
    const { result } = renderHook(() => useMeetingRecorder());

    await act(() => result.current.start());

    expect(result.current.state).toBe('blocked');
    expect(result.current.error).toBe(BLOCKED_MESSAGE);
    // Ready again: not 'requesting', and pressable.
    expect(result.current.state).not.toBe('requesting');
  });

  it('shows the denial and leaves the button usable', async () => {
    grant = async () => {
      throw Object.assign(new Error('denied'), { name: 'NotAllowedError' });
    };
    const user = userEvent.setup();
    render(<RecorderControl consentGranted />);

    await user.click(screen.getByRole('button', { name: /start recording/i }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      /microphone blocked/i,
    );
    const button = screen.getByRole('button', { name: /start recording/i });
    expect(button).toBeEnabled();
  });

  it('grants and records on a second press after a denial', async () => {
    /** The retry the criterion is protecting. If the first denial poisoned the
     *  control, this is what an operator could not do. */
    grant = async () => {
      throw Object.assign(new Error('denied'), { name: 'NotAllowedError' });
    };
    const { result } = renderHook(() => useMeetingRecorder());
    await act(() => result.current.start());
    expect(result.current.state).toBe('blocked');

    grant = async () => ({ getTracks: () => [{ stop: () => {} }] });
    await act(() => result.current.start());

    expect(result.current.state).toBe('recording');
  });
});

// ── AC-2 · the format the pipeline expects ───────────────────────────

describe('AC-2 · capture produces the format the pipeline expects', () => {
  it('test_unsupported_codec_refuses_loudly', async () => {
    /**
     * The card's named case. Recording in a codec §4.3's adapter cannot read
     * would produce a whole meeting of audio that fails at transcription — an
     * hour after the operator could have done anything about it.
     */
    FakeMediaRecorder.supported = ['audio/mp4'];
    const { result } = renderHook(() => useMeetingRecorder());

    await act(() => result.current.start());

    expect(result.current.state).toBe('unsupported');
    expect(result.current.error).toBe(UNSUPPORTED_MESSAGE);
    // And it never asked for the microphone, which is the point of checking
    // first: no permission prompt for a recording that cannot happen.
    expect(FakeMediaRecorder.instances).toHaveLength(0);
  });

  it('asks for opus and an explicit timeslice', async () => {
    const { result } = renderHook(() => useMeetingRecorder());

    await act(() => result.current.start());

    expect(latest().options.mimeType).toBe('audio/webm;codecs=opus');
    // Not the default. MediaRecorder's default fires ondataavailable once, at
    // stop — a 45-minute meeting would arrive as one blob with nothing to
    // stream, and F-03's chunking depends on the cadence.
    expect(latest().timeslice).toBe(TIMESLICE_MS);
  });

  it('accepts the ogg container when that is what the browser offers', async () => {
    /**
     * Firefox packages opus in Ogg, Chromium in WebM. Choosing between
     * containers is not the fallback AC-2 forbids — that is falling back to a
     * different *codec*, which the test above covers.
     */
    FakeMediaRecorder.supported = ['audio/ogg;codecs=opus'];
    const { result } = renderHook(() => useMeetingRecorder());

    await act(() => result.current.start());

    expect(result.current.state).toBe('recording');
    expect(latest().options.mimeType).toBe('audio/ogg;codecs=opus');
  });
});

// ── AC-3 · the state is unambiguous ──────────────────────────────────

describe('AC-3 · recording state is unambiguous at a glance', () => {
  it('test_elapsed_from_audio_timeline', async () => {
    /**
     * The card's named case, and FR-REC-02's rule: "elapsed time derives from
     * the audio timeline, not wall-clock, so a stalled tab does not report
     * phantom duration".
     *
     * Both halves are asserted, because only the pair distinguishes the two
     * clocks: the audio clock advancing moves the timer, and wall-clock
     * advancing on its own does not. A test that only advanced both together
     * would pass against Date.now().
     */
    // Fake timers *before* start(): the hook's ticker is a setInterval, and one
    // created under real timers is not advanced by advanceTimersByTime. The
    // first version of this test installed them afterwards and measured
    // nothing at all.
    jest.useFakeTimers();
    try {
      const { result } = renderHook(() => useMeetingRecorder());
      await act(() => result.current.start());
      const wallClockStart = Date.now();

      // The machine sleeps: wall-clock jumps ten minutes, audio does not.
      jest.setSystemTime(wallClockStart + 600_000);
      await act(async () => {
        jest.advanceTimersByTime(1000);
      });
      expect(result.current.elapsedSeconds).toBeLessThan(1);

      // Now the audio clock moves, and only then does the timer.
      FakeAudioContext.now = 42.5;
      await act(async () => {
        jest.advanceTimersByTime(1000);
      });
      expect(result.current.elapsedSeconds).toBeCloseTo(42.5, 1);
    } finally {
      jest.useRealTimers();
    }
  });

  it('shows a recording indicator with the elapsed time', async () => {
    const user = userEvent.setup();
    render(<RecorderControl consentGranted />);

    await user.click(screen.getByRole('button', { name: /start recording/i }));

    const indicator = await screen.findByRole('status');
    expect(indicator).toHaveTextContent(/recording/i);
    expect(screen.getByTestId('elapsed')).toHaveTextContent('00:00');
    expect(
      screen.getByRole('button', { name: /stop recording/i }),
    ).toBeInTheDocument();
  });

  it('puts the recording state in the tab title', async () => {
    /** AC-3: "so a backgrounded tab is still obvious" — the one indicator that
     *  survives the operator switching away, which is when forgetting is most
     *  likely. */
    document.title = 'Zorven';
    const { result, unmount } = renderHook(() => useMeetingRecorder());

    await act(() => result.current.start());
    expect(document.title).toMatch(/recording/i);

    unmount();
    expect(document.title).toBe('Zorven');
  });

  it.each([
    [0, '00:00'],
    [7.4, '00:07'],
    [61, '01:01'],
    [2705, '45:05'],
  ])('renders %ss as %s', (seconds, expected) => {
    expect(formatElapsed(seconds)).toBe(expected);
  });
});

// ── AC-4 · stopping is safe ──────────────────────────────────────────

describe('AC-4 · stopping is safe', () => {
  it('keeps every chunk, in arrival order, after stop', async () => {
    /** F-03 drains this queue. A dropped chunk is a hole in the recording that
     *  nothing downstream can reconstruct. */
    const { result } = renderHook(() => useMeetingRecorder());
    await act(() => result.current.start());

    await act(async () => {
      latest().emit(4);
      latest().emit(8);
      latest().emit(16);
    });
    await act(() => result.current.stop());

    expect(result.current.chunksRef.current.map((chunk) => chunk.index)).toEqual([0, 1, 2]);
    expect(result.current.chunksRef.current.map((chunk) => chunk.blob.size)).toEqual([4, 8, 16]);
  });

  it('registers a tab-close warning only while recording', async () => {
    /**
     * AC-4 wants the confirmation during a recording. A permanently installed
     * handler would warn on every navigation away from a meeting that was
     * never recording, which is how operators learn to click through the
     * dialog without reading it.
     */
    const added: string[] = [];
    const removed: string[] = [];
    const addSpy = jest
      .spyOn(window, 'addEventListener')
      .mockImplementation((type: string, ...rest: unknown[]) => {
        added.push(type);
        // @ts-expect-error - passing through to the real implementation
        return EventTarget.prototype.addEventListener.call(window, type, ...rest);
      });
    const removeSpy = jest
      .spyOn(window, 'removeEventListener')
      .mockImplementation((type: string, ...rest: unknown[]) => {
        removed.push(type);
        // @ts-expect-error - passing through to the real implementation
        return EventTarget.prototype.removeEventListener.call(window, type, ...rest);
      });

    try {
      const { result } = renderHook(() => useMeetingRecorder());
      expect(added).not.toContain('beforeunload');

      await act(() => result.current.start());
      expect(added).toContain('beforeunload');

      await act(() => result.current.stop());
      expect(removed).toContain('beforeunload');
    } finally {
      addSpy.mockRestore();
      removeSpy.mockRestore();
    }
  });

  it('releases the microphone and the audio context on stop', async () => {
    /** A live track keeps the browser's recording pip lit after the operator
     *  pressed stop, which says we are still listening when we are not. */
    const stopped: string[] = [];
    grant = async () => ({
      getTracks: () => [{ stop: () => stopped.push('track') }],
    });
    const { result } = renderHook(() => useMeetingRecorder());

    await act(() => result.current.start());
    await act(() => result.current.stop());

    expect(stopped).toEqual(['track']);
    expect(FakeAudioContext.closed).toBe(1);
    expect(result.current.state).toBe('idle');
  });

  it('reads the final elapsed before the audio context is closed', async () => {
    /** currentTime is meaningless after close(), and this is the value B-08's
     *  duration_s comes from. Reading it in the wrong order silently reports
     *  zero for every recording. */
    const { result } = renderHook(() => useMeetingRecorder());
    await act(() => result.current.start());
    FakeAudioContext.now = 128.25;

    await act(() => result.current.stop());

    await waitFor(() => expect(result.current.elapsedSeconds).toBeCloseTo(128.25, 1));
  });
});

// ── F-03 · upload state is visible ───────────────────────────────────

describe('F-03 · the operator can see whether audio is safe', () => {
  const uploaderStub = (over: Partial<UseChunkUploader> = {}): UseChunkUploader => ({
    status: 'uploading',
    uploadedBytes: 0,
    pendingBytes: 0,
    message: null,
    streams: [],
    finalise: async () => {},
    ...over,
  });

  it('shows "Saving delayed" rather than an error while retrying', () => {
    /**
     * AC-2: "the operator sees a transient 'Saving delayed' indicator, not an
     * error". The audio is not lost — it is held — and an error would make an
     * operator stop a meeting that is working.
     */
    render(
      <RecorderControl
        consentGranted
        recorder={recorderStub({ state: 'recording' })}
        uploader={uploaderStub({ status: 'delayed' })}
      />,
    );

    expect(screen.getByText(/saving delayed/i)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('surfaces the breaker message when uploads keep failing', () => {
    /** AC-3: the string comes from the breaker config the server serves, not
     *  from this component. §18.2: "these strings are the entire user
     *  experience of a failure". */
    render(
      <RecorderControl
        consentGranted
        recorder={recorderStub({ state: 'recording' })}
        uploader={uploaderStub({
          status: 'degraded',
          message: 'Upload delayed — recording continues locally.',
        })}
      />,
    );

    expect(screen.getByRole('alert')).toHaveTextContent(
      /recording continues locally/i,
    );
  });

  it('says nothing about uploads while they are working', () => {
    /** The control. A permanently visible "saving" notice is wallpaper, and
     *  the delayed state would stop meaning anything. */
    render(
      <RecorderControl
        consentGranted
        recorder={recorderStub({ state: 'recording' })}
        uploader={uploaderStub({ status: 'uploading' })}
      />,
    );

    expect(screen.queryByText(/saving delayed/i)).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('reports the bound explicitly when recording is stopped for it', () => {
    /** AC-3: "recording stops gracefully with an explicit message rather than
     *  silently discarding audio". Silence here is the failure. */
    render(
      <RecorderControl
        consentGranted
        recorder={recorderStub({ state: 'idle' })}
        uploader={uploaderStub({
          status: 'stopped',
          message: BOUND_REACHED_MESSAGE,
        })}
      />,
    );

    expect(screen.getByRole('alert')).toHaveTextContent(/could not be saved/i);
  });
});

// ── #738 · where each recorder sits on the recording's timeline ──────

describe('#738 · start frames carry the recorder origin by the audio clock', () => {
  it('the first recorder starts at origin 0, whatever the audio clock read', async () => {
    FakeAudioContext.now = 5; // a context that has been running a while
    const { result } = renderHook(() => useMeetingRecorder());
    await act(() => result.current.start());

    expect(result.current.recorderOrigin()).toBe(0);
  });

  it('a restarted recorder starts where the audio got to, not the wall clock', async () => {
    /**
     * The server adds this to every STT time from the new recorder. Wall-clock
     * would also count the reconnect, the browser's start-up and a stalled
     * tab, none of which is audio (#738). Both clocks move here, and only the
     * audio clock may show up in the origin.
     */
    jest.useFakeTimers();
    try {
      FakeAudioContext.now = 5;
      const { result } = renderHook(() => useMeetingRecorder());
      await act(() => result.current.start());

      jest.setSystemTime(Date.now() + 600_000); // ten minutes of wall clock
      FakeAudioContext.now = 5 + 42.5; // 42.5 s of audio
      await act(async () => {
        result.current.restartAudio();
      });

      expect(FakeMediaRecorder.instances).toHaveLength(2);
      expect(result.current.recorderOrigin()).toBeCloseTo(42.5, 6);
    } finally {
      jest.useRealTimers();
    }
  });

  it('the multi-mic recorder reports the same origin for its restart', async () => {
    const devices = [
      { deviceId: 'a', streamIndex: 0, label: 'Host' },
      { deviceId: 'b', streamIndex: 1, label: 'Guest' },
    ];
    const { result } = renderHook(() => useMultiMicRecorder(devices));
    await act(() => result.current.start());
    expect(result.current.recorderOrigin()).toBe(0);

    FakeAudioContext.now = 17.25;
    await act(async () => {
      result.current.restartAudio();
    });

    expect(result.current.recorderOrigin()).toBeCloseTo(17.25, 6);
  });

  it('sends recorder_origin_s in the first start and in the start after a resync', async () => {
    const sent: Record<string, unknown>[] = [];
    const resync: { current: (() => void) | null } = { current: null };
    const user = userEvent.setup();
    render(
      <RecorderControl
        consentGranted
        sessionId="738"
        sendControl={(frame) => sent.push(frame)}
        onResyncRef={resync}
        uploader={{
          status: 'uploading',
          uploadedBytes: 0,
          pendingBytes: 0,
          message: null,
          streams: [],
          finalise: async () => {},
        }}
      />,
    );

    await user.click(screen.getByRole('button', { name: /start recording/i }));
    await waitFor(() => expect(sent).toHaveLength(1));

    FakeAudioContext.now = 61.5;
    await act(async () => {
      resync.current?.();
    });

    expect(sent.map((f) => [f.type, f.recorder_origin_s])).toEqual([
      ['start', 0],
      ['start', 61.5],
    ]);
  });
});


describe('#738 review · a recorder that restarts itself still tells the server', () => {
  it('sends a start with the new origin after a MediaRecorder error', async () => {
    /**
     * The hook recovers from a MediaRecorder error by starting a new recorder
     * on the same stream: a new container at Timecode 0. That restart used to
     * send nothing, so the server, and the start frame useLiveSocket replays
     * on reconnect, kept the previous recorder's origin.
     */
    grant = async () => ({
      getTracks: () => [{ stop: () => {}, readyState: 'live' }],
    });
    const sent: Record<string, unknown>[] = [];
    const user = userEvent.setup();
    render(
      <RecorderControl
        consentGranted
        sessionId="738"
        sendControl={(frame) => sent.push(frame)}
        uploader={{
          status: 'uploading',
          uploadedBytes: 0,
          pendingBytes: 0,
          message: null,
          streams: [],
          finalise: async () => {},
        }}
      />,
    );
    await user.click(screen.getByRole('button', { name: /start recording/i }));
    await waitFor(() => expect(sent).toHaveLength(1));

    FakeAudioContext.now = 1800; // thirty minutes in
    await act(async () => {
      latest().onerror?.();
    });

    expect(FakeMediaRecorder.instances).toHaveLength(2);
    expect(sent.map((f) => [f.type, f.recorder_origin_s])).toEqual([
      ['start', 0],
      ['start', 1800],
    ]);
  });
});


// ── #750 / #751 ──────────────────────────────────────────────────────

const noUploads: UseChunkUploader = {
  status: 'uploading',
  uploadedBytes: 0,
  pendingBytes: 0,
  message: null,
  streams: [],
  finalise: async () => {},
};

/** Everything sent on the socket, in order: control frames and audio. */
type Sent = { start: number } | { audio: number[] };

function wire() {
  const log: Sent[] = [];
  return {
    log,
    sendControl: (frame: Record<string, unknown>) => {
      if (frame.type === 'start') log.push({ start: frame.recorder_origin_s as number });
    },
    sendBinary: (data: ArrayBuffer | Uint8Array) => {
      const bytes = data instanceof Uint8Array ? data : new Uint8Array(data);
      log.push({ audio: Array.from(bytes) });
    },
  };
}

/** The recorder's chunks are zero-filled: describe audio by stream and size. */
const describeLog = (log: Sent[], multi = false) =>
  log.map((entry) =>
    'start' in entry
      ? `start@${entry.start}`
      : multi
        ? `mic${entry.audio[0]}:${entry.audio.length - 1}`
        : `audio:${entry.audio.length}`,
  );

describe('#750 · start names the codec the browser is actually recording', () => {
  it('sends ogg as ogg, in the first start and after a resync', async () => {
    FakeMediaRecorder.supported = ['audio/ogg;codecs=opus'];
    const sent: Record<string, unknown>[] = [];
    const resync: { current: (() => void) | null } = { current: null };
    const user = userEvent.setup();
    render(
      <RecorderControl
        consentGranted
        sessionId="750"
        sendControl={(frame) => sent.push(frame)}
        onResyncRef={resync}
        uploader={noUploads}
      />,
    );
    await user.click(screen.getByRole('button', { name: /start recording/i }));
    await waitFor(() => expect(sent).toHaveLength(1));

    await act(async () => {
      resync.current?.();
    });

    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent.map((f) => f.codec)).toEqual([
      'audio/ogg;codecs=opus',
      'audio/ogg;codecs=opus',
    ]);
  });
});

describe('#751 · recorder robustness', () => {
  it('sends no start when the microphone is denied', async () => {
    grant = async () => {
      throw new DOMException('denied', 'NotAllowedError');
    };
    const sent: Record<string, unknown>[] = [];
    const user = userEvent.setup();
    render(
      <RecorderControl
        consentGranted
        sessionId="751"
        sendControl={(frame) => sent.push(frame)}
        uploader={noUploads}
      />,
    );
    await user.click(screen.getByRole('button', { name: /start recording/i }));

    expect(await screen.findByText(BLOCKED_MESSAGE)).toBeInTheDocument();
    expect(sent).toEqual([]);
  });

  it('keeps the old recorder\'s last chunk, and sends it before the new start', async () => {
    const { log, sendControl, sendBinary } = wire();
    const resync: { current: (() => void) | null } = { current: null };
    const user = userEvent.setup();
    render(
      <RecorderControl
        consentGranted
        sessionId="751"
        sendControl={sendControl}
        sendBinary={sendBinary}
        onResyncRef={resync}
        uploader={noUploads}
      />,
    );
    await user.click(screen.getByRole('button', { name: /start recording/i }));
    await act(async () => {
      latest().emit(3);
    });

    FakeMediaRecorder.finalBytes = 5;
    FakeAudioContext.now = 30;
    await act(async () => {
      resync.current?.();
    });
    await act(async () => {
      latest().emit(7);
    });

    await waitFor(() => expect(log).toHaveLength(5));
    expect(describeLog(log)).toEqual([
      'start@0',
      'audio:3',
      'audio:5', // the old recorder's last chunk, no longer dropped
      'start@30',
      'audio:7', // the new recorder, after its start
    ]);
  });

  it('multi-mic: every old last chunk goes before the one new start', async () => {
    const { log, sendControl, sendBinary } = wire();
    const resync: { current: (() => void) | null } = { current: null };
    const mics = [
      { deviceId: 'a', streamIndex: 0, label: 'Host', role: 'operator' as const },
      { deviceId: 'b', streamIndex: 1, label: 'Guest', role: 'participant' as const },
    ];
    const user = userEvent.setup();
    render(
      <RecorderControl
        consentGranted
        sessionId="751"
        sendControl={sendControl}
        sendBinary={sendBinary}
        onResyncRef={resync}
        micAssignments={mics}
        uploader={noUploads}
      />,
    );
    await user.click(screen.getByRole('button', { name: /start recording/i }));
    await waitFor(() => expect(log).toHaveLength(1));
    const [mic0, mic1] = FakeMediaRecorder.instances;
    await act(async () => {
      mic0.emit(2);
      mic1.emit(3);
    });

    FakeMediaRecorder.finalBytes = 4;
    FakeAudioContext.now = 12;
    await act(async () => {
      resync.current?.();
    });
    expect(FakeMediaRecorder.instances).toHaveLength(4);
    const [, , new0, new1] = FakeMediaRecorder.instances;
    await act(async () => {
      new0.emit(6);
      new1.emit(8);
    });

    await waitFor(() => expect(log).toHaveLength(8));
    expect(describeLog(log, true)).toEqual([
      'start@0',
      'mic0:2',
      'mic1:3',
      'mic0:4',
      'mic1:4',
      'start@12',
      'mic0:6',
      'mic1:8',
    ]);
  });

  it('resumes an audio clock the browser suspends mid-recording', async () => {
    const { result } = renderHook(() => useMeetingRecorder());
    await act(() => result.current.start());
    const context = FakeAudioContext.instances.at(-1)!;

    await act(async () => {
      context.suspendBy('interrupted');
    });

    expect(context.resumed).toBe(1);
    expect(context.state).toBe('running');
  });

  it('multi-mic resumes a suspended audio clock too', async () => {
    const devices = [{ deviceId: 'a', streamIndex: 0, label: 'Host' }];
    const { result } = renderHook(() => useMultiMicRecorder(devices));
    await act(() => result.current.start());
    const context = FakeAudioContext.instances.at(-1)!;

    await act(async () => {
      context.suspendBy('suspended');
    });

    expect(context.resumed).toBe(1);
  });
});


describe('#751 review · stopping and failing mid-restart', () => {
  function renderWired(extra: Partial<Parameters<typeof RecorderControl>[0]> = {}) {
    const { log, sendControl, sendBinary } = wire();
    const stops: number[] = [];
    const resync: { current: (() => void) | null } = { current: null };
    render(
      <RecorderControl
        consentGranted
        sessionId="751"
        sendControl={(frame) => {
          if (frame.type === 'stop') stops.push(log.length);
          sendControl(frame);
        }}
        sendBinary={sendBinary}
        onResyncRef={resync}
        uploader={noUploads}
        {...extra}
      />,
    );
    return { log, stops, resync };
  }

  it('a normal stop sends the last chunk, then stop', async () => {
    const { log, stops } = renderWired();
    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /start recording/i }));
    await act(async () => {
      latest().emit(3);
    });

    FakeMediaRecorder.finalBytes = 5;
    await user.click(screen.getByRole('button', { name: /stop recording/i }));

    await waitFor(() => expect(stops).toHaveLength(1));
    expect(describeLog(log)).toEqual(['start@0', 'audio:3', 'audio:5']);
    expect(stops).toEqual([3]); // after all three
  });

  it('stop during a restart keeps the last chunk and starts no new recorder', async () => {
    const { log, stops, resync } = renderWired();
    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /start recording/i }));
    await waitFor(() => expect(log).toHaveLength(1));

    FakeMediaRecorder.finalBytes = 5;
    FakeMediaRecorder.swallowStop = true; // hold the restart open
    await act(async () => {
      resync.current?.();
    });
    const old = latest();
    FakeMediaRecorder.swallowStop = false;
    // stop() now waits for the old recorder to flush.
    await user.click(screen.getByRole('button', { name: /stop recording/i }));
    await act(async () => {
      old.emit(5); // the old recorder's last chunk, then its stop event
      old.onstop?.();
    });

    await waitFor(() => expect(stops).toHaveLength(1));
    expect(FakeMediaRecorder.instances).toHaveLength(1);
    expect(describeLog(log)).toEqual(['start@0', 'audio:5']);
    expect(stops).toEqual([2]);
    expect(screen.getByRole('button', { name: /start recording/i })).toBeInTheDocument();
  });

  it('a mic unplugged during a restart stops the recording, visibly', async () => {
    const track = { stop: () => {}, readyState: 'live' as string };
    grant = async () => ({ getTracks: () => [track] });
    const { resync } = renderWired();
    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /start recording/i }));

    FakeMediaRecorder.swallowStop = true;
    await act(async () => {
      resync.current?.();
    });
    track.readyState = 'ended';
    await act(async () => {
      latest().onstop?.();
    });

    expect(await screen.findByText(/microphone became unavailable/i)).toBeInTheDocument();
    expect(FakeMediaRecorder.instances).toHaveLength(1);
    expect(screen.getByRole('button', { name: /start recording/i })).toBeInTheDocument();
  });

  it('a stop event that never comes does not block every later restart', async () => {
    jest.useFakeTimers();
    try {
      const { result } = renderHook(() => useMeetingRecorder());
      await act(() => result.current.start());
      FakeMediaRecorder.swallowStop = true;
      await act(async () => {
        result.current.restartAudio();
      });
      expect(FakeMediaRecorder.instances).toHaveLength(1);

      await act(async () => {
        jest.advanceTimersByTime(RESTART_FLUSH_TIMEOUT_MS);
      });

      expect(FakeMediaRecorder.instances).toHaveLength(2);
      expect(latest().state).toBe('recording');
    } finally {
      jest.useRealTimers();
    }
  });

  it('the uploader still gets every chunk while the socket is live', async () => {
    /**
     * The socket effect used to null each chunk's blob in the same commit
     * the chunk arrived, before the uploader's absorb() (declared later, so
     * run later) saw it: nothing reached GCS while the socket was connected.
     */
    const puts: number[] = [];
    global.fetch = jest.fn(async (input: unknown, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/upload-session/')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ session_url: 'https://gcs.test/session-1' }),
          text: async () => '',
        } as unknown as Response;
      }
      if (init?.method === 'PUT') puts.push((init.body as Blob).size);
      return {
        ok: true,
        status: 200,
        headers: { get: () => null },
        json: async () => ({}),
        text: async () => '',
      } as unknown as Response;
    }) as unknown as typeof fetch;
    localStorage.setItem('access_token', 'test-token');
    try {
      const { log } = wire();
      render(
        <RecorderControl
          consentGranted
          sessionId="751"
          sendControl={() => {}}
          sendBinary={(data) => log.push({ audio: Array.from(data as Uint8Array) })}
        />,
      );
      const user = userEvent.setup();
      await user.click(screen.getByRole('button', { name: /start recording/i }));
      await act(async () => {
        latest().emit(3);
        latest().emit(4);
      });
      await user.click(screen.getByRole('button', { name: /stop recording/i }));

      await waitFor(() => expect(puts.reduce((a, b) => a + b, 0)).toBe(7));
      expect(describeLog(log)).toEqual(['audio:3', 'audio:4']);
    } finally {
      localStorage.clear();
    }
  });
});
