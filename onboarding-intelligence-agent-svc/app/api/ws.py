"""WebSocket endpoint for LIVE mode — WS /v1/live/{session_id}.

Design §10.2.3, §4.3 · **the IG-10 gate only** (C-04 AC-4). The live protocol —
audio in, partial transcripts and signals out, reconnect and replay — is F-04.

Scaffolded by A-05, which named F-04 as the implementer. C-04 AC-4 needs the
refusal before F-04 needs the protocol: "a live session is attempted, it is
refused — the IG-10 gate — closing with 4403 and a message naming the missing
approval". Building only the gate keeps that AC honest without pre-empting the
streaming design.

**Read `docs/spikes/A-02-gateway-websocket-note.md` before extending this.**
Three findings from that spike shape what is here:

1. A close code cannot be delivered before ``accept()``. Closing a Starlette
   socket pre-accept makes the framework answer the handshake with plain HTTP
   403 and the client never sees a code. So the decision is made before accept
   and only the *verdict* is delivered after it — accept, then immediately
   close. No frame is ever read from or written to a refused socket.
2. The token arrives as ``?jwt=``: browsers cannot set headers on a WebSocket
   handshake. It therefore appears in gateway logs and browser history, so the
   frontend should mint a short-lived, single-purpose token rather than reuse
   the session JWT.
3. The rejection shape differs by environment — HTTP 401 before the upgrade
   through Kong, close 4401 after it on Cloud Run. A client must treat both as
   the same condition.

F-04 owns everything past the gate, including reading the tenant from a
verified claim. This endpoint takes the tenant from the query string, which is
adequate for a refusal that reveals nothing and is **not** adequate for a
socket that carries data — see the note on ``_tenant_of``.

F-05 adds the audio pipeline: binary audio → STT → partial/final frames.
"""

from __future__ import annotations

import asyncio
import json
import uuid
import weakref
from typing import Any, AsyncIterator

from fastapi import APIRouter, WebSocket
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from app.api.schemas import (
    AdhocDetected,
    CaptureMediaFrame,
    ClientFrameType,
    Coverage,
    ErrorFrame,
    EvidenceSpan,
    Followups,
    GreenSignal,
    MarkFollowupAskedFrame,
    MarkQuestionFrame,
    MediaAnalyzed,
    NotableFact,
    RecoveryFrame,
    Resync,
    ResumeFrame,
    StartFrame,
    StreamDescriptor,
    TranscriptFinal,
    TranscriptPartial,
)
from app.circuit_breaker.breaker import (
    BreakerRegistry,
    CircuitBreakerOpen,
    State,
)
from app.events.catalog import EventType
from app.core.logging import get_logger
from app.logic.consent_gate import (
    ConsentState,
    consent_verdict,
    emit_refusal,
    fetch_consent_state,
)
from app.logic.live_handshake import (
    CLOSE_CONFLICT,
    CLOSE_FORBIDDEN,
    CLOSE_INTERNAL,
    CLOSE_UNAUTHORIZED,
    Handshake,
    evaluate,
    expired,
)
from app.logic.live_lock import REFRESH_S, LiveLock, acquire
from app.logic.coverage import compute_coverage
from app.logic.field_map import (
    WorkflowTarget,
    infer_workflow_from_text,
    resolve_field,
    resolve_workflow_target,
)
from app.logic.live_session import LiveSessionManager, SegmentBatcher, SegmentBatch
from app.providers.stt import STTAdapter, STTResult, STTUnavailable
from app.skills.models import SkillContext, TenantContext, Origin
from app.skills.redact_pii import redact_text, RedactionResult
from app.skills.registry import SkillRegistry

logger = get_logger(__name__)

router = APIRouter()


@router.websocket("/v1/live/{session_id}")
async def live_websocket(websocket: WebSocket, session_id: str) -> None:
    """Authenticate, authorise, admit one socket, and hold it (F-04 PR 1).

    Everything AC-1 lists happens before ``accept()`` — spike A-02's first
    finding is that a close made any earlier reaches the client as plain HTTP
    403 with no code at all, so the decision is made first and only the
    *verdict* is delivered after accepting.

    The socket is then held open. C-04 closed it immediately on the grounds
    that "holding an accepted socket open with nothing behind it would look
    like a working meeting" — true when this file was only a gate. Holding the
    connection *is* the lifecycle, which is what this story owns; the frames
    that travel over it arrive in PR 2.
    """
    ticket = str(websocket.query_params.get("ticket") or "").strip()
    backend = getattr(websocket.app.state, "backend", None)
    events = getattr(websocket.app.state, "events", None)
    redis_manager = getattr(websocket.app.state, "redis", None)

    # The tenant now comes from the ticket Django resolved, not from a query
    # parameter the caller chose. C-04 flagged that as adequate for a refusal
    # and "**not** adequate for a socket that carries data" — this is that
    # socket, so it is fixed here.
    precheck = None
    if backend is not None:
        try:
            precheck = await backend.live_precheck(
                # Tenant is unknown until the ticket resolves, and the header
                # is what routes the request in Django. The ticket names the
                # tenant it belongs to, so a caller cannot widen its own scope
                # by naming another here — the auth block is authoritative.
                tenant_id=str(websocket.query_params.get("tenant_id") or ""),
                session_id=session_id,
                ticket=ticket,
            )
        except Exception:  # noqa: BLE001 - any failure is a refusal
            precheck = None

    verdict = evaluate(precheck)

    lock = None
    if not verdict.refused:
        from app.core.config import get_settings as _get_settings

        _cfg = _get_settings()
        max_slots = _cfg.MAX_CONCURRENT_LIVE_PER_COMPANY
        if redis_manager is not None:
            t_keys = redis_manager.keys_for(verdict.tenant_id)
            raw = await redis_manager.client.hget(
                t_keys.config(), "max_concurrent_sessions"
            )
            if raw is not None:
                try:
                    max_slots = max(1, int(raw))
                except (ValueError, TypeError):
                    pass

        lock = await acquire(
            redis_manager,
            tenant_id=verdict.tenant_id,
            company_id=verdict.company_id,
            token=uuid.uuid4().hex,
            max_slots=max_slots,
        )
        if lock is None:
            verdict = Handshake(
                code=CLOSE_CONFLICT,
                reason="Another socket is already live for this session.",
            )

    if verdict.refused:
        if verdict.code == CLOSE_FORBIDDEN and "consent" in verdict.reason:
            await emit_refusal(
                events,
                consent_verdict(ConsentState(present=False, active=False)),
                tenant_id=verdict.tenant_id or "unknown",
                session_id=session_id,
            )
        await websocket.accept()
        await websocket.close(
            code=verdict.code or CLOSE_INTERNAL, reason=verdict.reason
        )
        return

    await websocket.accept()
    try:
        await _hold(websocket, verdict, lock, backend, session_id, ticket, precheck)
    finally:
        if lock is not None:
            # Shielded for the same reason as the interruption marker (#679):
            # a client-initiated close cancels this task, and an unshielded
            # await here was cut short before the key was gone. The company's
            # live slot then stayed claimed for the full TTL and the operator
            # who dropped could not restart their own meeting -- they were
            # told another socket was already live, and it was their own
            # dead one (#680).
            await _await_shielded_teardown_write(
                asyncio.ensure_future(lock.release()),
                what="lock_release",
                session_id=session_id,
                detail="the live lock was not released; the company waits up "
                "to the lock TTL before it can start again",
            )


def _report_only_if_the_write_was_lost(what: str, session_id: str, detail: str) -> Any:
    """Report a shielded write that genuinely did not land -- and only then.

    The obvious thing is to log at the moment the `await` gives up, and that
    is what #679 and #681 did. It is wrong, and measuring it is what showed
    why (#680): on a client-initiated close the cancellation arrives in under
    a millisecond while the shielded write completes 1-4 ms later, every
    time. Across a four-file suite run: 22 awaits abandoned, 22 writes
    completed, slowest 22 ms, none anywhere near the 2 s budget.

    So both ERROR lines fired on *every* dropped socket, each claiming
    operator-visible harm -- "coverage may report not assessed", "the company
    may wait up to the lock TTL" -- that had not happened. Two false alarms
    per drop is how a log loses its reader, and these particular ones would
    send someone hunting a data-loss bug that does not exist.

    A done-callback instead reports the outcome the shield actually produced,
    whenever it lands and regardless of our own cancellation. Success is
    silent; only a cancelled or failed write speaks.
    """

    def _callback(task: "asyncio.Task[Any]") -> None:
        if task.cancelled():
            logger.error(f"live_{what}_lost", session_id=session_id, detail=detail)
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                f"live_{what}_lost",
                session_id=session_id,
                detail=detail,
                error=f"{type(exc).__name__}: {exc}",
            )

    return _callback


async def _await_shielded_teardown_write(
    task: "asyncio.Task[Any]",
    *,
    what: str,
    session_id: str,
    detail: str,
    budget_s: float = 2.0,
) -> None:
    """Await a shielded teardown write without ever letting it escape.

    All three of these run inside a `finally` whose remaining work must
    happen: the STT drain, the breaker flush, the lock release. Review of
    #685 found the guard too narrow -- `except (CancelledError,
    TimeoutError)` does not catch a Redis error, and `LiveLock.release`
    calls `client.eval` unguarded against a client whose `socket_timeout`
    is 2 s. Verified on the installed redis 5.2.1:

        redis.exceptions.ConnectionError -> RedisError -> Exception
        redis.exceptions.TimeoutError    -> RedisError -> Exception

    Neither is an `asyncio.TimeoutError`. `wait_for` re-raises the inner
    exception through `shield`, so a slow or down Redis during teardown
    escaped the `finally` and skipped everything after it -- re-opening
    exactly the leaked `_stt_loop` and live, billed STT stream that #679
    closed.

    The three outcomes are now distinguished, because they mean different
    things:

    * cancelled -- the normal client-initiated close. Silent: the
      done-callback reports what the write actually did, and measurement
      (#680) says it lands 1-4 ms later.
    * budget exceeded -- nothing observed in practice, so worth a WARNING
      rather than silence; a hard kill here is the one case where the
      callback never runs and the loss would otherwise be invisible.
    * any other failure -- swallowed here and reported by the callback,
      which has the exception and the context.
    """
    task.add_done_callback(_report_only_if_the_write_was_lost(what, session_id, detail))
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=budget_s)
    except asyncio.CancelledError:
        pass
    except asyncio.TimeoutError:
        logger.warning(
            f"live_{what}_slow",
            session_id=session_id,
            budget_s=budget_s,
            detail="the write had not confirmed within its budget; the "
            "done-callback will report its outcome unless this instance dies",
        )
    except Exception:  # noqa: BLE001 - the callback reports it with context
        pass


