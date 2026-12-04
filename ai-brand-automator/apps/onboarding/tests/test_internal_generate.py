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

    def __init__(self, result, during=None):
        self.result = result
        self.calls = 0
        self.established = None
        self.during = during

    def __call__(self, established):
        self.calls += 1
        self.established = established
        if self.during:
            self.during()  # something else writes while the model "runs"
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

    written, kept, _ = _fill_generated_gaps(co, STRATEGY, gen, session)

    co.refresh_from_db()
    assert co.mission_statement == "To enrich our community"
    assert "mission_statement" in kept
    assert set(written) == {"vision_statement", "values", "positioning_statement"}
    assert co.vision_statement == "generated vision_statement"


def test_a_confirmed_field_is_kept_even_when_empty(tenant, session):  # noqa: F811
    """A reviewer's decision stands, even when it left the field empty."""
    make_provenance(
        session=session,
        tenant=tenant,
        field_name="vision_statement",
        status=ProvenanceStatus.CONFIRMED,
    )
    gen = _Generator({name: "generated" for name in STRATEGY})

    written, kept, _ = _fill_generated_gaps(session.company, STRATEGY, gen, session)

    assert "vision_statement" in kept and "vision_statement" not in written


def test_a_value_typed_by_the_operator_is_kept(company, session):  # noqa: F811
    company.positioning_statement = "Typed by hand"
    company.save(update_fields=["positioning_statement"])
    gen = _Generator({name: "generated" for name in STRATEGY})

    _fill_generated_gaps(company, STRATEGY, gen, session)

    company.refresh_from_db()
    assert company.positioning_statement == "Typed by hand"


def test_the_model_is_not_called_when_nothing_is_missing(
    company, session  # noqa: F811
):
    for name in STRATEGY:
        setattr(company, name, "already here")
    company.save(update_fields=list(STRATEGY))
    gen = _Generator({})

    written, kept, result = _fill_generated_gaps(company, STRATEGY, gen, session)

    assert gen.calls == 0
    assert written == [] and set(kept) == set(STRATEGY) and result == {}


def test_another_companys_provenance_does_not_count(
    tenant, company, session  # noqa: F811
):
    other = make_session(company=make_company())
    make_provenance(session=other, field_name="vision_statement")
    gen = _Generator({"vision_statement": "generated"})

    written, _, _ = _fill_generated_gaps(company, ("vision_statement",), gen, session)

    assert written == ["vision_statement"]


def test_an_empty_generated_value_writes_nothing(company, session):  # noqa: F811
    gen = _Generator({"vision_statement": ""})

    written, _, _ = _fill_generated_gaps(company, ("vision_statement",), gen, session)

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
    tenant, company, session, url, fields  # noqa: F811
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


def test_pending_provenance_with_nothing_stored_does_not_block(
    tenant, session  # noqa: F811
):
    """Nothing reached the profile, so there is nothing to contradict."""
    make_provenance(
        session=session,
        tenant=tenant,
        field_name="vision_statement",
        status=ProvenanceStatus.PENDING,
    )
    gen = _Generator({"vision_statement": "generated"})

    written, _, _ = _fill_generated_gaps(
        session.company, ("vision_statement",), gen, session
    )

    assert written == ["vision_statement"]


def test_a_whitespace_value_counts_as_empty(company, session):  # noqa: F811
    company.messaging_guide = "  \n "
    company.save(update_fields=["messaging_guide"])
    gen = _Generator({"messaging_guide": "generated"})

    written, _, _ = _fill_generated_gaps(company, ("messaging_guide",), gen, session)

    assert written == ["messaging_guide"]


def test_a_value_written_during_generation_is_not_overwritten(
    company, session  # noqa: F811
):
    """A re-run or a reviewer fills the field while the model is running."""
    from onboarding.models import Company

    def meanwhile():
        Company.objects.filter(pk=company.pk).update(
            mission_statement="From the meeting"
        )

    gen = _Generator(
        {"mission_statement": "generated", "vision_statement": "generated"},
        during=meanwhile,
    )

    written, kept, _ = _fill_generated_gaps(
        company, ("mission_statement", "vision_statement"), gen, session
    )

    company.refresh_from_db()
    assert company.mission_statement == "From the meeting"
    assert written == ["vision_statement"] and kept == ["mission_statement"]


def test_generation_is_given_the_values_already_in_place(
    company, session  # noqa: F811
):
    company.mission_statement = "To enrich our community"
    company.save(update_fields=["mission_statement"])
    gen = _Generator({"vision_statement": "generated"})

    _fill_generated_gaps(
        company, ("mission_statement", "vision_statement"), gen, session
    )

    assert gen.established == {"mission_statement": "To enrich our community"}


def test_the_prompts_carry_established_values():
    from ai_services.services import ai_service

    data = {"name": "Pomodoro", "established": {"mission_statement": "Enrich"}}
    for build in (
        ai_service._build_brand_strategy_prompt,
        ai_service._build_brand_identity_prompt,
    ):
        prompt = build(data)
        assert "Mission Statement: Enrich" in prompt
        assert "do not contradict" in prompt
    # The user-facing generators pass no established values: prompt unchanged.
    assert "do not contradict" not in ai_service._build_brand_strategy_prompt(
        {"name": "Pomodoro"}
    )
