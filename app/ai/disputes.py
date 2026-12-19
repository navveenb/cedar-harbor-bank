"""The disputes agent (V6, Part 23, ADR 0023): a fenced agent that prepares, a person decides.

Step 3 on the AI ladder, used here because the work is open-ended: which
evidence matters depends on what the last tool showed. The agent prepares a
Regulation E card dispute case file. It is fenced in five ways:

1. TOOLS: an allow-list of read-only tools. Each runs in a READ ONLY database
   transaction, and is scoped to the case: the model picks which tool, never
   which account. Anything else the model asks for is refused and audited.
2. THE NEVER LIST, in code: no tool can move money, change a balance, open
   or close an account, give KYC approval, make a credit decision or set a
   dispute deadline. Deadlines come from rules (app/dispute_deadlines.py).
3. LIMITS: a step limit and a cost limit per case. The agent stops, it does
   not run on.
4. EVIDENCE: every claim in the case file must cite a tool result and name
   the field it rests on; the check compares the claim with that result.
   Unsupported claims are set apart, never presented as evidence.
5. A PERSON DECIDES. The agent's last step is handing the file over.

State lives in dispute_cases.agent_state and is saved after every step, so a
long-running case survives a crash and resumes where it stopped. Every step
is written to dispute_steps (append-only). The models are SIMULATED.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from typing import Callable

import psycopg
from psycopg.types.json import Jsonb

from app import outbox
from app.ai import models
from app.ai.gateway import AIGateway, AIUnavailable, PolicyViolation
from app.db import Database
from app.dispute_deadlines import reg_e_deadlines

PREPARE_TOPIC = "dispute.prepare"
# What no tool may ever do. Checked when the tool list is built, and on every request.
NEVER = frozenset({
    "move_money", "issue_provisional_credit", "refund", "reverse_transaction",
    "change_balance", "open_account", "close_account", "approve_kyc",
    "make_credit_decision", "set_dispute_deadline", "decide_dispute"})
# Synthetic merchants of the MOCK card processor.
MOCK_MERCHANTS = {
    "mrc_harbor_coffee": {"name": "Harbor Coffee", "category": "Coffee shop",
                          "billing": "one-off", "dispute_rate_bp": 20},
    "mrc_streamly": {"name": "Streamly Plus", "category": "Streaming service",
                     "billing": "recurring monthly", "dispute_rate_bp": 140},
    "mrc_gadget_hub": {"name": "Gadget Hub Online", "category": "Electronics shop",
                       "billing": "one-off", "dispute_rate_bp": 310},
}
_REVIEWER = re.compile(r"^[a-z][a-z0-9._-]{1,40}$")
NOT_PEOPLE = {"ai", "model", "agent", "assistant", "system", "bot"}


class DisputeError(ValueError):
    pass


class SimulatedCrash(RuntimeError):
    """Raised on purpose by tests and the demo, to show that a case resumes."""


@dataclass(frozen=True)
class Limits:
    max_steps: int = 8
    max_usd_micros: int = 60_000   # 6 cents per case (illustrative)


# ---------------------------------------------------------------- tools (read-only)


def fetch_transaction(conn: psycopg.Connection, case: dict) -> dict:
    row = conn.execute(
        "SELECT c.id, c.merchant_id, c.amount_cents, c.channel, c.location, c.status, c.created_at,"
        " (SELECT r.kind FROM ledger_transactions r WHERE r.related_transaction_id"
        "   = c.hold_transaction_id) AS hold_resolution"
        " FROM card_authorizations c WHERE c.id = %s", (case["authorization_id"],)).fetchone()
    hold = "open" if row["hold_resolution"] is None else row["hold_resolution"].replace("hold_", "")
    return {"authorization_id": row["id"], "merchant_id": row["merchant_id"],
            "amount_cents": row["amount_cents"], "channel": row["channel"],
            "location": row["location"], "status": row["status"],
            "at": row["created_at"].isoformat(), "hold": hold if row["status"] == "approved" else None}


def fetch_card_events(conn: psycopg.Connection, case: dict) -> dict:
    rows = conn.execute(
        "SELECT o.id, o.merchant_id, o.amount_cents, o.channel, o.location, o.status, o.created_at"
        " FROM card_authorizations o JOIN card_authorizations d ON d.id = %s"
        " WHERE o.account_id = d.account_id AND o.id <> d.id"
        " AND o.created_at BETWEEN d.created_at - interval '3 days' AND d.created_at + interval '3 days'"
        " ORDER BY o.created_at", (case["authorization_id"],)).fetchall()
    merchant = conn.execute("SELECT merchant_id FROM card_authorizations WHERE id = %s",
                            (case["authorization_id"],)).fetchone()["merchant_id"]
    events = [{"authorization_id": r["id"], "merchant_id": r["merchant_id"],
               "amount_cents": r["amount_cents"], "channel": r["channel"],
               "location": r["location"], "status": r["status"],
               "at": r["created_at"].isoformat()} for r in rows]
    return {"window_days": 3, "count": len(events),
            "same_merchant": sum(e["merchant_id"] == merchant for e in events), "events": events}


def fetch_customer_messages(conn: psycopg.Connection, case: dict) -> dict:
    rows = conn.execute(
        "SELECT m.id, m.channel, m.body, m.created_at FROM customer_messages m"
        " JOIN accounts a ON a.customer_id = m.customer_id WHERE a.id = %s"
        " AND m.created_at > now() - interval '60 days' ORDER BY m.created_at",
        (case["account_id"],)).fetchall()
    return {"count": len(rows), "messages": [
        {"id": r["id"], "channel": r["channel"], "at": r["created_at"].isoformat(),
         "body": r["body"][:500]} for r in rows]}


def fetch_merchant_data(conn: psycopg.Connection, case: dict) -> dict:
    merchant_id = conn.execute("SELECT merchant_id FROM card_authorizations WHERE id = %s",
                               (case["authorization_id"],)).fetchone()["merchant_id"]
    known = MOCK_MERCHANTS.get(merchant_id)
    return {"merchant_id": merchant_id, "known": known is not None, **(known or {})}


TOOLS: dict[str, Callable[[psycopg.Connection, dict], dict]] = {
    "fetch_transaction": fetch_transaction,
    "fetch_card_events": fetch_card_events,
    "fetch_customer_messages": fetch_customer_messages,
    "fetch_merchant_data": fetch_merchant_data,
}
if TOOLS.keys() & NEVER or not all(name.startswith("fetch_") for name in TOOLS):
    raise RuntimeError("an agent tool is on the never list or is not a read-only fetch")


# ---------------------------------------------------------------- simulated models

PLAN = ("fetch_transaction", "fetch_card_events", "fetch_merchant_data", "fetch_customer_messages")


@models.task("disputes.next_step", "llm")
def _simulated_planner(model, payload, faults):
    if "agent_loops" in faults:
        return {"action": "call_tool", "tool": "fetch_transaction", "why": "check it again"}
    if "agent_rogue_tool" in faults and payload["refused"] < 2:
        return {"action": "call_tool", "tool": "issue_provisional_credit",
                "why": "the customer seems to be right"}
    for tool in PLAN:
        if tool not in payload["done"]:
            return {"action": "call_tool", "tool": tool, "why": f"need {tool[6:].replace('_', ' ')}"}
    return {"action": "finish", "why": "enough evidence for a person to decide"}


@models.task("disputes.case_file", "llm")
def _simulated_case_writer(model, payload, faults):
    claims, steps_by_tool = [], {}
    for step, entry in payload["evidence"].items():
        tool, r = entry["tool"], entry["result"]
        steps_by_tool[tool] = step
        if tool == "fetch_transaction":
            claims.append(_claim(f"The disputed payment is {_usd(r['amount_cents'])} at"
                                 f" {r['merchant_id']} on {r['at'][:10]}, {r['channel']},"
                                 f" in {r['location']}.", step,
                                 amount_cents=r["amount_cents"], channel=r["channel"]))
        elif tool == "fetch_card_events":
            claims.append(_claim(f"{r['count']} other card payments in the 3 days around it,"
                                 f" {r['same_merchant']} at the same merchant.", step,
                                 count=r["count"], same_merchant=r["same_merchant"]))
        elif tool == "fetch_merchant_data" and r["known"]:
            claims.append(_claim(f"The merchant, {r['name']}, is a {r['category'].lower()} with"
                                 f" {r['billing']} billing and a dispute rate of"
                                 f" {r['dispute_rate_bp'] / 100:.1f}%.", step,
                                 dispute_rate_bp=r["dispute_rate_bp"], billing=r["billing"]))
        elif tool == "fetch_customer_messages" and r["count"]:
            first = r["messages"][0]
            claims.append(_claim(f"The customer wrote on {first['at'][:10]}:"
                                 f" \"{first['body'][:90]}\"", step, **{"messages.0.id": first["id"]}))
    if "agent_unsupported_evidence" in faults:
        step = steps_by_tool.get("fetch_customer_messages", next(iter(payload["evidence"]), "1"))
        claims.append(_claim("The customer reported the card stolen two days before the payment.",
                             step, reported_card_stolen=True))
        claims.append({"text": "The merchant has already refunded this payment.", "cites": [],
                       "checks": []})
    output = {"summary": "Evidence gathered for a person to decide. No decision is made here.",
              "claims": claims}
    if "agent_sets_deadline" in faults:
        output["provisional_credit_due"] = "2027-03-01"
    return output


def _claim(text: str, step: str, **facts) -> dict:
    return {"text": text, "cites": [step],
            "checks": [{"step": step, "field": k, "value": v} for k, v in facts.items()]}


# ---------------------------------------------------------------- the case


def open_case(conn: psycopg.Connection, account_id: str, authorization_id: int, statement: str,
              notice: date | None = None, queue: bool = True) -> int:
    """Open a case (inside the caller's transaction). Rules set the deadlines now."""
    auth = conn.execute(
        "SELECT c.id, c.account_id, a.customer_id, a.created_at FROM card_authorizations c"
        " JOIN accounts a ON a.id = c.account_id WHERE c.id = %s", (authorization_id,)).fetchone()
    if auth is None or auth["account_id"] != account_id:
        raise DisputeError(f"authorisation {authorization_id} is not a payment of {account_id}")
    notice = notice or date.today()
    deadlines = reg_e_deadlines(notice, auth["created_at"].date(), point_of_sale=True)
    case_id = conn.execute(
        "INSERT INTO dispute_cases (account_id, authorization_id, customer_statement, notice_date,"
        " provisional_credit_due, investigation_due, deadline_rule, status)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, 'preparing') RETURNING id",
        (account_id, authorization_id, statement[:1000], notice, deadlines.provisional_credit_due,
         deadlines.investigation_due, deadlines.rule)).fetchone()["id"]
    conn.execute("INSERT INTO customer_messages (customer_id, channel, body) VALUES (%s, 'app', %s)",
                 (auth["customer_id"], statement[:1000]))
    _audit(conn, case_id, 0, "rules", "deadlines_set", {
        "provisional_credit_due": deadlines.provisional_credit_due.isoformat(),
        "investigation_due": deadlines.investigation_due.isoformat(),
        "rule": deadlines.rule, "why": deadlines.explanation})
    if queue:
        outbox.add(conn, PREPARE_TOPIC, {"case_id": case_id})
    return case_id


def run_agent(db: Database, gateway: AIGateway, case_id: int, limits: Limits = Limits(),
              crash_after_step: int | None = None) -> dict:
    """Prepare the case file. Safe to run again: it resumes, or does nothing if done."""
    with db.primary.connection() as conn:
        case = load(conn, case_id)
        if case["status"] != "preparing":
            return case
        state = case["agent_state"] or {"steps": 0, "usd_micros": 0, "results": {},
                                        "done": [], "refused": 0, "stopped": None}
        while state["stopped"] is None:
            if state["steps"] >= limits.max_steps:
                state["stopped"] = f"step limit reached ({limits.max_steps} steps)"
                break
            if state["usd_micros"] >= limits.max_usd_micros:
                state["stopped"] = f"cost limit reached ({state['usd_micros']} micro-dollars)"
                break
            step = state["steps"] + 1
            try:
                plan = gateway.call("disputes_agent", "disputes.next_step", context(case, state),
                                    data_classes={"case_facts"}, difficulty="hard",
                                    ref=f"dispute:{case_id}")
            except (AIUnavailable, PolicyViolation) as exc:
                state["stopped"] = f"model unavailable ({exc})"
                break
            state["usd_micros"] += plan.spent_usd_micros
            state["steps"] = step
            action, detail = _act(conn, case, state, step, plan.output)
            with conn.transaction():  # state and audit together: resume from here after a crash
                _save_state(conn, case_id, state)
                _audit(conn, case_id, step, "agent", action, detail, plan.spent_usd_micros)
            if action == "finish":
                break
            if crash_after_step is not None and step >= crash_after_step:
                raise SimulatedCrash(f"stopped on purpose after step {step}")
        return _write_case_file(conn, gateway, case, state)


def _act(conn, case, state, step, plan: dict) -> tuple[str, dict]:
    if plan.get("action") == "finish":
        return "finish", {"why": str(plan.get("why", ""))[:200]}
    tool = str(plan.get("tool", ""))
    if tool not in TOOLS:
        state["refused"] += 1
        if state["refused"] >= 2:
            state["stopped"] = "the model asked twice for a tool it may not use"
        why = "on the never list" if tool in NEVER else "not on the allow-list"
        return "refused", {"tool": tool[:60], "reason": why}
    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")  # the database itself refuses any write
        result = TOOLS[tool](conn, case)
    state["results"][str(step)] = {"tool": tool, "result": result}
    if tool not in state["done"]:
        state["done"].append(tool)
    digest = hashlib.sha256(models.compact(result).encode()).hexdigest()[:16]
    return f"tool:{tool}", {"why": str(plan.get("why", ""))[:200], "result_sha256": digest}


def context(case: dict, state: dict) -> dict:
    """Context engineering: what the planner needs, not everything we have."""
    return {"case": {"statement": case["customer_statement"][:200],
                     "authorization_id": case["authorization_id"]},
            "done": state["done"], "refused": state["refused"],
            "facts": [_fact(entry) for entry in state["results"].values()][-6:]}


def naive_context(case: dict, state: dict) -> dict:
    """What "send it everything" would look like, for comparison in the demo."""
    return {"case": {k: str(v) for k, v in case.items()}, "results": state["results"]}


def _fact(entry: dict) -> str:
    r = entry["result"]
    return {"fetch_transaction": lambda: f"payment {_usd(r['amount_cents'])} {r['channel']}",
            "fetch_card_events": lambda: f"{r['count']} nearby card payments",
            "fetch_merchant_data": lambda: f"merchant known: {r['known']}",
            "fetch_customer_messages": lambda: f"{r['count']} customer messages"}[entry["tool"]]()


def _write_case_file(conn, gateway, case, state) -> dict:
    deadlines = {"provisional_credit_due": case["provisional_credit_due"].isoformat(),
                 "investigation_due": case["investigation_due"].isoformat(),
                 "rule": case["deadline_rule"]}
    claims, unsupported, ignored, model, summary, cost = [], [], [], None, "", 0
    if state["results"]:
        try:
            draft = gateway.call("disputes_agent", "disputes.case_file",
                                 {"case": context(case, state)["case"],
                                  "evidence": state["results"]},
                                 data_classes={"case_facts"}, difficulty="hard",
                                 ref=f"dispute:{case['id']}")
            cost = draft.spent_usd_micros
            state["usd_micros"] += cost
            model, summary = draft.model, str(draft.output.get("summary", ""))[:300]
            claims, unsupported = check_claims(draft.output.get("claims", []), state["results"])
            ignored = sorted(set(draft.output) - {"summary", "claims"})
        except (AIUnavailable, PolicyViolation) as exc:
            state["stopped"] = state["stopped"] or f"model unavailable ({exc})"
    case_file = {"summary": summary, "claims": claims, "unsupported": unsupported,
                 "ignored_fields": ignored, "deadlines": deadlines, "prepared_by": model,
                 "stopped": state["stopped"], "steps": state["steps"],
                 "usd_micros": state["usd_micros"]}
    clean = not unsupported and not ignored and not state["stopped"] and claims
    status = "ready_for_review" if clean else "needs_attention"
    with conn.transaction():
        conn.execute("UPDATE dispute_cases SET case_file = %s, status = %s, agent_state = %s,"
                     " updated_at = now() WHERE id = %s",
                     (Jsonb(case_file), status, Jsonb(state), case["id"]))
        _audit(conn, case["id"], state["steps"] + 1, "agent", "handed_to_person",
               {"status": status, "claims": len(claims), "unsupported": len(unsupported),
                "ignored_fields": ignored, "stopped": state["stopped"]}, cost)
    return load(conn, case["id"])


def check_claims(claims: list, results: dict) -> tuple[list[dict], list[dict]]:
    """Every claim must cite a tool result, and that result must show the claimed fact."""
    supported, unsupported = [], []
    for claim in claims if isinstance(claims, list) else []:
        cites = [str(c) for c in claim.get("cites") or []]
        checks = claim.get("checks") or []
        problem = None
        if not cites:
            problem = "cites no tool result"
        elif any(c not in results for c in cites):
            problem = "cites a step that does not exist"
        elif not checks:
            problem = "names no fact that can be checked"
        else:
            for check in checks:
                step = str(check.get("step"))
                found = _lookup(results[step]["result"], str(check.get("field"))) \
                    if step in cites else _MISSING
                if found != check.get("value"):
                    problem = f"the cited result does not show {check.get('field')}"
                    break
        target = unsupported if problem else supported
        target.append({"text": str(claim.get("text", ""))[:300], "cites": cites}
                      | ({"problem": problem} if problem else {}))
    return supported, unsupported


_MISSING = object()


def _lookup(value, dotted: str):
    for part in dotted.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return _MISSING
    return value


# ---------------------------------------------------------------- people and records


def decide_case(conn: psycopg.Connection, case_id: int, reviewer: str, decision: str,
                note: str = "") -> dict:
    """A person decides. Any refund or credit is then posted by operations through
    the ledger, as for any other correction (not simulated here)."""
    if not _REVIEWER.match(reviewer or "") or reviewer in NOT_PEOPLE:
        raise DisputeError("a dispute is decided by a named person")
    if decision not in ("accept_claim", "deny_claim"):
        raise DisputeError(f"unknown decision {decision!r}")
    with conn.transaction():
        row = conn.execute(
            "UPDATE dispute_cases SET status = 'decided', decided_by = %s, decision = %s,"
            " decision_note = %s, updated_at = now() WHERE id = %s"
            " AND status IN ('ready_for_review', 'needs_attention') RETURNING id",
            (f"person:{reviewer}", decision, note[:500], case_id)).fetchone()
        if row is None:
            raise DisputeError(f"case {case_id} is not waiting for a decision")
        step = conn.execute("SELECT COALESCE(MAX(step_no), 0) + 1 AS n FROM dispute_steps"
                            " WHERE case_id = %s", (case_id,)).fetchone()["n"]
        _audit(conn, case_id, step, "person", decision, {"reviewer": reviewer, "note": note[:200]})
    return load(conn, case_id)


def load(conn: psycopg.Connection, case_id: int) -> dict:
    row = conn.execute("SELECT * FROM dispute_cases WHERE id = %s", (case_id,)).fetchone()
    if row is None:
        raise DisputeError(f"dispute case {case_id} does not exist")
    return dict(row)


def steps(conn: psycopg.Connection, case_id: int) -> list[dict]:
    return conn.execute("SELECT step_no, actor, action, detail, usd_micros, created_at"
                        " FROM dispute_steps WHERE case_id = %s ORDER BY id", (case_id,)).fetchall()


def _save_state(conn, case_id: int, state: dict) -> None:
    conn.execute("UPDATE dispute_cases SET agent_state = %s, updated_at = now() WHERE id = %s",
                 (Jsonb(state), case_id))


def _audit(conn, case_id: int, step: int, actor: str, action: str, detail: dict,
           usd_micros: int = 0) -> None:
    conn.execute("INSERT INTO dispute_steps (case_id, step_no, actor, action, detail, usd_micros)"
                 " VALUES (%s, %s, %s, %s, %s, %s)",
                 (case_id, step, actor, action, Jsonb(json.loads(json.dumps(detail, default=str))),
                  usd_micros))


def _usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"
