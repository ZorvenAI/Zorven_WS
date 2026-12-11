"""How often a dead container STT stream may be replaced (#734).

``_RecoveryBudget`` is pure: these drive it with explicit timestamps. The
end-to-end behaviour against a real refusing Google endpoint is in
``tests/integration/test_stt_recovery_live.py``.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.providers.stt import (
    MAX_FAILED_RECOVERIES,
    RECOVERY_BACKOFF_S,
    RECOVERY_MIN_LIFE_S,
    _RecoveryBudget,
)

QUICK = 0.2  # a worker refused at once


@pytest.mark.unit
def test_quick_deaths_back_off_then_give_up():
    budget = _RecoveryBudget()
    now = 0.0
    for wait in RECOVERY_BACKOFF_S:
        assert budget.worker_died(lived_s=QUICK, produced=False, now=now)
        assert not budget.may_restart(now + wait - 0.01)
        assert budget.may_restart(now + wait)
        now += wait + QUICK
    assert not budget.worker_died(lived_s=QUICK, produced=False, now=now)
    assert budget.failed == MAX_FAILED_RECOVERIES + 1


@pytest.mark.unit
def test_a_long_lived_worker_resets_the_count():
    budget = _RecoveryBudget()
    budget.worker_died(lived_s=QUICK, produced=False, now=0.0)
    budget.worker_died(lived_s=QUICK, produced=False, now=1.0)
    assert budget.worker_died(lived_s=RECOVERY_MIN_LIFE_S, produced=False, now=20.0)
    assert budget.failed == 0
    assert budget.may_restart(20.0)


@pytest.mark.unit
def test_a_worker_that_transcribed_resets_the_count():
    budget = _RecoveryBudget()
    budget.worker_died(lived_s=QUICK, produced=False, now=0.0)
    assert budget.worker_died(lived_s=QUICK, produced=True, now=1.0)
    assert budget.failed == 0
    assert budget.may_restart(1.0)


@pytest.mark.unit
def test_a_fresh_budget_restarts_at_once():
    assert _RecoveryBudget().may_restart(0.0)


# A worker's life: (seconds it lived, whether it transcribed anything).
_lives = st.lists(
    st.tuples(
        st.floats(min_value=0.0, max_value=3 * RECOVERY_MIN_LIFE_S),
        st.booleans(),
    ),
    max_size=40,
)


def _failed(lived_s: float, produced: bool) -> bool:
    return not produced and lived_s < RECOVERY_MIN_LIFE_S


@pytest.mark.property
@given(_lives)
def test_gives_up_exactly_after_too_many_consecutive_failures(lives):
    """Feeding deaths until the budget refuses: it refuses on precisely the
    death that ends a run of MAX_FAILED_RECOVERIES + 1 quick, empty ones."""
    budget = _RecoveryBudget()
    run = 0
    now = 0.0
    for lived_s, produced in lives:
        now += lived_s
        run = run + 1 if _failed(lived_s, produced) else 0
        allowed = budget.worker_died(lived_s=lived_s, produced=produced, now=now)
        assert allowed == (run <= MAX_FAILED_RECOVERIES)
        if not allowed:
            return
        assert budget.failed == run


@pytest.mark.property
@given(_lives)
def test_restart_is_never_allowed_before_its_backoff(lives):
    budget = _RecoveryBudget()
    now = 0.0
    for lived_s, produced in lives:
        now += lived_s
        if not budget.worker_died(lived_s=lived_s, produced=produced, now=now):
            return
        wait = RECOVERY_BACKOFF_S[budget.failed - 1] if budget.failed else 0.0
        if wait:
            assert not budget.may_restart(now + wait / 2)
        assert budget.may_restart(now + wait)
