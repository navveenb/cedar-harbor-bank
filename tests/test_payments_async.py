"""Asynchronous payments (V4, Part 16): outbox, worker, mock rail, duplicates.

The spec's failure segment for this stage: "A payment event arrives twice".
"""

from __future__ import annotations

import random

import psycopg
import pytest

from app import accounts, ledger, outbox, payments
from app.rails import RailBehaviour, RailEvent
from app.schemas import PaymentRequest
from app.worker import Worker, build_mock_rail, payment_handlers
from tests.conftest import available


def _balance(db, account_id) -> ledger.Balance:
    with db.primary.connection() as conn:
        return ledger.balance(conn, account_id)


def _rows(db, sql, *params) -> list[dict]:
    with db.primary.connection() as conn:
        return conn.execute(sql, params).fetchall()


def _ledger_sums_to_zero(db) -> bool:
    totals = _rows(db, "SELECT SUM(amount_cents) AS total FROM ledger_entries"
                       " GROUP BY transaction_id, layer")
    return all(row["total"] == 0 for row in totals)


@pytest.fixture
def behaviour() -> RailBehaviour:
    return RailBehaviour(seed=1)


@pytest.fixture
def worker(db, clean_db, behaviour) -> Worker:
    rail = build_mock_rail(db, clean_db, behaviour)
    return Worker(db, payment_handlers(db, rail), worker_id="test-worker",
                  base_delay_s=0, rng=random.Random(3))


def submit(db, from_id, cents, key, beneficiary="ben_landlord", rail="rtp", max_depth=1_000):
    request = PaymentRequest(from_account_id=from_id, rail=rail, beneficiary_id=beneficiary,
                             amount_cents=cents, description="Rent")
    return payments.submit_payment(db, "demo-client", key, request, max_depth)


def test_submit_reserves_money_and_writes_the_event_in_one_transaction(db, make_account):
    account_id = make_account(60_000)
    result = submit(db, account_id, 50_000, "pay-1")
    assert (result.status_code, result.body["status"]) == (202, "pending")
    assert _balance(db, account_id) == ledger.Balance(60_000, -50_000, 10_000)  # held, not moved
    events = _rows(db, "SELECT topic, payload FROM outbox_events")
    assert events == [{"topic": "payment.submitted",
                       "payload": {"payment_id": result.body["payment_id"]}}]


def test_if_the_event_cannot_be_written_no_money_is_reserved(db, make_account, monkeypatch):
    """The dual-write problem, solved: no hold without its event, no event without its hold."""
    account_id = make_account(60_000)

    def broken_outbox(*args, **kwargs):
        raise psycopg.OperationalError("simulated crash while writing the event")

    monkeypatch.setattr(outbox, "add", broken_outbox)
    with pytest.raises(psycopg.OperationalError):
        submit(db, account_id, 50_000, "pay-crash")
    assert available(db, account_id) == 60_000
    assert _rows(db, "SELECT count(*) AS n FROM payments") == [{"n": 0}]
    assert _rows(db, "SELECT count(*) AS n FROM idempotency_keys") == [{"n": 0}]


def test_same_idempotency_key_is_one_payment(db, make_account):
    account_id = make_account(60_000)
    first, second = submit(db, account_id, 50_000, "pay-1"), submit(db, account_id, 50_000, "pay-1")
    assert second.replayed and second.body == first.body
    assert available(db, account_id) == 10_000
    assert _rows(db, "SELECT count(*) AS n FROM outbox_events") == [{"n": 1}]


def test_insufficient_funds_is_remembered_and_queues_nothing(db, make_account):
    account_id = make_account(1_000)
    result = submit(db, account_id, 50_000, "pay-1")
    assert result.status_code == 422 and result.body["error"]["code"] == "insufficient_funds"
    assert _rows(db, "SELECT count(*) AS n FROM outbox_events") == [{"n": 0}]