async def _audio_from_queue(
    audio_q: asyncio.Queue[bytes | None],
) -> AsyncIterator[bytes]:
    """Adapt a Queue to the async iterator the STT adapter expects."""
    while True:
        chunk = await audio_q.get()
        if chunk is None:
            return
        yield chunk


async def _stt_loop(
    websocket: WebSocket,
    session: LiveSessionManager,
    stt: STTAdapter | None,
    audio_q: asyncio.Queue[bytes | None],
    *,
    codec: str,
    sample_rate: int,
    stt_state: dict[str, Any],
    speaker: int = 0,
    speaker_name: str | None = None,
    speaker_role: str | None = None,
    resync_offset_s: float = 0.0,
) -> None:
    """Background task: feed audio to STT, emit frames.

    Partials go to the client as-is — no LLM, no redaction (§4.3).
    Finals are redacted before buffering (IG-04/SKL-OIA-16) but sent
    unredacted to the client who is hearing the conversation live.

    When STT becomes unavailable (circuit breaker opens), this task sets
    the session mode to RECORD_ONLY, sends ERR-07, and spawns a recovery
    task that periodically probes STT (F-06 §18.2).
    """
    recording_id = str(stt_state.get("recording_id") or "")
    allowlist = stt_state.get("allowlist") or []
    batcher = stt_state.get("batcher")
    analysis_state = stt_state.get("analysis_state")
    try:
        if stt is None:
            # No adapter configured: the same RECORD_ONLY fallback below as
            # any other STT failure, stated rather than left to AttributeError.
            raise RuntimeError("STT adapter is not configured")
        async for result in stt.stream(
            _audio_from_queue(audio_q),
            sample_rate=sample_rate,
            codec=codec,
        ):
            if resync_offset_s:
                result = STTResult(
                    text=result.text,
                    is_final=result.is_final,
                    t_start=result.t_start + resync_offset_s,
                    t_end=result.t_end + resync_offset_s,
                    stability=result.stability,
                )
            if result.is_final:
                await _emit_final(
                    websocket,
                    session,
                    result,
                    recording_id=recording_id,
                    allowlist=allowlist,
                    batcher=batcher,
                    analysis_state=analysis_state,
                    speaker=speaker,
                    speaker_name=speaker_name,
                    speaker_role=speaker_role,
                )
            else:
                import time as _time

                _partial_t0 = _time.perf_counter()
                await _emit_partial(
                    websocket,
                    session,
                    result,
                    speaker=speaker,
                    speaker_name=speaker_name,
                )
                from app.metrics import record_stt_partial_latency

                record_stt_partial_latency((_time.perf_counter() - _partial_t0) * 1000)
    except STTUnavailable as exc:
        if _superseded(stt_state):
            # Ended by a newer `start` (#748): its error or resync belongs to
            # audio nobody is waiting for. Reporting it would put a
            # transcribing session into RECORD_ONLY, or restart the recorders
            # yet again.
            logger.info("stt_superseded_stream_ended", reason=exc.reason)
            return
        if getattr(exc, "resync", False):
            # The adapter can't go on with this recorder's audio: a WebM stream
            # with no init segment (a reconnected socket) or a LINEAR16 stream
            # at its limit. Ask the browser to restart its MediaRecorder; its
            # next `start` carries the new recorder's origin (#738). #697
            # dropped this send, and live transcription then stopped silently
            # for the rest of the meeting after any reconnect.
            if stt_state.get("resync_sent"):
                # Multi-mic: every stream of one recorder generation hits the
                # same cause, but restartAudio() already restarts every
                # recorder. One resync per `start`, not one per mic.
                logger.info("stt_resync_already_requested", reason=exc.reason)
                return
            stt_state["resync_sent"] = True
            logger.info("stt_resync_requested", reason=exc.reason)
            try:
                frame = Resync(from_seq=0, reason="restart recorder")
                await websocket.send_json(frame.model_dump(mode="json"))
            except Exception:  # noqa: BLE001 - the socket may be closing
                logger.info("stt_resync_not_sent")
            return
        cause = exc.__cause__
        cause_str = f"{type(cause).__name__}: {cause}" if cause else ""
        is_auth_error = (
            "Reauthentication" in cause_str or "credentials" in cause_str.lower()
        )
        # Once the adapter has stopped replacing failing streams nothing else
        # retries, so even an auth failure must degrade visibly and start the
        # recovery probe; otherwise renewed credentials never bring live
        # transcription back (#734).
        if is_auth_error and not exc.retries_exhausted:
            logger.info("stt_auth_unavailable", reason=cause_str)
        else:
            logger.warning("stt_unavailable", reason=exc.reason, mode=exc.degraded_mode)
            await session.set_mode(LiveSessionManager.MODE_RECORD_ONLY)
            await _send_error_frame(websocket, session, exc.reason)
            # STTUnavailable comes only from the adapter, so it exists here.
            assert stt is not None
            recovery = asyncio.create_task(
                _stt_recovery_task(
                    websocket,
                    session,
                    stt,
                    codec=codec,
                    sample_rate=sample_rate,
                    stt_state=stt_state,
                )
            )
            stt_state["recovery_task"] = recovery
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        if _superseded(stt_state):
            logger.info("stt_superseded_stream_ended", reason=type(exc).__name__)
            return
        logger.error("stt_loop_failed", error=f"{type(exc).__name__}: {exc}")
        await session.set_mode(LiveSessionManager.MODE_RECORD_ONLY)
        await _send_error_frame(
            websocket, session, "Transcription temporarily unavailable."
        )


async def _send_error_frame(
    websocket: WebSocket, session: LiveSessionManager, message: str
) -> None:
    """Best-effort ERR-07 delivery; swallows failures (Redis may be down)."""
    try:
        seq = await session.next_seq()
        err = ErrorFrame(
            seq=seq,
            code="ERR-07",
            message=message,
            recoverable=True,
        )
        payload = await session.emit(err)
        await websocket.send_json(payload)
    except Exception:  # noqa: BLE001
        pass


async def _send_recovery_frame(
    websocket: WebSocket,
    session: LiveSessionManager,
    dependency: str,
    message: str,
) -> None:
    """Best-effort recovery notification; swallows failures."""
    try:
        seq = await session.next_seq()
        frame = RecoveryFrame(
            seq=seq,
            dependency=dependency,
            message=message,
        )
        payload = await session.emit(frame)
        await websocket.send_json(payload)
    except Exception:  # noqa: BLE001
        pass


async def _stt_recovery_task(
    websocket: WebSocket,
    session: LiveSessionManager,
    stt: STTAdapter,
    *,
    codec: str,
    sample_rate: int,
    stt_state: dict[str, Any],
) -> None:
    """Periodically probe STT until the breaker closes (F-06 §18.2).

    After ``reset_timeout_seconds`` (60 s by default), the breaker moves to
    HALF_OPEN and allows a trial call. If the probe succeeds, the breaker
    closes, mode returns to NORMAL, a recovery frame is sent, and a new
    STT loop is spawned with a fresh audio queue.
    """
    registry: BreakerRegistry | None = getattr(websocket.app.state, "breakers", None)
    breaker = registry.get("stt") if registry else None
    poll_s = float(breaker.config.reset_timeout_seconds if breaker else 60)

    try:
        while True:
            await asyncio.sleep(poll_s)

            if breaker:
                try:
                    breaker.before_call()
                except CircuitBreakerOpen:
                    continue

            async def _probe_audio() -> AsyncIterator[bytes]:
                yield b"\x00" * 320
                return

            try:
                async for _ in stt.stream(
                    _probe_audio(), sample_rate=16000, codec="LINEAR16"
                ):
                    break
            except STTUnavailable:
                logger.info("stt_recovery_probe_failed")
                continue
            except Exception:  # noqa: BLE001
                logger.info("stt_recovery_probe_error")
                continue

            await session.set_mode(LiveSessionManager.MODE_NORMAL)
            await _send_recovery_frame(
                websocket,
                session,
                "stt",
                "Live transcription resumed.",
            )
            logger.info("stt_recovered")

            audio_q: asyncio.Queue[bytes | None] = asyncio.Queue()
            task = asyncio.create_task(
                _stt_loop(
                    websocket,
                    session,
                    stt,
                    audio_q,
                    codec=codec,
                    sample_rate=sample_rate,
                    stt_state=stt_state,
                    # The current recorder's origin, so a recovered stream
                    # isn't placed at t=0. Still short by the media time at
                    # which the adapter joins mid-recorder: #746.
                    resync_offset_s=stt_state.get("stt_offset_s", 0.0),
                )
            )
            stt_state["audio_q"] = audio_q
            stt_state["stt_task"] = task
            task.add_done_callback(lambda _: stt_state.update(audio_q=None))
            return
    except asyncio.CancelledError:
        pass


async def _emit_partial(
    websocket: WebSocket,
    session: LiveSessionManager,
    result: STTResult,
    *,
    speaker: int = 0,
    speaker_name: str | None = None,
) -> None:
    """AC-1: partials within 2 s, no LLM/redaction pass."""
    try:
        seq = await session.next_seq()
        frame = TranscriptPartial(
            seq=seq,
            text=result.text,
            speaker=speaker,
            speaker_name=speaker_name,
        )
        payload = await session.emit(frame)
        await websocket.send_json(payload)
    except WebSocketDisconnect:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("emit_partial_failed")


