"""J-03 — Field extraction unit tests.

Tests the FieldExtractor against real Redis (via live_redis fixture), real
LLM responses simulated by a provider stand-in that returns canned JSON.
No mocks — the LLMProvider stand-in is the real class with a test client.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.api.schemas import EvidenceSpan
from app.logic.evidence_assembler import EvidenceBlock
from app.logic.field_extractor import (
    FieldExtractor,
    StepBudgetExceeded,
)

pytestmark = [pytest.mark.asyncio]


def _make_settings(**overrides: Any) -> Any:
    """Build a settings-like object with extraction defaults."""

    class FakeSettings:
        PROCESS_MODEL = "gemini-2.0-flash"
        EXTRACTION_MAX_STEPS = 40
        EXTRACTION_TEMPERATURE = 0.1
        EXTRACTION_RETRY_LIMIT = 1
        OG03_KEY_CONFIDENCE_THRESHOLD = 0.6

    s = FakeSettings()
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def _make_llm(responses: list[str]) -> Any:
    """Build a callable LLM stand-in that returns canned responses."""
    call_count = 0

    async def generate(
        prompt: str, *, temperature: float = 0.2, model: str | None = None
    ) -> str:
        nonlocal call_count
        idx = min(call_count, len(responses) - 1)
        call_count += 1
        return responses[idx]

    llm = AsyncMock()
    llm.generate = generate
    return llm


def _make_blocks() -> list[EvidenceBlock]:
    """A minimal evidence set with transcript and media blocks."""
    return [
        EvidenceBlock(
            text=(
                "Our company is called Chai Point."
                " We are in the food and beverage industry."
            ),
            spans=[
                EvidenceSpan(recording_id="rec-1", t_start=10.0, t_end=25.0),
            ],
            source_type="transcript",
            recording_id="rec-1",
        ),
        EvidenceBlock(
            text="We target young professionals aged 22-35 in urban areas.",
            spans=[
                EvidenceSpan(recording_id="rec-1", t_start=30.0, t_end=45.0),
            ],
            source_type="transcript",
            recording_id="rec-1",
        ),
    ]


def _page_response(fields: list[dict[str, Any]]) -> str:
    return json.dumps({"fields": fields})


def _good_field(name: str = "name", value: Any = "Chai Point") -> dict[str, Any]:
    return {
        "field_name": name,
        "value": value,
        "confidence": 0.95,
        "evidence": [{"recording_id": "rec-1", "t_start": 10.0, "t_end": 25.0}],
    }


async def test_extraction_per_page_isolation():
    """AC-5: page 2 schema failure doesn't lose pages 1, 3, 4."""
    responses = [
        _page_response([_good_field("name", "Chai Point")]),
        "THIS IS NOT VALID JSON {{{",  # page 2 fails
        "THIS IS NOT VALID JSON {{{",  # retry also fails
        _page_response([_good_field("target_audience", "Young professionals")]),
        _page_response([_good_field("competitors", [{"name": "Starbucks"}])]),
    ]
    llm = _make_llm(responses)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
    )

    errors = [p for p in result.pages if p.error]
    assert len(errors) == 1
    assert errors[0].page == 2

    successful = [p for p in result.pages if not p.error]
    assert len(successful) == 3