def test_worker_settles_a_payment(db, make_account, worker):
    account_id = make_account(60_000)
    payment_id = submit(db, account_id, 50_000, "pay-1").body["payment_id"]
    assert worker.run_until_idle() == 2  # payment.submitted, then rail.outcome
    payment = payments.get_payment(db, payment_id)
    assert (payment.status, payment.rail_reference.startswith("rr_")) == ("settled", True)
    assert _balance(db, account_id) == ledger.Balance(10_000, 0, 10_000)
    assert _balance(db, accounts.OUTBOUND_ACCOUNT_ID).posted_cents == 50_000
    assert _ledger_sums_to_zero(db)


def test_rejected_payment_releases_the_hold(db, make_account, worker):
    account_id = make_account(60_000)
    payment_id = submit(db, account_id, 50_000, "pay-1", beneficiary="ben_closed_9").body["payment_id"]
    worker.run_until_idle()
    payment = payments.get_payment(db, payment_id)
    assert (payment.status, payment.failure_reason) == ("failed", "account_closed")
    assert _balance(db, account_id) == ledger.Balance(60_000, 0, 60_000)


def test_duplicating_rail_cannot_capture_twice(db, make_account, worker, behaviour):
    """The rail delivers every outcome twice: the second copy is dropped at the door."""
    behaviour.duplicate_rate = 1.0
    account_id = make_account(60_000)
    submit(db, account_id, 50_000, "pay-1")
    worker.run_until_idle()
    assert available(db, account_id) == 10_000
    captures = _rows(db, "SELECT count(*) AS n FROM ledger_transactions WHERE kind = 'hold_capture'")
    assert captures == [{"n": 1}]
    assert _rows(db, "SELECT count(*) AS n FROM outbox_events WHERE topic = 'rail.outcome'") == [{"n": 1}]


def test_same_outbox_event_delivered_twice_changes_nothing(db, make_account, worker):
    """At-least-once delivery from our own queue: the consumer is idempotent."""
    account_id = make_account(60_000)
    submit(db, account_id, 50_000, "pay-1")
    worker.run_until_idle()
    with db.primary.connection() as conn:  # deliver every event again, as after a lost ack
        conn.execute("UPDATE outbox_events SET status = 'pending', attempts = 0")
    assert worker.run_until_idle() == 2
    assert available(db, account_id) == 10_000
    assert _rows(db, "SELECT count(*) AS n FROM processed_events") == [{"n": 2}]
    assert _ledger_sums_to_zero(db)


def test_two_different_outcome_events_for_one_payment_apply_once(db, make_account, worker):
    """A rail sends 'settled' twice under different ids: the payment state machine stops it."""
    account_id = make_account(60_000)
    payment_id = submit(db, account_id, 50_000, "pay-1").body["payment_id"]
    worker.run_until_idle()
    again = RailEvent("another-id", f"pay_{payment_id}", "rr_x", "settled")
    assert payments.receive_rail_event(db, again) is True  # new id: it passes the door
    worker.run_until_idle()
    assert available(db, account_id) == 10_000
    assert payments.get_payment(db, payment_id).status == "settled"


def test_outcome_before_sent_is_recorded_still_settles(db, make_account, worker):
    """Events can arrive out of order: pending -> settled is allowed, settled is final."""
    account_id = make_account(60_000)
    payment_id = submit(db, account_id, 50_000, "pay-1").body["payment_id"]
    payments.receive_rail_event(db, RailEvent("early", f"pay_{payment_id}", "rr_y", "settled"))
    with db.primary.connection() as conn:  # process only the outcome, not the submission
        conn.execute("UPDATE outbox_events SET next_attempt_at = now() + interval '1 hour'"
                     " WHERE topic = 'payment.submitted'")
    worker.run_until_idle()
    with db.primary.connection() as conn:
        conn.execute("UPDATE outbox_events SET next_attempt_at = now() WHERE status = 'pending'")
    worker.run_until_idle()
    assert payments.get_payment(db, payment_id).status == "settled"  # not moved back to 'sent'
    assert available(db, account_id) == 10_000


