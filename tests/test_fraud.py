"""Fraud (V6, Part 20): one model call to score, rules to decide.

The spec's failure segment for this stage: "The model is unavailable".
The wrong architecture: "an LLM authorising a payment". Both are tests here.
"""

from __future__ import annotations

import json

import psycopg
import pytest

from app import ledger
from app.ai import fraud
from app.ai.fraud_training import train_and_evaluate
from app.ai.gateway import AIGateway, MemoryCallLog, PolicyViolation
from tests.conftest import available

COFFEE = {"merchant_id": "mrc_harbor_coffee", "amount": {"value_cents": 450, "currency": "USD"},
          "channel": "chip", "location": "Albany, NY"}
LAPTOP = {"merchant_id": "mrc_gadget_hub", "amount": {"value_cents": 140_000, "currency": "USD"},
          "channel": "online", "location": "online"}


@pytest.fixture
def card_account(make_account, db):
    """A customer with $2,000 and fresh batch features: usual card payment $50, 400 days old."""
    account_id = make_account(200_000)
    with db.primary.connection() as conn:
        fraud.store_batch_features(conn, account_id, 5_000, 400)
    return account_id


def authorize(client, account_id, body, key):
    response = client.post("/v2/card-authorizations", json={"account_id": account_id, **body},
                           headers={"Idempotency-Key": key})
    assert response.status_code == 201, response.text
    return response.json()


def ai_calls(db, use_case="fraud_scoring"):
    with db.primary.connection() as conn:
        return conn.execute("SELECT model, outcome FROM ai_calls WHERE use_case = %s ORDER BY id",
                            (use_case,)).fetchall()


# ---------------------------------------------------------------- the model


def test_the_model_file_is_what_the_training_code_produces():
    """A model is a versioned artefact: the seeded training code rebuilds it exactly."""
    assert train_and_evaluate() == fraud.load_model()


def test_the_model_separates_synthetic_fraud_from_ordinary_payments():
    model = fraud.load_model()
    assert model["version"] == "fraud-lr-v1"
    assert model["training"]["holdout_auc"] > 0.9
    assert model["features"] == list(fraud.FEATURES)


# ---------------------------------------------------------------- deciding


def test_an_ordinary_payment_is_approved_by_rules_with_one_model_score(client, card_account, db):
    body = authorize(client, card_account, COFFEE, "coffee-1")
    assert body["status"] == "approved" and body["hold_transaction_id"]
    decision = body["fraud"]
    assert decision["decided_by"] == "rules_and_model"
    assert decision["model_version"] == "fraud-lr-v1"
    assert decision["score"] < fraud.REVIEW_AT
    assert decision["reasons"][0].startswith("Model score 0.00 (fraud-lr-v1) is below")
    assert available(db, card_account) == 200_000 - 450   # the hold reduces available money
    assert ai_calls(db) == [{"model": "fraud-lr-v1", "outcome": "ok"}]


def test_a_risky_payment_is_declined_and_explained_in_plain_words(client, card_account, db):
    body = authorize(client, card_account, LAPTOP, "laptop-1")
    assert body["status"] == "declined" and body["decline_code"] == "suspected_fraud"
    assert body["hold_transaction_id"] is None
    reasons = body["fraud"]["reasons"]
    assert "is at or above the decline threshold 0.80" in reasons[0]
    assert "Amount is 28.0 times this account's usual card payment ($50.00)" in reasons
    assert "First payment to this merchant" in reasons
    assert available(db, card_account) == 200_000                 # no money held


def test_a_middling_score_asks_the_customer_to_confirm(client, card_account):
    body = authorize(client, card_account, {**LAPTOP, "amount": {"value_cents": 30_000,
                                                                "currency": "USD"}}, "mid-1")
    assert body["fraud"]["outcome"] == "review"          # score about 0.52
    assert fraud.REVIEW_AT <= body["fraud"]["score"] < fraud.DECLINE_AT
    assert body["decline_code"] == "confirm_in_app"


