"""#709 — J-06 generation fills gaps only, never overwrites.

After PROCESS writes what the meeting said, the internal generate-strategy
and generate-identity endpoints used to replace those values with generated
text, so the profile disagreed with review. These tests pin the rule: a
field with a value, or with provenance on any of the company's sessions, is
never written by generation, and the model is not called when nothing is
missing.
"""

from __future__ import annotations

import pytest

from apps.onboarding.models import ProvenanceStatus
from apps.onboarding.tests.factories import make_company, make_provenance, make_session
from apps.onboarding.tests.test_field_extraction_internal import (  # noqa: F401
    _service_client,
    company,
    session,
    tenant,
)
from apps.onboarding.views import _fill_generated_gaps

pytestmark = pytest.mark.django_db

STRATEGY_URL = "/api/v1/onboarding/internal/companies/{pk}/generate-strategy/"
IDENTITY_URL = "/api/v1/onboarding/internal/companies/{pk}/generate-identity/"
STRATEGY = ("vision_statement", "mission_statement", "values", "positioning_statement")


class _Generator:
    """Counts calls, so a test can prove the model was never reached."""

    def __init__(self, result):
        self.result = result
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.result


def test_an_extracted_value_is_not_overwritten(tenant, session):  # noqa: F811
    co = session.company
    co.mission_statement = "To enrich our community"
    co.save(update_fields=["mission_statement"])
    make_provenance(
        session=session,
        tenant=tenant,
        field_name="mission_statement",
        extracted_value="To enrich our community",
    )
    gen = _Generator({name: f"generated {name}" for name in STRATEGY})

    written, kept, _ = _fill_generated_gaps(co, STRATEGY, gen)

    co.refresh_from_db()
    assert co.mission_statement == "To enrich our community"
    assert "mission_statement" in kept
    assert set(written) == {"vision_statement", "values", "positioning_statement"}
    assert co.vision_statement == "generated vision_statement"


def test_a_field_with_provenance_is_kept_even_when_empty(tenant, session):  # noqa: F811
    """Provenance whose value never reached the record (rejected, or the
    reviewer is mid-edit) still means the meeting covers this field."""
    make_provenance(
        session=session,
        tenant=tenant,
        field_name="vision_statement",
        status=ProvenanceStatus.CONFIRMED,
    )
    gen = _Generator({name: "generated" for name in STRATEGY})

    written, kept, _ = _fill_generated_gaps(session.company, STRATEGY, gen)

    assert "vision_statement" in kept and "vision_statement" not in written


def test_a_value_typed_by_the_operator_is_kept(company):  # noqa: F811
    company.positioning_statement = "Typed by hand"
    company.save(update_fields=["positioning_statement"])
    gen = _Generator({name: "generated" for name in STRATEGY})

    _fill_generated_gaps(company, STRATEGY, gen)

    company.refresh_from_db()
    assert company.positioning_statement == "Typed by hand"


def test_the_model_is_not_called_when_nothing_is_missing(company):  # noqa: F811
    for name in STRATEGY:
        setattr(company, name, "already here")
    company.save(update_fields=list(STRATEGY))
    gen = _Generator({})

    written, kept, result = _fill_generated_gaps(company, STRATEGY, gen)

    assert gen.calls == 0
    assert written == [] and set(kept) == set(STRATEGY) and result == {}


def test_another_companys_provenance_does_not_count(tenant, company):  # noqa: F811
    other = make_session(company=make_company())
    make_provenance(session=other, field_name="vision_statement")
    gen = _Generator({"vision_statement": "generated"})

    written, _, _ = _fill_generated_gaps(company, ("vision_statement",), gen)

    assert written == ["vision_statement"]


def test_an_empty_generated_value_writes_nothing(company):  # noqa: F811
    gen = _Generator({"vision_statement": ""})

    written, _, _ = _fill_generated_gaps(company, ("vision_statement",), gen)

    assert written == []


@pytest.mark.parametrize(
    "url,fields",
    [
        (STRATEGY_URL, STRATEGY),
        (
            IDENTITY_URL,
            ("color_palette_desc", "font_recommendations", "messaging_guide"),
        ),
    ],
)
def test_the_endpoints_keep_filled_fields_without_calling_the_model(
    tenant, company, url, fields  # noqa: F811
):
    """End to end through the real view. Every field is filled, so the
    response proves nothing was generated -- and no model call is made."""
    for name in fields:
        setattr(company, name, "from the meeting")
    company.save(update_fields=list(fields))

    resp = _service_client(tenant).post(url.format(pk=company.pk), {}, format="json")

    assert resp.status_code == 200
    body = resp.json()
    assert body["fields_written"] == []
    assert set(body["fields_kept"]) == set(fields)
    company.refresh_from_db()
    assert all(getattr(company, name) == "from the meeting" for name in fields)
