"""The seven financial invariants from the spec (Part 5). Owned by people; their own gate.

"Always true, checked continuously": in these tests, in reconciliation
(scripts/daily_ops.py) and in production monitoring (app/business_checks.py).
Each test drives the bank the way clients do, then checks the invariant on
the bank's own records.
"""

from __future__ import annotations

import random
import threading
from datetime import date

import psycopg
import pytest

from app import business_checks, interest, ledger, transfers
from app.schemas import TransferRequest
from app.worker import Worker, build_mock_rail, payment_handlers
from app.rails import RailBehaviour
from tests.conftest import available, transfer_body

pytestmark = pytest.mark.invariant


def _rows(db, sql: str, *params) -> list[dict]:
    with db.primary.connection() as conn:
        return conn.execute(sql, params).fetchall()


def _busy_day(client, db, clean_db, make_account) -> list[str]:
    """Transfers, payments (one rejected by the payee's bank), a card hold, interest."""
    people = [make_account(200_000) for _ in range(4)]
    for n in range(12):
        client.post("/v1/transfers", json=transfer_body(people[n % 4], people[(n + 1) % 4], 1_000 + n),
                    headers={"Idempotency-Key": f"day-t{n}"})
    for n, payee in enumerate(("ben_landlord", "ben_closed_account", "ben_plumber")):
        client.post("/v2/payments", headers={"Idempotency-Key": f"day-p{n}"}, json={
            "from_account_id": people[n], "amount": {"value_cents": 5_000 + n, "currency": "USD"},
            "payee": {"beneficiary_id": payee, "rail": "rtp"}})
    rail = build_mock_rail(db, clean_db, RailBehaviour(seed=2))
    Worker(db, payment_handlers(db, rail), base_delay_s=0, rng=random.Random(1)).run_until_idle()
    with db.primary.connection() as conn, conn.transaction():
        ledger.place_hold(conn, people[3], "acc_card_merchants", 2_500)
    with db.primary.connection() as conn:
        with conn.transaction():
            interest.open_savings(conn, people[0], 425)
        interest.accrue_day(conn, date(2026, 12, 1))
    return people


def test_1_every_transaction_sums_to_zero_so_the_ledger_does(client, db, clean_db, make_account):
    _busy_day(client, db, clean_db, make_account)
    per_transaction = _rows(db, "SELECT transaction_id, layer, SUM(amount_cents) AS total"
                                " FROM ledger_entries GROUP BY transaction_id, layer")
    assert per_transaction and all(row["total"] == 0 for row in per_transaction)
    whole = _rows(db, "SELECT layer, SUM(amount_cents) AS total FROM ledger_entries GROUP BY layer")
    assert all(row["total"] == 0 for row in whole)


