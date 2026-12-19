"""Train the fraud model on SYNTHETIC transactions (Part 20). Plain Python, no packages.

    python3 -m scripts.train_fraud_model      # writes app/ai/fraud_model_v1.json

The data is invented: legitimate card payments are small, at familiar merchants,
in person; fraudulent ones are larger than the customer's usual spend, at new
merchants, online, often several in an hour. The labels come from how each row
was generated, so this teaches the shape of the work (features, training, a
holdout, a version), not real fraud patterns.

Each row also carries a synthetic age band. It is NOT a model input; the
fairness check (scripts/fraud_fairness.py) uses it to compare groups.
"""

from __future__ import annotations

import math
import random

from app.ai.fraud import FEATURES, model_inputs, score_with, sigmoid

MODEL_VERSION = "fraud-lr-v1"
SEED = 2026
ROWS = 3_000
HOLDOUT = 600
AGE_BANDS = ("18-25", "26-40", "41-65", "66+")


def synthetic_transactions(n: int = ROWS, seed: int = SEED) -> list[dict]:
    rng = random.Random(seed)
    rows = []
    for _ in range(n):
        fraud = rng.random() < 0.10
        band = rng.choice(AGE_BANDS)
        usual = int(rng.lognormvariate(math.log(5_000), 0.6))         # about $50
        if fraud:
            amount = int(rng.lognormvariate(math.log(28_000), 0.9))   # about $280
            debits = rng.choice((0, 1, 2, 3, 4, 5, 6, 8))
            age = int(rng.expovariate(1 / 90)) if rng.random() < 0.5 else rng.randint(30, 3_000)
            new_merchant, online = rng.random() < 0.8, rng.random() < 0.75
        else:
            amount = int(rng.lognormvariate(math.log(4_500), 0.8))    # about $45
            debits = _poisson(rng, 0.6)
            # Younger customers more often have new accounts: a proxy worth watching.
            young_new = band == "18-25" and rng.random() < 0.4
            age = rng.randint(1, 120) if young_new else rng.randint(30, 3_000)
            new_merchant, online = rng.random() < 0.25, rng.random() < 0.35
        raw = {"amount_cents": max(100, min(amount, 240_000)), "usual_debit_cents": usual,
               "debits_last_hour": debits, "account_age_days": age,
               "new_merchant": new_merchant, "card_not_present": online}
        rows.append({"raw": raw, "label": int(fraud), "age_band": band})
    return rows


def train(rows: list[dict], epochs: int = 250, learning_rate: float = 0.5,
          l2: float = 0.001) -> dict:
    """Logistic regression by full-batch gradient descent on standardised inputs."""
    xs = [model_inputs(r["raw"]) for r in rows]
    ys = [r["label"] for r in rows]
    k, n = len(FEATURES), len(xs)
    means = [sum(x[j] for x in xs) / n for j in range(k)]
    stds = [math.sqrt(sum((x[j] - means[j]) ** 2 for x in xs) / n) or 1.0 for j in range(k)]
    zs = [[(x[j] - means[j]) / stds[j] for j in range(k)] for x in xs]
    weights, bias = [0.0] * k, 0.0
    for _ in range(epochs):
        grad_w, grad_b = [0.0] * k, 0.0
        for z, y in zip(zs, ys):
            error = sigmoid(bias + sum(w * v for w, v in zip(weights, z))) - y
            grad_b += error
            for j in range(k):
                grad_w[j] += error * z[j]
        bias -= learning_rate * grad_b / n
        weights = [w - learning_rate * (g / n + l2 * w) for w, g in zip(weights, grad_w)]
    return {"version": MODEL_VERSION, "features": list(FEATURES),
            "weights": [round(w, 6) for w in weights], "bias": round(bias, 6),
            "means": [round(m, 6) for m in means], "stds": [round(s, 6) for s in stds]}


def train_and_evaluate(seed: int = SEED, rows: int = ROWS, holdout: int = HOLDOUT) -> dict:
    data = synthetic_transactions(rows, seed)
    model = train(data[holdout:])
    scores = [score_with(model, r["raw"]) for r in data[:holdout]]
    model["training"] = {
        "data": f"synthetic, seed {seed}, {rows - holdout} training rows, {holdout} holdout rows",
        "holdout_auc": round(auc(scores, [r["label"] for r in data[:holdout]]), 4),
        "intended_use": "score debit card authorisations; rules decide (ADR 0020)",
        "not_for": "payments to other banks, credit decisions, anything about a person",
    }
    return model


def auc(scores: list[float], labels: list[int]) -> float:
    """Area under the ROC curve: the chance a fraud scores above a legitimate payment."""
    ranked = sorted(zip(scores, labels))
    positives = sum(labels)
    negatives = len(labels) - positives
    rank_sum = sum(rank for rank, (_, label) in enumerate(ranked, start=1) if label)
    return (rank_sum - positives * (positives + 1) / 2) / (positives * negatives)


def _poisson(rng: random.Random, mean: float) -> int:
    limit, count, product = math.exp(-mean), 0, rng.random()
    while product > limit:
        count += 1
        product *= rng.random()
    return count
