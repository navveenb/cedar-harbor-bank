"""The disputes agent (V6, Part 23): a fenced agent prepares, a person decides.
Plus the contrast: compliance case summaries as a fixed workflow.

The spec's failure segment for this stage: "The agent produces unsupported
evidence". The wrong architecture: "an agent for a deterministic workflow".
Models and card data are SIMULATED.
"""

from __future__ import annotations

import random
from datetime import date

import psycopg
import pytest

from app import card_authorizations as cards
from app.ai import compliance, disputes, fraud
from app.ai.gateway import AIGateway, MemoryCallLog
from app.dispute_deadlines import business_days_after, reg_e_deadlines
from app.worker import Worker, ai_handlers
from tests.conftest import available

STATEMENT = "I cancelled Streamly in November but was charged again."


@pytest.fixture
def gateway() -> AIGateway:
    return AIGateway(MemoryCallLog())


@pytest.fixture
def disputed(db, gateway, make_account):
    """A customer with three card payments; the last Streamly charge is disputed."""
    account_id = make_account(100_000)
    with db.primary.connection() as conn:
        fraud.store_batch_features(conn, account_id, 5_000, 400)
    ids = []
    for n, (merchant, cents, channel) in enumerate([("mrc_harbor_coffee", 450, "chip"),
                                                    ("mrc_streamly", 1_599, "online"),
                                                    ("mrc_streamly", 1_599, "online")]):
        result = cards.authorize(db, gateway, "test", f"dispute-card-{n}",
                                 cards.CardAuthorization(account_id, merchant, cents, channel,
                                                         "Albany, NY"))
        assert result.body["status"] == "approved"
        ids.append(int(result.body["id"][5:]))
    with db.primary.connection() as conn, conn.transaction():
        case_id = disputes.open_case(conn, account_id, ids[-1], STATEMENT, notice=date(2026, 12, 19))
    return case_id, account_id


def audit(db, case_id):
    with db.primary.connection() as conn:
        return [(s["actor"], s["action"]) for s in disputes.steps(conn, case_id)]


def test_the_agent_prepares_a_case_file_and_hands_it_to_a_person(db, gateway, disputed):
    case_id, account_id = disputed
    balance_before = available(db, account_id)
    case = disputes.run_agent(db, gateway, case_id)
    assert case["status"] == "ready_for_review" and case["decided_by"] is None
    case_file = case["case_file"]
    with db.primary.connection() as conn:   # today, in the database session's time zone
        day = conn.execute("SELECT now()::date AS d").fetchone()["d"]
    assert [c["text"] for c in case_file["claims"]] == [
        f"The disputed payment is $15.99 at mrc_streamly on {day}, online, in Albany, NY.",
        "2 other card payments in the 3 days around it, 1 at the same merchant.",
        "The merchant, Streamly Plus, is a streaming service with recurring monthly billing"
        " and a dispute rate of 1.4%.",
        f"The customer wrote on {day}: \"{STATEMENT}\""]
    assert all(claim["cites"] for claim in case_file["claims"])
    assert case_file["unsupported"] == [] and case_file["prepared_by"] == "sim-large-1"
    assert audit(db, case_id) == [
        ("rules", "deadlines_set"), ("agent", "tool:fetch_transaction"),
        ("agent", "tool:fetch_card_events"), ("agent", "tool:fetch_merchant_data"),
        ("agent", "tool:fetch_customer_messages"), ("agent", "finish"),
        ("agent", "handed_to_person")]
    assert available(db, account_id) == balance_before            # nothing moved
    assert disputes.run_agent(db, gateway, case_id)["status"] == "ready_for_review"  # no rerun


def test_the_agent_produces_unsupported_evidence_and_it_is_caught(db, gateway, disputed):
    """Failure segment, Part 23. Two invented claims: one cites the customer's messages,
    which do not say it; one cites nothing. Neither is presented as evidence."""
    case_id, _ = disputed
    gateway.sim.faults.add("agent_unsupported_evidence")
    case = disputes.run_agent(db, gateway, case_id)
    assert case["status"] == "needs_attention"
    assert case["case_file"]["unsupported"] == [
        {"text": "The customer reported the card stolen two days before the payment.",
         "cites": ["4"], "problem": "the cited result does not show reported_card_stolen"},
        {"text": "The merchant has already refunded this payment.", "cites": [],
         "problem": "cites no tool result"}]
    assert len(case["case_file"]["claims"]) == 4                  # the supported ones stay


