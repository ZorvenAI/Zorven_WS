"""Re-run cleanup: which fields a PROCESS run vouches for.

Django removes a session's unreviewed values from earlier runs that the new
run did not produce, on the SUCCEEDED callback, using ``keep_fields``. The
dangerous direction is sending it when the run could not see every field: a
page lost to an LLM outage would then delete good values. These tests pin
that ``keep_fields`` exists only for a complete result, and that the callback
carries it over a real HTTP request.
"""

from __future__ import annotations

from app.logic.field_extractor import ExtractionResult, PageResult
from app.logic.process_executor import ProcessExecutor
from app.services.backend_client import BackendClient
from tests.test_backend_client import breaker, django_stub  # noqa: F401


def _result(*errors: str | None) -> ExtractionResult:
    return ExtractionResult(
        pages=[PageResult(page=i, label=f"p{i}", error=e) for i, e in enumerate(errors)]
    )


def test_a_result_with_every_page_extracted_is_complete():
    assert _result(None, None, None).complete


def test_one_failed_page_makes_the_result_incomplete():
    assert not _result(None, "LLM unavailable: timeout", None).complete


def test_no_pages_is_not_complete():
    # No evidence, or the step budget ran out before any page: nothing was
    # looked at, so nothing can be called unsupported.
    assert not ExtractionResult().complete


def test_kept_fields_covers_written_protected_and_conflicting_fields():
    result = _result(None)
    result.fields_written = [{"field_name": "tagline"}]
    result.fields_skipped = [{"field_name": "vision", "reason": "protected"}]
    result.conflicts = [{"field_name": "mission"}]

    assert result.kept_fields() == [
        {"model_name": "Company", "field_name": n}
        for n in ("mission", "tagline", "vision")
    ]


def test_a_complete_run_that_found_nothing_keeps_nothing():
    # Every page ran and nothing was supported: all earlier unreviewed
    # values are stale, which an empty list (not None) says.
    assert _result(None, None).kept_fields() == []


async def _send(stub, **kwargs) -> dict:
    client = BackendClient(stub["url"], "tok", breaker=breaker())
    executor = ProcessExecutor(redis=None, backend=client)  # type: ignore[arg-type]
    stub["status"] = 200
    stub["body"] = {"status": "REVIEW_PENDING"}
    await executor._callback(
        callback_url=f"{stub['url']}/api/v1/onboarding/internal/sessions/6/"
        "process/callback/",
        tenant_id="t-1",
        job_id="job-1",
        status="SUCCEEDED",
        summary={},
        **kwargs,
    )
    return stub["requests"][-1]["body"]


async def test_the_callback_carries_keep_fields(django_stub):  # noqa: F811
    keep = [{"model_name": "Company", "field_name": "tagline"}]
    body = await _send(django_stub, keep_fields=keep)
    assert body["keep_fields"] == keep


async def test_an_empty_keep_list_is_still_sent(django_stub):  # noqa: F811
    body = await _send(django_stub, keep_fields=[])
    assert body["keep_fields"] == []


async def test_no_keep_fields_means_no_cleanup(django_stub):  # noqa: F811
    body = await _send(django_stub)
    assert "keep_fields" not in body


# ── Write-back: provenance only for what the company record received ─────


def _field(name: str) -> dict:
    return {
        "model_name": "Company",
        "field_name": name,
        "value": f"{name}-value",
        "confidence": 0.9,
        "classification": "SECONDARY",
        "evidence": [{"recording_id": "1", "t_start": 1.0, "t_end": 2.0}],
    }


async def _write_back(stub, patch_status: int, patch_body: dict):
    """Run ``_write_back`` against the real stub. The stub answers every
    request with one status/body, so the PATCH reply is set first and the
    bulk POST sees the same body -- only the PATCH reply matters here."""
    stub["status"] = patch_status
    stub["body"] = patch_body
    client = BackendClient(stub["url"], "tok", breaker=breaker())
    executor = ProcessExecutor(redis=None, backend=client)  # type: ignore[arg-type]
    result = await executor._write_back(
        tenant_id="t-1",
        session_id="6",
        company_id=10,
        fields_written=[_field("industry"), _field("sales_channels")],
        job_id="job-1",
    )
    bulk = [r for r in stub["requests"] if r["path"].endswith("/provenance/bulk/")]
    return result, bulk


async def test_a_rejected_field_gets_no_provenance(django_stub):  # noqa: F811
    """Django stored industry but refused sales_channels: review must not
    show a sales_channels value the company record never received."""
    (ok, rejected), bulk = await _write_back(
        django_stub,
        200,
        {"fields_written": ["industry"], "invalid_fields": {"sales_channels": []}},
    )

    assert ok is True
    assert rejected == ["sales_channels"]
    assert len(bulk) == 1
    assert [r["field_name"] for r in bulk[0]["body"]["records"]] == ["industry"]


async def test_a_failed_company_write_records_no_provenance(django_stub):  # noqa: F811
    (ok, rejected), bulk = await _write_back(django_stub, 400, {"error": "bad"})

    assert ok is False
    assert rejected == []
    assert bulk == []


async def test_a_full_write_records_every_field(django_stub):  # noqa: F811
    (ok, rejected), bulk = await _write_back(
        django_stub, 200, {"fields_written": ["industry", "sales_channels"]}
    )

    assert ok is True and rejected == []
    assert {r["field_name"] for r in bulk[0]["body"]["records"]} == {
        "industry",
        "sales_channels",
    }
