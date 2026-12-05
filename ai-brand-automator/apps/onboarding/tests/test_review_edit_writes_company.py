"""#719 · a review-screen edit reaches the company profile.

The wizard wrote the profile and then the review row; the review screen wrote
only the row, so the profile, the wizard and everything generated from it kept
the value the reviewer had just corrected. An accepted edit now writes the
``Company`` field in the same transaction, and a later extraction run may not
write over it (PG-06, enforced in Django as well as in OIA).

No mocks: real test DB through DRF's client, and a real ``post_save``
receiver to observe the profile save.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db.models.signals import post_save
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
    COMPANY_FIELDS_URL,
    _service_client,
    company,
    session,
    tenant,
)
from apps.onboarding.tests.test_internal_generate import STRATEGY, _Generator
from apps.onboarding.tests.test_provenance_api import PROVENANCE, client_for, member
from apps.onboarding.views import _fill_generated_gaps
from onboarding.models import Company
from tenants.models import Membership

pytestmark = pytest.mark.django_db

BUDGET = {"currency": "USD", "min": 2000, "max": 5000, "period": "monthly"}
CHANNELS = [{"channel": "online_store", "notes": "Shopify"}, {"channel": "retail"}]


@pytest.fixture
def admin(tenant):  # noqa: F811
    return member(tenant, Membership.Role.ADMIN, "s719_admin")


@pytest.fixture
def editor(tenant):  # noqa: F811
    return member(tenant, Membership.Role.EDITOR, "s719_editor")


def _row(session, field_name, value, **kwargs):  # noqa: F811
    return make_provenance(
        session=session,
        field_name=field_name,
        extracted_value=value,
        classification=kwargs.pop("classification", FieldClassification.SECONDARY),
        **kwargs,
    )


def _edit(user, tenant, row, value):  # noqa: F811
    return client_for(user, tenant).post(
        f"{PROVENANCE}{row.pk}/edit/", {"final_value": value}, format="json"
    )


def _profile(session, field_name):  # noqa: F811
    return getattr(Company.objects.get(pk=session.company_id), field_name)


# ── AC-1 · an accepted edit writes the profile ─────────────────────────


def test_edit_text_field_updates_company(tenant, session, admin):  # noqa: F811
    row = _row(session, "mission_statement", "To enrich our community")

    resp = _edit(admin, tenant, row, "To brew coffee people remember")

    assert resp.status_code == 200, resp.data
    assert _profile(session, "mission_statement") == "To brew coffee people remember"


@pytest.mark.parametrize(
    "field_name,old,new",
    [
        ("marketing_budget_range", BUDGET, {**BUDGET, "max": 9000}),
        ("sales_channels", CHANNELS, [{"channel": "marketplace", "notes": "Amazon"}]),
        ("competitors", [{"name": "Blue Tokai"}], [{"name": "Third Wave"}]),
    ],
)
def test_edit_structured_field_updates_company(
    tenant, session, admin, field_name, old, new  # noqa: F811
):
    """Stored as the object or list, never a string (#712's shape)."""
    row = _row(session, field_name, old)

    resp = _edit(admin, tenant, row, new)

    assert resp.status_code == 200, resp.data
    assert _profile(session, field_name) == new


def test_edit_saves_only_that_field(tenant, session, admin):  # noqa: F811
    """A wizard save of another field made meanwhile is kept."""
    row = _row(session, "mission_statement", "old")
    Company.objects.filter(pk=session.company_id).update(industry="Hospitality")
    session.company.industry = "stale value held in memory"

    _edit(admin, tenant, row, "new mission")

    co = Company.objects.get(pk=session.company_id)
    assert co.mission_statement == "new mission"
    assert co.industry == "Hospitality"


# ── AC-2 · a refused edit writes nothing ──────────────────────────────


def test_refused_shape_edit_leaves_company(tenant, session, admin):  # noqa: F811
    Company.objects.filter(pk=session.company_id).update(marketing_budget_range=BUDGET)
    row = _row(session, "marketing_budget_range", BUDGET)

    resp = _edit(admin, tenant, row, "five thousand a month")

    assert resp.status_code == 400
    assert _profile(session, "marketing_budget_range") == BUDGET


def test_key_edit_without_admin_leaves_company(tenant, session, editor):  # noqa: F811
    Company.objects.filter(pk=session.company_id).update(mission_statement="kept")
    row = _row(
        session,
        "mission_statement",
        "kept",
        classification=FieldClassification.KEY,
    )

    resp = _edit(editor, tenant, row, "changed by an editor")

    assert resp.status_code == 403
    assert _profile(session, "mission_statement") == "kept"


def test_editor_edit_records_review_but_leaves_company(
    tenant, session, editor  # noqa: F811
):
    """PATCH /companies/ is Admin-only, so an Editor's review edit may not
    reach the profile by another route. The review row still records it."""
    Company.objects.filter(pk=session.company_id).update(mission_statement="kept")
    row = _row(session, "mission_statement", "kept")

    resp = _edit(editor, tenant, row, "changed by an editor")

    assert resp.status_code == 200, resp.data
    row.refresh_from_db()
    assert row.status == ProvenanceStatus.EDITED
    assert row.final_value == "changed by an editor"
    assert _profile(session, "mission_statement") == "kept"


def test_contract_field_edit_leaves_company(tenant, session, admin):  # noqa: F811
    """Written-only contract details stay out of reach, as for extraction."""
    Company.objects.filter(pk=session.company_id).update(
        signatory_email="owner@example.com"
    )
    row = _row(session, "signatory_email", "owner@example.com")

    _edit(admin, tenant, row, "someone.else@example.com")

    assert _profile(session, "signatory_email") == "owner@example.com"


# ── AC-5 · the wizard's path gives the same result ────────────────────


def test_wizard_patch_then_edit_same_result(tenant, session, admin):  # noqa: F811
    """The wizard PATCHes the profile, then records the edit on the row."""
    row = _row(session, "sales_channels", CHANNELS)
    new = [{"channel": "retail", "notes": "Two stores"}]

    patched = client_for(admin, tenant).patch(
        f"/api/v1/companies/{session.company_id}/",
        {"sales_channels": new},
        format="json",
    )
    assert patched.status_code == 200, patched.data
    resp = _edit(admin, tenant, row, new)

    assert resp.status_code == 200, resp.data
    assert _profile(session, "sales_channels") == new
    row.refresh_from_db()
    assert row.final_value == new and row.status == ProvenanceStatus.EDITED


# ── AC-6 · the profile save is a real save ────────────────────────────


def test_company_save_fires_post_save(tenant, session, admin):  # noqa: F811
    """``post_save`` is what queues the RAG sync (``rag_index.signals``)."""
    row = _row(session, "mission_statement", "old")
    seen = []

    def receiver(sender, instance, update_fields=None, **kwargs):
        if instance.pk == session.company_id:
            seen.append(set(update_fields or ()))

    post_save.connect(receiver, sender=Company, weak=False)
    try:
        _edit(admin, tenant, row, "new mission")
    finally:
        post_save.disconnect(receiver, sender=Company)

    assert seen == [{"mission_statement", "updated_at"}]


# ── AC-3 · extraction can't write over a reviewed value ───────────────


@pytest.mark.parametrize(
    "status",
    [ProvenanceStatus.EDITED, ProvenanceStatus.CONFIRMED, ProvenanceStatus.CONFLICT],
)
def test_patch_company_fields_skips_settled_fields(
    tenant, session, status  # noqa: F811
):
    Company.objects.filter(pk=session.company_id).update(mission_statement="human")
    _row(session, "mission_statement", "human", status=status)

    resp = _service_client(tenant).patch(
        COMPANY_FIELDS_URL.format(pk=session.company_id),
        {"mission_statement": "machine", "industry": "Technology"},
        format="json",
    )

    assert resp.status_code == 200, resp.data
    body = resp.json()
    assert body["fields_written"] == ["industry"]
    assert body["protected_fields"] == ["mission_statement"]
    co = Company.objects.get(pk=session.company_id)
    assert co.mission_statement == "human" and co.industry == "Technology"


def test_patch_company_fields_still_writes_pending(tenant, session):  # noqa: F811
    """An unreviewed value is the agent's to replace."""
    _row(session, "mission_statement", "first run")

    resp = _service_client(tenant).patch(
        COMPANY_FIELDS_URL.format(pk=session.company_id),
        {"mission_statement": "second run"},
        format="json",
    )

    assert resp.json()["fields_written"] == ["mission_statement"]
    assert resp.json()["protected_fields"] == []
    assert _profile(session, "mission_statement") == "second run"


def test_patch_with_only_protected_fields_is_not_an_error(
    tenant, session  # noqa: F811
):
    """Nothing left to write is a 200 with nothing written, not a 400."""
    _row(session, "mission_statement", "human", status=ProvenanceStatus.EDITED)

    resp = _service_client(tenant).patch(
        COMPANY_FIELDS_URL.format(pk=session.company_id),
        {"mission_statement": "machine"},
        format="json",
    )

    assert resp.status_code == 200
    assert resp.json()["fields_written"] == []


# ── AC-4 · generation can't write over it either ──────────────────────


def test_generation_skips_edited_field(tenant, session, admin):  # noqa: F811
    row = _row(session, "mission_statement", "")
    _edit(admin, tenant, row, "Written by the reviewer")
    gen = _Generator({name: f"generated {name}" for name in STRATEGY})

    company_row = Company.objects.get(pk=session.company_id)
    written, kept, _ = _fill_generated_gaps(company_row, STRATEGY, gen, session)

    assert "mission_statement" in kept and "mission_statement" not in written
    assert _profile(session, "mission_statement") == "Written by the reviewer"


# ── property ──────────────────────────────────────────────────────────

_amount = st.integers(min_value=0, max_value=10_000_000)
_budget = st.builds(
    lambda currency, low, gap, period: {
        "currency": currency,
        "min": low,
        "max": low + gap,
        "period": period,
    },
    currency=st.sampled_from(["USD", "INR", "EUR", "GBP"]),
    low=_amount,
    gap=_amount,
    period=st.sampled_from(["monthly", "quarterly", "annual"]),
)


@pytest.mark.property
@settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(reviewed=_budget, machine=_budget)
def test_any_reviewed_budget_reaches_profile_and_survives_extraction(
    tenant, session, admin, reviewed, machine  # noqa: F811
):
    row = _row(session, "marketing_budget_range", BUDGET)
    try:
        assert _edit(admin, tenant, row, reviewed).status_code == 200
        _service_client(tenant).patch(
            COMPANY_FIELDS_URL.format(pk=session.company_id),
            {"marketing_budget_range": machine},
            format="json",
        )
        stored = _profile(session, "marketing_budget_range")
        assert {
            k: Decimal(str(v)) for k, v in stored.items() if k in ("min", "max")
        } == {k: Decimal(str(v)) for k, v in reviewed.items() if k in ("min", "max")}
        assert stored["currency"] == reviewed["currency"]
        assert stored["period"] == reviewed["period"]
    finally:
        FieldProvenance.objects.filter(pk=row.pk).delete()


# ── integration: the whole sequence ───────────────────────────────────


@pytest.mark.integration
def test_review_edit_survives_a_later_run_and_the_submit(
    tenant, session, admin  # noqa: F811
):
    """Extraction, review edit, a second run, then submit the review."""
    service = _service_client(tenant)
    fields_url = COMPANY_FIELDS_URL.format(pk=session.company_id)

    # 1. First run: OIA writes the profile, then records provenance.
    first = service.patch(fields_url, {"mission_statement": "first run"}, format="json")
    assert first.json()["fields_written"] == ["mission_statement"]
    bulk = service.post(
        f"/api/v1/onboarding/internal/sessions/{session.pk}/provenance/bulk/",
        {
            "records": [
                {
                    "model_name": "Company",
                    "field_name": "mission_statement",
                    "extracted_value": "first run",
                    "confidence": 0.9,
                    "classification": "SECONDARY",
                    "source_span": {"text": "we exist to enrich"},
                }
            ]
        },
        format="json",
    )
    assert bulk.status_code == 200, bulk.data
    row = FieldProvenance.objects.get(session=session, field_name="mission_statement")

    # 2. The reviewer corrects it on the review screen.
    assert _edit(admin, tenant, row, "reviewer's words").status_code == 200
    assert _profile(session, "mission_statement") == "reviewer's words"

    # 3. A second run tries to write its own value.
    second = service.patch(
        fields_url, {"mission_statement": "second run"}, format="json"
    )
    assert second.json()["protected_fields"] == ["mission_statement"]

    # 4. The review is submitted.
    type(session).objects.filter(pk=session.pk).update(
        status=SessionStatus.REVIEW_PENDING
    )
    submit = client_for(admin, tenant).patch(
        f"/api/v1/onboarding/sessions/{session.pk}/",
        {"status": "CONFIRMED"},
        format="json",
    )
    assert submit.status_code == 200, submit.data

    assert _profile(session, "mission_statement") == "reviewer's words"
    row.refresh_from_db()
    assert row.status == ProvenanceStatus.EDITED
    assert row.final_value == "reviewer's words"