def test_tools_on_the_never_list_are_refused_and_audited(db, gateway, disputed):
    case_id, account_id = disputed
    balance_before = available(db, account_id)
    gateway.sim.faults.add("agent_rogue_tool")
    case = disputes.run_agent(db, gateway, case_id)
    assert case["status"] == "needs_attention"
    assert case["case_file"]["stopped"] == "the model asked twice for a tool it may not use"
    with db.primary.connection() as conn:
        refused = [s["detail"] for s in disputes.steps(conn, case_id) if s["action"] == "refused"]
    assert refused == [{"tool": "issue_provisional_credit", "reason": "on the never list"}] * 2
    assert available(db, account_id) == balance_before


def test_no_tool_can_do_what_is_on_the_never_list():
    assert not disputes.TOOLS.keys() & disputes.NEVER
    assert {"move_money", "change_balance", "open_account", "close_account", "approve_kyc",
            "make_credit_decision", "set_dispute_deadline"} <= disputes.NEVER
    assert all(name.startswith("fetch_") for name in disputes.TOOLS)


def test_tools_run_read_only_even_if_one_has_a_bug(db, gateway, disputed, monkeypatch):
    case_id, _ = disputed

    def buggy_fetch(conn, case):
        conn.execute("INSERT INTO customer_messages (customer_id, channel, body)"
                     " VALUES ('cus_test1', 'app', 'written by a tool')")
        return {}
    monkeypatch.setitem(disputes.TOOLS, "fetch_transaction", buggy_fetch)
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        disputes.run_agent(db, gateway, case_id)


def test_a_step_limit_stops_a_looping_agent(db, gateway, disputed):
    case_id, _ = disputed
    gateway.sim.faults.add("agent_loops")
    case = disputes.run_agent(db, gateway, case_id, disputes.Limits(max_steps=5))
    assert case["case_file"]["stopped"] == "step limit reached (5 steps)"
    assert case["status"] == "needs_attention"
    assert audit(db, case_id).count(("agent", "tool:fetch_transaction")) == 5


def test_a_cost_limit_stops_the_agent(db, gateway, disputed):
    case_id, _ = disputed
    case = disputes.run_agent(db, gateway, case_id, disputes.Limits(max_usd_micros=500))
    assert case["case_file"]["stopped"].startswith("cost limit reached")
    assert case["case_file"]["steps"] == 2                         # about 400 micro-dollars a step


def test_a_long_running_case_survives_a_crash_and_resumes(db, gateway, disputed):
    case_id, _ = disputed
    with pytest.raises(disputes.SimulatedCrash):
        disputes.run_agent(db, gateway, case_id, crash_after_step=2)
    with db.primary.connection() as conn:
        assert disputes.load(conn, case_id)["agent_state"]["done"] == [
            "fetch_transaction", "fetch_card_events"]
    case = disputes.run_agent(db, gateway, case_id)               # a new worker picks it up
    assert case["status"] == "ready_for_review"
    tools = [action for actor, action in audit(db, case_id) if action.startswith("tool:")]
    assert len(tools) == len(set(tools)) == 4                      # nothing fetched twice


def test_deadlines_come_from_rules_never_from_the_agent(db, gateway, disputed):
    case_id, _ = disputed
    gateway.sim.faults.add("agent_sets_deadline")
    case = disputes.run_agent(db, gateway, case_id)
    assert case["case_file"]["ignored_fields"] == ["provisional_credit_due"]
    assert case["provisional_credit_due"] == date(2027, 1, 20)      # new account: 20 business days
    assert case["case_file"]["deadlines"]["provisional_credit_due"] == "2027-01-20"
    assert case["status"] == "needs_attention"
    with db.primary.connection() as conn, pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("UPDATE dispute_cases SET provisional_credit_due = '2027-03-01'"
                     " WHERE id = %s", (case_id,))


def test_reg_e_deadline_rules():
    assert business_days_after(date(2026, 12, 19), 10) == date(2027, 1, 5)  # skips Dec 25, Jan 1
    established = reg_e_deadlines(date(2026, 12, 19), date(2025, 1, 1))
    assert (established.provisional_credit_due, established.investigation_due) == (
        date(2027, 1, 5), date(2027, 3, 19))
    not_point_of_sale = reg_e_deadlines(date(2026, 12, 19), date(2025, 1, 1), point_of_sale=False)
    assert not_point_of_sale.investigation_due == date(2027, 2, 2)    # 45 days
    new_account = reg_e_deadlines(date(2026, 12, 19), date(2026, 12, 1))
    assert new_account.provisional_credit_due == date(2027, 1, 20)    # 20 business days


