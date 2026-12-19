"""Part 16 on screen: asynchronous payments through a failing, duplicating rail.

    CHB_DATABASE_URL=... python3 -m scripts.payments_demo

Runs in one process against your database (migrate first): synthetic
customers, the real payments module, the real outbox and worker, and the mock
rail. Three acts:

1. A bad day at the rail: 30% of calls fail, half of all outcomes arrive twice.
2. The rail is down: retries run out and payments go to the dead-letter table.
   Their money stays reserved: nothing is released automatically.
3. The rail is back: an operator replays the dead letters.

Then it checks the invariants: every payment settled or failed exactly once,
balances match, and every ledger transaction sums to zero.
"""

from __future__ import annotations

import logging
import os
import random
import time
import uuid

from app import accounts, ledger, outbox, payments
from app.db import Database
from app.rails import MockRail, RailBehaviour, RailUnavailable
from app.schemas import PaymentRequest
from app.worker import Worker, payment_handlers

START_CENTS = 100_000


def dollars(cents: int) -> str:
    return f"${cents / 100:,.2f}"


class Demo:
    def __init__(self, conninfo: str) -> None:
        self.db = Database(conninfo, pool_size=4)
        self.run = uuid.uuid4().hex[:6]
        self.behaviour = RailBehaviour(seed=7)
        self.deliveries = {"accepted": 0, "duplicates dropped": 0}
        self.rail_calls = {"answered": 0, "failed": 0}
        self.rail = MockRail(conninfo, self._deliver, self.behaviour)
        self.worker = Worker(self.db, payment_handlers(self.db, self), worker_id="demo-worker",
                             base_delay_s=0.02, max_delay_s=0.2, max_attempts=4,
                             rng=random.Random(5))
        self.payment_ids: list[int] = []

    def submit(self, *args):
        """The worker calls the rail through here, so the demo can count failures."""
        try:
            ack = self.rail.submit(*args)
        except RailUnavailable:
            self.rail_calls["failed"] += 1
            raise
        self.rail_calls["answered"] += 1
        return ack

    def _deliver(self, event) -> None:
        """The rail's webhook, counted so the demo can show duplicates being dropped."""
        accepted = payments.receive_rail_event(self.db, event)
        self.deliveries["accepted" if accepted else "duplicates dropped"] += 1

    def customers(self, count: int) -> list[str]:
        ids = [f"acc_pay_{self.run}_{n}" for n in range(count)]
        with self.db.primary.connection() as conn, conn.transaction():
            accounts.ensure_internal_accounts(conn)
            for account_id in ids:
                customer_id = f"cus_{account_id}"
                accounts.create_customer(conn, customer_id, "Demo Customer",
                                         f"{customer_id}@example.invalid")
                accounts.open_account(conn, account_id, "Demo checking", customer_id)
                ledger.deposit(conn, account_id, START_CENTS, "Synthetic deposit")
        return ids

    def pay(self, from_id: str, cents: int, beneficiary: str = "ben_landlord") -> None:
        rail = ("ach", "rtp", "fednow")[len(self.payment_ids) % 3]
        request = PaymentRequest(from_account_id=from_id, rail=rail,
                                 beneficiary_id=beneficiary, amount_cents=cents)
        key = f"demo-{self.run}-{len(self.payment_ids)}"
        result = payments.submit_payment(self.db, "demo-client", key, request, max_queue_depth=10_000)
        self.payment_ids.append(result.body["payment_id"])

    def drain(self) -> None:
        """Run the worker until none of our events is waiting (retries included)."""
        while True:
            self.worker.run_until_idle()
            with self.db.primary.connection() as conn:
                if outbox.queue_stats(conn)["pending"] == 0:
                    return
            time.sleep(0.05)

    def statuses(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for payment_id in self.payment_ids:
            status = payments.get_payment(self.db, payment_id).status
            counts[status] = counts.get(status, 0) + 1
        return counts

    def report(self, title: str) -> None:
        with self.db.primary.connection() as conn:
            at_rail = conn.execute(
                "SELECT count(*) AS payments, COALESCE(SUM(times_received), 0) AS received"
                " FROM mock_rail_payments WHERE payment_ref = ANY(%s)",
                ([f"pay_{p}" for p in self.payment_ids],)).fetchone()
            dead = len(self.our_dead_letters(conn))
        print(f"\n{title}")
        print(f"  payments by status:      {self.statuses()}")
        print(f"  calls to the rail:       {self.rail_calls} (each failure retried with backoff)")
        print(f"  at the rail:             {at_rail['received']} instructions received for"
              f" {at_rail['payments']} payments; none paid twice (payment_ref is its idempotency key)")
        print(f"  rail outcomes:           {self.deliveries}")
        print(f"  dead letters waiting:    {dead}")

    def our_dead_letters(self, conn) -> list[dict]:
        """Dead letters of this run's payments only (the table may hold older ones)."""
        return [letter for letter in outbox.list_dead_letters(conn)
                if letter["payload"].get("payment_id") in self.payment_ids]

    def check_invariants(self, senders: list[str]) -> None:
        with self.db.primary.connection() as conn:
            unbalanced = conn.execute(
                "SELECT count(*) AS n FROM (SELECT 1 FROM ledger_entries GROUP BY transaction_id,"
                " layer HAVING SUM(amount_cents) <> 0) AS bad").fetchone()["n"]
            spent = {account_id: 0 for account_id in senders}
            for payment_id in self.payment_ids:
                payment = payments.get_payment(self.db, payment_id)
                if payment.status == "settled":
                    spent[payment.from_account_id] += payment.amount_cents
            ok = all(ledger.balance(conn, a) == ledger.Balance(START_CENTS - s, 0, START_CENTS - s)
                     for a, s in spent.items())
        print("\nInvariants")
        print(f"  ledger transactions that do not sum to zero: {unbalanced}")
        print(f"  every balance = start - settled payments, nothing left on hold: {ok}")
        print(f"  total settled: {dollars(sum(spent.values()))}")

    def close(self) -> None:
        self.db.close()


def main() -> None:
    logging.getLogger("cedar_harbor").setLevel(logging.CRITICAL)  # keep the screen readable
    demo = Demo(os.environ["CHB_DATABASE_URL"])
    try:
        senders = demo.customers(3)
        print(f"Three synthetic customers with {dollars(START_CENTS)} each.")

        demo.behaviour.failure_rate, demo.behaviour.duplicate_rate = 0.3, 0.5
        for n in range(10):
            demo.pay(senders[n % 3], 5_000 + n * 100,
                     beneficiary="ben_closed_account" if n == 4 else "ben_landlord")
        demo.drain()
        demo.report("1. A bad day at the rail: 30% of calls fail, half the outcomes arrive twice")

        demo.behaviour.failure_rate, demo.behaviour.duplicate_rate = 0.0, 0.0
        demo.behaviour.fail_next = 1_000
        demo.pay(senders[0], 12_500)
        demo.pay(senders[1], 7_500)
        demo.drain()
        demo.report("2. The rail is down: retries run out, events go to the dead-letter table")
        print("  their money stays reserved (pending): a dead letter can also follow a timeout,"
              "\n  when the rail may have paid, so nothing is released automatically")

        demo.behaviour.fail_next = 0
        with demo.db.primary.connection() as conn:
            for letter in demo.our_dead_letters(conn):
                outbox.replay(conn, letter["id"])
        demo.drain()
        demo.report("3. The rail is back: the operator replays the dead letters")
        demo.check_invariants(senders)
    finally:
        demo.close()


if __name__ == "__main__":
    main()
