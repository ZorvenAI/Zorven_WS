"""J-02 — Evidence assembly for PROCESS mode.

Gathers every piece of evidence a session produced — transcripts, media OCR,
question state with evidence spans, unmapped batches — into a single working
context for extraction. Fetches the canonical data from Django, enriches with
Redis state when keys are still within the 4h TTL window.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from app.api.schemas import EvidenceManifest, EvidenceSpan
from app.cache.redis_manager import RedisManager
from app.cache.retry_queue import queue_size
from app.core.config import Settings
from app.core.logging import get_logger
from app.services.backend_client import BackendClient

logger = get_logger(__name__)


@dataclass
class EvidenceBlock:
    """One chunk of evidence with its provenance."""

    text: str
    spans: list[EvidenceSpan] = field(default_factory=list)
    source_type: str = "transcript"
    recording_id: str | None = None
    media_id: str | None = None
    compressed: bool = False
    original_token_estimate: int = 0
    #: Per-line text with its own timestamps: ``{recording_id, t_start, t_end,
    #: text}``. The extractor shows each line with its time so the model cites
    #: the line it read, and checks the citation against these afterwards.
    segments: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class AssembledEvidence:
    """The complete working context for extraction."""

    blocks: list[EvidenceBlock] = field(default_factory=list)
    questions: list[dict[str, Any]] = field(default_factory=list)
    missing_media: list[str] = field(default_factory=list)
    degraded_question_ids: list[str] = field(default_factory=list)
    token_estimate: int = 0
    compressed: bool = False
    compression_ratio: float = 1.0
    rag_chunks: list[EvidenceBlock] = field(default_factory=list)
    company_id: int | None = None
    #: Allowlisted during PROCESS-mode egress redaction, so a person-shaped
    #: business name is not stripped out of its own brand profile (#655).
    company_name: str | None = None
    valid_recording_ids: set[str] = field(default_factory=set)
    valid_media_ids: set[str] = field(default_factory=set)
    #: The session's recordings as Django returned them, one per meeting.
    recordings: list[dict[str, Any]] = field(default_factory=list)


def build_speaker_labels(segments: list[dict[str, Any]]) -> dict[int, str]:
    """Map each speaker index to a non-identifying prompt label (O-08 AC-3).

    Roles, not names. SKL-OIA-16 redacts PERSON from the transcript body before
    it is stored, so prefixing lines with the attendee's real name would put
    back — on every line — exactly what the redaction pass removed, in the
    payload sent to a model provider. "Operator" and "Participant" carry the
    whole discriminative value extraction needs (who asked, who answered) and
    identify nobody.

    Indices are appended only when two mics share a role, so the common
    operator-plus-participant meeting reads "Operator:" and "Participant:"
    rather than the noisier numbered form.
    """
    roles: dict[int, str] = {}
    for seg in segments:
        index = seg.get("speaker")
        # Coerced, not assumed: the Django callback that stores a transcript
        # validates only text and timestamps, so any JSON type can reach these
        # fields. A raise here would cost the whole session its evidence.
        role = str(seg.get("speaker_role") or "").strip()
        if isinstance(index, bool) or not isinstance(index, int) or not role:
            continue
        roles.setdefault(index, role)

    shared = Counter(roles.values())
    seen: Counter[str] = Counter()
    labels: dict[int, str] = {}
    for index in sorted(roles):
        role = roles[index]
        pretty = role.replace("_", " ").title()
        if shared[role] > 1:
            seen[role] += 1
            labels[index] = f"{pretty} {seen[role]}"
        else:
            labels[index] = pretty
    return labels


def label_for(labels: dict[int, str], speaker: Any) -> str | None:
    """The label for a segment's speaker index, tolerating a junk index.

    Segments come from a JSON column whose writer validates only text and
    timestamps, so ``speaker`` is ``Any``. Booleans are excluded for the reason
    ``build_speaker_labels`` excludes them: ``isinstance(True, int)`` is true in
    Python, and ``True`` is not mic 1.
    """
    if isinstance(speaker, bool) or not isinstance(speaker, int):
        return None
    return labels.get(speaker)


def attribute_segment(text: str, label: str | None) -> str:
    """Prefix a transcript line with its speaker label.

    In the block text rather than a field on ``EvidenceBlock``, because the
    prompt is the only channel the model reads — a structured attribute would
    be correct, auditable, and invisible to extraction.

    An unlabelled speaker gets no prefix. A single-mic recording has no role
    map, so "Speaker 0:" would spend tokens on every line to convey nothing.
    """
    clean = str(label or "").strip()
    if not clean:
        return text
    return f"{clean}: {text}"


class EvidenceAssembler:
    """Gather session evidence from Django and Redis into a working context."""

    def __init__(
        self,
        redis: RedisManager,
        backend: BackendClient | None,
        settings: Settings,
    ) -> None:
        self._redis = redis
        self._backend = backend
        self._settings = settings
        self._questions: list[dict[str, Any]] = []

    async def assemble(
        self,
        *,
        tenant_id: str,
        session_id: str,
        manifest: EvidenceManifest,
    ) -> AssembledEvidence:
        """Orchestrate the full evidence assembly."""
        django_data = await self._fetch_from_django(tenant_id, session_id)
        redis_questions = await self._load_redis_questions(tenant_id, session_id)

        questions = self._merge_questions(
            django_data.get("questions", []) if django_data else [],
            redis_questions,
        )
        self._questions = questions

        missing_media = await self._check_pending_ocr(tenant_id, session_id)

        if django_data and django_data.get("ocr_pending_count", 0) > 0:
            await_result = await self._await_pending_ocr(
                tenant_id, session_id, self._settings.OCR_AWAIT_TIMEOUT_S
            )
            missing_media.extend(await_result)
            refreshed = await self._fetch_from_django(tenant_id, session_id)
            if refreshed is not None:
                django_data = refreshed

        blocks, valid_rec_ids, valid_media_ids = self._build_blocks(
            django_data, redis_questions
        )
        degraded = self._mark_degraded_questions(questions)

        token_estimate = self._estimate_tokens(blocks)

        if not self.rag_chunks:
            logger.debug(
                "rag_retrieval_not_implemented",
                session_id=session_id,
            )

        company_id = None
        company_name = None
        recordings: list[dict[str, Any]] = []
        if django_data and isinstance(django_data, dict):
            company_id = django_data.get("company_id")
            company_name = django_data.get("company_name")
            recordings = [
                r for r in django_data.get("recordings") or [] if isinstance(r, dict)
            ]

        evidence = AssembledEvidence(
            blocks=blocks,
            questions=questions,
            missing_media=missing_media,
            degraded_question_ids=degraded,
            token_estimate=token_estimate,
            rag_chunks=[],
            company_id=company_id,
            company_name=company_name,
            valid_recording_ids=valid_rec_ids,
            valid_media_ids=valid_media_ids,
            recordings=recordings,
        )

        logger.info(
            "evidence_assembled",
            session_id=session_id,
            block_count=len(blocks),
            question_count=len(questions),
            missing_media_count=len(missing_media),
            degraded_count=len(degraded),
            token_estimate=token_estimate,
            django_available=django_data is not None,
            redis_questions_available=len(redis_questions) > 0,
        )

        return evidence

    @property
    def rag_chunks(self) -> list[EvidenceBlock]:
        return []

    def question_states_for_coverage(self) -> list[dict[str, Any]]:
        """Return the merged question list for coverage computation."""
        return self._questions

    async def _fetch_from_django(
        self, tenant_id: str, session_id: str
    ) -> dict[str, Any] | None:
        """Fetch the evidence bundle from Django's internal endpoint."""
        if self._backend is None:
            logger.warning("evidence_no_backend", session_id=session_id)
            return None

        result = await self._backend.get_session_evidence(
            tenant_id=tenant_id, session_id=session_id
        )

        if result is None:
            logger.warning(
                "evidence_django_unavailable",
                session_id=session_id,
                detail="backend returned None — breaker open or network error",
            )
            return None

        if isinstance(result, dict) and result.get("__status__") == 404:
            logger.warning(
                "evidence_session_not_found",
                session_id=session_id,
                detail="Django returned 404 for session evidence",
            )
            return None

        return result

    async def _load_redis_questions(
        self, tenant_id: str, session_id: str
    ) -> dict[str, dict[str, Any]]:
        """Load question state from Redis if keys are still live."""
        keys = self._redis.keys_for(tenant_id)
        q_key = keys.questions(session_id)

        try:
            raw = await self._redis.client.hgetall(  # type: ignore[misc,unused-ignore]
                q_key
            )
        except Exception:
            logger.warning("evidence_redis_questions_failed", session_id=session_id)
            return {}

        if not raw:
            return {}

        result: dict[str, dict[str, Any]] = {}
        for raw_qid, raw_val in raw.items():
            qid = str(raw_qid)
            val = str(raw_val) if not isinstance(raw_val, str) else raw_val
            try:
                result[qid] = json.loads(val)
            except (json.JSONDecodeError, TypeError):
                continue

        logger.info(
            "evidence_redis_questions_loaded",
            session_id=session_id,
            count=len(result),
        )
        return result

    def _merge_questions(
        self,
        django_questions: list[dict[str, Any]],
        redis_questions: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Merge Django and Redis question data, preferring Redis for live fields."""
        if not django_questions and not redis_questions:
            return []

        if not redis_questions:
            return django_questions

        if not django_questions:
            result: list[dict[str, Any]] = []
            for qid, rq in redis_questions.items():
                q = {**rq, "question_id": qid}
                result.append(q)
            return result

        merged: list[dict[str, Any]] = []
        django_by_id: dict[str, dict[str, Any]] = {}
        for q in django_questions:
            qid = str(q.get("id", ""))
            if qid:
                django_by_id[qid] = q

        seen: set[str] = set()
        for qid, rq in redis_questions.items():
            dq = django_by_id.get(qid, {})
            m = {**dq, **rq}
            m["question_id"] = qid
            merged.append(m)
            seen.add(qid)

        for qid, dq in django_by_id.items():
            if qid not in seen:
                dq["question_id"] = qid
                merged.append(dq)

        return merged

    async def _check_pending_ocr(self, tenant_id: str, session_id: str) -> list[str]:
        """Check the OCR retry queue for pending items."""
        keys = self._redis.keys_for(tenant_id)
        try:
            pending = await queue_size(self._redis.client, keys)
        except Exception:
            logger.warning("evidence_ocr_queue_check_failed", session_id=session_id)
            return []

        if pending > 0:
            logger.info(
                "evidence_ocr_pending",
                session_id=session_id,
                pending_count=pending,
            )

        return []

    async def _await_pending_ocr(
        self, tenant_id: str, session_id: str, timeout_s: int
    ) -> list[str]:
        """Wait up to timeout_s for pending OCR items to complete.

        Returns media_ids of items still pending after the timeout.
        Only polls queue_size — never dequeues, since the OCR retry
        pipeline owns item lifecycle.
        """
        keys = self._redis.keys_for(tenant_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        poll_interval = 5.0

        while loop.time() < deadline:
            pending = await queue_size(self._redis.client, keys)
            if pending == 0:
                return []

            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll_interval, remaining))

        final_pending = await queue_size(self._redis.client, keys)
        if final_pending > 0:
            logger.warning(
                "evidence_ocr_timeout",
                session_id=session_id,
                still_pending=final_pending,
                timeout_s=timeout_s,
            )

            from app.cache.retry_queue import OCRRetryItem

            key = keys.retry_queue("ocr")
            try:
                raw_items = await self._redis.client.zrange(key, 0, -1)
                return [
                    OCRRetryItem.from_json(
                        r.decode() if isinstance(r, bytes) else str(r)
                    ).media_id
                    for r in raw_items
                ]
            except Exception:
                return []

        return []

    def _build_blocks(
        self,
        django_data: dict[str, Any] | None,
        redis_questions: dict[str, dict[str, Any]],
    ) -> tuple[list[EvidenceBlock], set[str], set[str]]:
        """Construct the evidence block list and valid ID sets."""
        blocks: list[EvidenceBlock] = []
        valid_recording_ids: set[str] = set()
        valid_media_ids: set[str] = set()

        if django_data:
            for rec in django_data.get("recordings", []):
                raw_id = rec.get("id")
                if raw_id is not None:
                    rid = str(raw_id)
                    if rid:
                        valid_recording_ids.add(rid)

            for media in django_data.get("media", []):
                raw_id = media.get("id")
                if raw_id is not None:
                    mid = str(raw_id)
                    if mid:
                        valid_media_ids.add(mid)

            blocks.extend(self._blocks_from_recordings(django_data))
            blocks.extend(self._blocks_from_media(django_data))

        blocks.extend(self._blocks_from_merged_questions())

        return blocks, valid_recording_ids, valid_media_ids

    def _blocks_from_recordings(
        self, django_data: dict[str, Any]
    ) -> list[EvidenceBlock]:
        """Build evidence blocks from recording transcripts.

        O-08 AC-3: segments carry their speaker into the block text. An
        onboarding meeting is the operator asking and the business answering,
        and an unattributed transcript lets extraction read the operator's own
        leading phrasing as a claim about the business — the failure the whole
        multi-mic epic exists to prevent.
        """
        blocks: list[EvidenceBlock] = []

        for rec in django_data.get("recordings", []):
            recording_id = str(rec.get("id", ""))
            transcript = rec.get("transcript")

            if not transcript or not isinstance(transcript, list):
                continue

            segments_text: list[str] = []
            spans: list[EvidenceSpan] = []
            lines: list[dict[str, Any]] = []
            labels = build_speaker_labels(transcript)

            for seg in transcript:
                text = seg.get("text", "").strip()
                if not text:
                    continue

                said = attribute_segment(text, label_for(labels, seg.get("speaker")))
                segments_text.append(said)

                t_start = seg.get("t_start")
                t_end = seg.get("t_end")
                timed = t_start is not None and t_end is not None
                # Untimed lines are still shown to the model; they just
                # cannot be cited.
                lines.append(
                    {
                        "recording_id": recording_id,
                        "t_start": float(t_start) if timed else None,
                        "t_end": float(t_end) if timed else None,
                        "text": said,
                    }
                )
                if timed:
                    spans.append(
                        EvidenceSpan(
                            recording_id=recording_id,
                            t_start=float(t_start),
                            t_end=float(t_end),
                        )
                    )

            if segments_text:
                full_text = "\n".join(segments_text)
                blocks.append(
                    EvidenceBlock(
                        text=full_text,
                        spans=spans,
                        source_type="transcript",
                        recording_id=recording_id,
                        original_token_estimate=len(full_text) // 4,
                        segments=lines,
                    )
                )

            summary = rec.get("summary")
            if summary and isinstance(summary, dict):
                summary_text = summary.get("text", "")
                if summary_text:
                    blocks.append(
                        EvidenceBlock(
                            text=summary_text,
                            spans=[],
                            source_type="recording_summary",
                            recording_id=recording_id,
                            original_token_estimate=len(summary_text) // 4,
                        )
                    )

        return blocks

    def _blocks_from_media(self, django_data: dict[str, Any]) -> list[EvidenceBlock]:
        """Build evidence blocks from media OCR text."""
        blocks: list[EvidenceBlock] = []

        for media in django_data.get("media", []):
            ocr_text = media.get("ocr_text")
            if not ocr_text or not ocr_text.strip():
                continue

            if media.get("rag_excluded", False):
                continue

            raw_mid = media.get("id")
            media_id = str(raw_mid) if raw_mid is not None else None

            blocks.append(
                EvidenceBlock(
                    text=ocr_text.strip(),
                    spans=[],
                    source_type="media_ocr",
                    recording_id=None,
                    media_id=media_id,
                    original_token_estimate=len(ocr_text) // 4,
                )
            )

        return blocks

    def _blocks_from_merged_questions(self) -> list[EvidenceBlock]:
        """Build evidence blocks from the authoritative merged question list."""
        blocks: list[EvidenceBlock] = []

        for q in self._questions:
            status = q.get("status", "OPEN")
            if status != "GREEN":
                continue

            answer = q.get("answer_summary", "")
            if not answer:
                continue

            evidence_raw = q.get("evidence", [])
            spans: list[EvidenceSpan] = []
            if isinstance(evidence_raw, list):
                for e in evidence_raw:
                    if isinstance(e, dict) and all(
                        k in e for k in ("recording_id", "t_start", "t_end")
                    ):
                        spans.append(
                            EvidenceSpan(
                                recording_id=str(e["recording_id"]),
                                t_start=float(e["t_start"]),
                                t_end=float(e["t_end"]),
                            )
                        )

            text = f"Q: {q.get('text', '')}\nA: {answer}"
            blocks.append(
                EvidenceBlock(
                    text=text,
                    spans=spans,
                    source_type="question_answer",
                    recording_id=None,
                    original_token_estimate=len(text) // 4,
                )
            )

        return blocks

    def _mark_degraded_questions(self, questions: list[dict[str, Any]]) -> list[str]:
        """AC-4: questions marked GREEN manually with no evidence spans."""
        degraded: list[str] = []

        for q in questions:
            if q.get("status") != "GREEN":
                continue

            source = q.get("source", "")
            evidence = q.get("evidence", [])

            if source == "manual" and not evidence:
                qid = q.get("question_id", q.get("id", ""))
                degraded.append(str(qid))
                logger.info(
                    "evidence_degraded_question",
                    question_id=qid,
                    detail="manual GREEN with no evidence spans",
                )

        return degraded

    @staticmethod
    def _estimate_tokens(blocks: list[EvidenceBlock]) -> int:
        """Approximate token count as chars/4."""
        return sum(len(b.text) // 4 for b in blocks)