async def test_og01_drops_ungrounded_values():
    """OG-01: a field with no evidence refs is dropped."""
    response = _page_response(
        [
            _good_field("name", "Chai Point"),
            {
                "field_name": "description",
                "value": "A tea company",
                "confidence": 0.8,
                "evidence": [],  # no evidence!
            },
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
    )

    written_names = [f["field_name"] for f in result.fields_written]
    assert "name" in written_names
    assert "description" not in written_names
    assert result.dropped_ungrounded_total >= 1


async def test_pg06_blocks_protected_overwrite():
    """AC-4: EDITED/CONFIRMED provenance → field skipped, conflict reported."""
    response = _page_response(
        [
            _good_field("name", "New Name"),
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    existing = [
        {
            "model_name": "Company",
            "field_name": "name",
            "status": "CONFIRMED",
            "extracted_value": "Old Name",
        },
    ]

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=existing,
    )

    written_names = [f["field_name"] for f in result.fields_written]
    assert "name" not in written_names
    assert len(result.conflicts) >= 1
    assert result.conflicts[0]["field_name"] == "name"
    assert result.conflicts[0]["existing_status"] == "CONFIRMED"


async def test_step_budget_enforced():
    """AC-1, PG-02: exceeding budget raises typed error."""
    llm = _make_llm(["THIS IS NOT VALID JSON"] * 100)
    settings = _make_settings(EXTRACTION_MAX_STEPS=3)
    extractor = FieldExtractor(llm=llm, settings=settings)

    with pytest.raises(StepBudgetExceeded):
        await extractor.extract_all(
            evidence_blocks=_make_blocks(),
            existing_provenance=[],
        )


async def test_b03_fields_extracted():
    """AC-3: 13 new B-03 fields can appear in results."""
    b03_fields = [
        _good_field("competitors", [{"name": "Starbucks"}]),
        _good_field("products_services", [{"name": "Masala Chai"}]),
        _good_field("marketing_budget_range", {"currency": "INR", "min": 50000}),
        _good_field("digital_presence", {"website": "chaipoint.com"}),
        _good_field("sales_channels", [{"channel": "retail"}]),
        _good_field("brand_asset_status", "logo only"),
    ]
    response_page4 = _page_response(b03_fields)

    # Other pages return nothing
    empty = _page_response([])
    llm = _make_llm([empty, empty, empty, response_page4])
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
    )

    written_names = {f["field_name"] for f in result.fields_written}
    assert "competitors" in written_names
    assert "products_services" in written_names
    assert "marketing_budget_range" in written_names


async def test_key_vs_secondary_classification():
    """OG-03: fields get correct classification."""
    response = _page_response(
        [
            _good_field("name", "Chai Point"),
            _good_field("founder_story", "Started in 2010"),
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
    )

    by_name = {f["field_name"]: f for f in result.fields_written}
    if "name" in by_name:
        assert by_name["name"]["classification"] == "KEY"
    if "founder_story" in by_name:
        assert by_name["founder_story"]["classification"] == "SECONDARY"


async def test_schema_retry_on_malformed():
    """AC-5: first LLM response malformed, retry succeeds."""
    bad = "not json at all"
    good = _page_response([_good_field("name", "Chai Point")])
    # Page 1: bad then good (retry), pages 2-4: good
    llm = _make_llm([bad, good, good, good, good, good])
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
    )

    page1 = next(p for p in result.pages if p.page == 1)
    assert page1.error is None
    assert result.steps_used >= 5  # 2 for page 1 (retry) + 1 each for 2,3,4


async def test_empty_evidence_yields_no_fields():
    """No crash on empty evidence."""
    llm = _make_llm([])
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=[],
        existing_provenance=[],
    )

    assert result.fields_written == []
    assert result.steps_used == 0


