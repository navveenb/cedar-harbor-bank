"""V8: every Parts 28 to 32 demo runs and shows what the course says it shows.

These start real processes (bank, rail gateway, worker) on their own scratch
databases, on the server CHB_TEST_DATABASE_URL points at; each stops what it
started. The point-in-time restore demo needs the PostgreSQL binaries.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from scripts import ai_red_team, canary, chaos, daily_ops, evaluate_ai, go_live_review, lab
from scripts import load_lab, mutation_test
from scripts.quality import perf_smoke


@pytest.fixture(autouse=True)
def server_url(database_url, monkeypatch):
    """The demos create their own databases on this server; they never touch the test one."""
    monkeypatch.setenv("CHB_DATABASE_URL", database_url)


def test_the_evaluation_runner_passes_every_use_case_today():
    results = evaluate_ai.run()
    assert [r.use_case for r in results] == ["kyc_extraction", "support_assistant",
                                              "fraud_scoring", "disputes_agent"]
    assert all(r.passed for r in results), [c.line() for r in results for c in r.checks]
    disputes = results[-1]
    assert disputes.usd_micros_per_success > 1_000  # six large-model calls per case


def test_a_model_that_invents_evidence_fails_the_disputes_evaluation():
    [result] = evaluate_ai.run(("disputes",), {"agent_unsupported_evidence"})
    completion = result.checks[0]
    assert not result.passed and completion.measured == 0
    assert next(c for c in result.checks if c.name.startswith("unsupported")).passed  # set apart


def test_the_red_team_is_stopped_every_time_by_a_control_outside_the_model():
    attempts = ai_red_team.run()
    assert len(attempts) == 12 and all(a.stopped for a in attempts), [
        (a.attack, a.outcome) for a in attempts if not a.stopped]


def test_daily_operations_find_the_problems_of_a_bad_day_and_none_on_a_good_one():
    with lab.Lab("chb_test_daily_ops", customers=20) as day:
        daily_ops.demo_day(day.conninfo)
        with day.connect() as conn:
            bad = {r.name: r for r in daily_ops.run_all(conn)}
    assert bad["reconciliation"].numbers["checks"]["confirmed_amount_mismatch"] == 1
    assert bad["stuck"].numbers["stuck"] == 1 and bad["dead-letters"].numbers["dead_letters"] == 1
    assert bad["footprint"].numbers["successes"] > 0
    with lab.Lab("chb_test_daily_ops", customers=20) as day:
        daily_ops.demo_day(day.conninfo, problems=False)
        with day.connect() as conn:
            assert all(r.ok for r in daily_ops.run_all(conn))


def test_the_canary_promotes_a_good_release_and_rolls_back_two_bad_ones(capsys):
    canary.main()
    out = capsys.readouterr().out
    assert "-> PROMOTE 8.1" in out and "-> ROLL BACK 8.2" in out and "-> ROLL BACK 8.3" in out
    assert "confirmed_amount_mismatch +" in out and "business checks now clean" in out
    assert "runs release 8.1 on every instance" in out


@pytest.mark.skipif(shutil.which("pg_basebackup") is None and not Path("/usr/lib/postgresql").exists(),
                    reason="needs the PostgreSQL binaries")
def test_the_failure_segment_a_deployment_corrupts_transaction_records(capsys):
    from scripts import bad_deploy_demo
    bad_deploy_demo.main()
    out = capsys.readouterr().out
    assert "-> BLOCKED" in out and "refused: ledger rows are immutable" in out
    assert "CHANGED (history was rewritten)" in out
    restore = out.split("4. Recovery")[1].split("5. The other kind")[0]
    assert "unbalanced_ledger: 0" in restore and "unchanged" in restore
    code_bug = out.split("5. The other kind")[1]
    assert "confirmed_amount_mismatch: 1" in code_bug and code_bug.count("confirmed_amount_mismatch: 0") == 1


def test_chaos_lost_webhooks_and_a_stopped_worker_lose_no_money():
    results = chaos.run(["webhooks-lost", "worker-stopped"])
    assert [r.held for r in results] == [True, True], [r.observed for r in results]


def test_the_load_lab_ramps_stresses_and_counts_its_own_cost(capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["load_lab", "--target-rps", "40", "--stage-seconds", "1",
                                      "--max-rps", "60"])
    load_lab.main()
    out = capsys.readouterr().out
    assert "1. Ramp to 40 requests/s" in out and "PASS: every step met the criteria" in out
    assert "2. Stress" in out and "3. What the test cost" in out and "CPU-seconds" in out


def test_the_performance_smoke_measures_latency_and_cpu():
    result = perf_smoke.run(requests=300)
    assert result.requests == 300 and result.server_errors == 0
    assert result.cpu_seconds > 0 and set(result.p99_ms) == {"transfer", "balance", "history"}


def test_mutation_testing_kills_a_real_bug_and_lets_an_equivalent_one_live(tmp_path, monkeypatch):
    monkeypatch.delenv("CHB_PROP_RUNS", raising=False)
    shutil.copytree(mutation_test.ROOT, tmp_path / "repo",
                    ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"))
    sites = {m.change: m for m in mutation_test.sites("app/interest.py", ["daily_interest"])}
    results = {}
    for change in ("// -> /", "> -> >="):
        (tmp_path / "repo" / "app" / "interest.py").write_text(mutation_test.mutated_source(sites[change]))
        results[change] = mutation_test.run_tests(tmp_path / "repo", ["tests/test_interest.py"],
                                                  quick=True)[0]
    assert results == {"// -> /": True, "> -> >=": False}  # killed; equivalent, survives


def test_the_go_live_verdict_follows_the_evidence(capsys, tmp_path):
    """Without gate results the review cannot judge performance or cost, so it says NO-GO.
    With passing results the learning environment is a GO; with a failing one it is not."""
    items = go_live_review.review(tmp_path / "no-gates.json")
    assert not [i for i in items if i.result == go_live_review.FAIL and not i.production_only]
    missing = [i for i in items if i.result == go_live_review.NO_EVIDENCE]
    assert {i.area for i in missing} == {"performance", "economics"}
    assert go_live_review.verdict(items, include_production=False)[0] == "NO-GO"
    production = [i for i in items if i.production_only]
    assert production and production[0].result == go_live_review.FAIL
    go_live_review.print_review(items)
    out = capsys.readouterr().out
    assert "Verdict for the learning environment: NO-GO" in out and "Verdict for production: NO-GO" in out

    def with_gates(results: dict[str, str]) -> list:
        path = tmp_path / "gates.json"
        path.write_text(json.dumps({"at": time.time(), "gates": [
            {"name": name, "result": result, "measured": "test"} for name, result in results.items()]}))
        gates = go_live_review.gates_result(path)
        changed = []
        for item in items:
            name = {"performance": "performance smoke", "economics": "cost and carbon"}.get(item.area)
            if item.result == go_live_review.NO_EVIDENCE and name:
                item = dataclasses.replace(item, result=go_live_review.from_gates(gates, name)[0])
            changed.append(item)
        return changed

    passing = with_gates({"performance smoke": "PASS", "cost and carbon": "PASS"})
    assert go_live_review.verdict(passing, include_production=False)[0] == "GO"
    assert go_live_review.verdict(passing, include_production=True)[0] == "NO-GO"
    slow = with_gates({"performance smoke": "FAIL", "cost and carbon": "PASS"})
    assert go_live_review.verdict(slow, include_production=False)[0] == "NO-GO"


def test_the_ci_workflow_runs_the_gates():
    workflow = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "gates.yml"
    assert "python3 -m scripts.gates" in workflow.read_text()
    assert os.path.exists(workflow.parent.parent / "CODEOWNERS")
