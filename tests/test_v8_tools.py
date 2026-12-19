"""V8 (Parts 28 to 32): the arithmetic behind the evaluations, load stages, footprint and helpers.

Fast tests with no servers. The demos that use these run in tests/test_v8_demos.py.
"""

from __future__ import annotations

import pytest

from app import footprint
from app.ai import evaluation
from scripts import evaluate_ai, load
from scripts.load import StageResult, Stats
from tests.proptest import find_failure, ints, lists


# ---------------------------------------------------------------- the property-testing helper


def test_the_helper_shrinks_to_the_smallest_failing_case():
    def property_(x):
        assert x < 1_000

    case, error, _ = find_failure(property_, {"x": ints(0, 10**9)}, runs=200, seed=1)
    assert case == {"x": 1_000} and isinstance(error, AssertionError)


def test_the_helper_shrinks_lists_and_replays_with_the_same_seed():
    def property_(values):
        assert sum(values) < 50

    first = find_failure(property_, {"values": lists(ints(0, 100), 0, 20)}, runs=200, seed=9)
    again = find_failure(property_, {"values": lists(ints(0, 100), 0, 20)}, runs=200, seed=9)
    assert first[0] == again[0] and len(first[0]["values"]) <= 2 and sum(first[0]["values"]) == 50


def test_the_helper_passes_a_true_property():
    assert find_failure(lambda x: None, {"x": ints(-5, 5)}, runs=50, seed=3) is None


# ---------------------------------------------------------------- evaluation arithmetic


def test_precision_and_recall():
    matrix = evaluation.confusion([True, True, False, False, True], [True, False, True, False, True])
    assert (matrix.true_pos, matrix.false_pos, matrix.false_neg, matrix.true_neg) == (2, 1, 1, 1)
    assert matrix.precision == pytest.approx(2 / 3) and matrix.recall == pytest.approx(2 / 3)


def test_psi_is_near_zero_for_the_same_distribution_and_large_for_a_shift():
    same = [i % 100 for i in range(2_000)]
    assert evaluation.psi(same, [i % 100 for i in range(1_000)]) < 0.01
    assert evaluation.psi(same, [50 + i % 100 for i in range(1_000)]) > 0.25


def test_the_kyc_and_fraud_evaluations_pass_their_thresholds():
    kyc = evaluate_ai.evaluate_kyc(evaluate_ai.gateway_with(set()))
    fraud = evaluate_ai.evaluate_fraud()
    assert kyc.passed and fraud.passed
    wrong_approvals = next(c for c in kyc.checks if c.must_pass)
    assert wrong_approvals.measured == 0  # the officer's name misread twice, never approved


def test_a_worse_model_version_fails_its_evaluation():
    """The evaluation is a release gate for model changes, not only for code."""
    worse = evaluate_ai.evaluate_kyc(evaluate_ai.gateway_with({"kyc_malformed_output"}))
    assert not worse.passed and worse.usd_micros_per_success is not None


def test_shadow_mode_compares_a_candidate_without_acting_on_it():
    report = evaluate_ai.shadow_compare(rows=1_000)
    assert report["candidate"] == "fraud-lr-v2-candidate" and report["current"] == "fraud-lr-v1"
    assert 0.9 < report["agreement"] <= 1.0
    assert report["new_declines_of_legitimate_share"] <= 0.01


def test_drift_is_flagged_on_payday_traffic_and_not_on_a_normal_week():
    normal = evaluate_ai.drift_report(evaluate_ai.shifted_traffic(2_000, 2032))
    payday = evaluate_ai.drift_report()
    assert all(item["level"] == "stable" for item in normal.values())
    assert payday["log_amount"]["level"] == "act" and payday["score"]["level"] == "act"
    assert payday["debits_last_hour"]["level"] == "stable"


# ---------------------------------------------------------------- load stages


def _stage(target: float, answered: int, seconds: float, p99_ms: float, errors: int = 0,
           dropped: int = 0) -> StageResult:
    stats = Stats()
    for n in range(answered):
        stats.record("balance", 500 if n < errors else 200, p99_ms / 1000)
    return StageResult(target, seconds, stats, seconds, dropped)


def test_a_stage_passes_only_when_it_keeps_up_without_errors_within_targets():
    assert _stage(100, 300, 3, 40).failures() == []
    assert "kept up with 50/s" in _stage(100, 150, 3, 40).failures()[0]
    assert "server errors" in _stage(100, 300, 3, 40, errors=3).failures()[0]
    assert "balance p99 450 ms" in _stage(100, 300, 3, 450).failures()[0]
    assert "not sent" in " ".join(_stage(100, 300, 3, 40, dropped=10).failures())


def test_the_breaking_point_names_the_first_failing_stage():
    results = [_stage(100, 300, 3, 40), _stage(150, 450, 3, 60), _stage(225, 300, 3, 900)]
    text = load.breaking_point(results)
    assert text.startswith("broke at 225/s (last good stage 150/s)") and "balance p99" in text
    assert load.breaking_point(results[:2]).startswith("no breaking point up to 150/s")


def test_the_payday_mix_adds_up():
    for mix in load.PROFILES.values():
        assert sum(mix.values()) == pytest.approx(1.0)


# ---------------------------------------------------------------- cost and carbon


def test_footprint_per_successful_transaction():
    per = footprint.per_successful_transaction(successes=1_000, cpu_seconds=4.3,
                                               ai_usd_micros=2_000, ai_energy_mwh=500)
    assert per.cpu_ms == pytest.approx(4.3)
    assert per.energy_mwh == pytest.approx(4.3 * 10 / 3.6 / 1_000)   # 4.3 ms at 10 W
    assert per.ai_usd_micros == 2 and per.ai_energy_mwh == 0.5
    assert per.sci_mg == pytest.approx(footprint.carbon_mg(per.energy_mwh + 0.5))
    assert footprint.carbon_mg(1_000_000) == pytest.approx(400_000)  # 1 kWh at 400 g/kWh
