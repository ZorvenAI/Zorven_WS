"""#725 · an open CONFLICT keeps the values it's about.

J-05 marked a reviewed row CONFLICT and threw the challenging value away, so
the review card said "Conflict" without showing what with. The bulk endpoint
now stores each competing value on the row as a candidate, and the reviewer
resolves the dispute by picking one through the ordinary edit action.

No mocks: real test DB through DRF's client.
"""

from __future__ import annotations

import pytest
from django.db import connection
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from apps.onboarding.models import (
    CONFLICT_CANDIDATE_LIMIT,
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
from onboarding.models import Company
from tenants.models import Membership

pytestmark = pytest.mark.django_db

FIELD = "mission_statement"


@pytest.fixture
def admin(tenant):  # noqa: F811
    return member(tenant, Membership.Role.ADMIN, "s725_admin")


def _record(value, status="CONFLICT", t_start=12.5):
    record = {
        "model_name": "Company",
        "field_name": FIELD,
        "extracted_value": value,
        "confidence": 0.82,
        "classification": "SECONDARY",
        "source_span": {"recording_id": "r1", "t_start": t_start, "t_end": 18.0},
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


def _reviewed_row(tenant, session, status=ProvenanceStatus.CONFIRMED):  # noqa: F811
    return make_provenance(
        session=session,
        tenant=tenant,
        field_name=FIELD,
        extracted_value="reviewed",
        status=status,
    )


def _values(row):
    row.refresh_from_db()
    return [c["value"] for c in row.conflict_candidates]


# ── AC-1 · marking a dispute stores the challenger ────────────────────


def test_marking_stores_the_first_candidate(tenant, session):  # noqa: F811
    row = _reviewed_row(tenant, session)

    _bulk(tenant, session, _record("challenger"))

    row.refresh_from_db()
    assert row.status == ProvenanceStatus.CONFLICT
    assert row.extracted_value == "reviewed"
    assert row.final_value is None
    [cand] = row.conflict_candidates
    assert cand["value"] == "challenger"
    assert cand["confidence"] == 0.82
    assert cand["classification"] == "SECONDARY"
    assert cand["source_span"]["t_start"] == 12.5
    assert cand["added_at"]


# ── AC-2 · later values are added, duplicates are not ─────────────────


def test_a_later_value_is_added(tenant, session):  # noqa: F811
    row = _reviewed_row(tenant, session)
    _bulk(tenant, session, _record("challenger"))

    body = _bulk(tenant, session, _record("another"))

    assert _values(row) == ["challenger", "another"]
    assert body["candidates_added"] == [FIELD]
    assert row.status == ProvenanceStatus.CONFLICT
    assert row.extracted_value == "reviewed"


@pytest.mark.parametrize("repeat", ["challenger", "reviewed"])
def test_a_repeated_or_current_value_is_not_added(
    tenant, session, repeat  # noqa: F811
):
    row = _reviewed_row(tenant, session)
    _bulk(tenant, session, _record("challenger"))

    body = _bulk(tenant, session, _record(repeat))

    assert _values(row) == ["challenger"]
    assert body["candidates_added"] == []


def test_an_edited_rows_value_counts_as_current(tenant, session):  # noqa: F811
    row = _reviewed_row(tenant, session, ProvenanceStatus.EDITED)
    FieldProvenance.objects.filter(pk=row.pk).update(final_value="reviewer's")
    _bulk(tenant, session, _record("challenger"))

    _bulk(tenant, session, _record("reviewer's"))

    assert _values(row) == ["challenger"]


def test_the_newest_candidates_are_kept(tenant, session):  # noqa: F811
    row = _reviewed_row(tenant, session)
    _bulk(tenant, session, _record("v0"))

    for i in range(1, CONFLICT_CANDIDATE_LIMIT + 2):
        _bulk(tenant, session, _record(f"v{i}"))

    expected = [f"v{i}" for i in range(2, CONFLICT_CANDIDATE_LIMIT + 2)]
    assert _values(row) == expected


def test_a_pending_record_adds_nothing(tenant, session):  # noqa: F811
    row = _reviewed_row(tenant, session)
    _bulk(tenant, session, _record("challenger"))

    body = _bulk(tenant, session, _record("not a conflict", status=None))

    assert _values(row) == ["challenger"]
    assert body["skipped"][0]["reason"] == "conflict_open"


# ── AC-4 · a new dispute starts clean ─────────────────────────────────


def test_a_reopened_dispute_replaces_old_candidates(
    tenant, session, admin  # noqa: F811
):
    row = _reviewed_row(tenant, session)
    _bulk(tenant, session, _record("first dispute"))
    _bulk(tenant, session, _record("also first dispute"))
    assert (
        client_for(admin, tenant).post(f"{PROVENANCE}{row.pk}/confirm/").status_code
        == 200
    )

    _bulk(tenant, session, _record("second dispute"))

    assert _values(row) == ["second dispute"]
    assert row.status == ProvenanceStatus.CONFLICT


# ── AC-6 / AC-7 · the review API returns them; picking one resolves ───


def test_the_review_api_returns_candidates(tenant, session, admin):  # noqa: F811
    row = _reviewed_row(tenant, session)
    _bulk(tenant, session, _record("challenger"))

    resp = client_for(admin, tenant).get(f"{PROVENANCE}{row.pk}/")

    assert resp.status_code == 200, resp.data
    assert [c["value"] for c in resp.json()["conflict_candidates"]] == ["challenger"]


def test_candidates_are_read_only(tenant, session, admin):  # noqa: F811
    row = _reviewed_row(tenant, session)
    _bulk(tenant, session, _record("challenger"))

    resp = client_for(admin, tenant).post(
        f"{PROVENANCE}{row.pk}/edit/",
        {"final_value": "mine", "conflict_candidates": [{"value": "forged"}]},
        format="json",
    )

    # The edit resolves the dispute and clears the list; the client's own
    # list is ignored, never stored.
    assert resp.status_code == 200, resp.data
    assert _values(row) == []


def test_picking_a_candidate_resolves_and_writes_profile(
    tenant, session, admin  # noqa: F811
):
    row = _reviewed_row(tenant, session)
    _bulk(tenant, session, _record("challenger"))

    resp = client_for(admin, tenant).post(
        f"{PROVENANCE}{row.pk}/edit/", {"final_value": "challenger"}, format="json"
    )

    assert resp.status_code == 200, resp.data
    row.refresh_from_db()
    assert row.status == ProvenanceStatus.EDITED
    assert row.final_value == "challenger"
    assert row.extracted_value == "reviewed"
    assert Company.objects.get(pk=session.company_id).mission_statement == (
        "challenger"
    )


# ── review fixes · no dispute that isn't one ──────────────────────────


def test_a_candidate_for_a_closed_dispute_does_not_reopen_it(
    tenant, session, admin  # noqa: F811
):
    """OIA read the row as CONFLICT; the reviewer resolved it mid-run."""
    row = _reviewed_row(tenant, session)
    _bulk(tenant, session, _record("challenger"))
    picked = client_for(admin, tenant).post(
        f"{PROVENANCE}{row.pk}/edit/", {"final_value": "challenger"}, format="json"
    )
    assert picked.status_code == 200, picked.data

    body = _bulk(tenant, session, {**_record("late value"), "candidate": True})

    row.refresh_from_db()
    assert row.status == ProvenanceStatus.EDITED
    assert row.conflict_candidates == []
    assert body["skipped"][0]["reason"] == "dispute_closed"
    assert body["conflicts"] == []


@pytest.mark.parametrize(
    "reviewed, current",
    [(ProvenanceStatus.CONFIRMED, "reviewed"), (ProvenanceStatus.EDITED, "mine")],
)
def test_a_challenger_equal_to_the_reviewed_value_opens_no_dispute(
    tenant, session, reviewed, current  # noqa: F811
):
    row = _reviewed_row(tenant, session, reviewed)
    if reviewed == ProvenanceStatus.EDITED:
        FieldProvenance.objects.filter(pk=row.pk).update(final_value=current)

    body = _bulk(tenant, session, _record(current))

    row.refresh_from_db()
    assert row.status == reviewed
    assert row.conflict_candidates == []
    assert body["skipped"][0]["reason"] == "same_as_reviewed"
    assert body["conflicts"] == []


@pytest.mark.parametrize("action", ["confirm", "edit"])
def test_resolving_clears_the_candidates(tenant, session, admin, action):  # noqa: F811
    row = _reviewed_row(tenant, session)
    _bulk(tenant, session, _record("challenger"))
    _bulk(tenant, session, _record("another"))

    client = client_for(admin, tenant)
    if action == "confirm":
        resp = client.post(f"{PROVENANCE}{row.pk}/confirm/")
    else:
        resp = client.post(
            f"{PROVENANCE}{row.pk}/edit/", {"final_value": "another"}, format="json"
        )
    assert resp.status_code == 200, resp.data

    row.refresh_from_db()
    assert row.conflict_candidates == []
    assert resp.json()["conflict_candidates"] == []


# ── migration · the column has a database default ─────────────────────


def test_column_has_a_database_default(session):  # noqa: F811
    """A backend on the previous release inserts without the column (2.6)."""
    with connection.cursor() as cur:
        cur.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'onboarding_sessions_fieldprovenance' "
            "AND column_name = 'conflict_candidates'"
        )
        (default,) = cur.fetchone()
    assert default is not None and "[]" in default


# ── property: candidates stay bounded, distinct and separate ──────────


@pytest.mark.property
@settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    values=st.lists(
        st.sampled_from(["a", "b", "c", "d", "e", "f", "g", "reviewed"]),
        min_size=1,
        max_size=10,
    )
)
def test_candidates_are_bounded_distinct_and_never_current(
    tenant, session, values  # noqa: F811
):
    row = _reviewed_row(tenant, session)
    try:
        _bulk(tenant, session, _record("first"))
        for v in values:
            _bulk(tenant, session, _record(v))

        stored = _values(row)
        assert len(stored) <= CONFLICT_CANDIDATE_LIMIT
        assert len(stored) == len(set(stored))
        assert "reviewed" not in stored
        assert row.status == ProvenanceStatus.CONFLICT
        assert row.extracted_value == "reviewed"
        assert row.final_value is None
    finally:
        FieldProvenance.objects.filter(session=session).delete()


