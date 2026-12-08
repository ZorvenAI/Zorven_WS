"""J-03 — Per-page field extraction with grounding and protection.

Design §8.2 SKL-OIA-10, §9.3 PROCESS sequence.

Extracts Company fields from assembled evidence one wizard page at a time.
Every value must carry evidence references (OG-01); fields with EDITED or
CONFIRMED provenance are never overwritten (PG-06). A schema failure on
one page does not lose the others (AC-5).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.api.schemas import PageExtractionResponse
from app.core.config import Settings
from app.core.logging import get_logger
from app.logic.evidence_assembler import EvidenceBlock
from app.logic.field_types import FIELD_TYPE_HINTS, KEY_FIELDS, WIZARD_PAGES
from app.logic.output_guardrails import redact_value, scan_for_foreign_tenant
from app.providers.llm import LLMProvider, LLMUnavailable

# PG-06: provenance statuses a run must never overwrite. CONFLICT is a
# dispute waiting for a reviewer (#723).
PROTECTED_STATUSES = frozenset({"CONFIRMED", "EDITED", "CONFLICT"})

logger = get_logger(__name__)


class StepBudgetExceeded(Exception):
    """PG-02: the 40-step budget has been exhausted."""


@dataclass
class ExtractedField:
    """One field extracted by the LLM with its provenance."""

    field_name: str
    value: Any
    confidence: float
    evidence: list[dict[str, Any]]
    classification: str


@dataclass
class PageResult:
    """Extraction result for one wizard page."""

    page: int
    label: str
    fields: list[ExtractedField] = field(default_factory=list)
    dropped_ungrounded: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class ExtractionResult:
    """Aggregated extraction results across all pages."""

    pages: list[PageResult] = field(default_factory=list)
    fields_written: list[dict[str, Any]] = field(default_factory=list)
    fields_skipped: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    steps_used: int = 0
    dropped_ungrounded_total: int = 0
    # Company fields already in CONFLICT before this run, whether or not
    # this run extracted them again (#723).
    disputed_before: list[str] = field(default_factory=list)
    # #725: this run's values for fields already in CONFLICT, as CONFLICT
    # bulk records, so Django can add them to the reviewer's candidates.
    # They carry customer values: never put them in the run summary.
    open_conflict_records: list[dict[str, Any]] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """Every wizard page was extracted without error.

        Only a complete result says anything about the fields it does *not*
        contain. A page lost to an LLM outage or schema failure produced
        nothing, which is not evidence that its fields are unsupported, so an
        incomplete result must never be used to remove earlier values.
        """
        return bool(self.pages) and all(p.error is None for p in self.pages)

    def kept_fields(self) -> list[dict[str, str]]:
        """Every field this run has a result for: written, protected, or in
        conflict. Unreviewed earlier values outside this set are stale."""
        names = {f["field_name"] for f in self.fields_written}
        names |= {f["field_name"] for f in self.fields_skipped}
        names |= {c["field_name"] for c in self.conflicts}
        return [{"model_name": "Company", "field_name": n} for n in sorted(names)]

    def open_conflicts(self) -> list[str]:
        """Names of fields whose dispute is still open after this run (#723).

        Every field already in CONFLICT counts, not only those this run
        extracted again: a field the transcript no longer mentions still
        blocks the review submit. Names only: values are customer data and
        stay out of the summary.
        """
        names = set(self.disputed_before)
        names |= {
            f["field_name"]
            for f in self.fields_skipped
            if f.get("reason") == "conflict_open"
        }
        return sorted(names)


class FieldExtractor:
    """Extract Company fields from evidence, one wizard page at a time."""

    def __init__(
        self,
        llm: LLMProvider,
        settings: Settings,
    ) -> None:
        self._llm = llm
        self._settings = settings
        self._steps = 0
        self._max_steps = settings.EXTRACTION_MAX_STEPS
        self._retry_limit = settings.EXTRACTION_RETRY_LIMIT
        self._temperature = settings.EXTRACTION_TEMPERATURE

    async def extract_all(
        self,
        *,
        evidence_blocks: list[EvidenceBlock],
        existing_provenance: list[dict[str, Any]],
        valid_recording_ids: set[str] | None = None,
        valid_media_ids: set[str] | None = None,
        tenant_id: str | None = None,
        allowlist: list[str] | None = None,
    ) -> ExtractionResult:
        """Run extraction across all wizard pages.

        ``allowlist`` names strings egress redaction must leave alone — the
        company's own name, above all. PROCESS mode is the sole OG-02 defence
        for this path, and without the allowlist a business called "Sarah
        Johnson Consulting" had its name reduced to "<PERSON> Consulting" in the
        profile built from its own meeting (#655).
        """
        protected = self._build_protected_set(existing_provenance)
        disputed_before = sorted(
            key.split(".", 1)[1]
            for key, row in protected.items()
            if key.startswith("Company.") and row.get("status") == "CONFLICT"
        )

        evidence_text = self._build_evidence_text(evidence_blocks)
        if not evidence_text.strip():
            logger.warning("extraction_no_evidence")
            return ExtractionResult(disputed_before=disputed_before)

        result = ExtractionResult(disputed_before=disputed_before)

        for page_num in sorted(WIZARD_PAGES):
            page_label, page_fields = WIZARD_PAGES[page_num]

            page_result = await self._extract_page(
                page_num=page_num,
                page_label=page_label,
                page_fields=page_fields,
                evidence_text=evidence_text,
            )

            grounded, dropped = self._apply_grounding(
                page_result.fields,
                valid_recording_ids=valid_recording_ids,
                valid_media_ids=valid_media_ids,
            )
            for f in grounded:
                f.evidence, support = align_evidence(
                    f.evidence, evidence_blocks, f.value
                )
                f.confidence = score_confidence(f.confidence, support)
                f.classification = self._classify_field(f.field_name, f.confidence)
            page_result.fields = grounded
            page_result.dropped_ungrounded = dropped
            result.dropped_ungrounded_total += len(dropped)

            result.open_conflict_records.extend(
                self._open_conflict_records(page_result.fields, protected)
            )
            writable, skipped, conflicts = self._check_protected(
                page_result.fields, protected
            )
            page_result.fields = writable
            result.fields_skipped.extend(skipped)
            result.conflicts.extend(conflicts)

            for f in writable:
                result.fields_written.append(
                    {
                        "model_name": "Company",
                        "field_name": f.field_name,
                        "value": f.value,
                        "confidence": f.confidence,
                        "classification": f.classification,
                        "evidence": f.evidence,
                    }
                )

            result.pages.append(page_result)

        # OG-02: egress redaction — sole defense for PROCESS mode
        # (IG-04 covers the PREP/LIVE chain path, not this one)
        self._apply_egress_redaction(result, allowlist)

        # OG-05: cross-tenant isolation — sole defense for PROCESS mode
        if tenant_id:
            self._check_tenant_isolation(result, tenant_id)

        result.steps_used = self._steps
        return result

    async def _extract_page(
        self,
        *,
        page_num: int,
        page_label: str,
        page_fields: frozenset[str],
        evidence_text: str,
    ) -> PageResult:
        """One LLM call per page, with retry on schema failure."""
        prompt = self._build_prompt(page_label, page_fields, evidence_text)

        for attempt in range(1 + self._retry_limit):
            self._step()

            try:
                raw = await self._llm.generate(
                    prompt,
                    temperature=self._temperature,
                    model=self._settings.PROCESS_MODEL,
                )
            except LLMUnavailable as exc:
                logger.error(
                    "extraction_llm_unavailable",
                    page=page_num,
                    error=str(exc),
                )
                return PageResult(
                    page=page_num,
                    label=page_label,
                    error=f"LLM unavailable: {exc}",
                )

            fields = self._parse_response(raw, page_fields)
            if fields is not None:
                return PageResult(
                    page=page_num,
                    label=page_label,
                    fields=fields,
                )

            if attempt < self._retry_limit:
                logger.warning(
                    "extraction_schema_retry",
                    page=page_num,
                    attempt=attempt + 1,
                )

        logger.error(
            "extraction_schema_failed",
            page=page_num,
            detail="dropped after retries",
        )
        return PageResult(
            page=page_num,
            label=page_label,
            error="schema validation failed after retries",
        )

    def _step(self) -> None:
        """Increment and enforce PG-02 step budget."""
        self._steps += 1
        if self._steps > self._max_steps:
            raise StepBudgetExceeded(
                f"PG-02: step budget {self._max_steps} exceeded "
                f"at step {self._steps}"
            )

    def _build_prompt(
        self,
        page_label: str,
        page_fields: frozenset[str],
        evidence_text: str,
    ) -> str:
        """Construct the extraction prompt for one wizard page."""
        field_descriptions: list[str] = []
        for name in sorted(page_fields):
            hint = FIELD_TYPE_HINTS.get(name, "string")
            field_descriptions.append(f"  - {name}: {hint}")

        fields_block = "\n".join(field_descriptions)

        return (
            "You are extracting structured company information from "
            "onboarding meeting evidence. Extract ONLY the fields listed "
            "below for the given wizard page. Do NOT invent information — "
            "every value must be directly supported by the evidence.\n\n"
            f"## Wizard Page: {page_label}\n\n"
            f"### Fields to extract:\n{fields_block}\n\n"
            "### Evidence:\n"
            f"{evidence_text}\n\n"
            "### Instructions:\n"
            "1. For each field, extract the value ONLY if the evidence "
            "directly supports it.\n"
            "2. Every field MUST include evidence references pointing to "
            "the source — either {recording_id, t_start, t_end, quote} for "
            "transcript lines or {media_id, quote} for media OCR. Copy "
            "t_start and t_end from the [t_start-t_end] prefix of the exact "
            "line the value comes from: the answer, not the question that "
            "prompted it. quote is the supporting words copied verbatim "
            "from that line.\n"
            "3. Set confidence between 0.0 and 1.0 for each field on its "
            "own: 0.9 or more only when a speaker states the value "
            "outright; 0.6-0.8 when it is paraphrased, partial or "
            "inferred; below 0.5 when it is a guess. Fields differ, so do "
            "not give every field the same number.\n"
            "4. For JSON-typed fields (arrays, objects), return the value "
            "in the specified shape.\n"
            "5. Omit fields where the evidence is insufficient.\n\n"
            "Return ONLY valid JSON in this exact format:\n"
            "```json\n"
            '{"fields": [\n'
            '  {"field_name": "...", "value": ..., "confidence": <0.0-1.0>, '
            '"evidence": [{"recording_id": "...", "t_start": <line start>, '
            '"t_end": <line end>, "quote": "..."}]}\n'
            "]}\n"
            "```\n"
        )

    def _parse_response(
        self,
        raw: str,
        page_fields: frozenset[str],
    ) -> list[ExtractedField] | None:
        """Parse LLM JSON response. Returns None on schema failure."""
        text = raw.strip()
        if text.startswith("```"):
            lines = text.split("\n")
            lines = [line for line in lines if not line.strip().startswith("```")]
            text = "\n".join(lines)

        try:
            parsed = PageExtractionResponse.model_validate_json(text)
        except Exception:
            try:
                data = json.loads(text)
                parsed = PageExtractionResponse.model_validate(data)
            except Exception:
                logger.warning(
                    "extraction_parse_failed",
                    raw_length=len(raw),
                )
                return None

        result: list[ExtractedField] = []
        for candidate in parsed.fields:
            if candidate.field_name not in page_fields:
                logger.warning(
                    "extraction_unknown_field",
                    field=candidate.field_name,
                )
                continue

            evidence_dicts: list[dict[str, Any]] = []
            for ref in candidate.evidence:
                evidence_dicts.append(ref.model_dump(exclude_none=True))

            result.append(
                ExtractedField(
                    field_name=candidate.field_name,
                    value=candidate.value,
                    confidence=candidate.confidence,
                    evidence=evidence_dicts,
                    classification=self._classify_field(
                        candidate.field_name, candidate.confidence
                    ),
                )
            )

        return result

    @staticmethod
    def _apply_grounding(
        candidates: list[ExtractedField],
        valid_recording_ids: set[str] | None = None,
        valid_media_ids: set[str] | None = None,
    ) -> tuple[list[ExtractedField], list[str]]:
        """OG-01: drop values whose evidence does not resolve.

        J-04 upgrade: when valid ID sets are provided, each evidence ref
        is checked against them. A hallucinated recording_id with plausible
        timestamps is dropped, not just an empty evidence list.
        """
        grounded: list[ExtractedField] = []
        dropped: list[str] = []

        for f in candidates:
            if not f.evidence:
                dropped.append(f.field_name)
                logger.info(
                    "og01_grounding_drop",
                    field=f.field_name,
                    detail="no evidence references",
                )
                continue

            if valid_recording_ids is None and valid_media_ids is None:
                grounded.append(f)
                continue

            resolved_refs: list[dict[str, Any]] = []
            for ref in f.evidence:
                rec_id = ref.get("recording_id")
                med_id = ref.get("media_id")

                if not rec_id and not med_id:
                    logger.info(
                        "og01_ref_unresolved",
                        field=f.field_name,
                        detail="ref has no verifiable identifiers",
                    )
                    continue

                rec_ok = (
                    rec_id in valid_recording_ids
                    if rec_id and valid_recording_ids is not None
                    else False
                )
                med_ok = (
                    med_id in valid_media_ids
                    if med_id and valid_media_ids is not None
                    else False
                )

                if not rec_ok and not med_ok:
                    logger.info(
                        "og01_ref_unresolved",
                        field=f.field_name,
                        recording_id=rec_id,
                        media_id=med_id,
                        detail="no ID resolved against session evidence",
                    )
                    continue

                resolved_refs.append(ref)

            if not resolved_refs:
                dropped.append(f.field_name)
                logger.info(
                    "og01_grounding_drop",
                    field=f.field_name,
                    detail="all evidence refs failed resolution",
                )
                continue

            f.evidence = resolved_refs
            grounded.append(f)

        return grounded, dropped

    @staticmethod
    def _check_protected(
        candidates: list[ExtractedField],
        protected: dict[str, dict[str, Any]],
    ) -> tuple[
        list[ExtractedField],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        """PG-06: skip EDITED/CONFIRMED/CONFLICT fields, report conflicts.

        A field already in CONFLICT is waiting for a reviewer. It is skipped
        as ``conflict_open`` and not raised again: re-raising would re-send
        a CONFLICT record and another escalation on every run (#723).
        """
        writable: list[ExtractedField] = []
        skipped: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []

        for f in candidates:
            key = f"Company.{f.field_name}"
            existing = protected.get(key)

            if existing is None:
                writable.append(f)
                continue

            if existing["status"] == "CONFLICT":
                skipped.append(
                    {
                        "field_name": f.field_name,
                        "reason": "conflict_open",
                        "status": "CONFLICT",
                    }
                )
                logger.info("pg06_conflict_open_skip", field=f.field_name)
                continue

            conflicts.append(
                {
                    "field_name": f.field_name,
                    "existing_status": existing["status"],
                    "existing_value": existing.get("extracted_value"),
                    "new_value": f.value,
                    "new_evidence": f.evidence,
                    "new_confidence": f.confidence,
                    "new_classification": f.classification,
                    "existing_source_span": existing.get("source_span"),
                    "existing_confidence": existing.get("confidence"),
                }
            )
            skipped.append(
                {
                    "field_name": f.field_name,
                    "reason": "protected",
                    "status": existing["status"],
                }
            )
            logger.info(
                "pg06_protected_skip",
                field=f.field_name,
                status=existing["status"],
            )

        return writable, skipped, conflicts

    @staticmethod
    def _open_conflict_records(
        candidates: list[ExtractedField],
        protected: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Bulk records for values proposed for an already open CONFLICT (#725).

        Sent with ``status: "CONFLICT"`` so Django adds each to the row's
        candidates. No escalation is built for them: the dispute was already
        escalated when it opened (#723).
        """
        records: list[dict[str, Any]] = []
        for f in candidates:
            existing = protected.get(f"Company.{f.field_name}")
            if existing is None or existing.get("status") != "CONFLICT":
                continue
            records.append(
                {
                    "model_name": "Company",
                    "field_name": f.field_name,
                    "extracted_value": f.value,
                    "confidence": f.confidence,
                    "classification": f.classification,
                    "source_span": f.evidence[0] if f.evidence else None,
                    "status": "CONFLICT",
                    # Only adds to a dispute that is still open. The run read
                    # the row minutes ago; if a reviewer has closed it since,
                    # Django skips this rather than reopening it.
                    "candidate": True,
                }
            )
        return records

    @staticmethod
    def _build_protected_set(
        existing_provenance: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        """Build a lookup of protected provenance records.

        CONFLICT counts as protected: a dispute waiting for a reviewer must
        not be overwritten by a later run (#723).
        """
        protected: dict[str, dict[str, Any]] = {}
        for p in existing_provenance:
            status = p.get("status", "")
            if status in PROTECTED_STATUSES:
                key = f"{p.get('model_name', '')}.{p.get('field_name', '')}"
                protected[key] = p
        return protected

    def _classify_field(self, field_name: str, confidence: float = 1.0) -> str:
        """OG-03: KEY fields gate review, SECONDARY do not.

        J-04: confidence below threshold forces KEY regardless of field name,
        ensuring uncertain values go through mandatory review.
        """
        threshold = self._settings.OG03_KEY_CONFIDENCE_THRESHOLD
        if confidence < threshold:
            logger.info(
                "og03_confidence_key_forcing",
                field=field_name,
                confidence=confidence,
                threshold=threshold,
            )
            return "KEY"
        return "KEY" if field_name in KEY_FIELDS else "SECONDARY"

    @staticmethod
    def _apply_egress_redaction(
        result: "ExtractionResult", allowlist: list[str] | None = None
    ) -> None:
        """OG-02: re-apply PII redaction on egress values.

        Covers every value that leaves the service: fields written, the
        challenger of a new conflict, and candidates for an open one (#725).
        All three can reach ``Company`` through a review pick.
        """
        for entries, key in FieldExtractor._egress_values(result):
            for entry in entries:
                new_value, changed = redact_value(entry.get(key), allowlist=allowlist)
                if changed:
                    logger.info(
                        "og02_egress_redaction",
                        field=entry.get("field_name"),
                    )
                    entry[key] = new_value

    @staticmethod
    def _egress_values(
        result: "ExtractionResult",
    ) -> list[tuple[list[dict[str, Any]], str]]:
        """Each list of outgoing entries, with the key that holds its value."""
        return [
            (result.fields_written, "value"),
            (result.conflicts, "new_value"),
            (result.open_conflict_records, "extracted_value"),
        ]

    @staticmethod
    def _check_tenant_isolation(result: "ExtractionResult", tenant_id: str) -> None:
        """OG-05: cross-tenant identifier in any outgoing value → security BLOCK.

        Scans the same values as OG-02 (see ``_egress_values``), so a
        conflict challenger or candidate can't carry another tenant's id to
        the review screen (#725).
        """
        from app.logic.guardrails import Action, GuardrailViolation, Verdict

        for entries, key in FieldExtractor._egress_values(result):
            for entry in entries:
                foreign = scan_for_foreign_tenant(entry.get(key), tenant_id)
                if foreign is None:
                    continue
                logger.error(
                    "og05_cross_tenant_block",
                    field=entry.get("field_name"),
                    foreign_tenant_id=foreign,
                    detail="cross-tenant identifier in extraction output",
                )
                raise GuardrailViolation(
                    Verdict(
                        rule_id="OG-05",
                        action=Action.BLOCK,
                        detail=(
                            f"cross-tenant identifier {foreign} found in "
                            f"field {entry.get('field_name')}"
                        ),
                    )
                )

    @staticmethod
    def _build_evidence_text(blocks: list[EvidenceBlock]) -> str:
        """Format evidence blocks for the extraction prompt."""
        parts: list[str] = []

        for i, block in enumerate(blocks):
            header = f"[Evidence {i + 1} — {block.source_type}"
            if block.recording_id:
                header += f", recording={block.recording_id}"
            if block.media_id:
                header += f", media={block.media_id}"
            header += "]"

            if block.segments and not block.compressed:
                # Each line carries its own time, so a citation names the
                # line it came from. A separate list of every span left the
                # model to guess which time went with which line.
                body = "\n".join(
                    (
                        f"[{seg['t_start']:.1f}-{seg['t_end']:.1f}] {seg['text']}"
                        if seg.get("t_start") is not None
                        and seg.get("t_end") is not None
                        else f"[no time] {seg['text']}"
                    )
                    for seg in block.segments
                )
                parts.append(f"{header}\n{body}")
                continue

            span_info = ""
            if block.spans:
                spans_str = ", ".join(
                    f"{{recording_id: {s.recording_id}, "
                    f"t_start: {s.t_start}, t_end: {s.t_end}}}"
                    for s in block.spans
                )
                span_info = f"\nSpans: [{spans_str}]"

            parts.append(f"{header}{span_info}\n{block.text}")

        return "\n\n---\n\n".join(parts)


# ── Citation alignment and confidence (source + percentage fixes) ─────────

_WORD = re.compile(r"[\w']+")
_STOPWORDS = frozenset(
    "a an and are as at be but by do for from has have i in is it its of on "
    "or our so that the their this to us was we what with you your".split()
)

#: How much of the quote's words must appear in one line before the citation
#: is moved there. Below this, the citation stays on the line nearest the
#: cited time and only the confidence reflects the weak match.
_MIN_SUPPORT = 0.5


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.casefold()) if w not in _STOPWORDS}


def _value_words(value: Any) -> set[str]:
    """Words of a value's leaf strings and numbers, not its JSON keys."""
    if isinstance(value, dict):
        return set().union(*(_value_words(v) for v in value.values()))
    if isinstance(value, (list, tuple)):
        return set().union(*(_value_words(v) for v in value))
    if value is None or isinstance(value, bool):
        return set()
    return _words(str(value))


def _support(needle: set[str], line: str) -> float:
    """Share of ``needle``'s words that appear in ``line``."""
    if not needle:
        return 0.0
    return len(needle & _words(line)) / len(needle)


def _lines(blocks: list[EvidenceBlock]) -> list[dict[str, Any]]:
    """Lines that carry times, and so can be cited."""
    return [
        seg
        for b in blocks
        for seg in b.segments
        if seg.get("t_start") is not None and seg.get("t_end") is not None
    ]


def _strip_quote(ref: dict[str, Any]) -> dict[str, Any]:
    # The quote is model text that never went through redaction; it is for
    # matching only and must never reach the stored span.
    return {k: v for k, v in ref.items() if k != "quote"}


def align_evidence(
    evidence: list[dict[str, Any]],
    blocks: list[EvidenceBlock],
    value: Any = None,
) -> tuple[list[dict[str, Any]], float]:
    """Point each transcript citation at the line that actually says it.

    The model is shown every line with its time, but still cites the wrong
    one -- most often the operator's question rather than the answer, or a
    time copied from a neighbouring line. Each transcript citation is matched
    against the real lines of its recording using the quote it gave, and
    moved to the best-matching line when the match is strong; otherwise it
    stays on the line nearest the cited time. The span stored is always a
    real line's times, never a model-invented pair.

    Returns the corrected evidence and a support score (0.0-1.0): the mean,
    over transcript citations, of how much of each quote its line contains,
    capped by how much of the value itself appears in the recording -- so a
    real quote cannot vouch for an invented value. Media citations and
    evidence without timed lines are not checked and score 1.0.
    """
    lines = _lines(blocks)
    if not lines:
        return [_strip_quote(r) for r in evidence], 1.0

    aligned: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    supports: list[float] = []
    recordings: set[Any] = set()
    for ref in evidence:
        rec = ref.get("recording_id")
        candidates = [ln for ln in lines if ln["recording_id"] == rec]
        if ref.get("media_id") or not candidates:
            out = _strip_quote(ref)
        else:
            recordings.add(rec)
            quote = _words(str(ref.get("quote") or ""))
            cited = float(ref.get("t_start") or 0.0)

            def distance(ln: dict[str, Any]) -> float:
                return abs(float(ln["t_start"]) - cited)

            nearest = min(candidates, key=distance)
            if quote:
                best = max(
                    candidates,
                    key=lambda ln: (_support(quote, ln["text"]), -distance(ln)),
                )
                support = _support(quote, best["text"])
                if support < _MIN_SUPPORT:
                    best = nearest
            else:
                # No quote to check: trust the cited time, at half credit.
                best, support = nearest, 0.5
            supports.append(support)
            out = {
                "recording_id": rec,
                "t_start": best["t_start"],
                "t_end": best["t_end"],
            }
        key = tuple(sorted((k, str(v)) for k, v in out.items()))
        if key not in seen:
            seen.add(key)
            aligned.append(out)

    if not supports:
        return aligned, 1.0

    score = sum(supports) / len(supports)
    value_words = _value_words(value)
    if value_words:
        said = " ".join(ln["text"] for ln in lines if ln["recording_id"] in recordings)
        score = min(score, _support(value_words, said))
    return aligned, score


def score_confidence(model_confidence: float, support: float) -> float:
    """Combine the model's own rating with how well the source backs it.

    The model's number alone is not a measurement: it tends to repeat
    whatever example the prompt shows, which is how every field came out at
    exactly 95%. Weighting it by the support score gives a figure that moves
    with the evidence. The factor runs continuously from 0.25 (no support)
    through 0.75 (at ``_MIN_SUPPORT``) to 1.0 (full support), so a small
    change in overlap never jumps a field across the review threshold.
    """
    support = max(0.0, min(1.0, support))
    if support >= _MIN_SUPPORT:
        factor = 0.75 + 0.25 * (support - _MIN_SUPPORT) / (1 - _MIN_SUPPORT)
    else:
        factor = 0.25 + 0.5 * support / _MIN_SUPPORT
    return round(max(0.0, min(1.0, model_confidence * factor)), 3)
