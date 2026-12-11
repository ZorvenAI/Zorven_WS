"""#728 · picking a competing value is not a correction.

Since #725 a reviewer settles a CONFLICT by choosing one of its competing
values, through the ordinary edit action. The server couldn't tell that from
a typed value, so EVT-109 said EDIT (with the distance from the first
extraction) and L-02 queued a golden candidate scoring an extraction a human
had already accepted as wrong. A pick now says ``from_candidate``; the server
checks the value really is a candidate, records EVT-109 as PICK with distance
0, and sends no golden candidate.

No mocks: real test DB through DRF's client, and a real local HTTP server
standing in for OIA's skill endpoint, as in test_generated_provenance.
"""

from __future__ import annotations

import logging

import pytest
from django.test import TestCase, override_settings
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from apps.onboarding.models import FieldClassification, FieldProvenance
from apps.onboarding.models import ProvenanceStatus
from apps.onboarding.tests.factories import make_provenance
from apps.onboarding.tests.test_field_extraction_internal import (  # noqa: F401
    PROVENANCE_BULK_URL,
    _service_client,
    company,
    session,
    tenant,
)
from apps.onboarding.tests.test_generated_provenance import oia_stub  # noqa: F401
from apps.onboarding.tests.test_provenance_api import PROVENANCE, client_for, member
from onboarding.models import Company
from tenants.models import Membership

pytestmark = pytest.mark.django_db

FIELD = "mission_statement"
STALE = (
    "That competing value is no longer offered. "
    "The field now shows its current values."
)


@pytest.fixture
def admin(tenant):  # noqa: F811
    return member(tenant, Membership.Role.ADMIN, "s728_admin")


@pytest.fixture
def editor(tenant):  # noqa: F811
    return member(tenant, Membership.Role.EDITOR, "s728_editor")


@pytest.fixture
def golden(oia_stub):  # noqa: F811
    """Run the golden-candidate task inline against the local OIA stub.

    Yields the list of skill requests OIA received."""
    from brand_automator.celery import app

    url, seen = oia_stub
    eager = app.conf.task_always_eager
    app.conf.task_always_eager = True
    try:
        with override_settings(OIA_SERVICE_URL=url):
            yield seen
    finally:
        app.conf.task_always_eager = eager


@pytest.fixture
def evt109(caplog):
    """The EVT-109 events the review actions emitted, read from the
    suppressed-emission log line (Kafka is off in tests, as in production).

    Yields a callable giving ``[(action, edit_distance), ...]``."""
    caplog.set_level(logging.DEBUG, logger="apps.onboarding.events")
    # Pinned off, as in production: a developer's local settings may turn
    # Kafka on, and then the event is queued rather than logged.
    off = override_settings(ONBOARDING_KAFKA_ENABLED=False)
    off.enable()

    def events():
        out = []
        for r in caplog.records:
            if r.getMessage().startswith("EVT-109 suppressed"):
                _field, action, distance = r.args
                out.append((action, distance))
        return out

    yield events
    off.disable()


def _dispute(
    tenant, session, *challengers, field=FIELD, reviewed="reviewed", **kw  # noqa: F811
):
    """A reviewed row, then put into CONFLICT by OIA with ``challengers``."""
    row = make_provenance(
        session=session,
        tenant=tenant,
        field_name=field,
        extracted_value=reviewed,
        status=ProvenanceStatus.CONFIRMED,
        **kw,
    )
    for value in challengers:
        resp = _service_client(tenant).post(
            PROVENANCE_BULK_URL.format(pk=session.pk),
            {
                "records": [
                    {
                        "model_name": "Company",
                        "field_name": field,
                        "extracted_value": value,
                        "confidence": 0.8,
                        "classification": kw.get("classification", "SECONDARY"),
                        "source_span": {
                            "recording_id": "r1",
                            "t_start": 3.0,
                            "t_end": 9.0,
                        },
                        "status": "CONFLICT",
                    }
                ]
            },
            format="json",
        )
        assert resp.status_code == 200, resp.data
    row.refresh_from_db()
    assert row.status == ProvenanceStatus.CONFLICT
    return row


