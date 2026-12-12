"""How often a dead container STT stream may be replaced (#734).

``_RecoveryBudget`` is pure: these drive it with explicit timestamps. The
behaviour against a real refusing Google endpoint is in
``tests/integration/test_stt_recovery_live.py``.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.providers.stt import (
    MAX_FAILED_RECOVERIES,
    RECOVERY_BACKOFF_S,
    _RecoveryBudget,
)


@pytest.mark.unit
def test_failures_back_off_then_give_up():
    budget = _RecoveryBudget()
    now = 0.0
    for wait in RECOVERY_BACKOFF_S:
        assert budget.worker_died(produced=False, now=now)
        assert not budget.may_restart(now + wait - 0.01)
        assert budget.may_restart(now + wait)
        now += wait + 0.2
    assert not budget.worker_died(produced=False, now=now)
    assert budget.failed == MAX_FAILED_RECOVERIES + 1


@pytest.mark.unit
def test_a_worker_that_transcribed_resets_the_count():
    budget = _RecoveryBudget()
    budget.worker_died(produced=False, now=0.0)
    budget.worker_died(produced=False, now=1.0)
    assert budget.worker_died(produced=True, now=2.0)
    assert budget.failed == 0
    assert budget.may_restart(2.0)


@pytest.mark.unit
def test_age_alone_does_not_reset_the_count():
    """Review of #742: in a network outage each attempt hangs for a connect
    timeout before failing. An age rule ("lived 10 s, so it was working")
    reset the count on every one and retried for the rest of the meeting.
    The budget is no longer told a worker's age at all; dying without a
    result is a failure however long it took."""
    budget = _RecoveryBudget()
    now = 0.0
    for _ in range(MAX_FAILED_RECOVERIES):
        now += 20.0  # each refused attempt hung for 20 s
        assert budget.worker_died(produced=False, now=now)
    assert not budget.worker_died(produced=False, now=now + 20.0)


@pytest.mark.unit
def test_a_fresh_budget_restarts_at_once():
    assert _RecoveryBudget().may_restart(0.0)


# Each worker's end: (seconds since the previous one, transcribed anything).
_ends = st.lists(
    st.tuples(st.floats(min_value=0.0, max_value=60.0), st.booleans()),
    max_size=40,
)


@pytest.mark.property
@given(_ends)
def test_gives_up_exactly_after_too_many_consecutive_failures(ends):
    """Feeding deaths until the budget refuses: it refuses on precisely the
    death that ends a run of MAX_FAILED_RECOVERIES + 1 empty ones."""
    budget = _RecoveryBudget()
    run = 0
    now = 0.0
    for gap, produced in ends:
        now += gap
        run = 0 if produced else run + 1
        allowed = budget.worker_died(produced=produced, now=now)
        assert allowed == (run <= MAX_FAILED_RECOVERIES)
        if not allowed:
            return
        assert budget.failed == run


@pytest.mark.property
@given(_ends)
def test_restart_is_never_allowed_before_its_backoff(ends):
    budget = _RecoveryBudget()
    now = 0.0
    for gap, produced in ends:
        now += gap
        if not budget.worker_died(produced=produced, now=now):
            return
        wait = RECOVERY_BACKOFF_S[budget.failed - 1] if budget.failed else 0.0
        if wait:
            assert not budget.may_restart(now + wait / 2)
        assert budget.may_restart(now + wait)