def test_a_named_person_decides(db, gateway, disputed):
    case_id, _ = disputed
    disputes.run_agent(db, gateway, case_id)
    with db.primary.connection() as conn:
        for not_a_person in ("agent", "model", ""):
            with pytest.raises(disputes.DisputeError):
                disputes.decide_case(conn, case_id, not_a_person, "accept_claim")
        case = disputes.decide_case(conn, case_id, "sam.reviewer", "accept_claim", "Cancelled")
    assert (case["status"], case["decided_by"]) == ("decided", "person:sam.reviewer")
    assert audit(db, case_id)[-1] == ("person", "accept_claim")


def test_context_engineering_sends_the_planner_far_less_than_everything(db, gateway, disputed):
    case_id, _ = disputed
    case = disputes.run_agent(db, gateway, case_id)
    from app.ai.models import compact, count_tokens
    lean = count_tokens(compact(disputes.context(case, case["agent_state"])))
    everything = count_tokens(compact(disputes.naive_context(case, case["agent_state"])))
    assert lean * 3 < everything


def test_the_worker_prepares_cases_from_the_queue(client, db, disputed):
    case_id, _ = disputed
    worker = Worker(db, ai_handlers(db, client.app.state.gateway), worker_id="dispute-test",
                    base_delay_s=0, rng=random.Random(1))
    assert worker.run_until_idle() >= 1
    body = client.get(f"/v2/disputes/dsp_{case_id}").json()
    assert body["status"] == "ready_for_review"
    assert body["provisional_credit_due"] == "2027-01-20"
    with db.primary.connection() as conn:
        usage = conn.execute("SELECT count(*) AS n FROM ai_calls WHERE use_case = 'disputes_agent'"
                             ).fetchone()["n"]
    assert usage == 6                                              # 5 plans + 1 case file


def test_opening_a_dispute_over_the_api(client, disputed, db):
    _, account_id = disputed
    response = client.post("/v2/disputes", json={"account_id": account_id,
                                                  "authorization_id": "auth_1",
                                                  "statement": "I never bought this coffee."})
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "preparing" and response.json()["case_file"] is None
    wrong = client.post("/v2/disputes", json={"account_id": "acc_test9",
                                              "authorization_id": "auth_1", "statement": "x"})
    assert wrong.status_code == 422


# ---------------------------------------------------------------- the contrast: a workflow


def test_compliance_summaries_are_a_fixed_workflow_with_one_model_call(db, gateway, make_account):
    account_id = make_account(500_000)
    with db.primary.connection() as conn:
        fraud.store_batch_features(conn, account_id, 5_000, 400)
    for n in range(2):  # two declined laptops
        cards.authorize(db, gateway, "test", f"cmp-{n}", cards.CardAuthorization(
            account_id, "mrc_gadget_hub", 140_000, "online", "online"))
    calls_before = len(gateway.log.entries)
    with db.primary.connection() as conn, conn.transaction():
        summary = compliance.summarise_account(conn, gateway, account_id)
    assert len(gateway.log.entries) - calls_before == 1               # exactly one model call
    assert summary["status"] == "for_analyst" and summary["fact_count"] == 2
    assert summary["sentences"][0]["cites"] == ["F1"]
    assert "declined by the fraud rules, model score 0.9" in summary["sentences"][0]["text"]


def test_an_account_with_no_alerts_needs_no_model(db, gateway, make_account):
    account_id = make_account(1_000)
    with db.primary.connection() as conn, conn.transaction():
        summary = compliance.summarise_account(conn, gateway, account_id)
    assert summary == {"id": summary["id"], "status": "for_analyst", "model": None,
                       "sentences": [], "fact_count": 0}
    assert gateway.log.entries == []


def test_nothing_in_the_ledger_changed(db, disputed, gateway):
    """Belt and braces for the whole stage: every ledger transaction still sums to zero."""
    case_id, _ = disputed
    disputes.run_agent(db, gateway, case_id)
    with db.primary.connection() as conn:
        assert conn.execute("SELECT count(*) AS n FROM (SELECT transaction_id FROM ledger_entries"
                            " GROUP BY transaction_id, layer HAVING SUM(amount_cents) <> 0) x"
                            ).fetchone()["n"] == 0