async def _emit_final(
    websocket: WebSocket,
    session: LiveSessionManager,
    result: STTResult,
    *,
    recording_id: str = "",
    allowlist: list[str] | None = None,
    batcher: SegmentBatcher | None = None,
    analysis_state: dict[str, Any] | None = None,
    speaker: int = 0,
    speaker_name: str | None = None,
    speaker_role: str | None = None,
) -> None:
    """AC-4: persisted redacted, displayed unredacted.

    Two frames from one STT result: the redacted one goes to Redis (the
    replay buffer, the analysis loop, anything that stores or reasons about
    the text), and the unredacted one goes to the client who is hearing the
    words live and does not benefit from seeing ``<PHONE_NUMBER>`` on screen.

    G-01: emits EVT-103 with entity types (never text or values).
    G-02: feeds finalized segments to the batcher for analysis.
    """
    try:
        seq = await session.next_seq()
    except Exception:  # noqa: BLE001
        logger.warning("emit_final_seq_failed")
        return

    try:
        redaction = redact_text(result.text, allowlist=allowlist)
    except Exception:  # noqa: BLE001
        logger.warning("redact_text_failed", text_len=len(result.text))
        redaction = RedactionResult(text=result.text, applied=False)

    buffered = TranscriptFinal(
        seq=seq,
        text=redaction.text,
        speaker=speaker,
        speaker_name=speaker_name,
        speaker_role=speaker_role,
        t_start=result.t_start,
        t_end=result.t_end,
        redaction_applied=redaction.applied,
    )
    try:
        await session.emit(buffered)
    except Exception:  # noqa: BLE001
        logger.warning("emit_final_buffer_failed", seq=seq)

    try:
        await session.persist_final(buffered, recording_id)
    except Exception:  # noqa: BLE001
        logger.warning("persist_final_failed", seq=seq)

    displayed = TranscriptFinal(
        seq=seq,
        text=result.text,
        speaker=speaker,
        speaker_name=speaker_name,
        speaker_role=speaker_role,
        t_start=result.t_start,
        t_end=result.t_end,
        redaction_applied=False,
    )
    try:
        await websocket.send_json(displayed.model_dump(mode="json"))
    except WebSocketDisconnect:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("emit_final_send_failed", seq=seq)

    await _emit_evt103(
        websocket,
        session,
        recording_id=recording_id,
        seq=seq,
        redaction_applied=redaction.applied,
        entity_types=redaction.entity_types,
    )

    if batcher is not None:
        segment = {
            "text": redaction.text,
            "speaker": speaker,
            "speaker_name": speaker_name,
            "speaker_role": speaker_role,
            "t_start": result.t_start,
            "t_end": result.t_end,
        }
        batch = batcher.add(segment)
        if batch is not None:
            _spawn_analysis(websocket, session, batch, analysis_state)


async def _emit_evt103(
    websocket: WebSocket,
    session: LiveSessionManager,
    *,
    recording_id: str,
    seq: int,
    redaction_applied: bool,
    entity_types: list[str],
) -> None:
    """EVT-103: segment finalised — entity types only, never text or values."""
    events = getattr(websocket.app.state, "events", None)
    if events is None:
        return
    try:
        await events.emit(
            EventType.TRANSCRIPT_SEGMENT_FINALIZED,
            tenant_id=session.tenant_id,
            correlation_id=session.session_id,
            session_id=session.session_id,
            payload={
                "recording_id": recording_id,
                "seq": seq,
                "redaction_applied": redaction_applied,
                "entity_types": entity_types,
            },
            outcome="SUCCESS",
        )
    except Exception:  # noqa: BLE001
        logger.warning("evt103_emission_failed", seq=seq)


def _spawn_analysis(
    websocket: WebSocket,
    session: LiveSessionManager,
    batch: SegmentBatch,
    analysis_state: dict[str, Any] | None,
) -> None:
    """Fire-and-forget analysis task for a batch (G-02 AC-2).

    Runs in a separate asyncio task so the STT pipeline is never blocked.
    Only the SKL-OIA-04 mapping task is cancellable — the sufficiency,
    follow-up and coverage chain spawned after it completes is NOT tracked
    here and therefore survives the next batch arriving.  The old design
    cancelled the entire chain every 3 s, which meant sufficiency and
    follow-ups almost never completed.
    """
    if analysis_state is None:
        return
    prev = analysis_state.get("task")
    if prev is not None and not prev.done():
        prev.cancel()
    task = asyncio.create_task(
        _tolerating_a_closed_socket(
            _run_analysis(websocket, session, batch, analysis_state),
            what="analysis",
            session_id=session.session_id,
        )
    )
    analysis_state["task"] = task


async def _tolerating_a_closed_socket(
    coro: Any,
    *,
    what: str,
    session_id: str,
) -> None:
    """Await a background sender, tolerating the socket closing under it.

    Both of these outlive the receive loop: the STT loop emitting transcript
    frames, and the analysis task mapping a batch onto questions. The
    operator can close the socket while either is mid-send, and Starlette
    raises RuntimeError for a send after close. In a bare task that becomes
    an unretrieved task exception -- noise in production, and under
    TestClient a failure in whichever test *next* touches the socket, since
    it re-raises server exceptions at the client's next call.

    That is what made `test_ws_transcript_markers.py` unstable (#680): the
    failure surfaced in a different test from the one that caused it, which
    is why it looked like harness flakiness.

    Nothing is lost but the notification. Transcript segments and analysis
    results are both persisted to Redis before any frame is sent, and the
    client that would have received it has gone.

    Only that specific RuntimeError is swallowed; any other is a real bug and
    still propagates.
    """
    try:
        await coro
    except RuntimeError as exc:
        if "close message has been sent" not in str(exc):
            raise
        logger.info(
            "frames_dropped_socket_closed",
            what=what,
            session=session_id,
            detail="work finished after the socket closed; results persisted",
        )


def _hydrate_evidence_text(
    evidence: list[dict[str, Any]],
    segments: list[dict[str, Any]],
) -> None:
    """Add transcript text to evidence spans from the batch segments.

    Evidence spans from SKL-OIA-04 carry only time references; the
    sufficiency skill (SKL-OIA-05) needs the actual text to score.
    """
    for ev in evidence:
        if ev.get("text"):
            continue
        ev_start = ev.get("t_start", 0.0)
        ev_end = ev.get("t_end", 0.0)
        parts: list[str] = []
        for seg in segments:
            seg_start = seg.get("t_start", 0.0)
            seg_end = seg.get("t_end", 0.0)
            if seg_end >= ev_start and seg_start <= ev_end:
                txt = seg.get("text", "")
                if txt:
                    parts.append(txt)
        if parts:
            ev["text"] = " ".join(parts)


async def _run_analysis(
    websocket: WebSocket,
    session: LiveSessionManager,
    batch: SegmentBatch,
    analysis_state: dict[str, Any],
) -> None:
    """Map a transcript batch onto prepared questions and score sufficiency.

    G-02: SKL-OIA-04 maps batch → question attachments.
    G-03: SKL-OIA-05 scores sufficiency for each question that received new
    evidence; emits GreenSignal frames when the threshold is met.

    AC-3 (timeout): late results are discarded, not delayed.
    AC-4 (breaker): when the LLM breaker is open, analysis is skipped entirely.
    """
    registry: SkillRegistry | None = analysis_state.get("skill_registry")
    events = analysis_state.get("events")
    breaker_registry: BreakerRegistry | None = analysis_state.get("breakers")

    if registry is None:
        return

    llm_breaker = breaker_registry.get("llm") if breaker_registry else None
    if llm_breaker and llm_breaker.state is State.OPEN:
        if not analysis_state.get("degraded_sent"):
            msg = llm_breaker.config.user_message or (
                "Suggestions paused. Check questions off manually."
            )
            await _send_degraded_frame(websocket, session, msg)
            analysis_state["degraded_sent"] = True
        return

    if analysis_state.get("degraded_sent"):
        analysis_state["degraded_sent"] = False

    context = SkillContext(
        input_prompt="Map transcript to questions",
        input_context={
            "segments": batch.segments,
            "question_states": await session.get_questions(),
            "recording_id": batch.recording_id,
        },
        tenant_context=TenantContext(tenant_id=session.tenant_id, role="ADMIN"),
        origin=Origin.INTERNAL,
    )

    from app.core.config import get_settings as _get_settings

    _analysis_timeout = _get_settings().ANALYSIS_TIMEOUT_S

    try:
        chunks = await asyncio.wait_for(
            _collect_stream(registry, "SKL-OIA-04", context),
            timeout=_analysis_timeout,
        )
    except asyncio.TimeoutError:
        from app.metrics import record_analysis_drop

        record_analysis_drop()
        logger.warning(
            "analysis_timeout",
            session=session.session_id,
            batch_first_t=batch.first_t,
        )
        if events:
            try:
                await events.emit(
                    EventType.AGENT_FAILED,
                    tenant_id=session.tenant_id,
                    correlation_id=session.session_id,
                    session_id=session.session_id,
                    payload={
                        "skill": "SKL-OIA-04",
                        "reason": "timeout",
                        "batch_first_t": batch.first_t,
                        "batch_last_t": batch.last_t,
                    },
                    outcome="TIMEOUT",
                )
            except Exception:  # noqa: BLE001
                pass
        return
    except Exception as exc:  # noqa: BLE001
        logger.warning("analysis_failed", error=f"{type(exc).__name__}: {exc}")
        return

    has_result = False
    updated_questions: list[str] = []
    raw_speaker = batch.segments[0].get("speaker") if batch.segments else None
    batch_speaker = int(raw_speaker) if raw_speaker is not None else None
    op_speaker = await session.get_operator_speaker()

    seg_list = batch.segments

    for chunk in chunks:
        chunk_type = chunk.get("type", "")
        if chunk_type == "attachment":
            has_result = True
            qid = chunk.get("question_id", "")
            evidence = chunk.get("evidence", [])
            relevance = chunk.get("relevance", 0.0)
            if qid and evidence:
                _hydrate_evidence_text(evidence, seg_list)
                await session.store_analysis_result(qid, evidence, relevance)
                updated_questions.append(qid)

        elif chunk_type == "adhoc_question":
            adhoc_text = chunk.get("text", "")
            inferred = chunk.get("inferred_target_field", "")
            t_start = chunk.get("t_start", batch.first_t)
            if not adhoc_text:
                continue

            if op_speaker is not None and batch_speaker != op_speaker:
                wf = resolve_workflow_target(inferred)
                await _send_notable_fact(websocket, session, adhoc_text, wf)
                has_result = True
                continue

            has_result = True
            target_field, workflow_target = resolve_field(inferred)
            if workflow_target == "WF1" and not inferred:
                workflow_target = infer_workflow_from_text(adhoc_text)
            evidence = [
                {
                    "recording_id": batch.recording_id,
                    "t_start": t_start,
                    "t_end": batch.last_t,
                }
            ]
            _hydrate_evidence_text(evidence, seg_list)
            qid = await session.add_adhoc_question(
                text=adhoc_text,
                target_field=target_field,
                workflow_target=workflow_target,
                evidence=evidence,
            )
            updated_questions.append(qid)
            await _send_adhoc_detected(
                websocket,
                session,
                events,
                qid,
                adhoc_text,
                workflow_target,
                target_field,
            )

        elif chunk_type == "notable_fact":
            fact_text = chunk.get("text", "")
            suggested = chunk.get("suggested_field", "")
            if fact_text:
                has_result = True
                wf = resolve_workflow_target(suggested)
                await _send_notable_fact(websocket, session, fact_text, wf)

    if not has_result:
        await session.store_unmapped_batch(batch.segments)

    logger.info(
        "analysis_complete",
        session=session.session_id,
        attachments=len([c for c in chunks if c.get("type") == "attachment"]),
        adhoc=len([c for c in chunks if c.get("type") == "adhoc_question"]),
        facts=len([c for c in chunks if c.get("type") == "notable_fact"]),
        updated_questions=len(updated_questions),
    )

    # G-03 + G-06: sufficiency, follow-ups and coverage run in a separate
    # task so they are NOT cancelled when the next batcher window fires.
    # The mapping task (SKL-OIA-04) above is cancellable — it works on a
    # single batch and the next batch supersedes it.  The chain below
    # works on evidence that is already persisted and takes 5-10 s (one LLM
    # call per updated question), which is longer than the 3 s batcher
    # window.  Under the old design _spawn_analysis cancelled the whole
    # task, so sufficiency and follow-ups almost never completed.
    if updated_questions:
        # Monotonic version so a slower earlier chain cannot overwrite a
        # newer evaluation (Copilot review comment #3).
        post_version = analysis_state.get("post_version", 0) + 1
        analysis_state["post_version"] = post_version
        post_task = asyncio.create_task(
            _tolerating_a_closed_socket(
                _run_post_analysis(
                    websocket,
                    session,
                    registry,
                    events,
                    analysis_state,
                    updated_questions,
                    context.tenant_context,
                    version=post_version,
                ),
                what="post_analysis",
                session_id=session.session_id,
            )
        )
        post_tasks: list[asyncio.Task[None]] = analysis_state.get("post_tasks", [])
        post_tasks[:] = [t for t in post_tasks if not t.done()]
        post_tasks.append(post_task)