def _edit(user, tenant, row, value, **body):  # noqa: F811
    # The golden candidate is queued on commit (#733); run those callbacks as
    # a real commit would.
    with TestCase.captureOnCommitCallbacks(execute=True):
        return client_for(user, tenant).post(
            f"{PROVENANCE}{row.pk}/edit/",
            {"final_value": value, **body},
            format="json",
        )


# ── a pick ────────────────────────────────────────────────────────────


def test_a_pick_is_recorded_as_a_pick_not_a_correction(
    tenant, session, admin, golden, evt109  # noqa: F811
):
    row = _dispute(tenant, session, "challenger")

    resp = _edit(admin, tenant, row, "challenger", from_candidate=True)

    assert resp.status_code == 200, resp.data
    row.refresh_from_db()
    assert row.status == ProvenanceStatus.EDITED
    assert row.final_value == "challenger"
    assert row.extracted_value == "reviewed"
    assert row.conflict_candidates == []
    assert evt109() == [("PICK", 0)]
    assert golden == []
    # #719 still applies: an Admin's pick reaches the profile.
    assert Company.objects.get(pk=session.company_id).mission_statement == (
        "challenger"
    )


def test_a_typed_edit_of_a_dispute_is_still_a_correction(
    tenant, session, admin, golden, evt109  # noqa: F811
):
    row = _dispute(tenant, session, "challenger")

    resp = _edit(admin, tenant, row, "reviewer's own")

    assert resp.status_code == 200, resp.data
    [(action, distance)] = evt109()
    assert action == "EDIT"
    assert distance > 0
    assert len(golden) == 1
    ic = golden[0]["input_context"]
    assert (ic["extracted_value"], ic["admin_final_value"]) == (
        "reviewed",
        "reviewer's own",
    )


def test_typing_a_candidates_text_without_the_flag_stays_an_edit(
    tenant, session, admin, golden, evt109  # noqa: F811
):
    # Only the card's "Use this value" sends the flag; the server doesn't
    # guess. (The wizard and the typed path never send it.)
    row = _dispute(tenant, session, "challenger")

    resp = _edit(admin, tenant, row, "challenger")

    assert resp.status_code == 200, resp.data
    assert [a for a, _ in evt109()] == ["EDIT"]
    assert len(golden) == 1


def test_an_editors_pick_stays_off_the_profile(
    tenant, session, editor, golden, evt109  # noqa: F811
):
    row = _dispute(tenant, session, "challenger")
    before = Company.objects.get(pk=session.company_id).mission_statement

    resp = _edit(editor, tenant, row, "challenger", from_candidate=True)

    assert resp.status_code == 200, resp.data
    assert evt109() == [("PICK", 0)]
    assert Company.objects.get(pk=session.company_id).mission_statement == before


def test_an_editor_still_cannot_pick_for_a_key_field(
    tenant, session, editor, evt109  # noqa: F811
):
    row = _dispute(
        tenant,
        session,
        "Challenger Ltd",
        field="legal_name",
        reviewed="Reviewed Ltd",
        classification=FieldClassification.KEY,
    )

    resp = _edit(editor, tenant, row, "Challenger Ltd", from_candidate=True)

    assert resp.status_code == 403
    row.refresh_from_db()
    assert row.status == ProvenanceStatus.CONFLICT
    assert evt109() == []


def test_a_structured_value_is_matched_as_json(
    tenant, session, admin, golden, evt109  # noqa: F811
):
    budget = {"currency": "USD", "min": 2000, "max": 5000, "period": "monthly"}
    row = _dispute(
        tenant,
        session,
        budget,
        field="marketing_budget_range",
        reviewed={**budget, "max": 3000},
    )

    # Same object, keys in another order: JSON equality, not text.
    picked = dict(reversed(list(budget.items())))
    resp = _edit(admin, tenant, row, picked, from_candidate=True)

    assert resp.status_code == 200, resp.data
    assert evt109() == [("PICK", 0)]
    assert golden == []


# ── the guard: only an offered value is a pick ──────────────────────────


