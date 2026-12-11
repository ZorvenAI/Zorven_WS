"""#712 · a review edit keeps the field's shape.

The review screen used to send the textarea's string for every field, so a
budget edit stored ``"{\\n  \\"min\\": ..."`` where an object belongs. The edit
endpoint now holds ``final_value`` to the same rules a PATCH to /companies/
uses (``OnboardingFieldShapesMixin``), and a refused edit changes nothing.

No mocks: the real test DB through DRF's client, and for the golden-dataset
side effect a real local HTTP server standing in for OIA (the fixture from
test_generated_provenance), with Celery run eagerly.
"""

from __future__ import annotations

import logging
from decimal import Decimal

import pytest
from django.test import TestCase, override_settings
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from apps.onboarding.models import FieldClassification, ProvenanceStatus
from apps.onboarding.tests.factories import make_provenance
from apps.onboarding.tests.test_generated_provenance import oia_stub  # noqa: F401
from apps.onboarding.tests.test_provenance_api import PROVENANCE, client_for, member
from onboarding.serializers import ISO_4217_CODES
from tenants.models import Membership

pytestmark = pytest.mark.django_db

BUDGET = {"currency": "USD", "min": 2000, "max": 5000, "period": "monthly"}
CHANNELS = [
    {"channel": "online_store", "notes": "Shopify"},
    {"channel": "retail"},
]


@pytest.fixture
def admin(public_tenant):
    return member(public_tenant, Membership.Role.ADMIN, "s712_admin")


def _row(tenant, field_name, extracted_value):
    return make_provenance(
        tenant=tenant,
        field_name=field_name,
        extracted_value=extracted_value,
        classification=FieldClassification.SECONDARY,
    )


def _edit(admin, tenant, row, value):
    # The golden candidate is queued on commit (#733); run those callbacks as
    # a real commit would.
    with TestCase.captureOnCommitCallbacks(execute=True):
        return client_for(admin, tenant).post(
            f"{PROVENANCE}{row.pk}/edit/", {"final_value": value}, format="json"
        )


# ── budget ──────────────────────────────────────────────────────────


def test_budget_edit_accepts_object(public_tenant, admin):
    row = _row(public_tenant, "marketing_budget_range", BUDGET)
    edited = {**BUDGET, "max": 8000}

    resp = _edit(admin, public_tenant, row, edited)

    assert resp.status_code == 200
    row.refresh_from_db()
    assert row.final_value == edited
    assert row.status == ProvenanceStatus.EDITED


def test_budget_edit_rejects_string(public_tenant, admin):
    row = _row(public_tenant, "marketing_budget_range", BUDGET)

    resp = _edit(admin, public_tenant, row, '{"min": 2000, "max": 5000}')

    assert resp.status_code == 400
    assert "must be an object" in str(resp.data["final_value"])


def test_budget_edit_rejects_max_below_min(public_tenant, admin):
    row = _row(public_tenant, "marketing_budget_range", BUDGET)

    resp = _edit(admin, public_tenant, row, {**BUDGET, "min": 9000, "max": 100})

    assert resp.status_code == 400
    assert "max must be greater than or equal to min" in str(resp.data)


def test_budget_edit_rejects_bad_currency(public_tenant, admin):
    row = _row(public_tenant, "marketing_budget_range", BUDGET)

    resp = _edit(admin, public_tenant, row, {**BUDGET, "currency": "AAA"})

    assert resp.status_code == 400
    assert "ISO 4217" in str(resp.data)


# ── sales channels ──────────────────────────────────────────────────


def test_sales_channels_edit_accepts_list(public_tenant, admin):
    row = _row(public_tenant, "sales_channels", CHANNELS)
    edited = [{"channel": "wholesale", "notes": "cafés"}]

    resp = _edit(admin, public_tenant, row, edited)

    assert resp.status_code == 200
    row.refresh_from_db()
    assert row.final_value == edited


def test_sales_channels_edit_rejects_string(public_tenant, admin):
    row = _row(public_tenant, "sales_channels", CHANNELS)

    resp = _edit(admin, public_tenant, row, "online store, retail")

    assert resp.status_code == 400
    assert "sales_channels must be a list" in str(resp.data["final_value"])


