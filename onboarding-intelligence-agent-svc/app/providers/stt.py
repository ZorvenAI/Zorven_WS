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

logger = get_logger(__name__)

DEPENDENCY = "stt"
OVERLAP_S = 5.0


class STTUnavailable(Exception):
    """Speech-to-text could not be performed. Carries the operator-facing reason."""

    def __init__(
        self,
        reason: str,
        *,
        degraded_mode: str = "RECORD_ONLY",
        resync: bool = False,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.degraded_mode = degraded_mode
        self.resync = resync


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

    @property
    def configured(self) -> bool:
        return bool(self._project)

    def _ensure_client(self) -> Any:
        """Create the async client on first use and hold it.

        Mirrors ``llm.py``'s held-owner pattern — letting the client be
        garbage-collected between calls closed it, and every subsequent
        call failed with "client has been closed".
        """
        if self._client is None:
            from google.cloud.speech_v2 import SpeechAsyncClient

            kwargs: dict[str, Any] = {}
            if self._credentials_path:
                from google.oauth2 import service_account

                _load = service_account.Credentials.from_service_account_file
                kwargs["credentials"] = _load(  # type: ignore[no-untyped-call]
                    self._credentials_path
                )
            self._client = SpeechAsyncClient(**kwargs)
        return self._client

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
        _CLUSTER_ID = b"\x1f\x43\xb6\x75"
        init_buffer = bytearray() if container else None
        init_segment: bytes | None = None

        result_q: asyncio.Queue[tuple[float, STTResult] | Exception | None] = (
            asyncio.Queue()
        )
        seen: SeenFinals = {}
        current_feed: asyncio.Queue[bytes | None] = asyncio.Queue()
        # Two clocks. ``stream_start`` restarts with each Google stream and
        # decides when to roll over. ``session_start`` never moves: each new
        # stream's word offsets begin at zero, so it is stamped with how far
        # into the meeting it began, not how long the previous stream ran
        # (#731 — that was right for the second stream only).
        session_start = stream_start = time.monotonic()
        last_result_at = time.monotonic()
        last_audio_fed_at = time.monotonic()

        task = asyncio.create_task(
            self._stream_worker(current_feed, result_q, config=config, offset_s=0.0)
        )

        overlap_feed: asyncio.Queue[bytes | None] | None = None
        overlap_task: asyncio.Task[None] | None = None
        rolling_over = False
        overlap_started_at = 0.0

        try:
            async for chunk in audio:
                arrived = time.monotonic()
                elapsed = arrived - stream_start
                current_feed.put_nowait(chunk)
                last_audio_fed_at = time.monotonic()

                if container and init_segment is None and init_buffer is not None:
                    init_buffer.extend(chunk)
                    idx = init_buffer.find(_CLUSTER_ID)
                    if idx >= 0:
                        init_segment = bytes(init_buffer[:idx])
                        init_buffer = None
                        logger.info(
                            "stt_init_segment_captured",
                            size=len(init_segment),
                        )

                if task.done():
                    drain_exc: Exception | None = None
                    try:
                        async for r in self._drain_q(result_q, seen):
                            last_result_at = time.monotonic()
                            yield r
                    except Exception as _de:
                        drain_exc = _de

                    exc = drain_exc or (
                        task.exception() if not task.cancelled() else None
                    )

                    if container and init_segment is not None:
                        logger.info(
                            "stt_container_rollover_recovery",
                            elapsed_s=round(elapsed, 1),
                        )
                        current_feed = asyncio.Queue()
                        current_feed.put_nowait(init_segment)
                        current_feed.put_nowait(chunk)
                        task = asyncio.create_task(
                            self._stream_worker(
                                current_feed,
                                result_q,
                                config=config,
                                offset_s=arrived - session_start,
                            )
                        )
                        stream_start = time.monotonic()
                        continue

                    raise STTUnavailable(
                        "STT stream ended (time limit reached)",
                        resync=True,
                    ) from exc

                if not rolling_over and elapsed >= self._stream_limit_s:
                    if not container:
                        rolling_over = True
                        overlap_started_at = time.monotonic()
                        overlap_feed = asyncio.Queue()
                        overlap_feed.put_nowait(chunk)
                        overlap_task = asyncio.create_task(
                            self._stream_worker(
                                overlap_feed,
                                result_q,
                                config=config,
                                offset_s=arrived - session_start,
                            )
                        )
                        logger.info(
                            "stt_rollover_started",
                            elapsed_s=round(elapsed, 1),
                        )
                    elif init_segment is not None:
                        rolling_over = True
                        overlap_started_at = time.monotonic()
                        overlap_feed = asyncio.Queue()
                        overlap_feed.put_nowait(init_segment)
                        overlap_feed.put_nowait(chunk)
                        overlap_task = asyncio.create_task(
                            self._stream_worker(
                                overlap_feed,
                                result_q,
                                config=config,
                                offset_s=arrived - session_start,
                            )
                        )
                        logger.info(
                            "stt_container_rollover_started",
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

            await task
            if overlap_task is not None:
                await overlap_task

            async for r in self._drain_q(result_q, seen):
                yield r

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
    ) -> None:
        """One STT v2 bidirectional stream: reads audio_q, writes result_q."""
        from google.cloud.speech_v2.types import cloud_speech as cs

        chunks_sent = 0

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

        client = self._ensure_client()
        try:
            responses = await client.streaming_recognize(requests=_requests())
            logger.info("stt_worker_stream_opened", offset_s=round(offset_s, 1))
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
        except Exception as exc:
            logger.warning(
                "stt_worker_error",
                error=f"{type(exc).__name__}: {exc}",
                chunks_sent=chunks_sent,
            )
            if "Max duration" in str(exc):
                await result_q.put(None)
            else:
                await result_q.put(exc)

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
            client = self._ensure_client()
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