def test_rail_outage_is_retried_with_backoff(db, make_account, clean_db, behaviour):
    behaviour.fail_next = 2
    rail = build_mock_rail(db, clean_db, behaviour)
    worker = Worker(db, payment_handlers(db, rail), base_delay_s=30, max_delay_s=600,
                    rng=random.Random(3))
    account_id = make_account(60_000)
    submit(db, account_id, 50_000, "pay-1")
    assert worker.run_once() == 1
    row = _rows(db, "SELECT attempts, last_error, next_attempt_at - now() AS wait"
                    " FROM outbox_events")[0]
    assert row["attempts"] == 1 and "RailUnavailable" in row["last_error"]
    assert 0 <= row["wait"].total_seconds() <= 30  # first retry: somewhere in [0, 30 s]
    assert worker.run_once() == 0  # not ready yet: the worker waits instead of hammering


def test_retries_then_success(db, make_account, worker, behaviour):
    behaviour.fail_next = 3
    account_id = make_account(60_000)
    payment_id = submit(db, account_id, 50_000, "pay-1").body["payment_id"]
    worker.run_until_idle()
    assert payments.get_payment(db, payment_id).status == "settled"
    assert _rows(db, "SELECT times_received FROM mock_rail_payments") == [{"times_received": 1}]


def test_give_up_to_dead_letters_then_replay(db, make_account, worker, behaviour):
    behaviour.fail_next = 100  # the rail is down
    account_id = make_account(60_000)
    payment_id = submit(db, account_id, 50_000, "pay-1").body["payment_id"]
    worker.run_until_idle()
    with db.primary.connection() as conn:
        dead = outbox.list_dead_letters(conn)
    assert len(dead) == 1 and dead[0]["attempts"] == worker.max_attempts
    # The outcome is unknown to us, so the money stays reserved: never release on a guess.
    assert payments.get_payment(db, payment_id).status == "pending"
    assert _balance(db, account_id) == ledger.Balance(60_000, -50_000, 10_000)

    behaviour.fail_next = 0  # the rail is back
    with db.primary.connection() as conn:
        assert outbox.replay(conn, dead[0]["id"]) is True
        assert outbox.replay(conn, dead[0]["id"]) is False  # once only
    worker.run_until_idle()
    assert payments.get_payment(db, payment_id).status == "settled"


def test_poison_event_is_dead_lettered_at_once(db, worker):
    payments.receive_rail_event(db, RailEvent("bad-1", "not_ours_42", "rr_z", "settled"))
    worker.run_until_idle()
    with db.primary.connection() as conn:
        dead = outbox.list_dead_letters(conn)
    assert len(dead) == 1 and dead[0]["attempts"] == 1 and "poison" in dead[0]["last_error"]


def test_backpressure_refuses_before_reserving(db, make_account, worker):
    account_id = make_account(60_000)
    submit(db, account_id, 1_000, "pay-1", max_depth=1)
    submit(db, account_id, 1_000, "pay-2", max_depth=1)
    with pytest.raises(payments.QueueBusy):
        submit(db, account_id, 1_000, "pay-3", max_depth=1)
    assert available(db, account_id) == 58_000  # nothing reserved for pay-3
    worker.run_until_idle()  # the queue drains
    assert submit(db, account_id, 1_000, "pay-3", max_depth=1).status_code == 202


def test_lost_worker_lease_means_redelivery_and_one_payment(db, make_account, clean_db, behaviour):
    """A worker claims the event and dies. Its lease runs out; another worker finishes."""
    account_id = make_account(60_000)
    payment_id = submit(db, account_id, 50_000, "pay-1").body["payment_id"]
    with db.primary.connection() as conn, conn.transaction():
        crashed = outbox.claim(conn, "worker-that-dies", limit=10, lease_s=30)
    assert len(crashed) == 1
    rail = build_mock_rail(db, clean_db, behaviour)
    # The dying worker had already reached the rail before it crashed:
    rail.submit(f"pay_{payment_id}", "rtp", "ben_landlord", 50_000)
    survivor = Worker(db, payment_handlers(db, rail), worker_id="survivor", base_delay_s=0)
    with db.primary.connection() as conn:
        conn.execute("UPDATE outbox_events SET locked_until = now() - interval '1 second'"
                     " WHERE locked_by = 'worker-that-dies'")  # time passes
    survivor.run_until_idle()
    assert payments.get_payment(db, payment_id).status == "settled"
    assert available(db, account_id) == 10_000
    # The rail saw the instruction twice and paid once: payment_ref is its idempotency key.
    assert _rows(db, "SELECT times_received FROM mock_rail_payments") == [{"times_received": 2}]
    captures = _rows(db, "SELECT count(*) AS n FROM ledger_transactions WHERE kind = 'hold_capture'")
    assert captures == [{"n": 1}]


