"""Fraud (V6, Part 20, ADR 0020): one model call to score, rules to decide.

Step 1 on the AI ladder: a single model call. For every card authorisation:

1. FEATURES. Online features are computed now from the ledger (debits in the
   last hour) and our own records (first payment to this merchant?). Batch
   features (usual card spend, account age) come from a nightly table, and
   are only used while they are fresh enough (default: 26 hours).
2. HARD RULES first: over the card limit, a blocked merchant, too many
   payments in an hour. These decline whatever the model would say.
3. ONE MODEL CALL through the AI gateway: a logistic regression (SIMULATED
   training data) returns a number between 0 and 1. A number, not a decision.
4. RULES DECIDE: thresholds turn the score into approve, review or decline.
   If the model is unavailable, too slow, returns something that is not a
   score, or the batch features are stale, rules decide alone.
5. Every decision is stored with its reasons in plain words, the score and
   the model version (explainability and model risk management).

An LLM never authorises a payment: the gateway's fraud policy has no LLM on
its route, and decide() only accepts a number (tests/test_fraud.py).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from app.ai import models
from app.ai.gateway import AIGateway, AIUnavailable, PolicyViolation

MODEL_FILE = Path(__file__).with_name("fraud_model_v1.json")
FEATURES = ("log_amount", "amount_vs_usual", "debits_last_hour", "log_account_age_days",
            "new_merchant", "card_not_present")
DEFAULT_USUAL_CENTS = 5_000  # an account with no card history is compared with $50

# The rules. Owned by the fraud team, changed by review, not by retraining.
CARD_LIMIT_CENTS = 250_000           # $2,500 per card authorisation
BLOCKED_MERCHANTS = frozenset({"mrc_blocked_demo"})
VELOCITY_LIMIT = 10                  # debits in the last hour
DECLINE_AT, REVIEW_AT = 0.80, 0.40   # model score thresholds
RULES_ONLY_REVIEW_CENTS = 100_000    # without a model: review anything over $1,000 ...
RULES_ONLY_ONLINE_NEW_CENTS = 25_000  # ... or over $250 online at a new merchant
DEFAULT_FEATURE_MAX_AGE_S = 26 * 3600

APPROVE, REVIEW, DECLINE = "approve", "review", "decline"


@dataclass(frozen=True)
class Decision:
    outcome: str
    decided_by: str                  # hard_rule, rules_and_model or rules_only
    reasons: list[str]
    features: dict
    score: float | None = None
    model_version: str | None = None
    enforced: bool = True            # False in shadow mode
    ai_usd_micros: int = 0
    attempts: list = field(default_factory=list)


# ---------------------------------------------------------------- the model


def model_inputs(raw: dict) -> list[float]:
    """Raw features -> the numbers the model sees, in FEATURES order."""
    usual = raw["usual_debit_cents"] or DEFAULT_USUAL_CENTS
    return [math.log1p(raw["amount_cents"] / 100),
            min(raw["amount_cents"] / max(usual, 100), 20.0),
            float(min(raw["debits_last_hour"], 20)),
            math.log1p(raw["account_age_days"]),
            1.0 if raw["new_merchant"] else 0.0,
            1.0 if raw["card_not_present"] else 0.0]


@lru_cache(maxsize=1)
def load_model() -> dict:
    return json.loads(MODEL_FILE.read_text())


def sigmoid(value: float) -> float:
    return 1 / (1 + math.exp(-max(-30.0, min(30.0, value))))


def standardised(model: dict, inputs: list[float]) -> list[float]:
    return [(x - m) / s for x, m, s in zip(inputs, model["means"], model["stds"])]


def score_with(model: dict, raw: dict) -> float:
    z = standardised(model, model_inputs(raw))
    return sigmoid(model["bias"] + sum(w * v for w, v in zip(model["weights"], z)))


@models.task("fraud.score", "classifier")
def _simulated_classifier(model: models.Model, payload: dict, faults: set[str]) -> dict:
    """The model server: in-house logistic regression. Returns a score, nothing else."""
    weights = load_model()
    z = standardised(weights, [payload["inputs"][name] for name in FEATURES])
    return {"score": round(sigmoid(weights["bias"] + sum(w * v for w, v in zip(weights["weights"], z))), 4),
            "model_version": weights["version"]}


# ---------------------------------------------------------------- features


def card_features(conn: psycopg.Connection, account_id: str, merchant_id: str,
                  amount_cents: int, channel: str, max_age_s: int) -> tuple[dict, str | None]:
    """Raw features for one card authorisation, and why they are stale (or None)."""
    new_merchant = conn.execute(
        "SELECT NOT EXISTS (SELECT 1 FROM card_authorizations WHERE account_id = %s"
        " AND merchant_id = %s AND status = 'approved') AS new", (account_id, merchant_id),
    ).fetchone()["new"]
    return _features(conn, account_id, amount_cents, new_merchant, channel == "online", max_age_s)


def _features(conn, account_id, amount_cents, new_counterparty, card_not_present, max_age_s):
    debits = conn.execute(
        "SELECT count(*) AS n FROM ledger_entries e JOIN ledger_transactions t"
        " ON t.id = e.transaction_id WHERE e.account_id = %s AND e.amount_cents < 0"
        " AND t.kind IN ('hold', 'transfer') AND e.created_at > now() - interval '1 hour'",
        (account_id,)).fetchone()["n"]
    batch = conn.execute(
        "SELECT usual_debit_cents, account_age_days,"
        " EXTRACT(EPOCH FROM now() - computed_at)::bigint AS age_s"
        " FROM fraud_account_features WHERE account_id = %s", (account_id,)).fetchone()
    raw = {"amount_cents": amount_cents, "debits_last_hour": debits,
           "new_merchant": new_counterparty, "card_not_present": card_not_present,
           "usual_debit_cents": batch["usual_debit_cents"] if batch else None,
           "account_age_days": batch["account_age_days"] if batch else 0}
    if batch is None:
        return raw, "no batch features for this account yet"
    if batch["age_s"] > max_age_s:
        return raw, (f"batch features are {batch['age_s'] // 3600} hours old"
                     f" (limit {max_age_s // 3600})")
    return raw, None


def refresh_batch_features(conn: psycopg.Connection, account_ids: list[str] | None = None) -> int:
    """The nightly job: usual card spend over 30 days and account age, per customer account."""
    rows = conn.execute(
        """
        INSERT INTO fraud_account_features (account_id, usual_debit_cents, account_age_days, computed_at)
        SELECT a.id,
               (SELECT (-AVG(e.amount_cents))::bigint FROM ledger_entries e
                  JOIN ledger_transactions t ON t.id = e.transaction_id
                 WHERE e.account_id = a.id AND t.kind = 'hold' AND e.amount_cents < 0
                   AND e.created_at > now() - interval '30 days'),
               GREATEST(0, now()::date - a.created_at::date), now()
          FROM accounts a
         WHERE a.kind = 'customer' AND (%(ids)s::text[] IS NULL OR a.id = ANY(%(ids)s::text[]))
        ON CONFLICT (account_id) DO UPDATE SET usual_debit_cents = EXCLUDED.usual_debit_cents,
            account_age_days = EXCLUDED.account_age_days, computed_at = EXCLUDED.computed_at
        RETURNING account_id
        """, {"ids": account_ids}).fetchall()
    return len(rows)


def store_batch_features(conn: psycopg.Connection, account_id: str, usual_debit_cents: int | None,
                         account_age_days: int, hours_old: int = 0) -> None:
    """Stand-in for the nightly job's output (tests and demos with synthetic history)."""
    conn.execute(
        "INSERT INTO fraud_account_features VALUES (%s, %s, %s, now() - make_interval(hours => %s))"
        " ON CONFLICT (account_id) DO UPDATE SET usual_debit_cents = EXCLUDED.usual_debit_cents,"
        " account_age_days = EXCLUDED.account_age_days, computed_at = EXCLUDED.computed_at",
        (account_id, usual_debit_cents, account_age_days, hours_old))