async def _run_post_analysis(
    websocket: WebSocket,
    session: LiveSessionManager,
    registry: SkillRegistry,
    events: Any,
    analysis_state: dict[str, Any],
    updated_questions: list[str],
    tenant_context: TenantContext,
    version: int = 0,
) -> None:
    """Sufficiency, follow-ups and coverage — the chain after SKL-OIA-04.

    Runs in its own task so it is not cancelled when the next batcher
    window fires (the mapping task above IS cancellable).
    """
    import time as _time

    # If a newer chain was spawned while we were waiting, bail out so
    # an older, slower evaluation does not overwrite newer scores.
    current_pv = analysis_state.get("post_version", 0)
    if version and current_pv > version:
        logger.info(
            "post_analysis_superseded",
            version=version,
            current=current_pv,
            session=session.session_id,
        )
        return

    logger.info(
        "post_analysis_started",
        version=version,
        question_count=len(updated_questions),
        session=session.session_id,
    )

    _suf_t0 = _time.perf_counter()
    await _evaluate_sufficiency(
        websocket,
        session,
        registry,
        events,
        updated_questions,
        tenant_context,
    )
    from app.metrics import record_sufficiency_latency

    record_sufficiency_latency((_time.perf_counter() - _suf_t0) * 1000)

    # Re-check after the LLM call — another chain may have overtaken us.
    if version and analysis_state.get("post_version", 0) > version:
        return

    await _update_coverage(
        websocket, session, events, analysis_state, updated_questions
    )


async def _update_coverage(
    websocket: WebSocket,
    session: LiveSessionManager,
    events: Any,
    analysis_state: dict[str, Any] | None,
    updated_question_ids: list[str],
) -> None:
    """Recompute and emit WF1/WF2/WF3 coverage fractions."""
    try:
        settings = analysis_state.get("settings") if analysis_state else None
        if settings is None:
            from app.core.config import get_settings

            settings = get_settings()
        threshold = settings.COVERAGE_GREEN_THRESHOLD
        questions = await session.get_questions()
        result = compute_coverage(questions, threshold)
        await session.store_coverage(result)
        await _send_coverage(websocket, session, events, result, updated_question_ids)
    except Exception:  # noqa: BLE001
        logger.warning("coverage_update_failed", session_id=session.session_id)


async def _collect_stream(
    registry: SkillRegistry, skill_id: str, context: SkillContext
) -> list[dict[str, Any]]:
    """Collect a skill's streaming output into a list (awaitable for wait_for)."""
    chunks: list[dict[str, Any]] = []
    async for chunk in registry.execute_stream(skill_id, context):
        chunks.append(chunk)
    return chunks


async def _evaluate_sufficiency(
    websocket: WebSocket,
    session: LiveSessionManager,
    registry: SkillRegistry,
    events: Any,
    question_ids: list[str],
    tenant_context: TenantContext,
) -> None:
    """Score sufficiency for each question that received new evidence (G-03).

    Skips questions that are already GREEN (sticky) or manually overridden.
    Captures the question version before scoring; applies the green signal
    only if the version hasn't changed (AC-3 ordering hazard).
    """
    from app.core.config import get_settings as _gs

    cfg = _gs()
    threshold = cfg.SUFFICIENCY_GREEN_THRESHOLD
    _analysis_timeout = cfg.ANALYSIS_TIMEOUT_S

    logger.info(
        "sufficiency_eval_start",
        session=session.session_id,
        question_count=len(question_ids),
    )
    for qid in question_ids:
        entry = await session.get_question_entry(qid)
        if entry is None:
            logger.info("sufficiency_skip", qid=qid, reason="no_entry")
            continue

        if entry.get("status") == "GREEN":
            logger.info("sufficiency_skip", qid=qid, reason="already_green")
            continue
        if entry.get("source") == "manual":
            logger.info("sufficiency_skip", qid=qid, reason="manual")
            continue

        expected_version = entry.get("version", 0)
        evidence_spans = entry.get("evidence", [])

        if not evidence_spans:
            logger.info("sufficiency_skip", qid=qid, reason="no_evidence")
            continue

        logger.info(
            "sufficiency_scoring",
            qid=qid,
            evidence_count=len(evidence_spans),
        )

        suf_context = SkillContext(
            input_prompt="Score answer sufficiency",
            input_context={
                "question": entry.get("text", ""),
                "attached_spans": evidence_spans,
                "target_field": entry.get("target_field", ""),
            },
            tenant_context=tenant_context,
            origin=Origin.INTERNAL,
            config={"sufficiency_green_threshold": threshold},
        )

        try:
            chunks: list[dict[str, Any]] = await asyncio.wait_for(
                _collect_stream(registry, "SKL-OIA-05", suf_context),
                timeout=_analysis_timeout,
            )
        except asyncio.TimeoutError:
            from app.metrics import record_sufficiency_drop

            record_sufficiency_drop()
            logger.warning(
                "sufficiency_timeout",
                session=session.session_id,
                question_id=qid,
            )
            continue
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "sufficiency_failed",
                question_id=qid,
                error=f"{type(exc).__name__}: {exc}",
            )
            continue

        logger.info(
            "sufficiency_result",
            qid=qid,
            chunk_count=len(chunks),
            types=[c.get("type") for c in chunks],
        )
        for chunk in chunks:
            if chunk.get("type") != "sufficiency_result":
                continue

            score = chunk.get("sufficiency_score", 0.0)
            is_green = chunk.get("green", False)
            missing = chunk.get("missing_aspects", [])
            ev_spans = chunk.get("evidence", [])

            logger.info(
                "sufficiency_score_detail",
                qid=qid,
                score=score,
                is_green=is_green,
                evidence_count=len(ev_spans),
                missing=missing[:3],
            )

            if is_green and ev_spans:
                applied = await session.apply_green_signal(
                    qid,
                    score,
                    ev_spans,
                    expected_version,
                )
                if applied:
                    await _send_green_signal(
                        websocket,
                        session,
                        events,
                        qid,
                        score,
                        ev_spans,
                    )
            else:
                await session.update_sufficiency(qid, score, missing)
                if missing:
                    await _generate_followups(
                        websocket,
                        session,
                        registry,
                        events,
                        qid,
                        entry,
                        missing,
                        tenant_context,
                    )


async def _generate_followups(
    websocket: WebSocket,
    session: LiveSessionManager,
    registry: SkillRegistry,
    events: Any,
    question_id: str,
    entry: dict[str, Any],
    missing_aspects: list[str],
    tenant_context: TenantContext,
) -> None:
    """Invoke SKL-OIA-06 to generate follow-up suggestions (G-04)."""
    from app.core.config import get_settings as _gs2

    _analysis_timeout = _gs2().ANALYSIS_TIMEOUT_S
    already_asked = [
        s["text"] if isinstance(s, dict) else str(s)
        for s in entry.get("suggestions", [])
    ]

    fup_context = SkillContext(
        input_prompt="Generate follow-up questions",
        input_context={
            "question": entry.get("text", ""),
            "missing_aspects": missing_aspects,
            "conversation_tone": "professional",
            "already_asked": already_asked,
        },
        tenant_context=tenant_context,
        origin=Origin.INTERNAL,
        config={},
    )

    try:
        chunks: list[dict[str, Any]] = await asyncio.wait_for(
            _collect_stream(registry, "SKL-OIA-06", fup_context),
            timeout=_analysis_timeout,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "followup_timeout",
            session=session.session_id,
            question_id=question_id,
        )
        return
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "followup_failed",
            question_id=question_id,
            error=f"{type(exc).__name__}: {exc}",
        )
        return

    for chunk in chunks:
        if chunk.get("type") != "followup_suggestions":
            continue
        suggestions = chunk.get("suggestions", [])
        if not suggestions:
            continue

        await session.store_followups(question_id, suggestions)

        texts = [s["text"] if isinstance(s, dict) else str(s) for s in suggestions[:3]]
        await _send_followups(
            websocket,
            session,
            events,
            question_id,
            texts,
        )


async def _send_followups(
    websocket: WebSocket,
    session: LiveSessionManager,
    events: Any,
    question_id: str,
    suggestions: list[str],
) -> None:
    """Emit a Followups frame and EVT-105."""
    try:
        seq = await session.next_seq()
        frame = Followups(
            seq=seq,
            question_id=question_id,
            suggestions=suggestions,
        )
        payload = await session.emit(frame)
        await websocket.send_json(payload)
    except Exception:
        logger.warning("followup_send_failed", question_id=question_id)
        return

    if events:
        try:
            await events.emit(
                EventType.FOLLOWUP_SUGGESTED,
                tenant_id=session.tenant_id,
                correlation_id=session.session_id,
                session_id=session.session_id,
                payload={
                    "question_id": question_id,
                    "suggestion_count": len(suggestions),
                },
                outcome="SUCCESS",
            )
        except Exception:
            logger.warning("evt105_emission_failed", question_id=question_id)


