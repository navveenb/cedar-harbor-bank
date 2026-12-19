"""Accounts module: customers and accounts (synthetic data only).

Other modules reach the accounts tables only through these functions.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from app.errors import AccountNotFound, UnknownAccountInTransfer

FUNDING_ACCOUNT_ID = "acc_bank_funding"
MERCHANT_ACCOUNT_ID = "acc_card_merchants"
# V4: money on its way to other banks. A captured payment hold lands here; in a
# real bank this account is settled with the rail operator (not simulated).
OUTBOUND_ACCOUNT_ID = "acc_payments_outbound"
# V8: the bank's own interest expense. Interest paid to savers is debited here.
INTEREST_EXPENSE_ACCOUNT_ID = "acc_interest_expense"


@dataclass(frozen=True)
class Account:
    id: str
    kind: str
    currency: str
    allow_negative: bool


def create_customer(conn: psycopg.Connection, customer_id: str, full_name: str, email: str) -> None:
    conn.execute(
        "INSERT INTO customers (id, full_name, email) VALUES (%s, %s, %s)"
        " ON CONFLICT (id) DO NOTHING",
        (customer_id, full_name, email),
    )


def open_account(
    conn: psycopg.Connection,
    account_id: str,
    name: str,
    customer_id: str | None = None,
    kind: str = "customer",
    allow_negative: bool = False,
) -> bool:
    """Create an account if it does not exist yet. Returns True if it was created."""
    row = conn.execute(
        "INSERT INTO accounts (id, customer_id, name, kind, allow_negative)"
        " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING RETURNING id",
        (account_id, customer_id, name, kind, allow_negative),
    ).fetchone()
    return row is not None


def ensure_internal_accounts(conn: psycopg.Connection) -> None:
    """Internal accounts the simulator needs: funding, card merchants, outbound payments,
    and (V8) interest expense."""
    open_account(conn, FUNDING_ACCOUNT_ID, "Simulator funding", kind="internal", allow_negative=True)
    open_account(conn, MERCHANT_ACCOUNT_ID, "Mock card merchants", kind="internal")
    open_account(conn, OUTBOUND_ACCOUNT_ID, "Outbound payments clearing", kind="internal")
    open_account(conn, INTEREST_EXPENSE_ACCOUNT_ID, "Interest expense", kind="internal",
                 allow_negative=True)


def get_account(conn: psycopg.Connection, account_id: str) -> Account:
    row = conn.execute(
        "SELECT id, kind, currency, allow_negative FROM accounts WHERE id = %s", (account_id,)
    ).fetchone()
    if row is None:
        raise AccountNotFound(f"account {account_id} does not exist")
    return Account(**row)


def lock_accounts(conn: psycopg.Connection, account_ids: set[str]) -> dict[str, Account]:
    """Lock account rows for the rest of the current transaction.

    Rows are locked in id order so two transfers between the same pair of
    accounts cannot deadlock. See docs/adr/0101-pessimistic-row-locking.md.
    """
    rows = conn.execute(
        "SELECT id, kind, currency, allow_negative FROM accounts"
        " WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
        (sorted(account_ids),),
    ).fetchall()
    found = {row["id"]: Account(**row) for row in rows}
    missing = account_ids - found.keys()
    if missing:
        raise UnknownAccountInTransfer(f"unknown account(s): {', '.join(sorted(missing))}")
    return found