# ---------------------------------------------------------------- deciding


def screen_card(conn: psycopg.Connection, gateway: AIGateway, account_id: str, merchant_id: str,
                amount_cents: int, channel: str,
                max_age_s: int = DEFAULT_FEATURE_MAX_AGE_S) -> Decision:
    raw, stale = card_features(conn, account_id, merchant_id, amount_cents, channel, max_age_s)
    hard = hard_rule_reasons(raw, merchant_id)
    if hard:  # no model call needed: the rule decides on its own
        return Decision(DECLINE, "hard_rule", hard, raw)
    return _score_then_decide(gateway, raw, stale, ref="card_authorization")


def shadow_screen_payment(conn: psycopg.Connection, gateway: AIGateway, account_id: str,
                          beneficiary_id: str, amount_cents: int,
                          max_age_s: int = DEFAULT_FEATURE_MAX_AGE_S) -> Decision:
    """Payments to other banks are scored in SHADOW mode only: recorded, never acted on.

    fraud-lr-v1 was trained on card authorisations. Scoring payments in shadow
    collects the evidence a payment model would need, without letting the
    wrong model stop anyone's rent payment (experiment -> shadow -> assist).
    """
    new_payee = conn.execute(
        "SELECT NOT EXISTS (SELECT 1 FROM payments WHERE from_account_id = %s"
        " AND beneficiary_id = %s) AS new", (account_id, beneficiary_id)).fetchone()["new"]
    raw, stale = _features(conn, account_id, amount_cents, new_payee, True, max_age_s)
    decision = _score_then_decide(gateway, raw, stale, ref="payment")
    return Decision(decision.outcome, decision.decided_by,
                    decision.reasons + ["Shadow mode: recorded only; the payment is not affected"],
                    raw, decision.score, decision.model_version, enforced=False,
                    ai_usd_micros=decision.ai_usd_micros, attempts=decision.attempts)


