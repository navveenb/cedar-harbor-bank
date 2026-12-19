"""The circuit breaker (V5): closed, open, half-open, with a fake clock."""

from __future__ import annotations

import pytest

from app.circuit_breaker import CLOSED, HALF_OPEN, OPEN, CircuitBreaker, CircuitOpen


@pytest.fixture
def clock():
    now = [100.0]
    return now


@pytest.fixture
def breaker(clock):
    return CircuitBreaker("test", failure_threshold=3, reset_after_s=10, clock=lambda: clock[0])


def _fail(breaker, times):
    for _ in range(times):
        breaker.before_call()
        breaker.record_failure()


def test_opens_after_consecutive_failures(breaker):
    _fail(breaker, 2)
    assert breaker.state == CLOSED
    _fail(breaker, 1)
    assert breaker.state == OPEN
    with pytest.raises(CircuitOpen):
        breaker.before_call()


def test_a_success_resets_the_count(breaker):
    _fail(breaker, 2)
    breaker.before_call()
    breaker.record_success()
    _fail(breaker, 2)
    assert breaker.state == CLOSED


def test_half_open_lets_one_trial_through(breaker, clock):
    _fail(breaker, 3)
    clock[0] += 10
    assert breaker.state == HALF_OPEN
    breaker.before_call()  # the trial
    with pytest.raises(CircuitOpen):
        breaker.before_call()  # a second caller waits for the trial's result


def test_successful_trial_closes(breaker, clock):
    _fail(breaker, 3)
    clock[0] += 10
    breaker.before_call()
    breaker.record_success()
    assert breaker.state == CLOSED


def test_failed_trial_opens_again_for_a_full_cool_down(breaker, clock):
    _fail(breaker, 3)
    clock[0] += 10
    _fail(breaker, 1)
    assert breaker.state == OPEN
    clock[0] += 9
    assert breaker.state == OPEN
    clock[0] += 1
    assert breaker.state == HALF_OPEN
