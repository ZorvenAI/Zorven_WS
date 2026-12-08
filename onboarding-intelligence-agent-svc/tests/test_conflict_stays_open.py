"""#723 · a field already in CONFLICT is left for the reviewer.

PG-06 used to protect only CONFIRMED and EDITED rows, so a later run treated
an open dispute as unreviewed and planned to write it. Treating CONFLICT as a
protected hit would have been worse: every run would re-raise the conflict,
re-send a CONFLICT record and publish another escalation. An open dispute is
now skipped as ``conflict_open`` and never raised again.

Pure functions: no network, no stand-ins.
"""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.logic.field_extractor import (
    PROTECTED_STATUSES,
    ExtractedField,
    ExtractionResult,
    FieldExtractor,
)

pytestmark = pytest.mark.unit


def _candidate(name: str, value: Any = "new value") -> ExtractedField:
    return ExtractedField(
        field_name=name,
        value=value,
        confidence=0.9,
        evidence=[{"recording_id": "rec-1", "t_start": 1.0, "t_end": 2.0}],
        classification="SECONDARY",
    )


def _row(name: str, status: str) -> dict[str, Any]:
    return {
        "model_name": "Company",
        "field_name": name,
        "status": status,
        "extracted_value": "existing value",
    }


def _check(candidates, rows):
    protected = FieldExtractor._build_protected_set(rows)
    return FieldExtractor._check_protected(candidates, protected)


# ── AC-1 · CONFLICT is protected and not re-raised ────────────────────


def test_conflict_row_is_protected():
    protected = FieldExtractor._build_protected_set([_row("name", "CONFLICT")])
    assert "Company.name" in protected


def test_conflict_row_is_not_re_raised():
    writable, skipped, conflicts = _check(
        [_candidate("name")], [_row("name", "CONFLICT")]
    )
    assert writable == []
    assert conflicts == []
    assert skipped == [
        {"field_name": "name", "reason": "conflict_open", "status": "CONFLICT"}
    ]


@pytest.mark.parametrize("status", ["CONFIRMED", "EDITED"])
def test_reviewed_row_still_raises_conflict(status):
    writable, skipped, conflicts = _check([_candidate("name")], [_row("name", status)])
    assert writable == []
    assert [c["field_name"] for c in conflicts] == ["name"]
    assert conflicts[0]["existing_status"] == status
    assert skipped[0]["reason"] == "protected"


def test_pending_row_is_still_writable():
    writable, skipped, conflicts = _check(
        [_candidate("name")], [_row("name", "PENDING")]
    )
    assert [f.field_name for f in writable] == ["name"]
    assert skipped == conflicts == []


# ── AC-2 · the summary names open disputes, values stay out ───────────


def test_open_conflicts_lists_names_only():
    _w, skipped, _c = _check(
        [_candidate("name", "secret"), _candidate("mission_statement")],
        [_row("name", "CONFLICT"), _row("mission_statement", "CONFIRMED")],
    )
    result = ExtractionResult(fields_skipped=skipped)
    assert result.open_conflicts() == ["name"]


def test_open_conflicts_includes_disputes_this_run_did_not_extract():
    """A dispute the transcript no longer mentions still blocks submit."""
    result = ExtractionResult(disputed_before=["industry"])
    assert result.open_conflicts() == ["industry"]


async def test_extract_all_reports_disputes_even_without_evidence():
    class _Settings:
        EXTRACTION_MAX_STEPS = 1
        EXTRACTION_RETRY_LIMIT = 0
        EXTRACTION_TEMPERATURE = 0.0

    extractor = FieldExtractor(llm=None, settings=_Settings())  # type: ignore[arg-type]
    result = await extractor.extract_all(
        evidence_blocks=[],
        existing_provenance=[
            _row("industry", "CONFLICT"),
            _row("name", "CONFIRMED"),
        ],
    )
    assert result.open_conflicts() == ["industry"]


def test_open_conflict_still_counts_as_kept():
    """Stale-row cleanup must never treat an open dispute as unsupported."""
    _w, skipped, _c = _check([_candidate("name")], [_row("name", "CONFLICT")])
    result = ExtractionResult(fields_skipped=skipped)
    assert {"model_name": "Company", "field_name": "name"} in result.kept_fields()


# ── property: a settled field is never writable ───────────────────────

_FIELDS = ["name", "mission_statement", "industry", "brand_voice", "competitors"]
_STATUSES = ["PENDING", "CONFIRMED", "EDITED", "CONFLICT", "REJECTED", ""]


