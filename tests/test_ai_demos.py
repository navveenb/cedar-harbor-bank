"""The V6 demos run end to end and show what the course scripts say they show."""

from __future__ import annotations

import sys

import pytest


@pytest.fixture
def demo_db(clean_db, monkeypatch):
    monkeypatch.setenv("CHB_DATABASE_URL", clean_db)
    return clean_db


def run(module, capsys, *argv) -> str:
    sys_argv = sys.argv
    sys.argv = [module.__name__, *argv]
    try:
        result = module.main()
    finally:
        sys.argv = sys_argv
    assert result in (None, 0)
    return capsys.readouterr().out


def test_gateway_demo(capsys):
    from scripts import ai_gateway_demo
    out = run(ai_gateway_demo, capsys)
    assert "tried: sim-large-1 (provider_down) -> sim-large-b (ok)" in out
    assert "sim-large-1 provider_down, sim-large-b policy_blocked" in out
    assert "tried: sim-small-1 (timeout) -> sim-large-1 (ok)" in out
    assert "the prompt contains a full card number; it never goes to a model" in out
    assert "over_daily_budget" in out and "Without AI: hand over to a person." in out


def test_fraud_demo(demo_db, capsys):
    from scripts import fraud_demo
    out = run(fraud_demo, capsys)
    assert "Headphones, online, new shop      $300.00  score 0.71  rules_and_model declined (confirm_in_app)" in out
    assert "Laptop, online, new shop        $1,400.00  score 0.99  rules_and_model declined (suspected_fraud)" in out
    assert "hard_rule       declined (declined_by_rule)" in out
    assert "rules_only      declined (confirm_in_app)" in out
    assert "batch features are 30 hours old (limit 26): decided by rules alone" in out
    assert "Gateway: no llm model is allowed for fraud_scoring." in out


def test_training_check_and_fairness_scripts(capsys):
    from scripts import fraud_fairness, train_fraud_model
    assert "model file matches this code" in run(train_fraud_model, capsys, "--check")
    out = run(fraud_fairness, capsys)
    assert "-> PASS (needs 0.80)" in out and "A PERSON MUST REVIEW" in out


def test_kyc_demo(demo_db, capsys):
    from scripts import kyc_demo
    out = run(kyc_demo, capsys)
    assert "sim-small-1 read the name as 'JORDAN PINE' with confidence 0.97" in out
    assert "approved by person:sam.reviewer" in out and "rejected by person:sam.reviewer" in out
    assert "Riley, noisy scan                     sim-large-1  approved" in out
    assert "Shadow mode: a person decides (rules would say approved)" in out


def test_support_demo(demo_db, capsys):
    from scripts import support_demo
    out = run(support_demo, capsys)
    assert "staff-fraud-runbook#0 (staff)" in out
    assert out.count("handed to a person: No source answers this well enough") >= 3
    assert "sources: staff-fraud-runbook#0" in out            # for the fraud analyst only
    assert "The draft answer says something its sources do not support" in out
    assert "cache: hit; cost $0.000001" in out


def test_disputes_demo(demo_db, capsys):
    from scripts import disputes_demo
    out = run(disputes_demo, capsys)
    assert "NOT EVIDENCE (the cited result does not show reported_card_stolen)" in out
    assert "refused issue_provisional_credit" in out and "on the never list" in out
    assert "step limit reached (4 steps)" in out
    assert "-> ready_for_review: each tool ran once." in out
    assert "accept_claim by person:sam.reviewer" in out
    assert "1 model call (sim-small-1), status for_analyst" in out