async def _send_green_signal(
    websocket: WebSocket,
    session: LiveSessionManager,
    events: Any,
    question_id: str,
    score: float,
    evidence_spans: list[dict[str, Any]],
) -> None:
    """Emit a GreenSignal frame and EVT-104."""
    try:
        seq = await session.next_seq()
        frame = GreenSignal(
            seq=seq,
            question_id=question_id,
            score=score,
            evidence=[
                EvidenceSpan(
                    recording_id=s.get("recording_id", ""),
                    t_start=s.get("t_start", 0.0),
                    t_end=s.get("t_end", 0.0),
                )
                for s in evidence_spans
                if s.get("recording_id")
            ],
        )
        payload = await session.emit(frame)
        await websocket.send_json(payload)
    except Exception:  # noqa: BLE001
        logger.warning("green_signal_send_failed", question_id=question_id)
        return

    if events:
        try:
            await events.emit(
                EventType.SUFFICIENCY_SIGNAL,
                tenant_id=session.tenant_id,
                correlation_id=session.session_id,
                session_id=session.session_id,
                payload={
                    "question_id": question_id,
                    "score": score,
                    "green": True,
                    "evidence_span_count": len(evidence_spans),
                },
                outcome="SUCCESS",
            )
        except Exception:  # noqa: BLE001
            logger.warning("evt104_emission_failed", question_id=question_id)


async def _send_adhoc_detected(
    websocket: WebSocket,
    session: LiveSessionManager,
    events: Any,
    question_id: str,
    text: str,
    workflow_target: WorkflowTarget,
    target_field: str,
) -> None:
    """Emit an AdhocDetected frame and EVT-106."""
    try:
        seq = await session.next_seq()
        frame = AdhocDetected(
            seq=seq,
            question_id=question_id,
            text=text,
            workflow_target=workflow_target,
            target_field=target_field,
        )
        payload = await session.emit(frame)
        await websocket.send_json(payload)
    except Exception:  # noqa: BLE001
        logger.warning("adhoc_detected_send_failed", question_id=question_id)
        return

    if events:
        try:
            await events.emit(
                EventType.MEDIA_CAPTURED_ANALYZED,
                tenant_id=session.tenant_id,
                correlation_id=session.session_id,
                session_id=session.session_id,
                payload={
                    "question_id": question_id,
                    "origin": "ADHOC",
                    "workflow_target": workflow_target,
                    "target_field": target_field,
                },
                outcome="SUCCESS",
            )
        except Exception:  # noqa: BLE001
            logger.warning("evt106_adhoc_emission_failed", question_id=question_id)


async def _send_notable_fact(
    websocket: WebSocket,
    session: LiveSessionManager,
    text: str,
    workflow_target: WorkflowTarget,
) -> None:
    """Emit a NotableFact frame and buffer it for replay."""
    try:
        seq = await session.next_seq()
        frame = NotableFact(
            seq=seq,
            text=text,
            workflow_target=workflow_target,
        )
        payload = await session.emit(frame)
        await websocket.send_json(payload)
    except Exception:  # noqa: BLE001
        logger.warning("notable_fact_send_failed")


async def _send_coverage(
    websocket: WebSocket,
    session: LiveSessionManager,
    events: Any,
    result: Any,
    updated_question_ids: list[str],
) -> None:
    """Emit a Coverage frame and EVT-107."""
    try:
        seq = await session.next_seq()
        frame = Coverage(seq=seq, map=result.as_map())
        payload = await session.emit(frame)
        await websocket.send_json(payload)
    except Exception:  # noqa: BLE001
        logger.warning("coverage_send_failed", session_id=session.session_id)
        return

    if events:
        try:
            await events.emit(
                EventType.COVERAGE_UPDATED,
                tenant_id=session.tenant_id,
                correlation_id=session.session_id,
                session_id=session.session_id,
                payload={
                    "map": result.as_map(),
                    "satisfied": result.satisfied,
                    "delta_question_ids": updated_question_ids,
                },
                outcome="SUCCESS",
            )
        except Exception:  # noqa: BLE001
            logger.warning("evt107_emission_failed")


async def _send_degraded_frame(
    websocket: WebSocket, session: LiveSessionManager, message: str
) -> None:
    """Send the LLM degraded-mode message once (AC-4)."""
    try:
        seq = await session.next_seq()
        err = ErrorFrame(
            seq=seq,
            code="ERR-08",
            message=message,
            recoverable=True,
        )
        payload = await session.emit(err)
        await websocket.send_json(payload)
    except Exception:  # noqa: BLE001
        pass


def _superseded(stt_state: dict[str, Any]) -> bool:
    """Whether the current STT stream task was ended by a newer `start`."""
    ended = stt_state.get("superseded")
    return ended is not None and asyncio.current_task() in ended


async def _end_running_streams(
    queues: dict[int, asyncio.Queue[bytes | None]],
    tasks: dict[int, asyncio.Task[None]],
    stt_state: dict[str, Any],
    *,
    timeout_s: float = 5.0,
) -> None:
    """End every still-running multi-mic STT stream (#748).

    End of audio first, so each stream flushes the finals for audio it was
    already fed; cancel whatever hasn't finished within ``timeout_s``, one
    limit for all of them (this runs on the socket's receive loop). Each is
    marked superseded first, so its ending reports nothing to the browser.
    """
    running = [t for t in tasks.values() if not t.done()]
    ended: weakref.WeakSet[asyncio.Task[Any]] = stt_state.setdefault(
        "superseded", weakref.WeakSet()
    )
    ended.update(running)
    for q in list(queues.values()):
        q.put_nowait(None)
    if not running:
        return
    _, pending = await asyncio.wait(running, timeout=timeout_s)
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _cancel_recovery(stt_state: dict[str, Any]) -> None:
    """Cancel a pending recovery task and clear its slot."""
    recovery = stt_state.get("recovery_task")
    if recovery is not None and not recovery.done():
        recovery.cancel()
        try:
            await recovery
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    stt_state["recovery_task"] = None