def test_payments_api_validation(client):
    response = client.post("/payments", headers={"Idempotency-Key": "api-1"},
                           json={"from_account_id": "acc_nobody", "rail": "rtp",
                                 "beneficiary_id": "ben_landlord", "amount_cents": 100})
    assert response.status_code == 422 and response.json()["error"]["code"] == "unknown_account"
    bad = client.post("/payments", headers={"Idempotency-Key": "api-2"},
                      json={"from_account_id": "acc_nobody", "rail": "swift",
                            "beneficiary_id": "ben_landlord", "amount_cents": 100})
    assert bad.status_code == 422
    assert client.get("/payments/999").status_code == 404


def test_payments_api_end_to_end(client, db, make_account, worker):
    account_id = make_account(60_000)
    body = {"from_account_id": account_id, "rail": "fednow", "beneficiary_id": "ben_landlord",
            "amount_cents": 50_000, "description": "Rent"}
    accepted = client.post("/payments", json=body, headers={"Idempotency-Key": "e2e-1"})
    assert accepted.status_code == 202 and accepted.json()["status"] == "pending"
    worker.run_until_idle()
    done = client.get(f"/payments/{accepted.json()['payment_id']}").json()
    assert done["status"] == "settled" and done["amount_cents"] == 50_000


def test_api_backpressure_says_retry_after(client_for, make_account):
    client = client_for(queue_max_depth=0)
    account_id = make_account(60_000)
    body = {"from_account_id": account_id, "rail": "ach", "beneficiary_id": "ben_landlord",
            "amount_cents": 100}
    assert client.post("/payments", json=body, headers={"Idempotency-Key": "bp-1"}).status_code == 202
    busy = client.post("/payments", json=body, headers={"Idempotency-Key": "bp-2"})
    assert busy.status_code == 503 and busy.headers["Retry-After"] == "5"
    assert busy.json()["error"]["code"] == "payments_busy"


def test_chaos_run_keeps_every_invariant(db, make_account, worker, behaviour):
    """A failing and duplicating rail, twenty payments (slowness is skipped for speed)."""
    behaviour.failure_rate, behaviour.duplicate_rate = 0.3, 0.5
    worker.max_attempts = 20  # this test is about duplicates and retries, not giving up
    senders = [make_account(100_000) for _ in range(4)]
    rng = random.Random(11)
    expected = {account_id: 100_000 for account_id in senders}
    for n in range(20):
        account_id = rng.choice(senders)
        beneficiary = "ben_closed_1" if n % 5 == 0 else "ben_shop"
        submit(db, account_id, 1_000 + n, f"chaos-{n}", beneficiary=beneficiary)
        if beneficiary != "ben_closed_1":
            expected[account_id] -= 1_000 + n
    worker.run_until_idle()
    assert _rows(db, "SELECT count(*) AS n FROM dead_letters") == [{"n": 0}]
    for account_id, cents in expected.items():
        assert _balance(db, account_id) == ledger.Balance(cents, 0, cents)
    assert _ledger_sums_to_zero(db)


def test_payments_demo_runs_and_keeps_the_invariants(clean_db, capsys, monkeypatch):
    from scripts import payments_demo

    monkeypatch.setenv("CHB_DATABASE_URL", clean_db)
    payments_demo.main()
    out = capsys.readouterr().out
    assert "dead letters waiting:    2" in out
    assert "ledger transactions that do not sum to zero: 0" in out
    assert "nothing left on hold: True" in out