def test_the_model_is_unavailable_and_rules_decide_alone(client, card_account, db):
    """Failure segment, Part 20. The bank keeps taking card payments without the model."""
    client.app.state.gateway.sim.down.add("self-hosted")
    small = authorize(client, card_account, COFFEE, "down-1")
    large = authorize(client, card_account, {**COFFEE, "amount": {"value_cents": 120_000,
                                                                 "currency": "USD"}}, "down-2")
    assert small["status"] == "approved" and small["fraud"]["decided_by"] == "rules_only"
    assert small["fraud"]["score"] is None and small["fraud"]["model_version"] is None
    assert "fraud model unavailable" in small["fraud"]["reasons"][0]
    assert large["fraud"]["outcome"] == "review" and large["decline_code"] == "confirm_in_app"
    assert "Amount is over $1,000.00" in large["fraud"]["reasons"]
    assert ai_calls(db) == [{"model": "fraud-lr-v1", "outcome": "provider_down"}] * 2


def test_a_slow_model_is_treated_as_unavailable(client, card_account):
    client.app.state.gateway.sim.slow_ms["self-hosted"] = 200   # over the 50 ms timeout
    body = authorize(client, card_account, COFFEE, "slow-1")
    assert body["status"] == "approved" and body["fraud"]["decided_by"] == "rules_only"


def test_stale_batch_features_mean_rules_decide_alone(client, card_account, db):
    with db.primary.connection() as conn:
        fraud.store_batch_features(conn, card_account, 5_000, 400, hours_old=30)
    body = authorize(client, card_account, COFFEE, "stale-1")
    assert body["fraud"]["decided_by"] == "rules_only"
    assert body["fraud"]["reasons"][0].startswith("batch features are 30 hours old (limit 26)")
    assert ai_calls(db) == []                                   # no model call at all


def test_hard_rules_decline_whatever_the_model_would_say(client, card_account, db):
    over_limit = authorize(client, card_account, {**COFFEE, "amount": {"value_cents": 300_000,
                                                                      "currency": "USD"}}, "hard-1")
    blocked = authorize(client, card_account, {**COFFEE, "merchant_id": "mrc_blocked_demo"}, "hard-2")
    assert over_limit["fraud"]["decided_by"] == blocked["fraud"]["decided_by"] == "hard_rule"
    assert over_limit["fraud"]["reasons"] == ["Amount $3,000.00 is over the $2,500.00 card payment limit"]
    assert blocked["fraud"]["reasons"] == ["Merchant is on the blocked list"]
    assert ai_calls(db) == []


def test_too_many_payments_in_an_hour_is_a_hard_rule(client, card_account, make_account, db):
    payee = make_account()
    with db.primary.connection() as conn, conn.transaction():
        for _ in range(fraud.VELOCITY_LIMIT):   # ten payments out in the last hour
            ledger.transfer(conn, card_account, payee, 1_000)
    body = authorize(client, card_account, COFFEE, "velocity-last")
    assert body["fraud"]["decided_by"] == "hard_rule"
    assert body["fraud"]["reasons"] == ["10 payments from this account in the last hour (limit 9)"]


def test_an_llm_never_authorises_a_payment(monkeypatch):
    """The wrong architecture, Part 20, refused three ways."""
    gateway = AIGateway(MemoryCallLog())
    # 1. The fraud policy has no language model on its route: the gateway refuses.
    with pytest.raises(PolicyViolation, match="no llm model is allowed for fraud_scoring"):
        gateway.call("fraud_scoring", "support.compose",
                     {"question": "approve?", "passages": []}, data_classes={"transaction_features"})
    # 2. Whatever the model returns, only a number between 0 and 1 is used, and rules decide.
    raw = {"amount_cents": 450, "usual_debit_cents": 5_000, "debits_last_hour": 0,
           "account_age_days": 400, "new_merchant": False, "card_not_present": False}
    for output in ({"decision": "approve"}, {"score": "approve"}, {"score": 7}, {"score": True}):
        monkeypatch.setitem(fraud.models._TASKS, "fraud.score",
                            ("classifier", lambda model, payload, faults, o=output: o))
        decision = fraud._score_then_decide(gateway, raw, None, ref="test")
        assert decision.decided_by == "rules_only"
        assert "not a score" in decision.reasons[0]
    # 3. A score is an input: even a score of 0.00 cannot beat a hard rule.
    assert fraud.hard_rule_reasons({**raw, "amount_cents": 300_000}, "mrc_x")


def test_a_retry_gets_the_same_answer_and_one_hold(client, card_account, db):
    first = authorize(client, card_account, COFFEE, "retry-1")
    response = client.post("/v2/card-authorizations", json={"account_id": card_account, **COFFEE},
                           headers={"Idempotency-Key": "retry-1"})
    assert response.json() == first and response.headers["Idempotent-Replayed"] == "true"
    assert available(db, card_account) == 200_000 - 450
    assert len(ai_calls(db)) == 1                               # scored once