async def _handle_control(
    websocket: WebSocket,
    session: Any,
    message: Any,
    *,
    stt_state: dict[str, Any],
    rate_ctx: dict[str, Any] | None = None,
) -> None:
    """Act on one client control frame (§10.2.3).

    ``start`` creates the audio queue and spawns the STT loop.
    ``stop`` sends the sentinel that drains and closes the STT stream.
    ``resume`` replays buffered frames.
    ``mark_question`` is parsed and acknowledged by silence — G-03 gives it
    behaviour.

    Malformed input is ignored, never fatal. A client bug must not end a
    meeting that is otherwise recording fine.
    """
    # Wall clock for the #662 markers below, which are compared against the
    # recording's started_at/stopped_at. Function-local to match the three
    # other `import time as _time` sites in this module.
    import time as _time

    if session is None:
        return
    raw = message.get("text")
    if not raw:
        return

    if rate_ctx is not None:
        from app.logic.rate_limiter import check_rate

        rl_key = rate_ctx["rl_key"]
        rl_limit = rate_ctx["rl_limit"]
        count, exceeded = await check_rate(rate_ctx["redis_client"], rl_key, rl_limit)
        if exceeded:
            from app.events.catalog import EventType
            from app.logic.live_handshake import CLOSE_RATE_LIMITED

            evts = rate_ctx.get("events")
            if evts is not None:
                try:
                    await evts.emit(
                        EventType.AGENT_RATE_LIMITED,
                        tenant_id=rate_ctx["tenant_id"],
                        correlation_id=rate_ctx.get("session_id", ""),
                        session_id=rate_ctx.get("session_id", ""),
                        payload={
                            "user_id": rate_ctx["user_id"],
                            "count": count,
                            "limit": rl_limit,
                        },
                        outcome="BLOCKED",
                    )
                except Exception:  # noqa: BLE001
                    pass
            await websocket.close(
                code=CLOSE_RATE_LIMITED,
                reason=f"control frame rate exceeded: {count}/{rl_limit}/min",
            )
            return

    try:
        frame = json.loads(raw)
    except (TypeError, ValueError):
        logger.info("live_control_unparseable")
        return

    if not isinstance(frame, dict):
        return

    frame_type = frame.get("type")

    if frame_type == ClientFrameType.START.value:
        try:
            start = StartFrame(**frame)
        except ValidationError as invalid:
            bad_origin = any(
                err.get("loc") == ("recorder_origin_s",) for err in invalid.errors()
            )
            if not bad_origin:
                logger.info("live_start_malformed")
                return
            # A broken audio clock must not stop transcription for the whole
            # meeting with nothing on screen: drop the origin and fall back to
            # the wall-clock offset (#738). Anything else wrong still rejects.
            logger.warning("live_start_origin_rejected")
            frame = {k: v for k, v in frame.items() if k != "recorder_origin_s"}
            try:
                start = StartFrame(**frame)
            except ValidationError:
                logger.info("live_start_malformed")
                return

        ignored = sorted(set(frame) - set(StartFrame.model_fields))
        if ignored:
            # Names only, never values: a newer client sent fields this
            # service doesn't know yet. Transcription goes ahead (#738).
            logger.warning("live_start_fields_ignored", fields=ignored[:10])

        # Guard: if STT streams are already running, reject the duplicate
        # start — unless they are all dead (post-resync). In that case tear
        # down the stale entries so a fresh start can proceed.
        existing_sq = stt_state.get("stream_queues")
        existing_aq = stt_state.get("audio_q")
        if existing_sq or existing_aq is not None:
            # Check if all stream tasks are actually done (post-resync).
            all_done = True
            existing_tasks: dict[int, asyncio.Task[None]] = {}
            if existing_sq:
                existing_tasks = stt_state.get("stream_tasks") or {}
                all_done = (
                    all(t.done() for t in existing_tasks.values())
                    if existing_tasks
                    else not existing_sq
                )
            elif existing_aq is not None:
                existing_task = stt_state.get("stt_task")
                all_done = existing_task is not None and existing_task.done()

            if not all_done:
                ended = [i for i, t in existing_tasks.items() if t.done()]
                if not ended:
                    return
                # Multi-mic: one stream ended and asked for a resync, but the
                # browser's restartAudio() restarts every recorder. The
                # others are still being fed the old recorders' audio; end
                # them too, so every stream restarts on the new origin
                # rather than the new start being ignored (#748).
                logger.info(
                    "stt_resync_restarting_running_streams",
                    ended=len(ended),
                    running=len(existing_tasks) - len(ended),
                )
                await _end_running_streams(existing_sq or {}, existing_tasks, stt_state)

            # Stale streams — clean up so the new start can proceed.
            # Preserve the elapsed time so post-resync timestamps stay
            # recording-relative rather than resetting to zero.
            prev_started = stt_state.get("stt_started_at", 0.0)
            if prev_started:
                stt_state["stt_offset_s"] = stt_state.get("stt_offset_s", 0.0) + (
                    _time.monotonic() - prev_started
                )
            logger.info("stt_resync_cleanup", had_stream_queues=bool(existing_sq))
            stt_state["stream_queues"] = None
            stt_state["stream_tasks"] = None
            stt_state["stream_map"] = None
            stt_state["audio_q"] = None
            stt_state["stt_task"] = None

        await _cancel_recovery(stt_state)
        # A new recorder generation: its streams may ask for a resync again.
        stt_state["resync_sent"] = False

        stt: STTAdapter | None = getattr(websocket.app.state, "stt", None)
        stt_configured = stt is not None and getattr(stt, "configured", True)

        stt_state["recording_id"] = start.recording_id
        stt_state["stt_started_at"] = _time.monotonic()
        if start.recorder_origin_s is not None:
            # The browser's audio clock (#738). Unlike the wall-clock sum
            # below it ignores start-up, round trips and stalled tabs, and it
            # survives a reconnect: stt_state is per socket, so the sum
            # restarts at 0 on a new socket while the recorder does not.
            resync_offset = start.recorder_origin_s
            stt_state["stt_offset_s"] = resync_offset
        else:
            resync_offset = stt_state.get("stt_offset_s", 0.0)
        logger.info(
            "stt_offset_applied",
            offset_s=round(resync_offset, 3),
            source=(
                "recorder_origin"
                if start.recorder_origin_s is not None
                else "wall_clock"
            ),
        )

        if start.operator_speaker is not None:
            await session.set_operator_speaker(start.operator_speaker)

        batcher_obj = stt_state.get("batcher")
        if batcher_obj is not None:
            batcher_obj.recording_id = start.recording_id

        if start.streams:
            stream_map: dict[int, StreamDescriptor] = {}
            stream_queues: dict[int, asyncio.Queue[bytes | None]] = {}
            stream_tasks: dict[int, asyncio.Task[None]] = {}

            if stt_configured:
                for sd in start.streams:
                    stream_map[sd.stream_index] = sd
                    q: asyncio.Queue[bytes | None] = asyncio.Queue()
                    stream_queues[sd.stream_index] = q
                    t = asyncio.create_task(
                        _stt_loop(
                            websocket,
                            session,
                            stt,
                            q,
                            codec=start.codec,
                            sample_rate=start.sample_rate,
                            stt_state=stt_state,
                            speaker=sd.stream_index,
                            speaker_name=sd.speaker_name,
                            speaker_role=sd.speaker_role,
                            resync_offset_s=resync_offset,
                        )
                    )
                    idx = sd.stream_index

                    def _on_done(_: Any, _idx: int = idx) -> None:
                        stream_queues.pop(_idx, None)

                    t.add_done_callback(_on_done)
                    stream_tasks[sd.stream_index] = t
            else:
                logger.info("stt_skipped", reason="adapter not configured")

            stt_state["stream_map"] = stream_map
            stt_state["stream_queues"] = stream_queues
            stt_state["stream_tasks"] = stream_tasks

            # #662: the multi-mic path needs the same resume marker as the
            # single-stream one below. Only one of the two branches runs per
            # start, and marking just one would make coverage correct for
            # single-mic meetings and wrong for every multi-mic one.
            if session is not None:
                await session.record_marker("transcript.resumed", at=_time.time())

            # The stream map is no longer mirrored into Redis (#662, item C).
            # Nothing ever read it back: `get_stream_map` had no callers, so
            # this write stored every participant's name in Redis for no
            # reader. The local `stream_map` above is what attributes
            # transcript frames, and a reconnect re-establishes STT by
            # replaying its own `start` frame, which carries the stream
            # descriptors again. If a server-side resume is ever built, it
            # should add the write back together with the read that needs it.

            logger.info(
                "stt_started_multi",
                codec=start.codec,
                sample_rate=start.sample_rate,
                recording_id=start.recording_id,
                stream_count=len(start.streams),
            )
        else:
            audio_q: asyncio.Queue[bytes | None] = asyncio.Queue()
            task = asyncio.create_task(
                _stt_loop(
                    websocket,
                    session,
                    stt,
                    audio_q,
                    codec=start.codec,
                    sample_rate=start.sample_rate,
                    stt_state=stt_state,
                    resync_offset_s=resync_offset,
                )
            )
            stt_state["audio_q"] = audio_q
            stt_state["stt_task"] = task
            task.add_done_callback(lambda _: stt_state.update(audio_q=None))
            # #662: transcription is live from here. On a reconnect this is
            # what closes the gap opened by the `interrupted` marker; on a
            # first start it is a resume with nothing to resume, which
            # coverage ignores. Review of #673 found this write missing
            # altogether, so an interruption's gap always ran to the end of
            # the recording even when STT came straight back.
            await session.record_marker("transcript.resumed", at=_time.time())
            logger.info(
                "stt_started",
                codec=start.codec,
                sample_rate=start.sample_rate,
                recording_id=start.recording_id,
            )

        # Spawn T2/T3 background tasks for transcript processing.
        _t2 = stt_state.get("t2_cleaner")
        _t3 = stt_state.get("t3_generator")
        if _t2 and _t3 and not stt_state.get("t2_task"):
            cancel_ev = asyncio.Event()
            stt_state["t2t3_cancel"] = cancel_ev
            stt_state["t2_task"] = asyncio.create_task(
                _t2.run(cancel_ev), name=f"t2-clean-{session.session_id}"
            )
            stt_state["t3_task"] = asyncio.create_task(
                _t3.run(cancel_ev), name=f"t3-desc-{session.session_id}"
            )
            logger.info("t2t3_started", session_id=session.session_id)
        return

    if frame_type == ClientFrameType.STOP.value:
        await _cancel_recovery(stt_state)
        # The recording is over: its timeline must not carry into the next one
        # on this socket, which a legacy `start` would otherwise inherit (#738).
        stt_state["stt_offset_s"] = 0.0
        stt_state["stt_started_at"] = 0.0

        stop_queues: dict[int, asyncio.Queue[bytes | None]] | None = stt_state.get(
            "stream_queues"
        )
        if stop_queues:
            for sq in stop_queues.values():
                sq.put_nowait(None)
            stop_tasks: dict[int, asyncio.Task[None]] = stt_state.get(
                "stream_tasks", {}
            )
            for st in stop_tasks.values():
                if st is not None and not st.done():
                    try:
                        await asyncio.wait_for(st, timeout=5.0)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        st.cancel()
                        try:
                            await st
                        except (asyncio.CancelledError, Exception):  # noqa: BLE001
                            pass
            stt_state["stream_queues"] = None
            stt_state["stream_tasks"] = None
            stt_state["stream_map"] = None
        else:
            pending_q = stt_state.get("audio_q")
            if pending_q is not None:
                pending_q.put_nowait(None)
                stt_state["audio_q"] = None
                pending_task = stt_state.get("stt_task")
                if pending_task is not None and not pending_task.done():
                    try:
                        await asyncio.wait_for(pending_task, timeout=5.0)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        pending_task.cancel()
                        try:
                            await pending_task
                        except (asyncio.CancelledError, Exception):  # noqa: BLE001
                            pass
                stt_state["stt_task"] = None

        # #662: the positive evidence that completeness rests on.
        #
        # Without a marker for the clean ending, "no markers" would be the
        # same observation for a session that finished normally and one whose
        # marker writes failed, and coverage would have to guess. It guesses
        # neither: this is what lets it answer `complete`, and its absence is
        # what makes it answer "not assessed" instead of inventing one.
        if session is not None:
            await session.record_marker("transcript.stopped", at=_time.time())

        # Finalize T2/T3 transcript processing.
        _cancel_ev = stt_state.get("t2t3_cancel")
        if _cancel_ev is not None:
            _cancel_ev.set()
        _t2c = stt_state.get("t2_cleaner")
        _t3g = stt_state.get("t3_generator")
        from app.core.config import get_settings as _gs_fin

        _fin_timeout = getattr(_gs_fin(), "FINALIZE_TIMEOUT_S", 30)
        if _t2c:
            try:
                await asyncio.wait_for(_t2c.finalize(), timeout=_fin_timeout)
            except Exception:  # noqa: BLE001
                logger.warning("t2_finalize_timeout", session_id=session.session_id)
        if _t3g:
            try:
                await asyncio.wait_for(_t3g.finalize(), timeout=_fin_timeout)
            except Exception:  # noqa: BLE001
                logger.warning("t3_finalize_timeout", session_id=session.session_id)
        _t2t = stt_state.get("t2_task")
        _t3t = stt_state.get("t3_task")
        if _t2t or _t3t:
            tasks_to_wait = [t for t in (_t2t, _t3t) if t]
            await asyncio.wait_for(
                asyncio.gather(*tasks_to_wait, return_exceptions=True),
                timeout=5.0,
            )
        stt_state["t2_task"] = None
        stt_state["t3_task"] = None
        stt_state["t2t3_cancel"] = None

        logger.info("stt_stopped")
        return

    if frame_type == ClientFrameType.MARK_QUESTION.value:
        try:
            mark = MarkQuestionFrame(**frame)
        except ValidationError:
            logger.info("live_mark_question_malformed")
            return
        await session.mark_question(mark.question_id, mark.action)
        logger.info(
            "mark_question_stored",
            question_id=mark.question_id,
            action=mark.action,
        )
        events = getattr(websocket.app.state, "events", None)
        await _update_coverage(websocket, session, events, None, [mark.question_id])
        return

    if frame_type == ClientFrameType.MARK_FOLLOWUP_ASKED.value:
        try:
            mfa = MarkFollowupAskedFrame(**frame)
        except ValidationError:
            logger.info("live_mark_followup_malformed")
            return
        ok = await session.mark_followup_asked(mfa.question_id, mfa.suggestion_index)
        if ok:
            logger.info(
                "followup_accepted",
                question_id=mfa.question_id,
                suggestion_index=mfa.suggestion_index,
            )
            events = getattr(websocket.app.state, "events", None)
            if events:
                try:
                    await events.emit(
                        EventType.FOLLOWUP_SUGGESTED,
                        tenant_id=session.tenant_id,
                        correlation_id=session.session_id,
                        session_id=session.session_id,
                        payload={
                            "question_id": mfa.question_id,
                            "suggestion_index": mfa.suggestion_index,
                            "accepted": True,
                        },
                        outcome="SUCCESS",
                    )
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "evt105_acceptance_failed",
                        question_id=mfa.question_id,
                    )
        return

    if frame_type == ClientFrameType.RESUME.value:
        try:
            resume = ResumeFrame(**frame)
        except ValidationError:
            logger.info("live_resume_malformed")
            return

        frames, resync = await session.replay_after(resume.last_seq)
        if resync is not None:
            await websocket.send_json(resync.model_dump(mode="json"))
            return

        for replayed in frames:
            await websocket.send_json(replayed)
        return

    if frame_type == ClientFrameType.CAPTURE_MEDIA.value:
        try:
            capture = CaptureMediaFrame(**frame)
        except ValidationError:
            logger.info("live_capture_media_malformed")
            return

        asyncio.create_task(
            _process_captured_media(websocket, session, capture, stt_state)
        )
        return


