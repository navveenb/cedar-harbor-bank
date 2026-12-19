"""Compliance case summaries (V6, Part 23): a fixed WORKFLOW, not an agent.

The contrast with the disputes agent. Summarising an account's alerts for a
compliance analyst is the same every time, so the steps are fixed in code:

1. RULES gather the facts with fixed queries (fraud reviews and declines,
   declined card payments, large payments to other banks, last 30 days).
2. ONE model call drafts a summary; each sentence cites fact ids (SIMULATED).
3. RULES check every sentence cites a fact that exists.
4. The summary waits for an analyst, who decides what happens next.

No loop, no choice of tools, no memory between runs: cheaper, faster, easier
to test and to explain to an examiner. An agent here would be the wrong
architecture (ADR 0023).
"""

from __future__ import annotations

import psycopg
from psycopg.types.json import Jsonb

from app.ai import models
from app.ai.gateway import AIGateway, AIUnavailable, PolicyViolation

LARGE_PAYMENT_CENTS = 500_000  # $5,000


def gather_facts(conn: psycopg.Connection, account_id: str) -> list[dict]:
    """Step 1, rules: the same three queries for every account."""
    facts = []
    for row in conn.execute(
            "SELECT id, subject, outcome, amount_cents, counterparty, score_bp, created_at"
            " FROM fraud_decisions WHERE account_id = %s AND outcome <> 'approve' AND enforced"
            " AND created_at > now() - interval '30 days' ORDER BY id", (account_id,)):
        facts.append({"kind": "fraud_decision", "ref": f"fraud_decision:{row['id']}",
                      "outcome": row["outcome"], "amount_cents": row["amount_cents"],
                      "counterparty": row["counterparty"], "score_bp": row["score_bp"],
                      "date": row["created_at"].date().isoformat()})
    for row in conn.execute(
            "SELECT id, amount_cents, beneficiary_id, status, created_at FROM payments"
            " WHERE from_account_id = %s AND amount_cents >= %s"
            " AND created_at > now() - interval '30 days' ORDER BY id",
            (account_id, LARGE_PAYMENT_CENTS)):
        facts.append({"kind": "large_payment", "ref": f"payment:{row['id']}",
                      "amount_cents": row["amount_cents"], "counterparty": row["beneficiary_id"],
                      "status": row["status"], "date": row["created_at"].date().isoformat()})
    return [fact | {"id": f"F{n}"} for n, fact in enumerate(facts, start=1)]


@models.task("compliance.summary", "llm")
def _simulated_summariser(model, payload, faults):
    sentences = []
    for fact in payload["facts"]:
        amount = f"${fact['amount_cents'] / 100:,.2f}"
        if fact["kind"] == "fraud_decision":
            score = "" if fact["score_bp"] is None else f", model score {fact['score_bp'] / 10_000:.2f}"
            text = (f"On {fact['date']} a {amount} payment to {fact['counterparty']} was"
                    f" {'declined' if fact['outcome'] == 'decline' else 'held for review'}"
                    f" by the fraud rules{score}.")
        else:
            text = f"On {fact['date']} a {amount} payment to {fact['counterparty']} was sent ({fact['status']})."
        sentences.append({"text": text, "cites": [fact["id"]]})
    return {"sentences": sentences or [{"text": "No alerts in the last 30 days.", "cites": []}]}


def summarise_account(conn: psycopg.Connection, gateway: AIGateway, account_id: str) -> dict:
    """Steps 1 to 4. Exactly one model call, whatever the facts are."""
    facts = gather_facts(conn, account_id)
    status, model, sentences = "for_analyst", None, []
    if facts:
        try:
            result = gateway.call("compliance_summaries", "compliance.summary", {"facts": facts},
                                  data_classes={"case_facts"}, ref=f"compliance:{account_id}")
            model, sentences = result.model, result.output["sentences"]
        except (AIUnavailable, PolicyViolation):
            status = "needs_attention"
        known = {fact["id"] for fact in facts}
        if any(not s["cites"] or not set(s["cites"]) <= known for s in sentences):
            status = "needs_attention"
    summary = {"sentences": sentences, "fact_count": len(facts)}
    row = conn.execute(
        "INSERT INTO compliance_summaries (account_id, facts, summary, status, model)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (account_id, Jsonb(facts), Jsonb(summary), status, model)).fetchone()
    return {"id": row["id"], "status": status, "model": model, **summary}