def test_sales_channels_edit_rejects_unknown_channel(public_tenant, admin):
    row = _row(public_tenant, "sales_channels", CHANNELS)

    resp = _edit(admin, public_tenant, row, [{"channel": "carrier_pigeon"}])

    assert resp.status_code == 400


# ── text fields ─────────────────────────────────────────────────────


def test_text_field_rejects_object(public_tenant, admin):
    row = _row(public_tenant, "mission_statement", "Make good coffee")

    resp = _edit(admin, public_tenant, row, {"text": "Make great coffee"})

    assert resp.status_code == 400
    assert "mission_statement must be text" in str(resp.data["final_value"])


def test_text_field_still_accepts_text(public_tenant, admin):
    row = _row(public_tenant, "mission_statement", "Make good coffee")

    resp = _edit(admin, public_tenant, row, "Make great coffee")

    assert resp.status_code == 200


@pytest.mark.parametrize(
    "field_name, bad, good",
    [
        ("signatory_email", "jane at acme", "jane@acme.example"),
        ("website", "not a url", "https://acme.example"),
        ("legal_name", "x" * 300, "Acme Coffee LLP"),
    ],
)
def test_text_fields_get_the_profiles_own_rules(
    public_tenant, admin, field_name, bad, good
):
    """Email, URL and max_length, as a PATCH to /companies/ enforces them."""
    row = _row(public_tenant, field_name, good)

    assert _edit(admin, public_tenant, row, bad).status_code == 400
    assert _edit(admin, public_tenant, row, good).status_code == 200


# ── a refused edit changes nothing ──────────────────────────────────


def test_refused_edit_changes_nothing(
    public_tenant, admin, oia_stub, caplog  # noqa: F811
):
    """No status change, no reviewer stamp, no EVT-109, no golden candidate."""
    from brand_automator.celery import app

    url, seen = oia_stub
    row = _row(public_tenant, "marketing_budget_range", BUDGET)
    before = (row.status, row.final_value, row.reviewed_by_id, row.reviewed_at)

    eager = app.conf.task_always_eager
    app.conf.task_always_eager = True
    try:
        with override_settings(OIA_SERVICE_URL=url), caplog.at_level(logging.DEBUG):
            resp = _edit(admin, public_tenant, row, "five thousand a month")
    finally:
        app.conf.task_always_eager = eager

    assert resp.status_code == 400
    row.refresh_from_db()
    assert (row.status, row.final_value, row.reviewed_by_id, row.reviewed_at) == before
    assert seen == [], "a refused edit queued a golden-dataset candidate"
    assert "publish_event_to_kafka" not in caplog.text, "a refused edit emitted EVT-109"


def test_an_accepted_edit_still_feeds_the_golden_dataset(
    public_tenant, admin, oia_stub, caplog  # noqa: F811
):
    """The control for the test above: the same probes see an accepted edit."""
    from brand_automator.celery import app

    url, seen = oia_stub
    row = _row(public_tenant, "marketing_budget_range", BUDGET)

    eager = app.conf.task_always_eager
    app.conf.task_always_eager = True
    try:
        with override_settings(OIA_SERVICE_URL=url), caplog.at_level(logging.DEBUG):
            resp = _edit(admin, public_tenant, row, {**BUDGET, "max": 9000})
    finally:
        app.conf.task_always_eager = eager

    assert resp.status_code == 200
    assert len(seen) == 1
    assert "publish_event_to_kafka" in caplog.text  # EVT-109 queued


def test_null_edit_is_still_refused(public_tenant, admin):
    """Unchanged by #712: ProvenanceEditSerializer never accepted null, so a
    discard is an empty value of the field's own shape (``[]``, ``""``)."""
    row = _row(public_tenant, "sales_channels", CHANNELS)

    resp = _edit(admin, public_tenant, row, None)

    assert resp.status_code == 400


def test_empty_list_discards_sales_channels(public_tenant, admin):
    row = _row(public_tenant, "sales_channels", CHANNELS)

    resp = _edit(admin, public_tenant, row, [])

    assert resp.status_code == 200


# ── the wizard's payloads still pass (plan Assumption 6) ────────────