async def _process_captured_media(
    websocket: WebSocket,
    session: Any,
    capture: CaptureMediaFrame,
    stt_state: dict[str, Any],
) -> None:
    """Run SKL-OIA-07 and send MEDIA_ANALYZED to the client."""
    from app.skills.models import (
        Origin,
        SkillContext,
        TenantContext as SkillTenantContext,
    )

    registry = getattr(websocket.app.state, "skill_registry", None)
    if registry is None:
        logger.warning("skill_registry_not_available")
        return

    redis = getattr(websocket.app.state, "redis", None)
    redis_pool = redis.pool if redis else None
    events = getattr(websocket.app.state, "events", None)

    tenant_id = session.tenant_id
    asset_id = capture.media_id

    context = SkillContext(
        input_prompt="",
        tenant_context=SkillTenantContext(
            tenant_id=tenant_id,
            session_id=session.session_id,
            role="OWNER",
        ),
        input_context={
            "media_id": capture.media_id,
            "gcs_uri": capture.gcs_uri,
            "usage_tag": capture.usage_tag,
            "mime_type": capture.mime_type,
            "asset_id": asset_id,
            "redis": redis_pool,
            "events": events,
        },
        origin=Origin.INTERNAL,
    )

    try:
        result = await registry.execute("SKL-OIA-07", context)
        output = result.output

        seq = await session.next_seq()
        frame = MediaAnalyzed(
            seq=seq,
            media_id=output.get("media_id", capture.media_id),
            ocr_confidence=output.get("ocr_confidence", 0.0),
            retake_suggested=output.get("retake_suggested", True),
            doc_type=output.get("doc_type", "other"),
            sensitivity_class=output.get("sensitivity_class", "GENERAL"),
        )
        await websocket.send_json(frame.model_dump(mode="json"))
        await session.buffer_frame(frame.model_dump(mode="json"))

    except Exception:
        logger.exception("captured_media_processing_failed")