def test_a_value_that_is_not_a_candidate_is_refused(
    tenant, session, admin, golden, evt109  # noqa: F811
):
    row = _dispute(tenant, session, "challenger")
    company_before = Company.objects.get(pk=session.company_id).mission_statement

    resp = _edit(admin, tenant, row, "forged", from_candidate=True)

    assert resp.status_code == 409
    assert resp.json() == {"final_value": STALE}
    row.refresh_from_db()
    assert row.status == ProvenanceStatus.CONFLICT
    assert row.final_value is None
    assert [c["value"] for c in row.conflict_candidates] == ["challenger"]
    assert Company.objects.get(pk=session.company_id).mission_statement == (
        company_before
    )
    assert evt109() == []
    assert golden == []


def test_a_pick_from_a_settled_dispute_is_refused(
    tenant, session, admin, evt109  # noqa: F811
):
    # Two reviewers had the card open; the other one settled it first.
    row = _dispute(tenant, session, "challenger")
    first = _edit(admin, tenant, row, "challenger", from_candidate=True)
    assert first.status_code == 200, first.data

    resp = _edit(admin, tenant, row, "challenger", from_candidate=True)

    assert resp.status_code == 409
    assert evt109() == [("PICK", 0)]


@pytest.mark.parametrize(
    "offered, sent",
    [
        ({"min": 1200, "max": 2600}, {"min": 1200.0, "max": 2600}),
        (1, True),
        ("1200", 1200),
    ],
    ids=["int-vs-float", "int-vs-bool", "str-vs-int"],
)
def test_a_value_only_loosely_equal_to_a_candidate_is_refused(
    tenant, session, admin, evt109, offered, sent  # noqa: F811
):
    # Python's == says 1200 == 1200.0 and 1 == True; a pick must be the
    # candidate itself, or a client could record its own value as a pick.
    row = make_provenance(
        session=session,
        tenant=tenant,
        field_name=FIELD,
        extracted_value="reviewed",
        status=ProvenanceStatus.CONFLICT,
        conflict_candidates=[{"value": offered}],
    )

    resp = _edit(admin, tenant, row, sent, from_candidate=True)

    assert resp.status_code == 409
    row.refresh_from_db()
    assert row.final_value is None
    assert evt109() == []


def test_stale_candidates_on_a_row_out_of_dispute_are_not_a_pick(
    tenant, session, admin, evt109  # noqa: F811
):
    # Every path that settles a dispute clears the list, but the guard must
    # not depend on that: no open CONFLICT, no pick.
    row = make_provenance(
        session=session,
        tenant=tenant,
        field_name=FIELD,
        extracted_value="reviewed",
        status=ProvenanceStatus.CONFIRMED,
        conflict_candidates=[{"value": "leftover"}],
    )

    resp = _edit(admin, tenant, row, "leftover", from_candidate=True)

    assert resp.status_code == 409
    row.refresh_from_db()
    assert row.status == ProvenanceStatus.CONFIRMED
    assert row.final_value is None
    assert evt109() == []


@pytest.mark.property
@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    offered=st.lists(
        st.sampled_from(["a", "b", "c", "d", "e", "f"]), min_size=1, max_size=5
    ),
    submitted=st.sampled_from(["a", "b", "c", "d", "e", "f", "reviewed"]),
)
def test_a_pick_succeeds_exactly_when_the_value_is_offered(
    tenant, session, admin, caplog, offered, submitted  # noqa: F811
):
    row = make_provenance(
        session=session,
        tenant=tenant,
        field_name=FIELD,
        extracted_value="reviewed",
        status=ProvenanceStatus.CONFLICT,
        conflict_candidates=[{"value": v} for v in offered],
    )
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger="apps.onboarding.events")
    try:
        with override_settings(ONBOARDING_KAFKA_ENABLED=False):
            resp = _edit(admin, tenant, row, submitted, from_candidate=True)
        row.refresh_from_db()
        events = [
            r.args[1:]
            for r in caplog.records
            if r.getMessage().startswith("EVT-109 suppressed")
        ]
        if submitted in offered:
            assert resp.status_code == 200, resp.data
            assert row.final_value == submitted
            assert events == [("PICK", 0)]
        else:
            assert resp.status_code == 409
            assert row.status == ProvenanceStatus.CONFLICT
            assert row.final_value is None
            assert events == []
    finally:
        FieldProvenance.objects.filter(session=session).delete()
