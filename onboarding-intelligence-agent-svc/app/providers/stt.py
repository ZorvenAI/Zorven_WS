"""Speech-to-text provider — ABC plus the Google STT v2 implementation.

Design §8.4, §4.3, §9.2 · implemented by story F-05.

Two implementations from day one (F-05 technical note #3): the Google client
and a fixture-driven fake. The fake replays timings from a JSONL file so every
test above the adapter layer gets deterministic, free, fast results without
touching the network.

Spike A-01 established that STT v2 StreamingRecognize does NOT support speaker
diarization. Speaker attribution is deferred to a follow-up story; all segments
carry speaker=0.
"""

from __future__ import annotations

import asyncio
import json
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

from app.circuit_breaker.breaker import (
    BreakerRegistry,
    CircuitBreaker,
    CircuitBreakerOpen,
)
from app.core.logging import get_logger
from app.providers.webm import (
    EBML_ID,
    WebMClusterTracker,
    _NeedMore,
    is_webm_header,
)

logger = get_logger(__name__)

DEPENDENCY = "stt"
OVERLAP_S = 5.0

#: Longest a dead WebM stream waits for a Cluster to restart on before the
#: session falls back to a resync. MediaRecorder writes one every ~120 ms.
JOIN_WAIT_S = 10.0

#: Waits before each new container stream that follows a failed one (#734).
#: Their count is how many failures in a row are tolerated before the
#: session gives up.
RECOVERY_BACKOFF_S: tuple[float, ...] = (0.5, 1.0, 2.0)
MAX_FAILED_RECOVERIES = len(RECOVERY_BACKOFF_S)


class _RecoveryBudget:
    """How often a dead container stream may be replaced (#734).

    Without it, a stream Google refuses (expired credentials, an outage) was
    reopened on every chunk with a clean join point, ~17 a second, for the
    rest of the meeting. A stream that died having transcribed nothing is a
    failure however long it lived: during a network outage each attempt
    hangs for a connect timeout first, and an age rule let that retry for
    ever. One that transcribed something was working, and resets the count.
    Pure: the caller passes the clock.
    """

    def __init__(self, *, backoff_s: tuple[float, ...] = RECOVERY_BACKOFF_S) -> None:
        self._backoff_s = backoff_s
        self.failed = 0
        self._not_before = 0.0

    def worker_died(self, *, produced: bool, now: float) -> bool:
        """Record one dead worker. False means stop restarting."""
        if produced:
            self.failed = 0
            self._not_before = now
            return True
        self.failed += 1
        if self.failed > len(self._backoff_s):
            return False
        self._not_before = now + self._backoff_s[self.failed - 1]
        return True

    def may_restart(self, now: float) -> bool:
        return now >= self._not_before