def test_2_available_balance_never_goes_below_zero(db, make_account):
    """Twenty simultaneous $100.00 withdrawals from $500.00: five succeed, none overdraw."""
    alice, bob = make_account(50_000), make_account()
    barrier, statuses = threading.Barrier(20), []

    def withdraw(n: int) -> None:
        barrier.wait()
        request = TransferRequest(**transfer_body(alice, bob, 10_000))
        statuses.append(transfers.create_transfer(db, "demo-client", f"race-{n}", request).status_code)

    threads = [threading.Thread(target=withdraw, args=(n,)) for n in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(statuses).count(201) == 5 and available(db, alice) == 0
    customers = _rows(db, "SELECT id FROM accounts WHERE kind = 'customer'")
    assert all(available(db, row["id"]) >= 0 for row in customers)


def test_3_one_outcome_per_idempotency_key(db, make_account):
    """Ten copies of one request, at the same moment, under one key: one debit, one answer."""
    alice, bob = make_account(100_000), make_account()
    request = TransferRequest(**transfer_body(alice, bob, 50_000))
    barrier, answers = threading.Barrier(10), []

    def send() -> None:
        barrier.wait()
        answers.append(transfers.create_transfer(db, "demo-client", "one-key", request).body)

    threads = [threading.Thread(target=send) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len({a["transfer_id"] for a in answers}) == 1
    assert available(db, alice) == 50_000


def test_4_entries_are_never_updated_or_deleted_corrections_are_new_entries(client, db, make_account):
    alice, bob = make_account(100_000), make_account()
    sent = client.post("/v1/transfers", json=transfer_body(alice, bob, 50_000),
                       headers={"Idempotency-Key": "inv4"}).json()
    with db.primary.connection() as conn:
        before = business_checks.ledger_digest(conn)
        for sql in ("UPDATE ledger_entries SET amount_cents = 1",
                    "DELETE FROM ledger_entries", "TRUNCATE ledger_entries",
                    "UPDATE ledger_transactions SET description = 'x'"):
            with pytest.raises(psycopg.errors.RestrictViolation), conn.transaction():
                conn.execute(sql)
        with conn.transaction():
            ledger.reverse(conn, sent["transfer_id"], "Sent in error")
        assert business_checks.ledger_digest(conn, before.up_to_entry_id) == before
    assert available(db, alice) == 100_000


def test_5_amounts_are_whole_cents_with_a_currency(client, db, make_account):
    alice, bob = make_account(10_000), make_account()
    for amount in (10.50, "1050", 1e3, True):
        answer = client.post("/v1/transfers", json=transfer_body(alice, bob, amount),
                             headers={"Idempotency-Key": f"inv5-{amount}"})
        assert answer.status_code == 422, amount
    no_currency = client.post("/v2/payments", headers={"Idempotency-Key": "inv5-v2"}, json={
        "from_account_id": alice, "amount": {"value_cents": 100},
        "payee": {"beneficiary_id": "ben_landlord", "rail": "ach"}})
    assert no_currency.status_code == 422
    columns = _rows(db, "SELECT table_name, column_name, data_type FROM information_schema.columns"
                        " WHERE table_schema = current_schema() AND column_name LIKE '%%cents'")
    assert columns and all(c["data_type"] == "bigint" for c in columns), columns
    currencies = _rows(db, "SELECT table_name, is_nullable FROM information_schema.columns"
                           " WHERE table_schema = current_schema() AND column_name = 'currency'")
    assert {c["table_name"] for c in currencies} >= {"accounts", "payments"}
    assert all(c["is_nullable"] == "NO" for c in currencies)


def test_6_closing_balance_is_opening_plus_the_entries_in_the_period(client, db, make_account):
    alice, bob = make_account(100_000), make_account(5_000)
    for n in range(5):
        client.post("/v1/transfers", json=transfer_body(alice, bob, 700 + n),
                    headers={"Idempotency-Key": f"inv6-a{n}"})
    with db.primary.connection() as conn:
        start = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
    for n in range(7):
        client.post("/v1/transfers", json=transfer_body(bob, alice, 300 + n),
                    headers={"Idempotency-Key": f"inv6-b{n}"})
    with db.primary.connection() as conn:
        end = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]

        def posted_before(moment) -> int:
            return conn.execute("SELECT COALESCE(SUM(amount_cents), 0) AS s FROM ledger_entries"
                                " WHERE account_id = %s AND layer = 'posted' AND created_at < %s",
                                (alice, moment)).fetchone()["s"]

        period = ledger.history(conn, alice, 1_000, from_ts=start, to_ts=end)
    in_period = sum(row["amount_cents"] for row in period if row["layer"] == "posted")
    assert len(period) == 7 and posted_before(end) == posted_before(start) + in_period
    # The statement a customer pages through adds up to the balance too.
    pages, before = [], None
    while True:
        page = client.get(f"/v2/accounts/{alice}/transactions",
                          params={"limit": 4, **({"before": before} if before else {})}).json()
        pages += page["entries"]
        if not page["next_before"]:
            break
        before = page["next_before"]
    assert sum(e["amount_cents"] for e in pages) == client.get(
        f"/v1/accounts/{alice}/balance").json()["posted_cents"]


def test_7_our_ledger_matches_the_partners_settlement_records(client, db, clean_db, make_account):
    _busy_day(client, db, clean_db, make_account)
    ours = {f"pay_{r['id']}": r for r in _rows(
        db, "SELECT p.id, p.status, p.amount_cents, r.kind FROM payments p LEFT JOIN"
            " ledger_transactions r ON r.related_transaction_id = p.hold_transaction_id")}
    theirs = {r["payment_ref"]: r for r in _rows(
        db, "SELECT payment_ref, amount_cents, outcome FROM mock_rail_payments")}
    assert ours.keys() == theirs.keys() and len(ours) == 3
    for ref, payment in ours.items():
        partner = theirs[ref]
        assert payment["amount_cents"] == partner["amount_cents"]
        expected = {"settled": ("settled", "hold_capture"), "rejected": ("failed", "hold_release")}
        assert (payment["status"], payment["kind"]) == expected[partner["outcome"]]
    with db.primary.connection() as conn:
        assert business_checks.unreconciled_entries(conn).ok
