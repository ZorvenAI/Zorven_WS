"""#709 part 2 -- AI-generated values are reviewable.

PR #710 stopped generation overwriting what the meeting said; what it did
write still reached the profile with no review entry. These tests pin the
rest: a generated value always arrives with a PENDING ``GENERATED`` row, the
database lets that row exist without a source and forbids it a source, a
re-run's cleanup leaves it alone, and the meeting backing the field later
turns it into an extracted row.
"""

from __future__ import annotations

import pytest
from django.db import IntegrityError, transaction
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from apps.onboarding.models import (
    FieldClassification,
    FieldProvenance,
    ProvenanceOrigin,
    ProvenanceStatus,
    SessionStatus,
)
from apps.onboarding.services.provenance import write_provenance
from apps.onboarding.tests.factories import (
    evidence_span,
    make_company,
    make_provenance,
    make_session,
)
from apps.onboarding.tests.test_field_extraction_internal import (  # noqa: F401
    PROVENANCE_BULK_URL,
    _service_client,
    company,
    session,
    tenant,
)
from apps.onboarding.tests.test_internal_generate import (
    IDENTITY_URL,
    STRATEGY,
    STRATEGY_URL,
    _Generator,
)
from apps.onboarding.tests.test_process_dispatch import _callback, _running
from apps.onboarding.tests.test_provenance_api import PROVENANCE, client_for, member
from apps.onboarding.views import _fill_generated_gaps
from tenants.models import Membership

pytestmark = pytest.mark.django_db


def _generated(owner, field_name="vision_statement", **kwargs):
    return FieldProvenance.objects.create(
        session=owner,
        tenant=owner.tenant,
        model_name="Company",
        field_name=field_name,
        extracted_value="generated",
        origin=ProvenanceOrigin.GENERATED,
        **kwargs,
    )


# ── the database rule ───────────────────────────────────────────────


def test_a_generated_row_needs_no_source(session):  # noqa: F811
    row = _generated(session)
    assert row.origin == ProvenanceOrigin.GENERATED


def test_an_extracted_row_still_needs_a_source(session):  # noqa: F811
    with pytest.raises(IntegrityError), transaction.atomic():
        make_provenance(session=session, source_span=None)


def test_a_generated_row_may_not_cite_the_meeting(session):  # noqa: F811
    with pytest.raises(IntegrityError), transaction.atomic():
        _generated(session, source_span=evidence_span())


# ── generation writes the review row ────────────────────────────────


def test_a_generated_value_arrives_with_a_pending_review_row(
    session,  # noqa: F811
):
    co = session.company
    gen = _Generator({"vision_statement": "To be the town's living room"})

    written, _, _ = _fill_generated_gaps(co, ("vision_statement",), gen, session)

    assert written == ["vision_statement"]
    co.refresh_from_db()
    row = FieldProvenance.objects.get(session=session, field_name="vision_statement")
    assert row.origin == ProvenanceOrigin.GENERATED
    assert row.status == ProvenanceStatus.PENDING
    assert row.extracted_value == co.vision_statement
    assert row.classification == FieldClassification.KEY  # unclassified -> KEY
    assert row.source_span is None and row.source_recording_id is None


def test_the_classification_oia_sends_is_used(session):  # noqa: F811
    gen = _Generator({"messaging_guide": "Warm, plain, local"})

    _fill_generated_gaps(
        session.company,
        ("messaging_guide",),
        gen,
        session,
        {"messaging_guide": FieldClassification.SECONDARY},
    )

    row = FieldProvenance.objects.get(session=session, field_name="messaging_guide")
    assert row.classification == FieldClassification.SECONDARY


def test_an_unstored_extracted_row_is_replaced_by_the_generated_one(
    tenant, session  # noqa: F811
):
    """A PENDING row whose value never reached the profile is a gap; the
    generated value takes its place and drops the meeting citation."""
    make_provenance(
        session=session,
        tenant=tenant,
        field_name="vision_statement",
        extracted_value="heard but not stored",
    )
    gen = _Generator({"vision_statement": "generated"})

    _fill_generated_gaps(session.company, ("vision_statement",), gen, session)

    row = FieldProvenance.objects.get(session=session, field_name="vision_statement")
    assert row.origin == ProvenanceOrigin.GENERATED
    assert row.extracted_value == "generated"
    assert row.source_span is None