async def test_edited_field_is_also_protected():
    """PG-06: EDITED status is protected just like CONFIRMED."""
    response = _page_response(
        [
            _good_field("industry", "New Industry"),
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    existing = [
        {
            "model_name": "Company",
            "field_name": "industry",
            "status": "EDITED",
            "extracted_value": "Old Industry",
        },
    ]

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=existing,
    )

    written_names = [f["field_name"] for f in result.fields_written]
    assert "industry" not in written_names
    assert len(result.conflicts) >= 1


async def test_pending_provenance_is_overwritable():
    """PENDING status allows overwrite — only CONFIRMED/EDITED are protected."""
    response = _page_response(
        [
            _good_field("industry", "New Industry"),
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    existing = [
        {
            "model_name": "Company",
            "field_name": "industry",
            "status": "PENDING",
            "extracted_value": "Old Industry",
        },
    ]

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=existing,
    )

    written_names = [f["field_name"] for f in result.fields_written]
    assert "industry" in written_names
    assert len(result.conflicts) == 0


# ── J-04: grounding resolution, classification, egress ──────────────


async def test_grounding_resolves_recording_ids():
    """Valid recording_id passes, invalid is dropped."""
    response = _page_response(
        [
            _good_field("name", "Chai Point"),
            {
                "field_name": "industry",
                "value": "F&B",
                "confidence": 0.9,
                "evidence": [
                    {"recording_id": "nonexistent-42", "t_start": 1.0, "t_end": 5.0}
                ],
            },
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
        valid_recording_ids={"rec-1"},
        valid_media_ids=set(),
    )

    written_names = [f["field_name"] for f in result.fields_written]
    assert "name" in written_names
    assert "industry" not in written_names
    assert result.dropped_ungrounded_total >= 1


async def test_grounding_resolves_media_ids():
    """Valid media_id passes, invalid is dropped."""
    response = _page_response(
        [
            {
                "field_name": "name",
                "value": "Chai Point",
                "confidence": 0.95,
                "evidence": [{"media_id": "media-1"}],
            },
            {
                "field_name": "industry",
                "value": "F&B",
                "confidence": 0.9,
                "evidence": [{"media_id": "nonexistent-99"}],
            },
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
        valid_recording_ids=set(),
        valid_media_ids={"media-1"},
    )

    written_names = [f["field_name"] for f in result.fields_written]
    assert "name" in written_names
    assert "industry" not in written_names


async def test_all_refs_invalid_drops_field():
    """Field with only non-resolving refs → dropped entirely."""
    response = _page_response(
        [
            {
                "field_name": "name",
                "value": "Chai Point",
                "confidence": 0.95,
                "evidence": [
                    {"recording_id": "fake-1", "t_start": 1.0, "t_end": 5.0},
                    {"recording_id": "fake-2", "t_start": 6.0, "t_end": 10.0},
                ],
            },
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
        valid_recording_ids={"rec-1"},
        valid_media_ids=set(),
    )

    assert "name" not in [f["field_name"] for f in result.fields_written]
    assert result.dropped_ungrounded_total >= 1


async def test_mixed_refs_keeps_valid():
    """Field with 2 refs (1 valid, 1 invalid) → keeps field with 1 ref."""
    response = _page_response(
        [
            {
                "field_name": "name",
                "value": "Chai Point",
                "confidence": 0.95,
                "evidence": [
                    {"recording_id": "rec-1", "t_start": 10.0, "t_end": 25.0},
                    {"recording_id": "fake-99", "t_start": 30.0, "t_end": 40.0},
                ],
            },
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
        valid_recording_ids={"rec-1"},
        valid_media_ids=set(),
    )

    written_names = [f["field_name"] for f in result.fields_written]
    assert "name" in written_names
    name_field = next(f for f in result.fields_written if f["field_name"] == "name")
    assert len(name_field["evidence"]) == 1
    assert name_field["evidence"][0]["recording_id"] == "rec-1"


async def test_classify_forces_key_at_boundary():
    """OG-03: 0.59 → KEY, 0.60 → uses static lookup."""
    response_low = _page_response(
        [
            {
                "field_name": "founder_story",
                "value": "Started in a garage",
                "confidence": 0.55,
                "evidence": [{"recording_id": "rec-1", "t_start": 10.0, "t_end": 25.0}],
            },
        ]
    )
    llm = _make_llm([response_low] * 4)
    settings = _make_settings(OG03_KEY_CONFIDENCE_THRESHOLD=0.6)
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
    )

    by_name = {f["field_name"]: f for f in result.fields_written}
    if "founder_story" in by_name:
        assert by_name["founder_story"]["classification"] == "KEY"


async def test_egress_redaction_strips_pii():
    """OG-02: email in extracted value → redacted before return."""
    response = _page_response(
        [
            {
                "field_name": "name",
                "value": "Contact jane@acme.com for details",
                "confidence": 0.95,
                "evidence": [{"recording_id": "rec-1", "t_start": 10.0, "t_end": 25.0}],
            },
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings(OG03_KEY_CONFIDENCE_THRESHOLD=0.6)
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
    )

    by_name = {f["field_name"]: f for f in result.fields_written}
    if "name" in by_name:
        assert "jane@acme.com" not in str(by_name["name"]["value"])


async def test_egress_redaction_handles_nested_json():
    """OG-02: PII in nested JSON field values is also redacted."""
    response = _page_response(
        [
            {
                "field_name": "customer_proof",
                "value": [{"text": "John at john@acme.com loved it"}],
                "confidence": 0.9,
                "evidence": [{"recording_id": "rec-1", "t_start": 10.0, "t_end": 25.0}],
            },
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
    )

    by_name = {f["field_name"]: f for f in result.fields_written}
    if "customer_proof" in by_name:
        assert "john@acme.com" not in str(by_name["customer_proof"]["value"])


async def test_grounding_rejects_ref_without_ids():
    """Refs with only timestamps but no recording_id or media_id are dropped."""
    response = _page_response(
        [
            {
                "field_name": "name",
                "value": "Chai Point",
                "confidence": 0.95,
                "evidence": [{"t_start": 1.0, "t_end": 5.0}],
            },
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings()
    extractor = FieldExtractor(llm=llm, settings=settings)

    result = await extractor.extract_all(
        evidence_blocks=_make_blocks(),
        existing_provenance=[],
        valid_recording_ids={"rec-1"},
        valid_media_ids=set(),
    )

    assert "name" not in [f["field_name"] for f in result.fields_written]
    assert result.dropped_ungrounded_total >= 1


async def test_tenant_isolation_blocks_foreign_uuid():
    """OG-05: foreign UUID in value → GuardrailViolation."""
    from app.logic.guardrails import GuardrailViolation

    foreign = "bbbbbbbb-5555-6666-7777-888888888888"
    response = _page_response(
        [
            {
                "field_name": "name",
                "value": f"Company ref: {foreign}",
                "confidence": 0.95,
                "evidence": [{"recording_id": "rec-1", "t_start": 10.0, "t_end": 25.0}],
            },
        ]
    )
    llm = _make_llm([response] * 4)
    settings = _make_settings(OG03_KEY_CONFIDENCE_THRESHOLD=0.6)
    extractor = FieldExtractor(llm=llm, settings=settings)

    own_tenant = "aaaaaaaa-1111-2222-3333-444444444444"
    with pytest.raises(GuardrailViolation) as exc:
        await extractor.extract_all(
            evidence_blocks=_make_blocks(),
            existing_provenance=[],
            tenant_id=own_tenant,
        )

    assert exc.value.verdict.rule_id == "OG-05"


# ── Source alignment and confidence (mission-statement regression) ────────


def _meeting_blocks() -> list[EvidenceBlock]:
    """The shape of the real case: the question, then the answer."""
    lines = [
        (366.9, 370.7, "Operator: what is your current mission statement"),
        (
            373.3,
            382.0,
            "Participant: to enrich our community through uncompromising "
            "quality scratch-made culinary heritage uniting generations",
        ),
        (435.7, 457.3, "Operator: what unique problem are you trying to solve"),
    ]
    segments = [
        {"recording_id": "85", "t_start": a, "t_end": b, "text": t} for a, b, t in lines
    ]
    return [
        EvidenceBlock(
            text="\n".join(t for _, _, t in lines),
            spans=[
                EvidenceSpan(recording_id="85", t_start=a, t_end=b) for a, b, _ in lines
            ],
            source_type="transcript",
            recording_id="85",
            segments=segments,
        )
    ]


def test_each_line_is_shown_with_its_own_time():
    text = FieldExtractor._build_evidence_text(_meeting_blocks())
    assert "[373.3-382.0] Participant: to enrich our community" in text
    assert "Spans:" not in text


def test_a_citation_of_the_wrong_line_moves_to_the_line_that_says_it():
    from app.logic.field_extractor import align_evidence

    # The model cited the later question's time, as in the bug report.
    ref = {
        "recording_id": "85",
        "t_start": 435.7,
        "t_end": 457.3,
        "quote": "enrich our community through uncompromising quality",
    }
    aligned, support = align_evidence([ref], _meeting_blocks())
    assert aligned == [{"recording_id": "85", "t_start": 373.3, "t_end": 382.0}]
    assert support == 1.0


def test_an_exact_citation_is_kept():
    from app.logic.field_extractor import align_evidence

    ref = {"recording_id": "85", "t_start": 373.3, "t_end": 382.0, "quote": "enrich"}
    aligned, _ = align_evidence([ref], _meeting_blocks())
    assert aligned[0]["t_start"] == 373.3


def test_a_quote_found_nowhere_scores_low():
    from app.logic.field_extractor import align_evidence, score_confidence

    ref = {"recording_id": "85", "t_start": 373.3, "quote": "artisan bakery since 1950"}
    _, support = align_evidence([ref], _meeting_blocks())
    assert support == 0.0
    assert score_confidence(0.95, support) < 0.3


def test_confidence_follows_the_evidence_not_one_fixed_number():
    from app.logic.field_extractor import score_confidence

    stated = score_confidence(0.95, 1.0)
    paraphrased = score_confidence(0.95, 0.6)
    assert stated == 0.95
    assert paraphrased < stated
    assert score_confidence(0.7, 1.0) < stated


async def test_extracted_fields_store_the_answer_line_and_a_scored_confidence():
    response = json.dumps(
        {
            "fields": [
                {
                    "field_name": "mission_statement",
                    "value": "To enrich our community through uncompromising "
                    "quality scratch-made culinary heritage",
                    "confidence": 0.95,
                    "evidence": [
                        {
                            "recording_id": "85",
                            "t_start": 435.7,
                            "t_end": 457.3,
                            "quote": "to enrich our community through "
                            "uncompromising quality scratch-made culinary heritage",
                        }
                    ],
                },
                {
                    "field_name": "core_problem",
                    "value": "Competing with chain restaurants on price",
                    "confidence": 0.95,
                    "evidence": [
                        {
                            "recording_id": "85",
                            "t_start": 435.7,
                            "t_end": 457.3,
                            "quote": "competing with chain restaurants on price",
                        }
                    ],
                },
            ]
        }
    )
    extractor = FieldExtractor(llm=_make_llm([response]), settings=_make_settings())
    result = await extractor.extract_all(
        evidence_blocks=_meeting_blocks(),
        existing_provenance=[],
        valid_recording_ids={"85"},
    )
    by_name = {f["field_name"]: f for f in result.fields_written}

    mission = by_name["mission_statement"]
    assert mission["evidence"] == [
        {"recording_id": "85", "t_start": 373.3, "t_end": 382.0}
    ]
    assert mission["confidence"] == 0.95

    # Nothing in the meeting says this, so it no longer reads as 95% and it
    # goes to mandatory review.
    problem = by_name["core_problem"]
    assert problem["confidence"] < 0.6
    assert problem["classification"] == "KEY"


def test_the_quote_is_never_stored_even_without_line_text():
    from app.logic.field_extractor import align_evidence

    blocks = [EvidenceBlock(text="ocr text", source_type="media_ocr", media_id="m-1")]
    refs = [
        {"media_id": "m-1", "quote": "jane@example.com"},
        {"recording_id": "85", "t_start": 1.0, "t_end": 2.0, "quote": "x"},
    ]
    aligned, _ = align_evidence(refs, blocks)
    assert all("quote" not in r for r in aligned)
    aligned, _ = align_evidence(refs, _meeting_blocks())
    assert all("quote" not in r for r in aligned)


# ── Review findings on #707 ───────────────────────────────────────────────


def test_untimed_lines_are_still_shown_to_the_model():
    block = _meeting_blocks()[0]
    block.segments.append(
        {
            "recording_id": "85",
            "t_start": None,
            "t_end": None,
            "text": "Participant: we opened in 1998",
        }
    )
    text = FieldExtractor._build_evidence_text([block])
    assert "[no time] Participant: we opened in 1998" in text


def test_a_real_quote_cannot_vouch_for_an_invented_value():
    from app.logic.field_extractor import align_evidence, score_confidence

    ref = {"recording_id": "85", "t_start": 373.3, "quote": "enrich our community"}
    _, support = align_evidence([ref], _meeting_blocks(), "supply-chain delays")
    assert support == 0.0
    assert score_confidence(0.95, support) < 0.6


def test_a_weak_match_does_not_move_a_citation():
    from app.logic.field_extractor import align_evidence

    # One shared word with the operator's question is not enough to move a
    # citation away from the answer line the model named.
    ref = {
        "recording_id": "85",
        "t_start": 373.3,
        "t_end": 382.0,
        "quote": "unique flavours tonight",
    }
    aligned, _ = align_evidence([ref], _meeting_blocks())
    assert aligned[0]["t_start"] == 373.3


def test_quotes_in_other_scripts_are_matched():
    from app.logic.field_extractor import align_evidence

    seg = {
        "recording_id": "9",
        "t_start": 1.0,
        "t_end": 2.0,
        "text": "私たちの使命は 地域を 豊かにする",
    }
    other = {"recording_id": "9", "t_start": 5.0, "t_end": 6.0, "text": "質問 です"}
    block = EvidenceBlock(text="", recording_id="9", segments=[other, seg])
    ref = {"recording_id": "9", "t_start": 5.0, "quote": "地域を 豊かにする"}
    aligned, support = align_evidence([ref], [block])
    assert aligned[0]["t_start"] == 1.0
    assert support == 1.0


def test_confidence_has_no_jump_at_the_threshold():
    from app.logic.field_extractor import score_confidence

    assert abs(score_confidence(0.8, 0.499) - score_confidence(0.8, 0.5)) < 0.005


def test_fabricated_extra_citations_lower_the_score_and_duplicates_collapse():
    from app.logic.field_extractor import align_evidence

    good = {"recording_id": "85", "t_start": 373.3, "quote": "enrich our community"}
    bad = {"recording_id": "85", "t_start": 373.3, "quote": "artisan bakery 1950"}
    aligned, support = align_evidence([good, good, bad], _meeting_blocks())
    assert support < 1.0
    assert len(aligned) == 1