class STTUnavailable(Exception):
    """Speech-to-text could not be performed. Carries the operator-facing reason."""

    def __init__(
        self,
        reason: str,
        *,
        degraded_mode: str = "RECORD_ONLY",
        resync: bool = False,
        retries_exhausted: bool = False,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.degraded_mode = degraded_mode
        self.resync = resync
        #: The adapter stopped replacing failing streams (#734). The caller
        #: must degrade visibly and probe for recovery whatever the cause:
        #: nothing else will retry.
        self.retries_exhausted = retries_exhausted


@dataclass(frozen=True)
class _WorkerEnd:
    """How one Google stream ended.

    The worker returns this rather than posting its error to the shared
    result queue, where it couldn't be told apart from the other stream's
    during a rollover, and could be read before the task was done (#734).
    """

    error: Exception | None
    produced: bool


def _ended(task: asyncio.Task[_WorkerEnd]) -> _WorkerEnd:
    """The end of a finished worker task (the worker itself never raises)."""
    if task.cancelled():
        return _WorkerEnd(error=None, produced=False)
    return task.result()


#: Chunks a new WebM stream may carry before its EBML header (#746 review).
#: A browser still running pre-#751 code sends each chunk when its async blob
#: read finishes, so the old recorder's last chunk or two can follow the new
#: `start`. Those are skipped rather than answered with a resync, which would
#: restart the recorder into the same race, in a loop. Mid-recorder audio has
#: no header at all, so this only delays its resync by a few chunks.
WEBM_LEAD_IN_CHUNKS = 8
#: Hard caps on that scan, whatever a header split across chunks suggests:
#: without them a client could keep "maybe a header" true forever and grow
#: the buffer without bound. ~100 B per MediaRecorder chunk, so both are
#: far above anything a browser sends ahead of its header.
WEBM_LEAD_IN_MAX_BYTES = 64 * 1024
WEBM_LEAD_IN_MAX_CHUNKS = 2 * WEBM_LEAD_IN_CHUNKS


async def _starting_at_webm_header(
    audio: AsyncIterator[bytes],
) -> AsyncIterator[bytes] | None:
    """``audio`` from its WebM EBML header on (#746); None if it ends before
    any byte arrives.

    A new STT loop gets the recorder's audio mid-stream after a RECORD_ONLY
    recovery or on a reconnected socket: no init segment, so Google can't
    decode it, and its times would be off by the unknown media position.
    Raise ``resync`` before any stream opens instead: the browser restarts
    its recorder, and the new ``start`` carries that recorder's origin
    (#738). Up to ``WEBM_LEAD_IN_CHUNKS`` chunks ahead of the header are
    dropped. MediaRecorder's first chunk always starts with the header.
    """
    buf = bytearray()
    it = audio.__aiter__()
    chunks = 0
    at: int | None = None
    head = b""
    while True:
        try:
            buf.extend(await it.__anext__())
        except StopAsyncIteration:
            if not buf:
                return None
            break
        chunks += 1
        at, need_more = _find_webm_header(buf)
        if at is not None:
            if at:
                logger.info("stt_webm_lead_in_skipped", skipped_bytes=at)
            head = bytes(buf[at:])
            break
        if chunks >= WEBM_LEAD_IN_CHUNKS and not need_more:
            break
        if len(buf) > WEBM_LEAD_IN_MAX_BYTES or chunks >= WEBM_LEAD_IN_MAX_CHUNKS:
            break
    if at is None:
        logger.info("stt_webm_join_without_header", head_bytes=len(buf))
        raise STTUnavailable("WebM audio joined mid-recorder", resync=True)

    async def _replayed() -> AsyncIterator[bytes]:
        yield head
        async for chunk in it:
            yield chunk

    return _replayed()


def _find_webm_header(buf: bytes | bytearray) -> tuple[int | None, bool]:
    """(offset of the first WebM EBML header, or None; whether the bytes
    end inside a possible header, so more are needed to tell)."""
    i = buf.find(EBML_ID)
    while i != -1:
        try:
            if is_webm_header(buf, i):
                return i, False
        except _NeedMore:
            return None, True
        i = buf.find(EBML_ID, i + 1)
    # The ID itself may be split across chunks.
    tail = bytes(buf[-(len(EBML_ID) - 1) :])
    partial = any(EBML_ID.startswith(tail[k:]) for k in range(len(tail)))
    return None, partial


@dataclass
class STTResult:
    """One result from the STT stream — partial or final."""

    text: str
    is_final: bool
    t_start: float
    t_end: float
    stability: float


class STTAdapter(ABC):
    """The interface both implementations share.

    ``stream()`` accepts an async iterator of raw audio bytes and yields
    ``STTResult`` objects. Rollover, reconnection and dedup are internal
    concerns — the caller sees a single continuous stream.
    """

    @abstractmethod
    async def stream(
        self,
        audio: AsyncIterator[bytes],
        *,
        sample_rate: int = 16000,
        codec: str = "LINEAR16",
        language: str = "en-US",
    ) -> AsyncIterator[STTResult]:
        yield  # type: ignore[misc]

    @abstractmethod
    async def recognize(
        self,
        audio: bytes,
        *,
        sample_rate: int = 16000,
        codec: str = "LINEAR16",
        language: str = "en-US",
    ) -> str: ...


def _dedup_key(result: STTResult) -> tuple[float, str]:
    """Key for deduplicating finals across stream rollover."""
    return (round(result.t_start, 1), result.text[:40].strip().lower())


#: How far apart the outgoing and incoming streams of a rollover may stamp
#: the same words and still count as one line. Each stream's offset is the
#: wall-clock arrival of its first chunk, so the two streams' clocks differ by
#: that arrival jitter plus Google's word timing. Measured against real STT
#: v2 the copies landed 0.1 s apart (42.2 s vs 42.3 s), one rounding step, so
#: an exact key misses them; 1 s is that skew with a wide margin (#731).
DEDUP_WINDOW_S = 1.0

#: Final keys already emitted, each mapped to the stream that emitted it. A
#: stream is identified by its ``offset_s``, which is distinct per stream.
SeenFinals = dict[tuple[float, str], float]


def _is_duplicate(seen: SeenFinals, result: STTResult, stream: float) -> bool:
    """Whether a final repeats one already emitted.

    An exact key match is a repeat whichever stream sent it. The
    ``DEDUP_WINDOW_S`` tolerance applies only between *different* streams,
    i.e. the overlap of a rollover: one speaker saying "No." twice within a
    second is two lines of a legal transcript, not one.
    """
    t, text = _dedup_key(result)
    if (t, text) in seen:
        return True
    steps = round(DEDUP_WINDOW_S * 10)
    for k in range(-steps, steps + 1):
        other = seen.get((round(t + k / 10, 1), text))
        if other is not None and other != stream:
            return True
    return False


# ── Google STT v2 ────────────────────────────────────────────────────


class GoogleSTTAdapter(STTAdapter):
    """Real STT v2 streaming with circuit breaker and stream rollover.

    Lazy client initialisation follows ``llm.py``'s pattern: the
    ``SpeechAsyncClient`` is created on first use and held for the process
    lifetime.

    Stream rollover (AC-3): at ``stream_limit_s`` seconds, a new Google
    stream opens with a 5-second audio overlap. Finals in the overlap
    window are deduplicated so the operator sees neither a gap nor a
    duplicate: the same ``text[:40]`` from the other stream within
    ``DEDUP_WINDOW_S`` is one line (see ``_is_duplicate``).
    """

    def __init__(
        self,
        *,
        project: str,
        location: str = "global",
        recognizer: str = "_",
        credentials_path: str = "",
        stream_limit_s: int = 280,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self._project = project
        self._location = location
        self._recognizer = (
            f"projects/{project}/locations/{location}/recognizers/{recognizer}"
        )
        self._credentials_path = credentials_path
        self._stream_limit_s = stream_limit_s
        self._breaker = breaker or BreakerRegistry().get(DEPENDENCY)
        self._client: Any = None
        self._client_lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self._project)

    def _load_credentials(self) -> Any:
        """Import the client library and load credentials: the slow, blocking
        part of building a client (~2.3 s measured), safe off the loop."""
        import google.cloud.speech_v2  # noqa: F401  (warms the import)

        if self._credentials_path:
            from google.oauth2 import service_account

            _load = service_account.Credentials.from_service_account_file
            return _load(self._credentials_path)  # type: ignore[no-untyped-call]
        import google.auth

        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        return creds

    async def _ensure_client(self) -> Any:
        """Create the async client on first use and hold it.

        Mirrors ``llm.py``'s held-owner pattern — letting the client be
        garbage-collected between calls closed it, and every subsequent
        call failed with "client has been closed".

        Importing the library and loading credentials blocked the event loop
        for several seconds on first use, stalling every socket on the
        instance (#735), so both run in a worker thread. The client itself is
        constructed here, on the loop: its gRPC channel binds to the running
        loop and fails if made in a thread. With credentials in hand that
        takes ~10 ms. The lock stops two first streams building two clients.
        """
        if self._client is None:
            async with self._client_lock:
                if self._client is None:
                    creds = await asyncio.to_thread(self._load_credentials)
                    from google.cloud.speech_v2 import SpeechAsyncClient

                    self._client = SpeechAsyncClient(credentials=creds)
        return self._client

    async def warm(self) -> None:
        """Build the client ahead of the first meeting. Never raises: a
        failure here is retried, and reported, by the first real stream."""
        try:
            await self._ensure_client()
            logger.info("stt_client_warmed")
        except Exception as exc:
            logger.warning("stt_client_warm_failed", error=type(exc).__name__)

    async def stream(
        self,
        audio: AsyncIterator[bytes],
        *,
        sample_rate: int = 16000,
        codec: str = "LINEAR16",
        language: str = "en-US",
    ) -> AsyncIterator[STTResult]:
        if not self.configured:
            raise STTUnavailable("no GCP project configured for STT")

        if "webm" in codec.lower():
            # Before the breaker: audio joined mid-recorder is not Google's
            # failure, and must not use up a half-open trial either.
            joined = await _starting_at_webm_header(audio)
            if joined is None:
                return  # no audio at all: nothing to transcribe
            audio = joined

        try:
            self._breaker.before_call()
        except CircuitBreakerOpen as exc:
            raise STTUnavailable(
                exc.user_message or f"{exc.dependency} is unavailable",
                degraded_mode=exc.degraded_mode,
            ) from exc

        try:
            async for result in self._stream_with_rollover(
                audio, sample_rate=sample_rate, codec=codec, language=language
            ):
                yield result
            self._breaker.record_success()
        except STTUnavailable:
            self._breaker.record_failure()
            raise
        except Exception as exc:
            self._breaker.record_failure()
            logger.warning("stt_stream_failed", error=f"{type(exc).__name__}: {exc}")
            raise STTUnavailable(
                "Live transcription interrupted. Recording continues."
            ) from exc

    @staticmethod
    def _is_container_codec(codec: str) -> bool:
        """Container formats (WebM, OGG) cannot be split mid-stream."""
        normalized = codec.lower()
        return "webm" in normalized or "ogg" in normalized

    async def _stream_with_rollover(
        self,
        audio: AsyncIterator[bytes],
        *,
        sample_rate: int,
        codec: str,
        language: str,
    ) -> AsyncIterator[STTResult]:
        # Build (or wait, without blocking, for the warm-up to build) the
        # client first: it imports the library in a worker thread. Importing
        # it here on the loop thread while that import runs would block the
        # loop on Python's import lock for the rest of it (#735).
        await self._ensure_client()
        from google.cloud.speech_v2.types import cloud_speech as cs

        config = cs.StreamingRecognitionConfig(
            config=cs.RecognitionConfig(
                explicit_decoding_config=cs.ExplicitDecodingConfig(
                    encoding=self._encoding_for(codec),
                    sample_rate_hertz=sample_rate,
                    audio_channel_count=1,
                ),
                language_codes=[language],
                model="long",
                features=cs.RecognitionFeatures(enable_word_time_offsets=True),
            ),
            streaming_features=cs.StreamingRecognitionFeatures(
                interim_results=True,
            ),
        )

        container = self._is_container_codec(codec)
        # WebM: join every new stream at a Cluster and stamp it with that
        # Cluster's Timecode, the recorder's own audio clock (#735). OGG has
        # pages, not Clusters, and is only used where WebM isn't supported:
        # it keeps the chunk join and wall-clock offset of #731.
        webm = WebMClusterTracker() if "webm" in codec.lower() else None
        _CLUSTER_ID = b"\x1f\x43\xb6\x75"
        ogg_buffer = bytearray() if container and webm is None else None
        ogg_init: bytes | None = None
        bytes_per_s = sample_rate * 2  # LINEAR16 mono

        result_q: asyncio.Queue[tuple[float, STTResult] | Exception | None] = (
            asyncio.Queue()
        )
        seen: SeenFinals = {}
        current_feed: asyncio.Queue[bytes | None] = asyncio.Queue()
        # ``stream_start`` restarts with each Google stream and decides when
        # to roll over: a wall-clock decision. Where a stream sits in the
        # recording comes from the audio (above); ``session_start`` serves
        # only the OGG fallback.
        session_start = stream_start = time.monotonic()
        last_result_at = time.monotonic()
        last_audio_fed_at = time.monotonic()
        audio_bytes = 0  # LINEAR16 bytes fed so far
        join_wait_since: float | None = None

        task = asyncio.create_task(
            self._stream_worker(current_feed, result_q, config=config, offset_s=0.0)
        )

        overlap_feed: asyncio.Queue[bytes | None] | None = None
        overlap_task: asyncio.Task[_WorkerEnd] | None = None
        rolling_over = False
        overlap_started_at = 0.0

        # Container recovery (#734). ``death_counted``: the current worker's
        # death is already on the budget (the dead-worker branch runs on
        # every chunk until a replacement starts).
        budget = _RecoveryBudget()
        death_counted = False

        def give_up(error: Exception | None) -> STTUnavailable:
            logger.warning(
                "stt_container_recovery_gave_up",
                failed_streams=budget.failed,
                error=type(error).__name__ if error else None,
            )
            exhausted = STTUnavailable(
                "Live transcription interrupted. Recording continues.",
                retries_exhausted=True,
            )
            exhausted.__cause__ = error
            return exhausted

        def opening(chunk: bytes, arrived: float) -> tuple[list[bytes], float] | None:
            """First bytes and offset for a stream starting with this chunk,
            or None when it can't start cleanly yet (try the next chunk)."""
            if webm is not None:
                joined = webm.join()
                if joined is None:
                    return None
                return [joined[0]], joined[1]
            if ogg_buffer is not None:
                if ogg_init is None:
                    return None
                return [ogg_init, chunk], arrived - session_start
            return [chunk], (audio_bytes - len(chunk)) / bytes_per_s

        def start_worker(
            first: list[bytes], offset: float
        ) -> tuple[asyncio.Queue[bytes | None], asyncio.Task[_WorkerEnd]]:
            feed: asyncio.Queue[bytes | None] = asyncio.Queue()
            for piece in first:
                feed.put_nowait(piece)
            worker = asyncio.create_task(
                self._stream_worker(feed, result_q, config=config, offset_s=offset)
            )
            return feed, worker

        try:
            async for chunk in audio:
                arrived = time.monotonic()
                elapsed = arrived - stream_start
                current_feed.put_nowait(chunk)
                last_audio_fed_at = time.monotonic()
                audio_bytes += len(chunk)
                if webm is not None:
                    webm.feed(chunk)
                elif ogg_buffer is not None and ogg_init is None:
                    ogg_buffer.extend(chunk)
                    idx = ogg_buffer.find(_CLUSTER_ID)
                    if idx >= 0:
                        ogg_init = bytes(ogg_buffer[:idx])

                if rolling_over and overlap_task is not None and overlap_task.done():
                    # The incoming stream died during the overlap (#734). Keep
                    # the outgoing one, which is still working, rather than
                    # swap a healthy stream for a dead one at OVERLAP_S; the
                    # next rollover waits out the budget's backoff.
                    lost = _ended(overlap_task)
                    overlap_task = overlap_feed = None
                    rolling_over = False
                    logger.warning(
                        "stt_rollover_aborted",
                        error=type(lost.error).__name__ if lost.error else None,
                    )
                    if not budget.worker_died(produced=lost.produced, now=arrived):
                        raise give_up(lost.error)

                if task.done():
                    async for r in self._drain_q(result_q, seen):
                        last_result_at = time.monotonic()
                        yield r
                    end = _ended(task)
                    exc = end.error

                    if (
                        rolling_over
                        and overlap_task is not None
                        and overlap_feed is not None
                        and not overlap_task.done()
                    ):
                        # The outgoing stream died during the overlap. The
                        # incoming one is already running on a clean join:
                        # hand over to it now, so it misses no chunk.
                        overlap_feed.put_nowait(chunk)
                        task, current_feed = overlap_task, overlap_feed
                        overlap_task = overlap_feed = None
                        rolling_over = False
                        stream_start = overlap_started_at
                        death_counted = False
                        logger.info(
                            "stt_rollover_completed_early",
                            error=type(exc).__name__ if exc else None,
                        )
                        continue

                    if container:
                        # Count this worker's death once (#734). A stream that
                        # transcribed something was working and ended; one
                        # that didn't was refused, and replacing it on every
                        # chunk only hammers STT.
                        if not death_counted:
                            death_counted = True
                            if not budget.worker_died(
                                produced=end.produced, now=arrived
                            ):
                                raise give_up(exc)
                        if not budget.may_restart(arrived):
                            # Backing off: don't queue audio for the dead
                            # worker meanwhile. The recording keeps it.
                            current_feed = asyncio.Queue()
                            continue
                        first = opening(chunk, arrived)
                        if first is not None:
                            logger.info(
                                "stt_container_rollover_recovery",
                                elapsed_s=round(elapsed, 1),
                                failed_restarts=budget.failed,
                            )
                            current_feed, task = start_worker(*first)
                            stream_start = time.monotonic()
                            death_counted = False
                            join_wait_since = None
                            continue
                        # No clean join point yet (between a recorder's
                        # header and its first Cluster, or after junk). Wait
                        # for one, but don't queue audio for the dead worker,
                        # and don't wait for ever.
                        current_feed = asyncio.Queue()
                        if join_wait_since is None:
                            join_wait_since = arrived
                        if (
                            webm is None
                            or webm.init_segment is None
                            or arrived - join_wait_since > JOIN_WAIT_S
                        ):
                            raise STTUnavailable(
                                "STT stream ended (time limit reached)",
                                resync=True,
                            ) from exc
                        continue

                    if exc is not None:
                        # LINEAR16: a failed stream is a failure (breaker,
                        # RECORD_ONLY), not a time limit. A resync would have
                        # the browser reopen it, the same loop one level up.
                        raise exc
                    raise STTUnavailable(
                        "STT stream ended (time limit reached)",
                        resync=True,
                    )

                if (
                    not rolling_over
                    and elapsed >= self._stream_limit_s
                    and budget.may_restart(arrived)
                ):
                    first = opening(chunk, arrived)
                    if first is not None:
                        rolling_over = True
                        overlap_started_at = time.monotonic()
                        overlap_feed, overlap_task = start_worker(*first)
                        logger.info(
                            (
                                "stt_container_rollover_started"
                                if container
                                else "stt_rollover_started"
                            ),
                            elapsed_s=round(elapsed, 1),
                        )
                elif rolling_over and overlap_feed is not None:
                    overlap_feed.put_nowait(chunk)
                    if time.monotonic() - overlap_started_at >= OVERLAP_S:
                        current_feed.put_nowait(None)
                        await task
                        assert overlap_task is not None
                        task = overlap_task
                        current_feed = overlap_feed
                        overlap_feed = None
                        overlap_task = None
                        rolling_over = False
                        stream_start = time.monotonic()
                        death_counted = False
                        logger.info("stt_rollover_completed")

                drained = False
                async for r in self._drain_q(result_q, seen):
                    drained = True
                    last_result_at = time.monotonic()
                    yield r

                # Only mark the stream stale when the transport itself is
                # dead — audio has stopped flowing AND no results arrived.
                # Silence (audio flowing, no speech) is a normal meeting
                # pause and must not kill the stream.
                _now = time.monotonic()
                _audio_gap = _now - last_audio_fed_at
                if not drained and _now - last_result_at > 30.0 and _audio_gap > 5.0:
                    logger.warning(
                        "stt_stream_stale",
                        seconds_since_result=round(_now - last_result_at, 1),
                        seconds_since_audio=round(_audio_gap, 1),
                    )
                    raise STTUnavailable("STT stream stale — no results for 30 s")

            current_feed.put_nowait(None)
            if overlap_feed is not None:
                overlap_feed.put_nowait(None)

            end = await task
            if overlap_task is not None:
                # An incoming stream's error at the end changes nothing: the
                # outgoing one was still serving. The worker has logged it.
                await overlap_task

            async for r in self._drain_q(result_q, seen):
                yield r
            if end.error is not None and not (death_counted and budget.failed == 0):
                # The last stream failed, and wasn't a working stream that
                # had already been judged to have ended (e.g. audio stopped
                # during a backoff): report it, so the breaker counts it.
                raise end.error

        finally:
            for t in [task, overlap_task]:
                if t is not None and not t.done():
                    t.cancel()
                    try:
                        await t
                    except asyncio.CancelledError:
                        pass

    async def _stream_worker(
        self,
        audio_q: asyncio.Queue[bytes | None],
        result_q: asyncio.Queue[tuple[float, STTResult] | Exception | None],
        *,
        config: Any,
        offset_s: float,
    ) -> _WorkerEnd:
        """One STT v2 bidirectional stream: reads audio_q, writes results to
        result_q, and returns how it ended. It never raises (bar cancel)."""
        from google.cloud.speech_v2.types import cloud_speech as cs

        chunks_sent = 0
        produced = False

        async def _requests() -> AsyncIterator[Any]:
            nonlocal chunks_sent
            yield cs.StreamingRecognizeRequest(
                recognizer=self._recognizer, streaming_config=config
            )
            while True:
                chunk = await audio_q.get()
                if chunk is None:
                    return
                chunks_sent += 1
                yield cs.StreamingRecognizeRequest(audio=chunk)

        try:
            client = await self._ensure_client()
            responses = await client.streaming_recognize(requests=_requests())
            logger.info("stt_worker_stream_opened", offset_s=round(offset_s, 3))
            async for response in responses:
                for result in response.results:
                    if not result.alternatives:
                        continue
                    alt = result.alternatives[0]
                    t_start, t_end = self._timestamps(result, alt, offset_s)
                    await result_q.put(
                        (
                            offset_s,
                            STTResult(
                                text=alt.transcript,
                                is_final=result.is_final,
                                t_start=t_start,
                                t_end=t_end,
                                stability=getattr(
                                    result,
                                    "stability",
                                    1.0 if result.is_final else 0.5,
                                ),
                            ),
                        )
                    )
                    produced = True
        except Exception as exc:
            logger.warning(
                "stt_worker_error",
                error=f"{type(exc).__name__}: {exc}",
                chunks_sent=chunks_sent,
            )
            if "Max duration" in str(exc):
                return _WorkerEnd(error=None, produced=produced)
            return _WorkerEnd(error=exc, produced=produced)
        return _WorkerEnd(error=None, produced=produced)

    @staticmethod
    def _timestamps(result: Any, alt: Any, offset_s: float) -> tuple[float, float]:
        words = getattr(alt, "words", None)
        if words:
            t_start = words[0].start_offset.total_seconds() + offset_s
            t_end = words[-1].end_offset.total_seconds() + offset_s
            return t_start, t_end
        end = getattr(result, "result_end_offset", None)
        t_end = end.total_seconds() + offset_s if end else offset_s
        return t_end, t_end

    @staticmethod
    async def _drain_q(
        result_q: asyncio.Queue[tuple[float, STTResult] | Exception | None],
        seen: SeenFinals,
    ) -> AsyncIterator[STTResult]:
        while not result_q.empty():
            item = result_q.get_nowait()
            if item is None:
                continue
            if isinstance(item, Exception):
                raise item
            stream, result = item
            if result.is_final:
                if _is_duplicate(seen, result, stream):
                    continue
                seen[_dedup_key(result)] = stream
            yield result

    @staticmethod
    def _encoding_for(codec: str) -> Any:
        from google.cloud.speech_v2.types import cloud_speech as cs

        normalized = codec.lower().replace(" ", "")
        if "webm" in normalized and "opus" in normalized:
            return cs.ExplicitDecodingConfig.AudioEncoding.WEBM_OPUS
        if "ogg" in normalized and "opus" in normalized:
            return cs.ExplicitDecodingConfig.AudioEncoding.OGG_OPUS

        mapping = {
            "LINEAR16": cs.ExplicitDecodingConfig.AudioEncoding.LINEAR16,
            "WEBM_OPUS": cs.ExplicitDecodingConfig.AudioEncoding.WEBM_OPUS,
            "OGG_OPUS": cs.ExplicitDecodingConfig.AudioEncoding.OGG_OPUS,
        }
        return mapping.get(
            codec.upper(),
            cs.ExplicitDecodingConfig.AudioEncoding.LINEAR16,
        )

    async def recognize(
        self,
        audio: bytes,
        *,
        sample_rate: int = 16000,
        codec: str = "LINEAR16",
        language: str = "en-US",
    ) -> str:
        if not self.configured:
            raise STTUnavailable("no GCP project configured for STT")

        try:
            self._breaker.before_call()
        except CircuitBreakerOpen as exc:
            raise STTUnavailable(
                exc.user_message or f"{exc.dependency} is unavailable",
                degraded_mode=exc.degraded_mode,
            ) from exc

        try:
            # Before the import below: see _stream_with_rollover.
            client = await self._ensure_client()
        except Exception as exc:
            self._breaker.record_failure()
            logger.warning("stt_recognize_failed", error=f"{type(exc).__name__}: {exc}")
            raise STTUnavailable("Clip transcription failed.") from exc

        from google.cloud.speech_v2.types import cloud_speech as cs

        config = cs.RecognitionConfig(
            explicit_decoding_config=cs.ExplicitDecodingConfig(
                encoding=self._encoding_for(codec),
                sample_rate_hertz=sample_rate,
                audio_channel_count=1,
            ),
            language_codes=[language],
            model="short",
        )
        request = cs.RecognizeRequest(
            recognizer=self._recognizer,
            config=config,
            content=audio,
        )

        try:
            response = await client.recognize(request=request)
            self._breaker.record_success()
        except Exception as exc:
            self._breaker.record_failure()
            logger.warning("stt_recognize_failed", error=f"{type(exc).__name__}: {exc}")
            raise STTUnavailable("Clip transcription failed.") from exc

        parts: list[str] = []
        for result in response.results:
            if result.alternatives:
                parts.append(result.alternatives[0].transcript)
        return " ".join(parts).strip()


# ── Fixture-driven fake ─────────────────────────────────────────────


class FakeSTTAdapter(STTAdapter):
    """Replays events from a JSONL fixture or a provided event list.

    Used by every test above the adapter layer. The events carry text,
    timing and a ``delay_ms`` that simulates real-world pacing. The fake
    consumes (and discards) the audio iterator in the background so callers
    that produce audio are not blocked.
    """

    def __init__(
        self,
        fixture_path: Path | str | None = None,
        *,
        events: list[dict[str, Any]] | None = None,
    ) -> None:
        if events is not None:
            self._events = events
        elif fixture_path is not None:
            self._events = self._load(Path(fixture_path))
        else:
            self._events = []

    @property
    def configured(self) -> bool:
        """Always ready.

        `/health/ready` reads this off whichever adapter is installed, and a fake
        with no such attribute read as unconfigured — so readiness probes never
        marked the container ready in precisely the mode this exists to provide.
        """
        return True

    @staticmethod
    def _load(path: Path) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        if not path.is_file():
            # Logged and empty, not raised. This runs inside `lifespan`, so a
            # mistyped OIA_STT_FAKE_FIXTURE took the service down with a raw
            # traceback instead of falling back to the silent stream the
            # constructor already supports.
            logger.warning("stt_fake_fixture_missing", path=str(path))
            return events
        for line in path.read_text().splitlines():
            line = line.strip()
            if line:
                events.append(json.loads(line))
        return events

    async def stream(
        self,
        audio: AsyncIterator[bytes],
        *,
        sample_rate: int = 16000,
        codec: str = "LINEAR16",
        language: str = "en-US",
    ) -> AsyncIterator[STTResult]:
        drain_task = asyncio.create_task(self._drain_audio(audio))
        try:
            import time as _time

            if not self._events:
                # Nothing to replay: wait out the audio. Looping over an
                # empty list never awaits, so it starved the drain task and
                # spun forever.
                await drain_task
                return

            offset_s = 0.0
            while not drain_task.done():
                loop_start = _time.monotonic()
                max_t_end = 0.0
                for event in self._events:
                    if drain_task.done():
                        return
                    target = event["t_end"]
                    elapsed = _time.monotonic() - loop_start
                    if target > elapsed:
                        await asyncio.sleep(target - elapsed)
                    t_start = event["t_start"] + offset_s
                    t_end = event["t_end"] + offset_s
                    max_t_end = max(max_t_end, t_end)
                    yield STTResult(
                        text=event["text"],
                        is_final=event["is_final"],
                        t_start=t_start,
                        t_end=t_end,
                        stability=event.get(
                            "stability", 1.0 if event["is_final"] else 0.5
                        ),
                    )
                offset_s = max_t_end + 1.0
        finally:
            if not drain_task.done():
                drain_task.cancel()
                try:
                    await drain_task
                except asyncio.CancelledError:
                    pass

    async def recognize(
        self,
        audio: bytes,
        *,
        sample_rate: int = 16000,
        codec: str = "LINEAR16",
        language: str = "en-US",
    ) -> str:
        finals = [e["text"] for e in self._events if e.get("is_final")]
        return " ".join(finals).strip() if finals else "Test Speaker"

    @staticmethod
    async def _drain_audio(audio: AsyncIterator[bytes]) -> None:
        async for _ in audio:
            pass
