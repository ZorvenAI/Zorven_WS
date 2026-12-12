"""FastAPI application, lifespan and dependency wiring.

Configuration is resolved at import time. A missing required variable raises a
Pydantic validation error here — before the server binds a port — so a
misconfigured deploy fails loudly at rollout rather than quietly at the first
meeting (A-05 AC-2).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI

from app.api.routes import router
from app.api.ws import router as ws_router
from app.cache.redis_manager import RedisManager
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.core.telemetry import TraceContextMiddleware, configure_telemetry
from app.events.emitter import EventEmitter
from app.messaging.consumer import CommandConsumer
from app.logic.prep_executor import PrepExecutor
from app.messaging.producer import KafkaProducer
from app.providers.llm import LLMProvider
from app.providers.ocr import OCRProvider
from app.providers.vision import VisionProvider
from app.circuit_breaker.breaker import BreakerRegistry
from app.logic.watchdog import watchdog_loop
from app.metrics import record_circuit_state
from app.providers.stt import FakeSTTAdapter, GoogleSTTAdapter
from app.providers.tavily import TavilyProvider
from app.services.backend_client import BackendClient
from app.skills.registry import SkillRegistry
from app.messaging.provision import provision, verify

settings = get_settings()
configure_logging(settings.LOG_LEVEL, cache_loggers=settings.LOG_CACHE)
configure_telemetry(settings.OTEL_EXPORTER_ENDPOINT)
logger = get_logger(__name__)


def _register_all_rules(chain: Any, s: Any) -> None:
    """M-01: register all 24 guardrail rules on one chain."""
    from app.logic.guardrails import Layer
    from app.skills.redact_pii import _ensure_engines, ig04_redact
    from app.logic.consent_gate import ConsentState, as_rule as consent_as_rule
    from app.logic.live_gate import LiveVerdict, as_rule as live_as_rule
    from app.logic.green_signal_integrity import og06_green_signal_integrity
    from app.logic.grounding import ground_output
    from app.logic.output_guardrails import (
        og02_egress_redact,
        og03_confidence_gate,
        og04_sampled_judge,
        og05_tenant_isolation,
    )
    from app.logic.input_guardrails import (
        ig01_prompt_injection,
        ig02_scam_filter,
        ig03_scope_filter,
        ig05_tenant_context,
        ig06_input_size,
        ig07_rate_limit,
        ig09_brand_identity,
    )
    from app.logic.process_guardrails import (
        pg01_plan_required,
        pg02_skill_allowlist,
        pg03_rbac,
        pg04_write_scope,
        pg05_prompt_pinning,
        pg06_field_protection,
        pg07_budget_guard,
    )
    from app.logic.pg08 import pg08_sensitive_media

    _ensure_engines()

    # IG layer
    chain.register(Layer.INPUT, "IG-01", ig01_prompt_injection)
    chain.register(Layer.INPUT, "IG-02", ig02_scam_filter)
    chain.register(Layer.INPUT, "IG-03", ig03_scope_filter)
    chain.register(Layer.INPUT, "IG-04", ig04_redact)
    chain.register(Layer.INPUT, "IG-05", ig05_tenant_context)
    chain.register(Layer.INPUT, "IG-06", ig06_input_size)
    chain.register(Layer.INPUT, "IG-07", ig07_rate_limit)
    chain.register(
        Layer.INPUT,
        "IG-08",
        consent_as_rule(ConsentState(present=True, active=True)),
    )
    chain.register(Layer.INPUT, "IG-09", ig09_brand_identity)
    chain.register(
        Layer.INPUT,
        "IG-10",
        live_as_rule(LiveVerdict(allowed=True)),
    )

    # PG layer
    chain.register(Layer.PROCESS, "PG-01", pg01_plan_required)
    chain.register(Layer.PROCESS, "PG-02", pg02_skill_allowlist)
    chain.register(Layer.PROCESS, "PG-03", pg03_rbac)
    chain.register(Layer.PROCESS, "PG-04", pg04_write_scope)
    chain.register(Layer.PROCESS, "PG-05", pg05_prompt_pinning)
    chain.register(Layer.PROCESS, "PG-06", pg06_field_protection)
    chain.register(Layer.PROCESS, "PG-07", pg07_budget_guard)
    chain.register(Layer.PROCESS, "PG-08", pg08_sensitive_media)

    # OG layer
    chain.register(Layer.OUTPUT, "OG-01", ground_output)
    chain.register(Layer.OUTPUT, "OG-02", og02_egress_redact)
    chain.register(Layer.OUTPUT, "OG-03", og03_confidence_gate)
    chain.register(Layer.OUTPUT, "OG-04", og04_sampled_judge)
    chain.register(Layer.OUTPUT, "OG-05", og05_tenant_isolation)
    chain.register(Layer.OUTPUT, "OG-06", og06_green_signal_integrity)

    chain._ig_budget_ms = s.IG_BUDGET_MS
    chain._og_budget_ms = s.OG_BUDGET_MS


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open connections on startup, close them on shutdown.

    Startup does not abort when a dependency is down. The health probe is the
    place where that is reported — a service that refuses to start cannot tell
    anyone *why* it is unhealthy, and Cloud Run would restart-loop it.
    """
    app.state.settings = settings
    app.state.redis = RedisManager(settings)
    app.state.kafka = KafkaProducer(settings)

    await app.state.redis.connect()
    try:
        await app.state.kafka.start()
    except Exception as exc:  # noqa: BLE001 — reported via /health
        logger.warning("kafka_start_failed", error=str(exc))

    # AC-1: provision the fleet topics and prove they are reachable. This runs
    # BEFORE the consumer subscribes and before the emitter can publish:
    # either would trigger Kafka's auto-create first, and an auto-created
    # topic takes the broker's default retention rather than the §13.1 value.
    # Skipped entirely where no broker is configured, which is production.
    if settings.kafka_enabled:
        try:
            report = await provision(settings.KAFKA_BOOTSTRAP_SERVERS)
            reachable, missing = await verify(settings.KAFKA_BOOTSTRAP_SERVERS)
            logger.info(
                "kafka_topics_ready",
                created=report.created,
                existing=report.existing,
                reconciled=report.reconciled,
                reachable=reachable,
                missing=missing,
            )
        except Exception as exc:  # noqa: BLE001 — reported via /health
            logger.warning("kafka_topic_provisioning_failed", error=str(exc))

    # F-06 / M-04: shared breaker registry — constructed FIRST so every
    # client and provider receives the same breaker instances, and M-04
    # callbacks observe the real state across all callers.
    app.state.breakers = BreakerRegistry()

    # Phase B: backend write outbox — buffers writes while the breaker is open,
    # drains on recovery. Created before BackendClient so the client can use it.
    from app.cache.outbox import OutboxWriter, register_outbox_drain
    from app.events.catalog import EventType

    async def _emit_overflow(tenant_id: str, dropped: int) -> None:
        if hasattr(app.state, "events") and app.state.events is not None:
            import uuid

            try:
                tid = uuid.UUID(tenant_id) if tenant_id else uuid.uuid4()
            except ValueError:
                tid = uuid.uuid4()
            await app.state.events.emit(
                EventType.AGENT_OUTBOX_OVERFLOW,
                tenant_id=tid,
                correlation_id=f"outbox-overflow-{tenant_id}",
                payload={"tenant_id": tenant_id, "dropped": dropped},
            )

    app.state.outbox = OutboxWriter(
        app.state.redis,
        on_overflow=_emit_overflow,
    )

    # C-02. Built once: loading the registry parses YAML and imports sixteen
    # modules, which is startup work rather than per-request work. The
    # providers are constructed here so a missing key is visible at boot in
    # the logs rather than on the first operator's turn.
    app.state.backend = BackendClient(
        settings.BACKEND_BASE_URL,
        settings.SERVICE_TOKEN,
        breaker=app.state.breakers.get("backend"),
        outbox=app.state.outbox,
    )

    # J-01: PROCESS mode executor. Shares the BackendClient and Redis.
    from app.cache.idempotency import IdempotencyGuard
    from app.logic.process_executor import ProcessExecutor

    app.state.guard = IdempotencyGuard(app.state.redis)
    app.state.process_executor = ProcessExecutor(
        app.state.redis,
        backend=app.state.backend,
        settings=settings,
        llm=LLMProvider(settings.GEMINI_KEY, breaker=app.state.breakers.get("llm")),
        kafka=app.state.kafka,
        events=None,  # wired below after EventEmitter is created
        guard=app.state.guard,
    )

    app.state.prep = PrepExecutor(
        app.state.redis,
        tavily=TavilyProvider(
            settings.TAVILY_API_KEY, breaker=app.state.breakers.get("tavily")
        ),
        llm=LLMProvider(settings.GEMINI_KEY, breaker=app.state.breakers.get("llm")),
        backend=app.state.backend,
    )
    if not settings.TAVILY_API_KEY:
        logger.warning(
            "tavily_not_configured",
            detail="research will degrade to operator-provided information only",
        )

    # M-04: expose breaker state as Prometheus gauge per dependency.
    _STATE_ORDINAL = {"CLOSED": 0, "OPEN": 1, "HALF_OPEN": 2}
    for dep_name in app.state.breakers.names():
        breaker = app.state.breakers.get(dep_name)
        record_circuit_state(dep_name, 0)
        breaker.add_on_state_change(
            lambda dep, _old, new: record_circuit_state(
                dep, _STATE_ORDINAL.get(str(new), 0)
            )
        )

    # Phase B: drain outbox on backend breaker recovery, and on startup.
    register_outbox_drain(
        app.state.breakers.get("backend"),
        app.state.outbox,
        app.state.backend.replay_entry,
    )
    try:
        startup_drained = await app.state.outbox.drain_all(
            app.state.backend.replay_entry,
        )
        if startup_drained:
            logger.info("outbox_startup_drain", replayed=startup_drained)
    except Exception as exc:  # noqa: BLE001 — reported via /health
        logger.warning("outbox_startup_drain_failed", error=str(exc))

    # N-03: OCR retry queue drain on vision breaker recovery.
    from app.logic.ocr_drain import register_drain_callback

    register_drain_callback(
        app.state.breakers.get("vision"),
        app.state.redis.client,
    )

    # Phase B: GCS storage provider with LOCAL_DISK_SPOOL degraded mode.
    from app.providers.storage import StorageProvider, register_spool_drain

    app.state.storage = StorageProvider(
        settings.GCS_BUCKET,
        breaker=app.state.breakers.get("gcs"),
        spool_dir=settings.GCS_SPOOL_DIR,
        spool_max_bytes=settings.GCS_SPOOL_MAX_BYTES,
        signed_url_expiry_s=settings.GCS_SIGNED_URL_EXPIRY_S,
    )
    await app.state.storage.initialize()
    register_spool_drain(
        app.state.breakers.get("gcs"),
        app.state.storage,
    )
    startup_spool_drained = await app.state.storage.drain_spool()
    if startup_spool_drained:
        logger.info("spool_startup_drain", drained=startup_spool_drained)

    # L-01: prompt resolution chain. Built after the breaker registry so POI
    # calls are protected by the poi breaker (§18.2, circuit_breakers.yaml).
    from app.prompts.loader import PromptLoader
    from app.services.poi_client import POIClient as _POIClient

    poi_client = _POIClient(
        settings.POI_URL,
        breaker=app.state.breakers.get("poi"),
    )
    app.state.prompt_loader = PromptLoader(
        redis=app.state.redis,
        poi_client=poi_client,
        breaker=app.state.breakers.get("poi"),
    )
    app.state.process_executor._prompt_loader = app.state.prompt_loader
    if not poi_client.configured:
        logger.info(
            "poi_not_configured",
            detail="prompt resolution will use Redis cache or hardcoded fallbacks",
        )

    # F-05: STT adapter and IG-04 registration.
    if settings.STT_PROVIDER == "fake":
        from pathlib import Path

        fixture = settings.STT_FAKE_FIXTURE or None
        app.state.stt = FakeSTTAdapter(
            fixture_path=Path(fixture) if fixture else None,
        )
        logger.info("stt_fake_enabled", fixture=fixture or "(empty — silent)")
    else:
        adapter = GoogleSTTAdapter(
            project=settings.STT_PROJECT,
            location=settings.STT_LOCATION,
            recognizer=settings.STT_RECOGNIZER,
            credentials_path=settings.STT_CREDENTIALS,
            stream_limit_s=settings.STT_STREAM_LIMIT_S,
            breaker=app.state.breakers.get("stt"),
        )
        # Installed even when unconfigured. An absent adapter makes `ws.py`
        # return from the `start` handler before it sets `recording_id`, so the
        # frame is silently ignored, no ERR-07 reaches the operator, and the
        # meeting is not recorded at all. Left in place, `_stt_loop` raises
        # STTUnavailable, which is what switches the session to RECORD_ONLY and
        # keeps the audio — F-06's degraded mode.
        app.state.stt = adapter
        if not adapter.configured:
            logger.warning(
                "stt_not_configured",
                detail="live transcription unavailable — set OIA_STT_PROJECT",
            )
        else:
            # Build the Google client now, in a thread, so the first meeting
            # on this instance doesn't wait ~7 s for it (#735). Not awaited:
            # startup and /health must not depend on it.
            app.state.stt_warm_task = asyncio.create_task(adapter.warm())

    # H-03: LIVE skill registry with OCR/Vision providers.
    ocr_provider = OCRProvider(breaker=app.state.breakers.get("vision"))
    vision_provider = VisionProvider(
        settings.GEMINI_KEY, breaker=app.state.breakers.get("vision")
    )
    live_llm = LLMProvider(settings.GEMINI_KEY, breaker=app.state.breakers.get("llm"))
    if live_llm.configured:
        # Guarded: this runs inside `lifespan`, and `_ensure_client` imports the
        # SDK and builds a client, so a bad key format or import failure would
        # abort startup rather than surfacing per call as LLMUnavailable.
        try:
            live_llm._ensure_client()
            logger.info("llm_client_warmed")
        except Exception:  # noqa: BLE001 - a cold client is not a failed boot
            logger.warning("llm_warm_failed", detail="first call will pay the cost")

    app.state.skill_registry = SkillRegistry(
        providers={
            "ocr": ocr_provider,
            "vision": vision_provider,
            "backend": app.state.backend,
            "llm": live_llm,
            "redis": app.state.redis,
            "prompt_loader": app.state.prompt_loader,
            "producer": app.state.kafka,
            "storage": app.state.storage,
        }
    )
    app.state.skill_registry.load()

    # M-01: register all 24 guardrail rules on both chains.
    _register_all_rules(app.state.prep.registry.chain, settings)
    _register_all_rules(app.state.skill_registry.chain, settings)

    app.state.events = EventEmitter(app.state.kafka)
    await app.state.events.start()

    # J-05: wire events into ProcessExecutor now that the emitter exists
    app.state.process_executor._events = app.state.events

    # L-02: wire emitter into SKL-OIA-13 now that EventEmitter exists.
    # Updating _providers would be too late — load() already instantiated the
    # skill with emitter=None. Wire the instance directly, same as J-05 above.
    app.state.skill_registry.get("SKL-OIA-13")._emitter = app.state.events

    # M-04: stuck-session watchdog background task.
    app.state.watchdog_task = asyncio.create_task(
        watchdog_loop(
            app.state.redis.client,
            app.state.backend,
            app.state.events,
            interval_s=settings.WATCHDOG_INTERVAL_S,
            timeout_s=settings.WATCHDOG_TIMEOUT_S,
            breakers=app.state.breakers,
        )
    )

    app.state.commands = CommandConsumer(settings, app.state.kafka)
    try:
        await app.state.commands.start()
    except Exception as exc:  # noqa: BLE001 — reported via /health
        logger.warning("command_consumer_start_failed", error=str(exc))

    # AC-5: session state must not be evictable. Reported rather than fatal —
    # refusing to start would take the service down for a condition an
    # operator has to fix on the shared instance anyway.
    policy = await app.state.redis.eviction_policy()
    app.state.eviction_policy = policy
    if policy is None:
        logger.warning("redis_eviction_policy_unknown", detail="CONFIG GET refused")
    elif policy != "noeviction":
        logger.warning(
            "redis_eviction_policy_unsafe",
            policy=policy,
            detail=(
                "live session state can be evicted mid-meeting; "
                "expected noeviction (A-03 AC-5)"
            ),
        )

    logger.info(
        "service_started",
        service="onboarding-intelligence-agent",
        port=settings.PORT,
        redis_db=settings.REDIS_DB,
        kafka_configured=settings.kafka_enabled,
        eviction_policy=policy,
    )

    yield

    pending = app.state.process_executor._running_tasks
    if pending:
        logger.info("draining_process_tasks", count=len(pending))
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    warm = getattr(app.state, "stt_warm_task", None)
    if warm is not None and not warm.done():
        warm.cancel()
    if hasattr(app.state, "watchdog_task"):
        app.state.watchdog_task.cancel()
        try:
            await app.state.watchdog_task
        except asyncio.CancelledError:
            pass
    await app.state.commands.stop()
    await app.state.events.stop()
    await app.state.kafka.stop()
    await app.state.redis.close()
    logger.info("service_stopped")


app = FastAPI(
    title="Onboarding Intelligence Agent",
    description=(
        "Turns a recorded onboarding conversation, the documents shown during "
        "it, and the operator's prepared questions into a complete, "
        "provenance-tracked brand profile."
    ),
    version="0.1.0",
    lifespan=lifespan,
)
app.add_middleware(TraceContextMiddleware)
app.include_router(router)
# The LIVE socket. Only the IG-10 gate is behind it until F-04 lands; see
# app/api/ws.py and the A-02 spike note it cites.
app.include_router(ws_router)