def test_without_a_session_nothing_is_generated(company):  # noqa: F811
    gen = _Generator({"vision_statement": "generated"})

    written, _, _ = _fill_generated_gaps(company, ("vision_statement",), gen, None)

    assert written == [] and gen.calls == 0
    company.refresh_from_db()
    assert not company.vision_statement


# ── a re-run leaves generated rows alone ────────────────────────────


def test_cleanup_keeps_generated_rows_and_their_values(public_tenant):
    """Without the exemption every generated value would be deleted at the
    end of the run that made it: keep_fields lists only extraction."""
    sess = _running(public_tenant)
    gen = _Generator({"vision_statement": "generated"})
    _fill_generated_gaps(sess.company, ("vision_statement",), gen, sess)

    resp = _callback(public_tenant, sess, job_id="job-2", keep_fields=[])

    assert resp.status_code == 200 and resp.json()["removed"] == 0
    sess.company.refresh_from_db()
    assert sess.company.vision_statement == "generated"
    assert FieldProvenance.objects.filter(
        session=sess, origin=ProvenanceOrigin.GENERATED
    ).exists()


def test_cleanup_still_removes_stale_extracted_rows(public_tenant):
    sess = _running(public_tenant)
    _generated(sess, field_name="vision_statement")
    make_provenance(session=sess, field_name="tagline")

    resp = _callback(public_tenant, sess, job_id="job-2", keep_fields=[])

    assert resp.json()["removed"] == 1
    assert set(
        FieldProvenance.objects.filter(session=sess).values_list(
            "field_name", flat=True
        )
    ) == {"vision_statement"}


# ── the meeting backing a field turns it into an extracted row ──────


def test_extraction_turns_a_pending_generated_row_into_an_extracted_one(
    tenant, session  # noqa: F811
):
    _generated(session)

    resp = _service_client(tenant).post(
        PROVENANCE_BULK_URL.format(pk=session.pk),
        {
            "records": [
                {
                    "model_name": "Company",
                    "field_name": "vision_statement",
                    "extracted_value": "What the founder said",
                    "classification": "KEY",
                    "confidence": 0.9,
                    "source_span": evidence_span(),
                }
            ]
        },
        format="json",
    )

    assert resp.status_code == 200
    row = FieldProvenance.objects.get(session=session, field_name="vision_statement")
    assert row.origin == ProvenanceOrigin.EXTRACTED
    assert row.extracted_value == "What the founder said"
    assert row.source_span == evidence_span()


def test_the_write_service_also_resets_origin(session):  # noqa: F811
    _generated(session)

    write_provenance(
        session,
        [
            {
                "model_name": "Company",
                "field_name": "vision_statement",
                "extracted_value": "heard",
                "source_span": evidence_span(),
            }
        ],
    )

    row = FieldProvenance.objects.get(session=session, field_name="vision_statement")
    assert row.origin == ProvenanceOrigin.EXTRACTED


def test_a_confirmed_generated_row_is_protected(session):  # noqa: F811
    _generated(session, status=ProvenanceStatus.CONFIRMED)

    result = write_provenance(
        session,
        [
            {
                "model_name": "Company",
                "field_name": "vision_statement",
                "extracted_value": "heard",
                "source_span": evidence_span(),
            }
        ],
    )

    assert len(result.conflicted) == 1
    row = FieldProvenance.objects.get(session=session, field_name="vision_statement")
    assert row.extracted_value == "generated"
    assert row.origin == ProvenanceOrigin.GENERATED


# ── endpoints ───────────────────────────────────────────────────────


