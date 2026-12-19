"""The payment saga across two services (V5, Part 17).

The bank (TestClient), the rail gateway (TestClient) and the worker run in
one process; the worker calls the gateway through the real HttpRailClient and
the gateway calls the bank's signed webhook. tests/test_services_e2e.py runs
the same pieces as separate processes over real HTTP.

The spec's failure segment for this stage: "A downstream service times out".
"""

from __future__ import annotations

import json
import random
from types import SimpleNamespace

import pytest

from app import ledger, payment_saga, payments
from app.circuit_breaker import OPEN, CircuitBreaker
from app.rail_client import HttpRailClient
from app.rails import RailOutcomeUnknown
from app.schemas import PaymentRequest
from app.worker import Worker, payment_handlers
from services.rail_gateway.app import sign
from tests.conftest import GATEWAY_KEY, WEBHOOK_SECRET, available


@pytest.fixture
def stack(client_for, gateway_for, db):
    bank = client_for(rail_webhook_secret=WEBHOOK_SECRET)
    webhook_answers: list[dict] = []

    def deliver(body: bytes, headers: dict) -> None:
        response = bank.post("/v1/webhooks/payment-rail", content=body, headers=headers)
        response.raise_for_status()
        webhook_answers.append(response.json())

    gateway = gateway_for(deliver)
    rail = HttpRailClient("http://gateway", GATEWAY_KEY, http=gateway,
                          breaker=CircuitBreaker("rail-gateway", failure_threshold=3))
    worker = Worker(db, payment_handlers(db, rail), worker_id="saga-test", base_delay_s=0,
                    rng=random.Random(1))
    return SimpleNamespace(bank=bank, gateway=gateway, rail=rail, worker=worker,
                           webhooks=webhook_answers, db=db)


def pay_v2(stack, account_id, cents=50_000, beneficiary="ben_landlord", key="saga-1"):
    body = {"from_account_id": account_id, "amount": {"value_cents": cents, "currency": "USD"},
            "payee": {"beneficiary_id": beneficiary, "rail": "rtp"}}
    response = stack.bank.post("/v2/payments", json=body, headers={"Idempotency-Key": key})
    assert response.status_code == 202, response.text
    return response.json()["id"]


def steps(stack, ref):
    return [(s["step"], s["outcome"]) for s in stack.bank.get(f"/v2/payments/{ref}").json()["steps"]]


def test_saga_happy_path(stack, make_account):
    account_id = make_account(60_000)
    ref = pay_v2(stack, account_id)
    stack.worker.run_until_idle()
    assert stack.bank.get(f"/v2/payments/{ref}").json()["status"] == "settled"
    assert steps(stack, ref) == [("reserve_funds", "done"), ("send_to_rail", "accepted"),
                                 ("settle", "done")]
    assert available(stack.db, account_id) == 10_000


def test_rejection_runs_the_compensating_action(stack, make_account):
    account_id = make_account(60_000)
    ref = pay_v2(stack, account_id, beneficiary="ben_closed_7")
    stack.worker.run_until_idle()
    payment = stack.bank.get(f"/v2/payments/{ref}").json()
    assert (payment["status"], payment["failure_reason"]) == ("failed", "account_closed")
    assert steps(stack, ref)[-1] == ("compensate_release_funds", "done")
    with stack.db.primary.connection() as conn:
        assert ledger.balance(conn, account_id) == ledger.Balance(60_000, 0, 60_000)


def test_duplicate_webhooks_capture_once(stack, make_account):
    stack.gateway.put("/v1/chaos", json={"duplicate_rate": 1.0})
    account_id = make_account(60_000)
    pay_v2(stack, account_id)
    stack.worker.run_until_idle()
    assert [a["duplicate"] for a in stack.webhooks] == [False, True]
    assert available(stack.db, account_id) == 10_000


class AnswerLost:
    """The gateway accepts the instruction, but its answer never reaches us (a timeout)."""

    def __init__(self, rail, before_sending: bool = False, times: int = 1) -> None:
        self.rail, self.before_sending, self.times = rail, before_sending, times

    def submit(self, *args):
        if self.times > 0:
            self.times -= 1
            if not self.before_sending:
                self.rail.submit(*args)  # it reached the rail...
            raise RailOutcomeUnknown("read timeout")  # ...but we never heard back
        return self.rail.submit(*args)

    def status(self, payment_ref):
        return self.rail.status(payment_ref)