async def _hold(
    websocket: WebSocket,
    verdict: Handshake,
    lock: LiveLock | None,
    backend: Any,
    session_id: str,
    ticket: str,
    precheck_data: dict[str, Any] | None = None,
) -> None:
    """Keep the socket open while it remains authorised.

    Two things can end a live meeting from the server side, and NFR-SEC-02
    insists neither waits for traffic: the authorisation expiring, and consent
    being revoked. "A token that expires mid-session closes the socket with
    4401, **not at the next message boundary**" — an idle socket is exactly
    the case that matters, because a meeting where nobody is speaking still
    holds a connection.

    One poll covers both, and refreshes the lock on the same tick. Three
    timers would be three things to get wrong.
    """
    # Injected through app.state, like `backend` and `redis`. A test that had
    # to wait a real thirty seconds per iteration is a test nobody runs, and
    # patching the module constant would leave the production path untested.
    poll_s = float(getattr(websocket.app.state, "live_poll_s", REFRESH_S))

    redis_manager = getattr(websocket.app.state, "redis", None)
    session = (
        LiveSessionManager(
            redis=redis_manager,
            tenant_id=verdict.tenant_id,
            session_id=session_id,
        )
        if redis_manager is not None
        else None
    )

    from app.metrics import WS_SESSIONS_ACTIVE

    WS_SESSIONS_ACTIVE.inc()

    allowlist = [t for t in [verdict.company_name] if t]
    if session is not None and allowlist:
        try:
            await session.set_allowlist(allowlist)
        except Exception:  # noqa: BLE001
            logger.warning("set_allowlist_failed")

    # G-02: store approved questions from precheck for analysis mapping
    questions = []
    if precheck_data and precheck_data.get("questions"):
        questions = precheck_data["questions"]
    if session is not None and questions:
        try:
            await session.set_questions(questions)
        except Exception:  # noqa: BLE001
            logger.warning("set_questions_failed")
        try:
            _events = getattr(websocket.app.state, "events", None)
            await _update_coverage(websocket, session, _events, None, [])
        except Exception:  # noqa: BLE001
            logger.warning("initial_coverage_failed")

    # L-01: resolve and pin prompt versions at LIVE session start.
    loader = getattr(websocket.app.state, "prompt_loader", None)
    if loader is not None and redis_manager is not None:
        from app.prompts.mapping import LIVE_PROMPTS

        try:
            resolved, degraded = await loader.resolve_for_session(
                LIVE_PROMPTS, verdict.tenant_id
            )
            prompt_versions = {pid: r.version for pid, r in resolved.items()}
            keys = redis_manager.keys_for(verdict.tenant_id)
            import json as _json

            await redis_manager.client.hset(
                keys.session(session_id),
                "prompt_versions",
                _json.dumps(prompt_versions),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "live_prompt_resolution_failed",
                session_id=session_id,
                error=f"{type(exc).__name__}: {exc}",
            )

    # G-02: batcher and analysis state
    from app.core.config import get_settings

    cfg = get_settings()
    batcher = SegmentBatcher(
        window_s=cfg.BATCH_WINDOW_S,
        min_duration_s=cfg.BATCH_MIN_DURATION_S,
    )

    skill_registry: SkillRegistry | None = getattr(
        websocket.app.state, "skill_registry", None
    )
    events = getattr(websocket.app.state, "events", None)
    breaker_registry: BreakerRegistry | None = getattr(
        websocket.app.state, "breakers", None
    )

    analysis_state: dict[str, Any] = {
        "skill_registry": skill_registry,
        "events": events,
        "breakers": breaker_registry,
        "task": None,
        "post_tasks": [],
        "degraded_sent": False,
    }

    # T2/T3 transcript processing
    from app.logic.transcript_cleaner import TranscriptCleaner
    from app.logic.description_generator import DescriptionGenerator

    llm_provider = getattr(websocket.app.state, "llm", None)
    storage_provider = getattr(websocket.app.state, "storage", None)
    t_keys = redis_manager.keys_for(verdict.tenant_id) if redis_manager else None

    async def _send_ws_frame(frame: dict[str, Any]) -> None:
        try:
            seq = await session.next_seq() if session else 0
            frame["seq"] = seq
            await websocket.send_json(frame)
        except Exception:  # noqa: BLE001
            pass

    t2_cleaner: TranscriptCleaner | None = None
    t3_generator: DescriptionGenerator | None = None
    if redis_manager and t_keys and llm_provider and storage_provider:
        t2_cleaner = TranscriptCleaner(
            redis=redis_manager,
            keys=t_keys,
            session_id=session_id,
            llm=llm_provider,
            storage=storage_provider,
            settings=cfg,
            send_ws=_send_ws_frame,
        )
        t3_generator = DescriptionGenerator(
            redis=redis_manager,
            keys=t_keys,
            session_id=session_id,
            llm=llm_provider,
            storage=storage_provider,
            settings=cfg,
            send_ws=_send_ws_frame,
        )

    stt_state: dict[str, Any] = {
        "audio_q": None,
        "stt_task": None,
        "recovery_task": None,
        "allowlist": allowlist,
        "batcher": batcher,
        "analysis_state": analysis_state,
        "t2_cleaner": t2_cleaner,
        "t3_generator": t3_generator,
        "t2_task": None,
        "t3_task": None,
        "t2t3_cancel": None,
    }

    rate_ctx: dict[str, Any] | None = None
    if redis_manager is not None and verdict.user_id:
        rl_keys = redis_manager.keys_for(verdict.tenant_id)
        rate_ctx = {
            "redis_client": redis_manager.client,
            "rl_key": rl_keys.ratelimit(verdict.user_id),
            "rl_limit": cfg.RATE_LIMIT_PREP_PER_MIN,
            "tenant_id": verdict.tenant_id,
            "user_id": verdict.user_id,
            "session_id": session_id,
            "events": events,
        }
    _breaker_cb = None
    _breaker_ref = None
    if breaker_registry and events:
        _breaker_ref = breaker_registry.get("stt")

        def _on_breaker_change(dep: str, old: State, new: State) -> None:
            if new is State.OPEN:
                event_type = EventType.AGENT_CIRCUIT_OPENED
            elif new is State.CLOSED:
                event_type = EventType.AGENT_CIRCUIT_CLOSED
            else:
                return
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(
                    events.emit(
                        event_type,
                        tenant_id=verdict.tenant_id,
                        correlation_id=session_id,
                        session_id=session_id,
                        payload={
                            "dependency": dep,
                            "from_state": old.value,
                            "to_state": new.value,
                        },
                        outcome="DEGRADED" if new is State.OPEN else "SUCCESS",
                    )
                )
            except Exception:  # noqa: BLE001
                pass

        _breaker_cb = _on_breaker_change
        _breaker_ref.add_on_state_change(_breaker_cb)

    import time as _time

    _SLOW_CHECK_INTERVAL = float(
        getattr(websocket.app.state, "live_slow_check_s", 10.0)
    )
    _last_slow_check = 0.0
    _consent_unreachable_streak = 0
    _MAX_UNREACHABLE_BEFORE_CLOSE = int(
        getattr(websocket.app.state, "live_consent_grace", 3)
    )

    try:
        while True:
            now = _time.monotonic()
            if now - _last_slow_check >= _SLOW_CHECK_INTERVAL:
                _last_slow_check = now

                if session is not None:
                    try:
                        await session.write_heartbeat()
                    except Exception:  # noqa: BLE001
                        pass

                if expired(verdict.valid_until):
                    await websocket.close(
                        code=CLOSE_UNAUTHORIZED,
                        reason="Session authorisation expired.",
                    )
                    return

                if lock is not None and not await lock.refresh():
                    await websocket.close(
                        code=CLOSE_CONFLICT,
                        reason="Another socket took over this session.",
                    )
                    return

                state = await fetch_consent_state(
                    backend,
                    tenant_id=verdict.tenant_id,
                    session_id=session_id,
                )
                refusal = consent_verdict(state)
                if refusal.blocked:
                    if not state.reachable:
                        _consent_unreachable_streak += 1
                        if _consent_unreachable_streak < _MAX_UNREACHABLE_BEFORE_CLOSE:
                            logger.warning(
                                "consent_check_unreachable",
                                streak=_consent_unreachable_streak,
                                max=_MAX_UNREACHABLE_BEFORE_CLOSE,
                                session_id=session_id,
                            )
                            # Fail-closed: pause STT while consent is
                            # unverifiable so no speech is processed during
                            # the grace window.
                            _pause_q = stt_state.get("audio_q")
                            if _pause_q is not None:
                                _pause_q.put_nowait(None)
                                stt_state["audio_q"] = None
                            _pause_sq = stt_state.get("stream_queues")
                            if _pause_sq:
                                for _q in _pause_sq.values():
                                    _q.put_nowait(None)
                                stt_state["stream_queues"] = {}
                            continue
                    await websocket.close(
                        code=CLOSE_FORBIDDEN, reason=refusal.detail[:120]
                    )
                    return
                _consent_unreachable_streak = 0

            # G-02: check batcher timer on each poll cycle
            timer_batch = batcher.check_timer()
            if timer_batch is not None and session is not None:
                _spawn_analysis(websocket, session, timer_batch, analysis_state)

            try:
                message = await asyncio.wait_for(websocket.receive(), timeout=poll_s)
            except asyncio.TimeoutError:
                continue
            except (WebSocketDisconnect, RuntimeError):
                return

            if message.get("type") == "websocket.disconnect":
                return

            # Binary audio → STT queue(s) (F-05, O-03)
            raw_bytes = message.get("bytes")
            if raw_bytes:
                stream_queues = stt_state.get("stream_queues")
                if stream_queues:
                    if len(raw_bytes) > 1:
                        stream_idx = raw_bytes[0]
                        q = stream_queues.get(stream_idx)
                        if q is not None:
                            q.put_nowait(raw_bytes[1:])
                    continue
                elif stt_state.get("audio_q") is not None:
                    stt_state["audio_q"].put_nowait(raw_bytes)
                    continue

            try:
                await _handle_control(
                    websocket,
                    session,
                    message,
                    stt_state=stt_state,
                    rate_ctx=rate_ctx,
                )
            except RuntimeError as exc:
                # The peer went away mid-handling (#680).
                #
                # This loop already treats a closed socket as "stop looping"
                # around `receive()`, but not around the handling, and
                # `_handle_control` replies to several frames -- a `start`
                # sends a resync. A close landing between the receive and the
                # reply made Starlette raise, which escaped `_hold` and the
                # endpoint entirely. Under TestClient that surfaced in
                # whichever test next touched a socket, so it read as
                # unrelated flakiness rather than as this race.
                if "close message has been sent" not in str(exc):
                    raise
                return
    finally:
        WS_SESSIONS_ACTIVE.dec()

        # #662: record the interruption FIRST, before anything else awaits.
        #
        # A client-initiated close cancels this task, and the cancellation
        # escapes the `finally` through a block whose `except Exception`
        # cannot catch it -- CancelledError is a BaseException. Everything
        # after that point was simply skipped, which is why the marker, once
        # written at the end, never landed.
        #
        # Deliberately not more precise than the evidence: *which* await the
        # cancellation lands on is timing-dependent. Two traces of this same
        # teardown stopped at different points, and an earlier version of this
        # comment asserted one of them as the mechanism. What holds either way
        # is that work placed late in this block is not guaranteed to run, so
        # anything that must happen goes first.
        #
        # `was_transcribing` is still read before the queues below are nulled,
        # which is what it depends on.
        def _still_live(value: Any) -> bool:
            """Is this piece of STT state actually in flight?

            Presence is not liveness, and the difference showed up in review.
            `_stt_loop`'s done-callback nulls `audio_q` but leaves the finished
            Task in `stt_state`, and the `stop` handler only nulls `stt_task`
            inside `if pending_q is not None`, so a stream that ended before
            the operator pressed stop left a completed Task behind. Reading
            that as "transcribing" put a `transcript.interrupted` on a cleanly
            stopped meeting -- the cries-wolf failure `compute_transcript_
            coverage` exists to avoid. The multi-stream path does the same with
            a dict the per-task callback empties: `{} is not None` is True.
            """
            if value is None:
                return False
            if isinstance(value, asyncio.Task):
                return not value.done()
            if isinstance(value, dict):
                return any(
                    not t.done() for t in value.values() if isinstance(t, asyncio.Task)
                ) or bool(
                    [v for v in value.values() if not isinstance(v, asyncio.Task)]
                )
            return True

        was_transcribing = any(
            _still_live(stt_state.get(key))
            for key in ("audio_q", "stream_queues", "stt_task", "stream_tasks")
        )
        if was_transcribing and session is not None:
            # Hold a reference: a bare `shield` leaves the write with nothing
            # awaiting it, so on an instance shutdown (Cloud Run scale-down,
            # SIGTERM -- a common cause of this very event) the loop stops
            # before it lands and the marker is lost with no log at all,
            # because `record_marker`'s own ERROR never runs either.
            marker_write = asyncio.ensure_future(
                session.record_marker(
                    "transcript.interrupted",
                    # Wall clock: these are compared against the segments'
                    # absolute t_start/t_end and the recording's window.
                    at=_time.time(),
                    reason="socket_closed",
                )
            )
            await _await_shielded_teardown_write(
                marker_write,
                what="interruption_marker",
                session_id=getattr(session, "session_id", ""),
                # Accurate about the worse case, per #685 review.
                # `compute_transcript_coverage` only reports "not assessed"
                # when there are no markers at all; if an earlier stop wrote
                # `transcript.stopped` and this interruption is lost, it
                # reports complete=True -- a false claim of completeness
                # about a truncated transcript, which is worse.
                detail="the interruption marker was not recorded; coverage "
                "for this recording may claim completeness it cannot support",
            )

        # Give the live slot back now, not at the end.
        #
        # The outer `finally` releases it too, and that is still the backstop,
        # but it only runs once this teardown has finished -- which includes
        # waiting out the analysis flush. A socket that has gone is not a live
        # meeting, so holding the company's only slot while we tidy up means
        # the operator who dropped is refused when they reconnect, told that
        # another socket is already live (#680). Release is a single atomic
        # compare-and-delete, so doing it here and again below is harmless.
        if lock is not None:
            await _await_shielded_teardown_write(
                asyncio.ensure_future(lock.release()),
                what="lock_release_early",
                session_id=session_id,
                detail="the early live-lock release was not recorded; the "
                "outer release in the endpoint is the backstop",
            )

        # The STT teardown runs HERE, before anything that can be cut short.
        #
        # Review of #679 found it stranded: it sat after the L-03 block, whose
        # `except Exception` cannot catch CancelledError, so on a dropped
        # socket the cancellation escaped the `finally` and none of this ran.
        # Every dropped socket then leaked an asyncio task and a live, billed
        # STT stream for the life of the process, with `_stt_loop` parked for
        # ever on `audio_q.get()` and `recovery_task` still probing.
        #
        # Which await the cancellation lands on is timing-dependent -- two
        # traces of the same teardown stopped at different points -- so the fix
        # is not to guard one call but to do the work that must happen where
        # nothing has had a chance to raise yet.
        audio_q = stt_state.get("audio_q")
        if audio_q is not None:
            audio_q.put_nowait(None)
        cleanup_stream_queues = stt_state.get("stream_queues")
        if cleanup_stream_queues:
            for sq in cleanup_stream_queues.values():
                sq.put_nowait(None)
        cleanup_stream_tasks = stt_state.get("stream_tasks") or {}
        for st in cleanup_stream_tasks.values():
            if st is not None and not st.done():
                st.cancel()
                try:
                    await st
                except asyncio.CancelledError:
                    pass
        for key in ("stt_task", "recovery_task"):
            task = stt_state.get(key)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        # T2/T3 cleanup on disconnect.
        _dc_cancel = stt_state.get("t2t3_cancel")
        if _dc_cancel is not None:
            _dc_cancel.set()
        for key in ("t2_task", "t3_task"):
            task = stt_state.get(key)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        _dc_t2 = stt_state.get("t2_cleaner")
        _dc_t3 = stt_state.get("t3_generator")
        if _dc_t2:
            try:
                await asyncio.wait_for(_dc_t2.finalize(), timeout=10.0)
            except Exception:  # noqa: BLE001
                pass
        if _dc_t3:
            try:
                await asyncio.wait_for(_dc_t3.finalize(), timeout=10.0)
            except Exception:  # noqa: BLE001
                pass

        if _breaker_ref is not None and _breaker_cb is not None:
            _breaker_ref.remove_on_state_change(_breaker_cb)

        # G-02: flush remaining segments; let the final analysis finish
        final_batch = batcher.flush()
        if final_batch is not None and session is not None:
            _spawn_analysis(websocket, session, final_batch, analysis_state)

        analysis_task = analysis_state.get("task")
        if analysis_task is not None and not analysis_task.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(analysis_task),
                    timeout=get_settings().ANALYSIS_TIMEOUT_S,
                )
            except (
                asyncio.TimeoutError,
                asyncio.CancelledError,
                Exception,
            ):  # noqa: BLE001
                analysis_task.cancel()
                try:
                    await analysis_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

        post_tasks = [t for t in analysis_state.get("post_tasks", []) if not t.done()]
        if post_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*post_tasks, return_exceptions=True),
                    timeout=get_settings().ANALYSIS_TIMEOUT_S,
                )
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                for t in post_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*post_tasks, return_exceptions=True)

        # L-03: persist prompt versions to Django at LIVE session end.
        if backend is not None and redis_manager is not None:
            try:
                keys = redis_manager.keys_for(verdict.tenant_id)
                raw_pv = await redis_manager.client.hget(
                    keys.session(session_id), "prompt_versions"
                )
                if raw_pv:
                    import json as _json

                    pv = _json.loads(raw_pv)
                    if isinstance(pv, dict) and pv:
                        await backend.persist_prompt_versions(
                            tenant_id=verdict.tenant_id,
                            session_id=session_id,
                            prompt_versions=pv,
                        )
            except BaseException:  # noqa: BLE001
                # BaseException, not Exception: CancelledError is not an
                # Exception, and letting it escape here is what stranded the
                # STT teardown until it moved above.
                logger.warning("live_prompt_versions_persist_failed")
