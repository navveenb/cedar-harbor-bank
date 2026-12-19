"""The wrong architecture for Part 15, run for real: caching the available balance.

    CHB_DATABASE_URL=... python3 -m scripts.wrong_balance_demo

A synthetic customer has $600. A "fast" design caches the available balance.
The customer pays $500 rent; the cached copy still says $600. A second $500
payment, approved from the copy, would send money that is not there.

Then the same steps in the bank's real design: the funds check reads the
ledger under a row lock (ADR 0101), so the second payment is refused, and
the cache module refuses to store a balance at all (ADR 0015).
"""

from __future__ import annotations

import os
import uuid

from app import accounts, ledger, transfers
from app.cache import MemoryCache, NeverCache
from app.db import Database
from app.schemas import TransferRequest


def dollars(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def main() -> None:
    db = Database(os.environ["CHB_DATABASE_URL"], pool_size=2)
    run = uuid.uuid4().hex[:8]
    customer, landlord = f"acc_demo_{run}_a", f"acc_demo_{run}_b"
    try:
        with db.primary.connection() as conn, conn.transaction():
            accounts.ensure_internal_accounts(conn)
            for account_id in (customer, landlord):
                accounts.create_customer(conn, f"cus_demo_{account_id}", "Demo Customer",
                                         f"{account_id}@example.invalid")
                accounts.open_account(conn, account_id, "Demo checking", f"cus_demo_{account_id}")
            ledger.deposit(conn, customer, 60_000, "Synthetic deposit")

        def ledger_available() -> int:
            with db.primary.connection() as conn:
                return ledger.balance(conn, customer).available_cents

        def pay(key: str) -> transfers.TransferResult:
            request = TransferRequest(from_account_id=customer, to_account_id=landlord,
                                      amount_cents=50_000, description="Rent")
            return transfers.create_transfer(db, "demo-client", f"{run}-{key}", request)

        print("WRONG ARCHITECTURE: cache the available balance")
        naive_cache = {customer: ledger_available()}  # what a "fast" design would store
        print(f"  balance cached: {dollars(naive_cache[customer])}")
        pay("rent")
        print(f"  customer pays $500.00 rent: cached copy says {dollars(naive_cache[customer])},"
              f" ledger says {dollars(ledger_available())}")
        if naive_cache[customer] >= 50_000:
            print("  a second $500.00 payment checked against the cached copy: APPROVED."
                  " The bank would send $500.00 that is not there.")

        print("\nOUR DESIGN: money decisions read the ledger, never a cache")
        second = pay("second")
        print(f"  second $500.00 payment: HTTP {second.status_code}"
              f" {second.body['error']['code']}; ledger still says {dollars(ledger_available())}")
        try:
            MemoryCache().put("available_balance", (customer,), {"available_cents": 60_000})
        except NeverCache as refusal:
            print(f"  and the cache refuses the balance: {refusal}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