@pytest.mark.parametrize("url", [STRATEGY_URL, IDENTITY_URL])
def test_a_session_of_another_company_is_refused(tenant, company, url):  # noqa: F811
    # One company per tenant, so the other company's session is untenanted
    # -- still visible to this tenant, which is exactly why the company
    # check matters.
    other = make_session(company=make_company())

    resp = _service_client(tenant).post(
        url.format(pk=company.pk), {"session_id": other.pk}, format="json"
    )

    assert resp.status_code == 404


def test_a_malformed_session_id_is_refused(tenant, company):  # noqa: F811
    resp = _service_client(tenant).post(
        STRATEGY_URL.format(pk=company.pk), {"session_id": "abc"}, format="json"
    )

    assert resp.status_code == 404


def test_with_no_active_session_nothing_is_generated(tenant, company):  # noqa: F811
    """An older OIA sends no session_id; with no session to review in, the
    gaps stay empty and the model is never asked."""
    make_session(company=company, tenant=tenant, status=SessionStatus.COMPLETED)

    resp = _service_client(tenant).post(
        STRATEGY_URL.format(pk=company.pk), {}, format="json"
    )

    assert resp.status_code == 200
    assert resp.json()["fields_written"] == []
    company.refresh_from_db()
    assert all(not getattr(company, name) for name in STRATEGY)


def test_the_review_list_shows_origin(public_tenant):
    editor = member(public_tenant, Membership.Role.EDITOR, "gen_editor")
    sess = make_session(tenant=public_tenant)
    _generated(sess)

    resp = client_for(editor, public_tenant).get(
        f"/api/v1/onboarding/sessions/{sess.pk}/provenance/"
    )

    rows = [r for g in resp.data["groups"] for r in g["fields"]]
    assert [r["origin"] for r in rows] == ["GENERATED"]


def test_an_editor_cannot_confirm_a_generated_key_field(public_tenant):
    editor = member(public_tenant, Membership.Role.EDITOR, "gen_editor2")
    sess = make_session(tenant=public_tenant)
    row = _generated(sess, classification=FieldClassification.KEY)

    resp = client_for(editor, public_tenant).post(f"{PROVENANCE}{row.pk}/confirm/")

    assert resp.status_code == 403
    row.refresh_from_db()
    assert row.status == ProvenanceStatus.PENDING


# ── the invariant ───────────────────────────────────────────────────

_STATES = st.sampled_from(["blank", "filled", *[s.value for s in ProvenanceStatus]])


@settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(states=st.lists(_STATES, min_size=4, max_size=4))
@pytest.mark.property
def test_generation_never_leaves_unreviewed_generated_text(public_tenant, states):
    """Whatever the starting mix, after generation and a complete run's
    cleanup: every field holding generated text has a GENERATED row, no
    GENERATED row cites a source, and no reviewed value has changed."""
    with transaction.atomic():
        sess = _running(public_tenant)
        co = sess.company
        before = {}
        for name, state in zip(STRATEGY, states):
            if state == "filled":
                setattr(co, name, f"typed {name}")
            elif state != "blank":
                value = f"reviewed {name}" if state != "PENDING" else ""
                setattr(co, name, value)
                make_provenance(
                    session=sess,
                    field_name=name,
                    status=state,
                    extracted_value=value,
                )
            before[name] = getattr(co, name)
        co.save()

        gen = _Generator({name: f"generated {name}" for name in STRATEGY})
        _fill_generated_gaps(co, STRATEGY, gen, sess)
        _callback(public_tenant, sess, job_id="job-2", keep_fields=[])

        co.refresh_from_db()
        generated_rows = {
            p.field_name: p
            for p in FieldProvenance.objects.filter(
                session=sess, origin=ProvenanceOrigin.GENERATED
            )
        }
        for name, state in zip(STRATEGY, states):
            value = getattr(co, name)
            if value == f"generated {name}":
                assert name in generated_rows
                assert generated_rows[name].extracted_value == value
            if state in ("CONFIRMED", "EDITED", "filled"):
                assert value == before[name]
        assert all(
            p.source_span is None
            and p.source_recording_id is None
            and p.source_media_id is None
            for p in generated_rows.values()
        )
        transaction.set_rollback(True)
