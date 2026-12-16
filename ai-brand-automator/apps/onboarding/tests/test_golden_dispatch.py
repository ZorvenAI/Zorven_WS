"""#733 · the golden-dataset candidate is queued after the edit commits.

``edit`` used to call ``emit_golden_candidate.delay`` inside its transaction,
holding the row lock. With the broker down that publish retried for ~20 s and
then raised, so the reviewer's edit rolled back with a 500; and a candidate
could go to OIA for an edit that never committed. The candidate is now sent
from ``on_commit``, fails fast, and a failure to queue it is logged, never
surfaced.

No mocks: the real test DB through DRF's client, Celery pointed at a genuinely
closed local port, and a real local HTTP server standing in for OIA
(``oia_stub``, as in test_generated_provenance).
"""

from __future__ import annotations

import logging
import socket
import time

import pytest
from django.test import TestCase, override_settings

from apps.onboarding.models import ProvenanceStatus
from apps.onboarding.tests.factories import make_provenance
from apps.onboarding.tests.test_candidate_pick import _dispute
from apps.onboarding.tests.test_field_extraction_internal import (  # noqa: F401
    company,
    session,
    tenant,
)
from apps.onboarding.tests.test_generated_provenance import (  # noqa: F401
    _generated,
    oia_stub,
)
from apps.onboarding.tests.test_provenance_api import PROVENANCE, client_for, member
from onboarding.models import Company
from tenants.models import Membership

pytestmark = pytest.mark.django_db

FIELD = "mission_statement"


@pytest.fixture
def admin(tenant):  # noqa: F811
    return member(tenant, Membership.Role.ADMIN, "s733_admin")


@pytest.fixture
def eager_oia(oia_stub):  # noqa: F811
    """Run queued candidates inline against the local OIA stub; yields what
    OIA received."""
    from brand_automator.celery import app

    url, seen = oia_stub
    eager = app.conf.task_always_eager
    app.conf.task_always_eager = True
    try:
        with override_settings(OIA_SERVICE_URL=url):
            yield seen
    finally:
        app.conf.task_always_eager = eager


def _closed_port() -> int:
    """A local port with nothing listening: bound, then released."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# A closed local port refuses at once; 10.255.255.1 (non-routable) drops the
# SYN, as an unreachable Memorystore IP would, so a connect waits on timeouts.
BROKER_FAILURES = {
    "refused": lambda: f"redis://127.0.0.1:{_closed_port()}/0",
    "black_holed": lambda: "redis://10.255.255.1:6379/0",
}


@pytest.fixture(params=sorted(BROKER_FAILURES))
def broker_down(request):
    """Point Celery's broker and result backend at a dead address.

    Through the environment: Celery reads ``CELERY_BROKER_URL`` and
    ``CELERY_RESULT_BACKEND`` from it ahead of every other source, so this
    wins whatever the local ``.env`` says. Celery caches its connection pool,
    producer pool and backend on first use, so those are dropped here and
    again on the way out: neither this test nor the next uses a connection
    built for the other's URL."""
    from brand_automator.celery import app

    def reset():
        app._pool = None
        app.amqp._producer_pool = None
        app._local.__dict__.pop("backend", None)

    url = BROKER_FAILURES[request.param]()
    # Its own MonkeyPatch, so tearing down undoes only these two variables.
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CELERY_BROKER_URL", url)
        mp.setenv("CELERY_RESULT_BACKEND", url)
        eager = app.conf.task_always_eager
        app.conf.task_always_eager = False
        reset()
        # Host and port, not the URI: as_uri() masks a configured broker
        # password (CI sets one) as ":**@".
        conn = app.connection_for_write()
        target = url.split("//", 1)[1].rsplit("/", 1)[0]
        assert f"{conn.hostname}:{conn.port}" == target
        assert app.conf.result_backend == url
        try:
            yield url
        finally:
            app.conf.task_always_eager = eager
    reset()


def _edit(user, tenant, row, value, **body):  # noqa: F811
    return client_for(user, tenant).post(
        f"{PROVENANCE}{row.pk}/edit/", {"final_value": value, **body}, format="json"
    )


def _row(session):  # noqa: F811
    return make_provenance(
        session=session,
        tenant=session.tenant,
        field_name=FIELD,
        extracted_value="We roast coffee",
    )


# ── a broker outage never costs the reviewer the edit ─────────────────


def test_an_edit_is_kept_when_the_broker_is_down(
    tenant, session, admin, broker_down, caplog  # noqa: F811
):
    row = _row(session)
    caplog.set_level(logging.WARNING, logger="apps.onboarding.views")

    # Kafka pinned off, as in production (a developer's local settings may
    # turn it on): with it on, EVT-109's own publish would also wait on the
    # dead broker, which #733 leaves alone and the PR lists.
    with override_settings(ONBOARDING_KAFKA_ENABLED=False):
        with TestCase.captureOnCommitCallbacks(execute=False) as queued:
            resp = _edit(admin, tenant, row, "We roast and sell coffee")
        assert resp.status_code == 200, resp.data
        assert len(queued) >= 1, "the candidate was not deferred to on_commit"

        # What the request spends on the send once the edit has committed;
        # timed apart from the request itself, whose DB round trips vary.
        # Before #733: ~19 s of result-store reconnects then a 500 (refused),
        # or minutes per attempt (black-holed). Now ~0.6 s / ~2 s.
        started = time.monotonic()
        for callback in queued:
            callback()  # must not raise
        elapsed = time.monotonic() - started

    row.refresh_from_db()
    assert row.status == ProvenanceStatus.EDITED
    assert row.final_value == "We roast and sell coffee"
    # #719: an Admin's edit still reaches the profile.
    assert Company.objects.get(pk=session.company_id).mission_statement == (
        "We roast and sell coffee"
    )
    [warning] = [
        r for r in caplog.records if r.getMessage().startswith("golden_candidate")
    ]
    assert warning.levelno == logging.WARNING
    assert warning.getMessage().startswith("golden_candidate_not_queued")
    # The field is named, the values are not (they're the reviewer's words).
    assert FIELD in warning.getMessage()
    assert "roast" not in warning.getMessage()
    assert elapsed < 4, f"the send waited {elapsed:.1f}s on a dead broker"