@pytest.mark.parametrize(
    "field_name, value",
    [
        # Exactly what the four wizard pages send after their PATCH succeeds.
        (
            "marketing_budget_range",
            {"currency": "INR", "min": 50000, "period": "monthly"},
        ),
        ("sales_channels", [{"channel": "marketplace", "notes": "Amazon"}]),
        ("competitors", [{"name": "Blue Tokai"}]),
        ("products_services", [{"name": "Pour-over kit"}]),
        ("digital_presence", {"website": "https://example.com"}),
        ("customer_proof", []),
        ("audience_languages", ["en-IN", "hi-IN"]),
        ("business_goals", "Open a second store"),
        ("brand_asset_status", "partial"),
        ("legal_name", "Pomodoro Cafe LLP"),
    ],
)
def test_wizard_shaped_values_still_accepted(public_tenant, admin, field_name, value):
    row = _row(public_tenant, field_name, value)

    resp = _edit(admin, public_tenant, row, value)

    assert resp.status_code == 200, resp.data


# ── properties ──────────────────────────────────────────────────────


@pytest.fixture
def budget_row(public_tenant):
    """One row per test, reset by each example.

    A row per example would mean a session (and a Company) per example, and a
    tenant may have only one Company.
    """
    return _row(public_tenant, "marketing_budget_range", BUDGET)


def _reset(row):
    type(row).objects.filter(pk=row.pk).update(
        status=ProvenanceStatus.PENDING, final_value=None, reviewed_by=None
    )


_amount = st.decimals(
    min_value=Decimal("0"),
    max_value=Decimal("999999999"),
    places=2,
    allow_nan=False,
    allow_infinity=False,
)
_currency = st.sampled_from(sorted(ISO_4217_CODES))
_period = st.sampled_from(["monthly", "quarterly", "annual"])


@pytest.mark.property
@settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    currency=_currency,
    low=_amount,
    extra=_amount,
    open_ended=st.booleans(),
    period=_period,
)
def test_any_valid_budget_is_stored_unchanged(
    public_tenant, admin, budget_row, currency, low, extra, open_ended, period
):
    value = {"currency": currency, "min": float(low), "period": period}
    if not open_ended:
        value["max"] = float(low + extra)
    row = budget_row
    _reset(row)

    resp = _edit(admin, public_tenant, row, value)

    assert resp.status_code == 200, resp.data
    row.refresh_from_db()
    assert row.final_value == value


@pytest.mark.property
@settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(currency=_currency, high=_amount, gap=_amount.filter(lambda d: d > 0))
def test_any_inverted_budget_is_refused_and_row_untouched(
    public_tenant, admin, budget_row, currency, high, gap
):
    value = {"currency": currency, "min": float(high + gap), "max": float(high)}
    row = budget_row
    _reset(row)

    resp = _edit(admin, public_tenant, row, value)

    assert resp.status_code == 400
    row.refresh_from_db()
    assert row.final_value is None
    assert row.status == ProvenanceStatus.PENDING


# ── integration: the edited object reaches the onboarding PDF ───────


@pytest.mark.integration
def test_budget_edit_reaches_the_pdf_and_a_refused_one_does_not(public_tenant, admin):
    """The PDF's Key Findings reads ``final_value``: the one downstream reader
    of a review edit today. An accepted object edit shows there; a refused
    string edit leaves the PDF exactly as it was."""
    from apps.onboarding.tests.test_pdf_snapshot import make_company, pdf_text
    from apps.onboarding.tests.factories import make_session

    company = make_company()
    company.tenant = public_tenant
    company.save(update_fields=["tenant"])
    session = make_session(tenant=public_tenant, company=company)
    row = make_provenance(
        session=session,
        tenant=public_tenant,
        field_name="marketing_budget_range",
        extracted_value=BUDGET,
        classification=FieldClassification.KEY,
    )

    edited = {"currency": "EUR", "min": 3100, "max": 4700, "period": "quarterly"}
    assert _edit(admin, public_tenant, row, edited).status_code == 200
    after_edit = pdf_text(company, session=session)
    assert "EUR" in after_edit and "4700" in after_edit and "quarterly" in after_edit

    assert _edit(admin, public_tenant, row, "lots of money").status_code == 400
    assert pdf_text(company, session=session) == after_edit