@pytest.mark.property
@given(
    statuses=st.fixed_dictionaries(
        {}, optional={f: st.sampled_from(_STATUSES) for f in _FIELDS}
    ),
    asked=st.lists(st.sampled_from(_FIELDS), unique=True),
)
def test_settled_fields_are_never_written_and_disputes_never_re_raised(statuses, asked):
    rows = [_row(name, status) for name, status in statuses.items()]
    writable, skipped, conflicts = _check([_candidate(n) for n in asked], rows)

    for f in writable:
        assert statuses.get(f.field_name) not in PROTECTED_STATUSES
    for c in conflicts:
        # Each raised conflict is on the row it was raised against.
        assert c["existing_status"] == statuses[c["field_name"]]
        assert c["existing_status"] != "CONFLICT"
    assert len(writable) + len(skipped) == len(asked)


# ── #725 · values for an open dispute go to the reviewer's candidates ─


def _open_records(candidates, rows):
    protected = FieldExtractor._build_protected_set(rows)
    return FieldExtractor._open_conflict_records(candidates, protected)


def test_open_dispute_value_becomes_a_conflict_record():
    f = _candidate("name", "A new name")
    [record] = _open_records([f], [_row("name", "CONFLICT")])
    assert record == {
        "model_name": "Company",
        "field_name": "name",
        "extracted_value": "A new name",
        "confidence": 0.9,
        "classification": "SECONDARY",
        "source_span": f.evidence[0],
        "status": "CONFLICT",
        "candidate": True,
    }


@pytest.mark.parametrize("status", ["PENDING", "CONFIRMED", "EDITED"])
def test_only_open_disputes_produce_candidate_records(status):
    assert _open_records([_candidate("name")], [_row("name", status)]) == []


def test_open_dispute_still_raises_no_escalation():
    """The record goes to Django; no new conflict means no new escalation."""
    _w, _s, conflicts = _check([_candidate("name")], [_row("name", "CONFLICT")])
    assert conflicts == []


def test_candidate_values_stay_out_of_the_summary_fields():
    """Summary fields are names and counts only (AC-7)."""
    rows = [_row("name", "CONFLICT")]
    candidates = [_candidate("name", "secret value")]
    _w, skipped, _c = _check(candidates, rows)
    result = ExtractionResult(
        fields_skipped=skipped,
        open_conflict_records=_open_records(candidates, rows),
    )
    assert "secret value" not in repr(result.fields_skipped)
    assert "secret value" not in repr(result.open_conflicts())
    assert "secret value" not in repr(result.kept_fields())


# ── #725 review · challengers and candidates pass OG-02 and OG-05 ──────

_OWN_TENANT = "aaaaaaaa-1111-2222-3333-444444444444"
_FOREIGN = "bbbbbbbb-5555-6666-7777-888888888888"


def _egress_result(value: Any) -> ExtractionResult:
    rows = [_row("name", "CONFLICT"), _row("mission_statement", "CONFIRMED")]
    candidates = [_candidate("name", value), _candidate("mission_statement", value)]
    _w, skipped, conflicts = _check(candidates, rows)
    return ExtractionResult(
        fields_skipped=skipped,
        conflicts=conflicts,
        open_conflict_records=_open_records(candidates, rows),
    )


def test_candidate_records_are_marked_as_candidates():
    [record] = _open_records([_candidate("name")], [_row("name", "CONFLICT")])
    assert record["candidate"] is True


def test_egress_redaction_covers_challengers_and_candidates():
    result = _egress_result("Write to jane.doe@example.com for orders")

    FieldExtractor._apply_egress_redaction(result)

    assert "jane.doe@example.com" not in repr(result.open_conflict_records)
    assert "jane.doe@example.com" not in repr(
        [c["new_value"] for c in result.conflicts]
    )


@pytest.mark.parametrize("where", ["candidate", "challenger"])
def test_tenant_isolation_covers_challengers_and_candidates(where):
    from app.logic.guardrails import GuardrailViolation

    result = _egress_result("plain value")
    entries, key = (
        (result.open_conflict_records, "extracted_value")
        if where == "candidate"
        else (result.conflicts, "new_value")
    )
    entries[0][key] = f"Company ref: {_FOREIGN}"

    with pytest.raises(GuardrailViolation) as exc:
        FieldExtractor._check_tenant_isolation(result, _OWN_TENANT)
    assert exc.value.verdict.rule_id == "OG-05"


def test_tenant_isolation_passes_own_tenant_ids():
    result = _egress_result(f"Company ref: {_OWN_TENANT}")
    before = repr(result)

    FieldExtractor._check_tenant_isolation(result, _OWN_TENANT)

    # No block raised, and the scan changed nothing it checked.
    assert repr(result) == before
    assert result.open_conflict_records[0]["extracted_value"] == (
        f"Company ref: {_OWN_TENANT}"
    )
