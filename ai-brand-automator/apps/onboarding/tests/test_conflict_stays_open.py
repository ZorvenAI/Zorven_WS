"""#723 · an open CONFLICT stays open across extraction runs.

A CONFLICT row is a dispute waiting for a reviewer. The bulk-provenance
endpoint used to treat it as unreviewed: any later record for that field took
the "update existing" branch, overwrote ``extracted_value`` and reset the row
to PENDING, so the dispute vanished from review and the submit stopped
blocking on it.

No mocks: real test DB through DRF's client.
"""

from __future__ import annotations

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from apps.onboarding.models import (
    FieldClassification,
    FieldProvenance,
    ProvenanceStatus,
    SessionStatus,
)
from apps.onboarding.tests.factories import make_provenance
from apps.onboarding.tests.test_field_extraction_internal import (  # noqa: F401
    PROVENANCE_BULK_URL,
    _service_client,
    company,
    session,
    tenant,
)
from apps.onboarding.tests.test_provenance_api import PROVENANCE, client_for, member
from tenants.models import Membership

pytestmark = pytest.mark.django_db

FIELD = "mission_statement"


@pytest.fixture
def admin(tenant):  # noqa: F811
    return member(tenant, Membership.Role.ADMIN, "s723_admin")


def _record(value, status=None):
    record = {
        "model_name": "Company",
        "field_name": FIELD,
        "extracted_value": value,
        "confidence": 0.9,
        "classification": "SECONDARY",
        "source_span": {"text": value},
    }
    if status is not None:
        record["status"] = status
    return record


def _bulk(tenant, session, *records):  # noqa: F811
    resp = _service_client(tenant).post(
        PROVENANCE_BULK_URL.format(pk=session.pk),
        {"records": list(records)},
        format="json",
    )
    assert resp.status_code == 200, resp.data
    return resp.json()


def _conflict_row(tenant, session, value="disputed"):  # noqa: F811
    return make_provenance(
        session=session,
        tenant=tenant,
        field_name=FIELD,
        extracted_value=value,
        classification=FieldClassification.SECONDARY,
        status=ProvenanceStatus.CONFLICT,
    )


def _assert_untouched(row, value="disputed"):
    row.refresh_from_db()
    assert row.status == ProvenanceStatus.CONFLICT
    assert row.extracted_value == value


# ── AC-3 · the bulk endpoint never reopens a dispute ───────────────────


# A CONFLICT record for an open dispute adds a candidate instead (#725,
# test_conflict_candidates.py); the row's status and values still hold.
@pytest.mark.parametrize("incoming", [None, "PENDING"])
def test_bulk_record_leaves_conflict_row(tenant, session, incoming):  # noqa: F811
    row = _conflict_row(tenant, session)

    body = _bulk(tenant, session, _record("a later run", status=incoming))

    _assert_untouched(row)
    assert body["updated"] == 0
    assert body["created"] == 0
    assert body["conflicts"] == []
    assert body["skipped"] == [
        {"field_name": FIELD, "reason": "conflict_open", "status": "CONFLICT"}
    ]


# ── AC-4 · marking a reviewed row still works ─────────────────────────


@pytest.mark.parametrize(
    "reviewed", [ProvenanceStatus.CONFIRMED, ProvenanceStatus.EDITED]
)
def test_bulk_conflict_record_still_marks_reviewed_row(
    tenant, session, reviewed  # noqa: F811
):
    row = make_provenance(
        session=session,
        tenant=tenant,
        field_name=FIELD,
        extracted_value="reviewed",
        status=reviewed,
    )

    body = _bulk(tenant, session, _record("challenger", status="CONFLICT"))

    row.refresh_from_db()
    assert row.status == ProvenanceStatus.CONFLICT
    assert row.extracted_value == "reviewed"
    assert body["conflicts"][0]["marked"] is True
    # The response reports what the row was before it was marked.
    assert body["conflicts"][0]["existing_status"] == reviewed


# ── AC-6 · resolving the dispute makes the field protected again ──────


def test_resolved_conflict_is_protected_again(tenant, session, admin):  # noqa: F811
    row = _conflict_row(tenant, session)

    resp = client_for(admin, tenant).post(f"{PROVENANCE}{row.pk}/confirm/")
    assert resp.status_code == 200, resp.data

    body = _bulk(tenant, session, _record("a later run"))

    row.refresh_from_db()
    assert row.status == ProvenanceStatus.CONFIRMED
    assert row.extracted_value == "disputed"
    assert body["skipped"][0]["reason"] == "protected"


# ── property: no record sequence moves an open dispute ────────────────


@pytest.mark.property
@settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    runs=st.lists(
        st.tuples(
            st.text(min_size=1, max_size=40),
            st.sampled_from([None, "PENDING", "CONFLICT"]),
        ),
        min_size=1,
        max_size=5,
    )
)
def test_no_record_sequence_reopens_a_conflict(tenant, session, runs):  # noqa: F811
    row = _conflict_row(tenant, session)
    try:
        for value, status in runs:
            _bulk(tenant, session, _record(value, status=status))
        row.refresh_from_db()
        assert row.status == ProvenanceStatus.CONFLICT
        assert row.extracted_value == "disputed"
    finally:
        FieldProvenance.objects.filter(session=session).delete()


# ── integration: a re-run over an open dispute, then submit ───────────


@pytest.mark.integration
def test_rerun_keeps_dispute_and_submit_blocks(tenant, session, admin):  # noqa: F811
    """First run, review, conflict, second run, submit, resolve, third run."""
    reviewer = client_for(admin, tenant)

    # 1. First run records the field; the reviewer confirms it.
    _bulk(tenant, session, _record("first run"))
    row = FieldProvenance.objects.get(session=session, field_name=FIELD)
    assert reviewer.post(f"{PROVENANCE}{row.pk}/confirm/").status_code == 200

    # 2. A run disagrees: OIA signals a conflict on the confirmed row.
    _bulk(tenant, session, _record("challenger", status="CONFLICT"))
    _assert_untouched(row, "first run")

    # 3. A second run sends both shapes OIA could send for the field.
    body = _bulk(
        tenant,
        session,
        _record("second run"),
        _record("third candidate", status="CONFLICT"),
    )
    _assert_untouched(row, "first run")
    # The PENDING record is skipped; the CONFLICT one becomes a candidate.
    assert [s["reason"] for s in body["skipped"]] == ["conflict_open"]
    assert body["candidates_added"] == [FIELD]

    # 4. Submitting the review still refuses (AC-5).
    type(session).objects.filter(pk=session.pk).update(
        status=SessionStatus.REVIEW_PENDING
    )
    submit = reviewer.patch(
        f"/api/v1/onboarding/sessions/{session.pk}/",
        {"status": "CONFIRMED"},
        format="json",
    )
    assert submit.status_code == 409, submit.data
    assert submit.json()["code"] == "UNRESOLVED_CONFLICTS"
    assert submit.json()["unresolved_fields"] == [FIELD]

    # 5. The reviewer resolves it; a third run is then skipped as protected.
    edit = reviewer.post(
        f"{PROVENANCE}{row.pk}/edit/", {"final_value": "settled"}, format="json"
    )
    assert edit.status_code == 200, edit.data
    body = _bulk(tenant, session, _record("third run"))
    row.refresh_from_db()
    assert row.status == ProvenanceStatus.EDITED
    assert row.final_value == "settled"
    assert body["skipped"][0]["reason"] == "protected"