# ── integration: dispute, more evidence, pick one, submit ─────────────


@pytest.mark.integration
def test_reviewer_picks_a_competing_value_then_submits(
    tenant, session, admin  # noqa: F811
):
    reviewer = client_for(admin, tenant)

    # 1. First run records the field; the reviewer confirms it.
    _bulk(tenant, session, _record("first run", status=None))
    row = FieldProvenance.objects.get(session=session, field_name=FIELD)
    assert reviewer.post(f"{PROVENANCE}{row.pk}/confirm/").status_code == 200

    # 2. A run disagrees; 3. a later run proposes another value.
    _bulk(tenant, session, _record("second run"))
    _bulk(tenant, session, _record("third run", t_start=40.0))
    assert _values(row) == ["second run", "third run"]

    # 4. The review can't be submitted while the dispute is open.
    type(session).objects.filter(pk=session.pk).update(
        status=SessionStatus.REVIEW_PENDING
    )
    url = f"/api/v1/onboarding/sessions/{session.pk}/"
    blocked = reviewer.patch(url, {"status": "CONFIRMED"}, format="json")
    assert blocked.status_code == 409, blocked.data

    # 5. The Admin picks the second candidate.
    picked = reviewer.post(
        f"{PROVENANCE}{row.pk}/edit/", {"final_value": "third run"}, format="json"
    )
    assert picked.status_code == 200, picked.data

    row.refresh_from_db()
    assert row.status == ProvenanceStatus.EDITED
    assert Company.objects.get(pk=session.company_id).mission_statement == ("third run")
    submit = reviewer.patch(url, {"status": "CONFIRMED"}, format="json")
    assert submit.status_code == 200, submit.data