def test_timeout_after_the_rail_accepted_is_resolved_by_asking(stack, make_account, db):
    """Never compensate on a timeout: ask the rail. It had it, so carry on; pay once."""
    worker = Worker(db, payment_handlers(db, AnswerLost(stack.rail)), base_delay_s=0)
    account_id = make_account(60_000)
    ref = pay_v2(stack, account_id)
    worker.run_until_idle()
    assert stack.bank.get(f"/v2/payments/{ref}").json()["status"] == "settled"
    assert ("send_to_rail", "outcome_unknown") in steps(stack, ref)
    assert available(db, account_id) == 10_000
    assert stack.gateway.get(f"/v1/rail-payments/{ref}").status_code == 200


def test_timeout_before_the_rail_got_it_is_sent_again(stack, make_account, db):
    worker = Worker(db, payment_handlers(db, AnswerLost(stack.rail, before_sending=True)),
                    base_delay_s=0)
    account_id = make_account(60_000)
    ref = pay_v2(stack, account_id)
    worker.run_until_idle()
    assert stack.bank.get(f"/v2/payments/{ref}").json()["status"] == "settled"
    assert steps(stack, ref) == [("reserve_funds", "done"), ("send_to_rail", "outcome_unknown"),
                                 ("send_to_rail", "accepted"), ("settle", "done")]


def test_gateway_down_opens_the_breaker_and_money_stays_reserved(make_account, db):
    rail = HttpRailClient("http://127.0.0.1:1", GATEWAY_KEY, connect_timeout_s=0.2,
                          breaker=CircuitBreaker("rail-gateway", failure_threshold=2,
                                                 reset_after_s=60))
    worker = Worker(db, payment_handlers(db, rail), base_delay_s=60)
    account_id = make_account(60_000)
    request = PaymentRequest(from_account_id=account_id, rail="ach",
                                      beneficiary_id="ben_landlord", amount_cents=1_000)
    for n in range(3):
        payments.submit_payment(db, "demo-client", f"down-{n}", request, 1_000)
    worker.run_once()
    assert rail.breaker.state == OPEN
    with db.primary.connection() as conn:
        details = [row["detail"] for row in conn.execute(
            "SELECT detail FROM payment_saga_steps WHERE outcome = 'unavailable' ORDER BY id")]
    assert len(details) == 3
    assert "circuit" in details[2]  # the third call failed fast, without the network
    assert available(db, account_id) == 57_000  # reserved, not lost and not released


def test_lost_webhook_is_found_by_reconciliation(stack, make_account):
    stack.gateway.put("/v1/chaos", json={"deliver_webhooks": False})
    account_id = make_account(60_000)
    ref = pay_v2(stack, account_id)
    stack.worker.run_until_idle()
    assert stack.bank.get(f"/v2/payments/{ref}").json()["status"] == "sent"  # stuck
    assert payment_saga.reconcile(stack.db, stack.rail, older_than_s=0) == 1
    stack.worker.run_until_idle()
    assert stack.bank.get(f"/v2/payments/{ref}").json()["status"] == "settled"
    assert payment_saga.reconcile(stack.db, stack.rail, older_than_s=0) == 0
    # The webhook turns up late after all: same event id, so it is a duplicate.
    late = stack.gateway.get(f"/v1/rail-payments/{ref}").json()
    body = json.dumps(late).encode()
    answer = stack.bank.post("/v1/webhooks/payment-rail", content=body,
                             headers={"X-Rail-Signature": sign(WEBHOOK_SECRET, body)})
    assert answer.json() == {"accepted": False, "duplicate": True}
    assert available(stack.db, account_id) == 10_000


def test_webhook_rejects_bad_signatures_and_malformed_events(stack):
    body = b'{"event_id":"x","payment_ref":"pay_1","rail_reference":"r","outcome":"settled"}'
    assert stack.bank.post("/v1/webhooks/payment-rail", content=body,
                           headers={"X-Rail-Signature": "sha256=forged"}).status_code == 401
    bad = b'{"event_id":"x","outcome":"maybe"}'
    assert stack.bank.post("/v1/webhooks/payment-rail", content=bad,
                           headers={"X-Rail-Signature": sign(WEBHOOK_SECRET, bad)}).status_code == 400


def test_webhook_is_closed_without_a_secret(client):
    assert client.post("/v1/webhooks/payment-rail", content=b"{}").status_code == 401