def _score_then_decide(gateway: AIGateway, raw: dict, stale: str | None, ref: str) -> Decision:
    if stale:
        return decide(raw, None, None, f"{stale}: decided by rules alone")
    inputs = {name: round(value, 4) for name, value in zip(FEATURES, model_inputs(raw))}
    try:
        result = gateway.call("fraud_scoring", "fraud.score", {"inputs": inputs},
                              data_classes={"transaction_features"}, ref=ref)
    except (AIUnavailable, PolicyViolation) as exc:
        return decide(raw, None, None, f"fraud model unavailable ({exc}): decided by rules alone")
    score = result.output.get("score")
    if not isinstance(score, (int, float)) or isinstance(score, bool) or not 0 <= score <= 1:
        return decide(raw, None, None, "fraud model returned something that is not a score:"
                                       " decided by rules alone")
    decision = decide(raw, float(score), result.output.get("model_version"))
    return Decision(decision.outcome, decision.decided_by, decision.reasons, raw, decision.score,
                    decision.model_version, ai_usd_micros=result.spent_usd_micros,
                    attempts=result.attempts)


def hard_rule_reasons(raw: dict, merchant_id: str) -> list[str]:
    reasons = []
    if raw["amount_cents"] > CARD_LIMIT_CENTS:
        reasons.append(f"Amount {_usd(raw['amount_cents'])} is over the"
                       f" {_usd(CARD_LIMIT_CENTS)} card payment limit")
    if merchant_id in BLOCKED_MERCHANTS:
        reasons.append("Merchant is on the blocked list")
    if raw["debits_last_hour"] >= VELOCITY_LIMIT:
        reasons.append(f"{raw['debits_last_hour']} payments from this account in the last hour"
                       f" (limit {VELOCITY_LIMIT - 1})")
    return reasons


def decide(raw: dict, score: float | None, model_version: str | None,
           without_model: str | None = None) -> Decision:
    """The rules. A score is one input; it never decides by itself."""
    if score is None:
        online_new = raw["card_not_present"] and raw["new_merchant"]
        if raw["amount_cents"] > RULES_ONLY_REVIEW_CENTS:
            outcome, why = REVIEW, f"Amount is over {_usd(RULES_ONLY_REVIEW_CENTS)}"
        elif online_new and raw["amount_cents"] > RULES_ONLY_ONLINE_NEW_CENTS:
            outcome, why = REVIEW, (f"Online, at a new merchant, over"
                                    f" {_usd(RULES_ONLY_ONLINE_NEW_CENTS)}")
        else:
            outcome, why = APPROVE, "Within the limits the rules allow without a model"
        return Decision(outcome, "rules_only", [without_model or "No model score", why], raw)
    outcome = DECLINE if score >= DECLINE_AT else REVIEW if score >= REVIEW_AT else APPROVE
    threshold = {DECLINE: f"at or above the decline threshold {DECLINE_AT:.2f}",
                 REVIEW: f"at or above the review threshold {REVIEW_AT:.2f}",
                 APPROVE: f"below the review threshold {REVIEW_AT:.2f}"}[outcome]
    reasons = [f"Model score {score:.2f} ({model_version}) is {threshold}"] + explain(raw)
    return Decision(outcome, "rules_and_model", reasons, raw, score, model_version)


def explain(raw: dict, top: int = 3) -> list[str]:
    """The features that pushed the score up the most, in plain words."""
    model = load_model()
    pushes = [(w * z, name) for w, z, name in
              zip(model["weights"], standardised(model, model_inputs(raw)), FEATURES)]
    usual = raw["usual_debit_cents"] or DEFAULT_USUAL_CENTS
    words = {
        "log_amount": f"The amount, {_usd(raw['amount_cents'])}, raised the score",
        "amount_vs_usual": (f"Amount is {raw['amount_cents'] / usual:.1f} times this account's"
                            f" usual card payment ({_usd(usual)})"),
        "debits_last_hour": f"{raw['debits_last_hour']} other payments in the last hour",
        "log_account_age_days": f"Account opened {raw['account_age_days']} days ago",
        "new_merchant": "First payment to this merchant",
        "card_not_present": "Card not present (online payment)",
    }
    reasons = [words[name] for push, name in sorted(pushes, reverse=True)[:top] if push > 0.25]
    return reasons or ["No unusual signals"]


def record(conn: psycopg.Connection, decision: Decision, subject: str, account_id: str,
           amount_cents: int, counterparty: str) -> int:
    score_bp = None if decision.score is None else round(decision.score * 10_000)
    return conn.execute(
        "INSERT INTO fraud_decisions (subject, account_id, amount_cents, counterparty, outcome,"
        " decided_by, score_bp, model_version, reasons, features, enforced)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (subject, account_id, amount_cents, counterparty, decision.outcome, decision.decided_by,
         score_bp, decision.model_version, Jsonb(decision.reasons), Jsonb(decision.features),
         decision.enforced)).fetchone()["id"]


def _usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"