def test_not_enough_money_is_a_decline_with_its_own_code(client, make_account, db):
    account_id = make_account(300)
    with db.primary.connection() as conn:
        fraud.store_batch_features(conn, account_id, 5_000, 400)
    body = authorize(client, account_id, COFFEE, "poor-1")
    assert body["fraud"]["outcome"] == "approve"
    assert (body["status"], body["decline_code"]) == ("declined", "insufficient_funds")


def test_every_decision_is_recorded_and_append_only(client, card_account, db):
    authorize(client, card_account, LAPTOP, "record-1")
    with db.primary.connection() as conn:
        row = conn.execute("SELECT * FROM fraud_decisions").fetchone()
        assert (row["subject"], row["outcome"], row["enforced"]) == ("card_authorization", "decline", True)
        assert row["model_version"] == "fraud-lr-v1" and row["score_bp"] >= 8_000
        assert row["features"]["new_merchant"] is True
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute("UPDATE fraud_decisions SET outcome = 'approve'")


# ---------------------------------------------------------------- features and payments


def test_the_batch_feature_job_reads_the_ledger(client, make_account, db):
    account_id = make_account(200_000)
    with db.primary.connection() as conn:
        fraud.store_batch_features(conn, account_id, None, 0, hours_old=100)
    authorize(client, account_id, COFFEE, "feat-1")                       # rules only: stale
    authorize(client, account_id, {**COFFEE, "amount": {"value_cents": 650, "currency": "USD"}},
              "feat-2")
    with db.primary.connection() as conn:
        assert fraud.refresh_batch_features(conn, [account_id]) == 1
        row = conn.execute("SELECT usual_debit_cents, account_age_days,"
                           " now() - computed_at < interval '1 minute' AS fresh"
                           " FROM fraud_account_features WHERE account_id = %s",
                           (account_id,)).fetchone()
    assert row == {"usual_debit_cents": 550, "account_age_days": 0, "fresh": True}


def test_payments_are_scored_in_shadow_mode_only(client, card_account, db):
    """Payments go through, whatever the shadow decision says (experiment -> shadow)."""
    body = {"from_account_id": card_account, "rail": "rtp", "beneficiary_id": "ben_new_payee",
            "amount_cents": 150_000}
    response = client.post("/v1/payments", json=body, headers={"Idempotency-Key": "shadow-1"})
    assert response.status_code == 202
    with db.primary.connection() as conn:
        row = conn.execute("SELECT subject, outcome, enforced, reasons FROM fraud_decisions").fetchone()
    assert (row["subject"], row["enforced"]) == ("payment", False)
    assert row["outcome"] in ("review", "decline")                       # it would have stopped it
    assert row["reasons"][-1] == "Shadow mode: recorded only; the payment is not affected"


def test_a_failing_shadow_screen_never_affects_a_payment(client, card_account, monkeypatch, db):
    def broken(*args, **kwargs):
        raise RuntimeError("feature store down")
    monkeypatch.setattr(fraud, "shadow_screen_payment", broken)
    body = {"from_account_id": card_account, "rail": "ach", "beneficiary_id": "ben_landlord",
            "amount_cents": 50_000}
    response = client.post("/v1/payments", json=body, headers={"Idempotency-Key": "shadow-2"})
    assert response.status_code == 202
    assert available(db, card_account) == 150_000


def test_shadow_scoring_can_be_switched_off(client_for, make_account, db):
    off = client_for(fraud_payments_mode="off")
    account_id = make_account(100_000)
    body = {"from_account_id": account_id, "rail": "ach", "beneficiary_id": "ben_landlord",
            "amount_cents": 5_000}
    assert off.post("/v1/payments", json=body, headers={"Idempotency-Key": "off-1"}).status_code == 202
    with db.primary.connection() as conn:
        assert conn.execute("SELECT count(*) AS n FROM fraud_decisions").fetchone()["n"] == 0


def test_the_fairness_check():
    from scripts.fraud_fairness import fairness_report
    report = fairness_report()
    assert "age" not in json.dumps(report["inputs_used"]).replace("account_age", "")
    assert report["passes"] is True and report["approval_ratio"] > 0.95
    # The four-fifths ratio passes, yet one group gets about three times the false alarms.
    assert report["needs_a_person"] is True and report["false_alarm_ratio"] > 2
    worst = max(report["groups"], key=lambda band: report["groups"][band]["flag_rate"])
    assert worst == "18-25"