# ── nothing leaves before the edit commits ────────────────────────────


def test_the_candidate_is_sent_only_once_the_edit_commits(
    tenant, session, admin, eager_oia  # noqa: F811
):
    row = _row(session)

    with TestCase.captureOnCommitCallbacks(execute=False) as queued:
        resp = _edit(admin, tenant, row, "We roast and sell coffee")

    assert resp.status_code == 200, resp.data
    assert eager_oia == [], "a candidate left before the edit committed"

    for callback in queued:
        callback()

    [sent] = eager_oia
    assert sent["skill_id"] == "SKL-OIA-13"
    ic = sent["input_context"]
    assert ic["field_name"] == FIELD
    assert ic["extracted_value"] == "We roast coffee"
    assert ic["admin_final_value"] == "We roast and sell coffee"
    assert ic["classification"] == row.classification
    assert ic["session_id"] == str(session.pk)
    assert sent["tenant_context"]["tenant_id"] == str(tenant.id)
    assert 0 < ic["edit_distance"] <= 1.0


def test_a_refused_edit_sends_nothing(tenant, session, admin, eager_oia):  # noqa: F811
    row = make_provenance(
        session=session,
        tenant=tenant,
        field_name="marketing_budget_range",
        extracted_value={"min": 1000, "max": 5000, "currency": "USD"},
    )

    with TestCase.captureOnCommitCallbacks(execute=True):
        resp = _edit(admin, tenant, row, "about five grand")

    assert resp.status_code == 400
    assert eager_oia == []


# ── editing again ─────────────────────────────────────────────────────


def test_each_changed_edit_sends_its_own_candidate(
    tenant, session, admin, eager_oia  # noqa: F811
):
    row = _row(session)

    with TestCase.captureOnCommitCallbacks(execute=True):
        first = _edit(admin, tenant, row, "We roast and sell coffee")
        second = _edit(admin, tenant, row, "We roast and sell great coffee")

    assert first.status_code == 200, first.data
    assert second.status_code == 200, second.data
    assert [c["input_context"]["admin_final_value"] for c in eager_oia] == [
        "We roast and sell coffee",
        "We roast and sell great coffee",
    ]
    # Each is measured against the agent's proposal, not the previous edit.
    assert {c["input_context"]["extracted_value"] for c in eager_oia} == {
        "We roast coffee"
    }


def test_saving_an_edited_value_unchanged_sends_nothing_more(
    tenant, session, admin, eager_oia  # noqa: F811
):
    row = _row(session)

    with TestCase.captureOnCommitCallbacks(execute=True):
        _edit(admin, tenant, row, "We roast and sell coffee")
        again = _edit(admin, tenant, row, "We roast and sell coffee")

    assert again.status_code == 200, again.data
    assert again.data["final_value"] == "We roast and sell coffee"
    assert len(eager_oia) == 1, "an unchanged save was recorded as a correction"


def test_a_pick_saved_again_unchanged_stays_out_of_the_dataset(
    tenant, session, admin, eager_oia  # noqa: F811
):
    row = _dispute(tenant, session, "challenger")

    with TestCase.captureOnCommitCallbacks(execute=True):
        picked = _edit(admin, tenant, row, "challenger", from_candidate=True)
        again = _edit(admin, tenant, row, "challenger")

    assert picked.status_code == 200, picked.data
    assert again.status_code == 200, again.data
    assert eager_oia == []


def test_an_admin_saving_an_editors_value_unchanged_still_writes_the_profile(
    tenant, session, admin, eager_oia  # noqa: F811
):
    row = _row(session)
    editor = member(tenant, Membership.Role.EDITOR, "edit_again_editor")

    with TestCase.captureOnCommitCallbacks(execute=True):
        by_editor = _edit(editor, tenant, row, "We roast and sell coffee")
        session.company.refresh_from_db()
        before = getattr(session.company, FIELD)
        by_admin = _edit(admin, tenant, row, "We roast and sell coffee")

    assert by_editor.status_code == 200, by_editor.data
    assert by_admin.status_code == 200, by_admin.data
    assert before != "We roast and sell coffee", "an Editor's edit reached the profile"
    session.company.refresh_from_db()
    assert getattr(session.company, FIELD) == "We roast and sell coffee"
    assert len(eager_oia) == 1


# ── what never fed the golden dataset still doesn't ───────────────────


def test_a_pick_still_sends_nothing(tenant, session, admin, eager_oia):  # noqa: F811
    row = _dispute(tenant, session, "challenger")

    with TestCase.captureOnCommitCallbacks(execute=True):
        resp = _edit(admin, tenant, row, "challenger", from_candidate=True)

    assert resp.status_code == 200, resp.data
    assert eager_oia == []


def test_a_generated_row_still_sends_nothing(
    tenant, session, admin, eager_oia  # noqa: F811
):
    row = _generated(session)

    with TestCase.captureOnCommitCallbacks(execute=True):
        resp = _edit(admin, tenant, row, "Admin's own words")

    assert resp.status_code == 200, resp.data
    assert eager_oia == []
