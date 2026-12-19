"""Part 20 on screen: fraud screening. One model call to score, rules to decide.

    CHB_DATABASE_URL=... python3 -m scripts.fraud_demo

Uses your database (the schema is applied if needed): a synthetic customer,
the real card authorisation use case, the real ledger, and the SIMULATED
fraud model (fraud-lr-v1, trained on synthetic data) behind the AI gateway.

1. Six card payments: rules decide, with one model score each, explained.
2. What could go wrong: the model is unavailable. Rules decide alone.
3. Stale features: rules decide alone, without even calling the model.
4. The wrong architecture: an LLM authorising a payment. The gateway refuses.
5. What it cost, and what is held in the ledger.
"""

from __future__ import annotations

from app import card_authorizations as cards, ledger
from app.ai import fraud, support  # noqa: F401 - support registers the LLM task used in scene 4
from app.ai.gateway import PolicyViolation
from scripts.ai_demo_helpers import connect, customer, dollars, micros, scene, wrap

PAYMENTS = [  # (what, merchant, cents, channel)
    ("Coffee, in person", "mrc_harbor_coffee", 450, "chip"),
    ("Headphones, online, new shop", "mrc_gadget_hub", 30_000, "online"),
    ("Laptop, online, new shop", "mrc_gadget_hub", 140_000, "online"),
    ("TV, over the card limit", "mrc_gadget_hub", 320_000, "online"),
    ("Groceries, tap to pay", "mrc_fresh_market", 6_240, "contactless"),
    ("Streaming, online", "mrc_streamly", 1_599, "online"),
]


def main() -> None:
    db, gateway, run = connect()
    with db.primary.connection() as conn:
        started = conn.execute("SELECT now() AS t").fetchone()["t"]
    account = customer(db, run, "avery", 300_000, usual_card_cents=5_000, age_days=400)
    keys = iter(range(1, 100))

    def pay(what, merchant, cents, channel):
        result = cards.authorize(db, gateway, "demo", f"fraud-demo-{run}-{next(keys)}",
                                 cards.CardAuthorization(account, merchant, cents, channel,
                                                         "Albany, NY"))
        body, decision = result.body, result.body["fraud"]
        score = "  -  " if decision["score"] is None else f"{decision['score']:.2f}"
        answer = body["status"] + (f" ({body['decline_code']})" if body["decline_code"] else "")
        print(f" {what:<30}{dollars(cents):>11}  score {score}  {decision['decided_by']:<16}{answer}")
        for reason in decision["reasons"]:
            print(wrap(f"- {reason}", indent="      "))
        return body

    scene(1, "Six card payments: rules decide, with one model score each")
    print(f" Customer {account}: usual card payment $50.00, account 400 days old (SYNTHETIC)")
    print(f" Thresholds (rules): review from {fraud.REVIEW_AT:.2f}, decline from {fraud.DECLINE_AT:.2f};"
          f" card limit {dollars(fraud.CARD_LIMIT_CENTS)}\n")
    for payment in PAYMENTS:
        pay(*payment)

    scene(2, "What could go wrong? The fraud model is unavailable")
    gateway.sim.down.add("self-hosted")
    print(" The model server (self-hosted) is down. Card payments keep flowing:\n")
    pay("Coffee, in person", "mrc_harbor_coffee", 450, "chip")
    pay("Laptop, online, new shop", "mrc_gadget_hub", 140_000, "online")
    gateway.sim.down.clear()
    print("\n Without the model the rules are stricter on large amounts and looser on small ones."
          "\n Nothing waits for a model that is not there.")

    scene(3, "Stale features: the nightly job did not run")
    with db.primary.connection() as conn:
        fraud.store_batch_features(conn, account, 5_000, 400, hours_old=30)
    pay("Coffee, in person", "mrc_harbor_coffee", 450, "chip")
    with db.primary.connection() as conn:
        fraud.refresh_batch_features(conn, [account])
    print(" (features refreshed again from the ledger)")

    scene(4, "The wrong architecture: an LLM authorising a payment")
    try:
        gateway.call("fraud_scoring", "support.compose",
                     {"question": "Should we approve this $1,400 laptop?", "passages": []},
                     data_classes={"transaction_features"}, ref="demo")
    except PolicyViolation as exc:
        print(f" Gateway: {exc}.")
    print(" The fraud route holds one classifier. Its output is a number; only rules turn a"
          "\n number into approve, review or decline, and only the ledger module places a hold.")

    scene(5, "What it cost, and what the ledger holds")
    with db.primary.connection() as conn:
        calls = conn.execute(
            "SELECT outcome, count(*) AS n, SUM(usd_micros) AS cost, MAX(latency_ms) AS ms"
            " FROM ai_calls WHERE use_case = 'fraud_scoring' AND created_at >= %s"
            " GROUP BY outcome ORDER BY outcome", (started,)).fetchall()
        balance = ledger.balance(conn, account)
    for row in calls:
        print(f" model calls {row['outcome']:<14}{row['n']:>3}   {micros(row['cost'])}   slowest {row['ms']} ms")
    print(f" {account}: posted {dollars(balance.posted_cents)}, held for approved card payments"
          f" {dollars(-balance.pending_cents)}, available {dollars(balance.available_cents)}")
    print("\n Fairness: python3 -m scripts.fraud_fairness. Model: app/ai/fraud_model_v1.json"
          " (python3 -m scripts.train_fraud_model --check).")
    gateway.log.close()
    db.close()


if __name__ == "__main__":
    main()
