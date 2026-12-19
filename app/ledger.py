"""Ledger module: double-entry, append-only, integer cents.

Every money movement is one ledger transaction with two or more entries that
sum to zero in each layer:

* ``posted``  - money that has moved; final.
* ``pending`` - money held by an authorisation (a hold) that has not moved yet.

Nothing is ever updated or deleted. Capturing or releasing a hold, and
reversing a mistake, are new transactions that point at the original one.

Balances for an account:

* posted    = sum of its posted entries
* pending   = sum of its pending entries (open holds, net)
* available = posted + its open hold debits (holds reduce what can be spent;
              incoming holds do not increase it)

All write functions must run inside an open database transaction.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable

import psycopg
from psycopg.pq import TransactionStatus

from app import accounts
from app.errors import CurrencyMismatch, InsufficientFunds, LedgerRuleViolation
from telemetry import tracing

POSTED = "posted"
PENDING = "pending"
REVERSIBLE_KINDS = ("deposit", "transfer", "hold_capture", "interest")


@dataclass(frozen=True)
class Leg:
    """One side of a ledger transaction. Negative = debit, positive = credit."""

    account_id: str
    amount_cents: int
    layer: str = POSTED


@dataclass(frozen=True)
class LedgerTransaction:
    id: int
    kind: str
    created_at: datetime


@dataclass(frozen=True)
class Balance:
    posted_cents: int
    pending_cents: int
    available_cents: int


# ---------------------------------------------------------------- writing


def post_transaction(
    conn: psycopg.Connection,
    kind: str,
    legs: list[Leg],
    description: str = "",
    related_id: int | None = None,
) -> LedgerTransaction:
    """Lock the accounts, write one balanced transaction, then check funds.

    Raises InsufficientFunds if any customer account would end with a
    negative available balance; the caller's transaction then rolls back.
    """
    _require_open_transaction(conn)
    _require_balanced(legs)
    # V7: one span per ledger transaction. Ids and counts only, never amounts or names.
    with tracing.span(f"ledger.{kind}", attributes={"chb.ledger.entries": len(legs)}) as span:
        locked = accounts.lock_accounts(conn, {leg.account_id for leg in legs})
        _require_single_currency(locked.values())
        txn = _insert_transaction(conn, kind, description, related_id)
        _insert_entries(conn, txn.id, legs)
        _require_available_funds(conn, locked, legs)
        span.set_attribute("chb.ledger.transaction_id", txn.id)
    return txn


def deposit(conn: psycopg.Connection, account_id: str, amount_cents: int,
            description: str = "Opening deposit") -> LedgerTransaction:
    """Credit an account from the simulator's internal funding account."""
    legs = [Leg(accounts.FUNDING_ACCOUNT_ID, -amount_cents), Leg(account_id, amount_cents)]
    return post_transaction(conn, "deposit", legs, description)


def transfer(conn: psycopg.Connection, from_id: str, to_id: str, amount_cents: int,
             description: str = "") -> LedgerTransaction:
    """Move posted money between two accounts."""
    legs = [Leg(from_id, -amount_cents), Leg(to_id, amount_cents)]
    return post_transaction(conn, "transfer", legs, description)


def post_interest(conn: psycopg.Connection, account_id: str, amount_cents: int,
                  description: str) -> LedgerTransaction:
    """V8: pay a saver's interest from the bank's interest expense account.

    The amount is worked out by app/interest.py (whole cents, rounding rule
    there); only this module writes the entries (course ADR-006).
    """
    legs = [Leg(accounts.INTEREST_EXPENSE_ACCOUNT_ID, -amount_cents), Leg(account_id, amount_cents)]
    return post_transaction(conn, "interest", legs, description)


def place_hold(conn: psycopg.Connection, account_id: str, merchant_id: str,
               amount_cents: int, description: str = "Card authorisation") -> LedgerTransaction:
    """Reserve money (for example a card authorisation). Nothing is posted yet."""
    legs = [Leg(account_id, -amount_cents, PENDING), Leg(merchant_id, amount_cents, PENDING)]
    return post_transaction(conn, "hold", legs, description)


def capture_hold(conn: psycopg.Connection, hold_id: int) -> LedgerTransaction:
    """Turn a hold into posted money: undo the pending entries, post the same amounts."""
    entries = _entries_of(conn, hold_id, expected_kind="hold")
    legs = _negated(entries, PENDING) + [Leg(e.account_id, e.amount_cents, POSTED) for e in entries]
    return _post_related(conn, "hold_capture", legs, hold_id, "Hold captured")


def release_hold(conn: psycopg.Connection, hold_id: int) -> LedgerTransaction:
    """Cancel a hold: undo its pending entries. No money moves."""
    entries = _entries_of(conn, hold_id, expected_kind="hold")
    return _post_related(conn, "hold_release", _negated(entries, PENDING), hold_id, "Hold released")


def reverse(conn: psycopg.Connection, transaction_id: int, description: str = "Reversal") -> LedgerTransaction:
    """Undo a posted transaction with a new, opposite transaction."""
    entries = _entries_of(conn, transaction_id, expected_kind=REVERSIBLE_KINDS)
    return _post_related(conn, "reversal", _negated(entries, POSTED), transaction_id, description)


# ---------------------------------------------------------------- reading


def balance(conn: psycopg.Connection, account_id: str) -> Balance:
    """Compute posted, pending and available balances from the entries."""
    row = conn.execute(BALANCE_SQL, {"account_id": account_id}).fetchone()
    return Balance(
        posted_cents=row["posted_cents"],
        pending_cents=row["pending_cents"],
        available_cents=row["posted_cents"] + row["open_hold_debits"],
    )


def history(conn: psycopg.Connection, account_id: str, limit: int,
            before_entry_id: int | None = None, from_ts: datetime | None = None,
            to_ts: datetime | None = None) -> list[dict]:
    """Newest-first entries for an account, with keyset pagination.

    ``before_entry_id`` is the cursor: the last entry of the previous page.
    ``from_ts`` (inclusive) and ``to_ts`` (exclusive) limit the page to a
    statement period.
    """
    sql, params = history_query(account_id, limit, before_entry_id, from_ts, to_ts)
    return conn.execute(sql, params).fetchall()


def history_query(account_id: str, limit: int, before_entry_id: int | None = None,
                  from_ts: datetime | None = None,
                  to_ts: datetime | None = None) -> tuple[str, dict]:
    """Build the history SQL with only the filters that are in use.

    V3 (Part 15): the query and its index are designed together. Pages are
    ordered by (created_at, id), newest first, which is exactly the order of
    the index ledger_entries_account_created. PostgreSQL can then jump to the
    start of the period and read 50 rows in order. In V2 the order was by id
    alone: for an old month the planner walked newer rows and threw them
    away (scripts/perf_lab.py shows both plans).

    Why fixed fragments instead of one query with "(%(x)s IS NULL OR ...)"?
    After a few runs psycopg prepares the statement and PostgreSQL may switch
    to a generic plan that cannot use the index for those OR clauses. Values
    always travel as parameters, never inside the SQL text.
    """
    conditions = ["e.account_id = %(account_id)s"]
    if before_entry_id is not None:
        # Keyset pagination: everything strictly older than the cursor entry.
        conditions.append("(e.created_at, e.id) < (SELECT c.created_at, c.id FROM ledger_entries c"
                          " WHERE c.id = %(before)s)")
    if from_ts is not None:
        conditions.append("e.created_at >= %(from_ts)s")
    if to_ts is not None:
        conditions.append("e.created_at < %(to_ts)s")
    sql = f"""
        SELECT e.id AS entry_id, e.transaction_id, t.kind, e.layer,
               e.amount_cents, t.description, e.created_at
          FROM ledger_entries e
          JOIN ledger_transactions t ON t.id = e.transaction_id
         WHERE {" AND ".join(conditions)}
         ORDER BY e.created_at DESC, e.id DESC
         LIMIT %(limit)s
    """
    params = {"account_id": account_id, "before": before_entry_id,
              "from_ts": from_ts, "to_ts": to_ts, "limit": limit}
    return sql, params


# The balance is computed from every entry of the account, so its cost grows
# with the account's history. scripts/perf_lab.py measures it. The fix is not a
# cache (ADR 0015): it is a balance snapshot kept in the same transaction as
# the entries, a later step, recorded in ADR 0015 under "reconsider".
BALANCE_SQL = """
SELECT
    COALESCE(SUM(e.amount_cents) FILTER (WHERE e.layer = 'posted'), 0)::bigint  AS posted_cents,
    COALESCE(SUM(e.amount_cents) FILTER (WHERE e.layer = 'pending'), 0)::bigint AS pending_cents,
    COALESCE(SUM(e.amount_cents) FILTER (
        WHERE e.layer = 'pending' AND t.kind = 'hold' AND e.amount_cents < 0
          AND NOT EXISTS (SELECT 1 FROM ledger_transactions r
                           WHERE r.related_transaction_id = t.id)
    ), 0)::bigint AS open_hold_debits
FROM ledger_entries e
JOIN ledger_transactions t ON t.id = e.transaction_id
WHERE e.account_id = %(account_id)s
"""


# ---------------------------------------------------------------- helpers


@dataclass(frozen=True)
class _Entry:
    account_id: str
    amount_cents: int
    layer: str


def _require_open_transaction(conn: psycopg.Connection) -> None:
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise RuntimeError("ledger writes must run inside conn.transaction()")


def _require_balanced(legs: list[Leg]) -> None:
    if len(legs) < 2:
        raise LedgerRuleViolation("a ledger transaction needs at least two entries")
    totals: dict[str, int] = defaultdict(int)
    for leg in legs:
        if not isinstance(leg.amount_cents, int) or leg.amount_cents == 0:
            raise LedgerRuleViolation("entry amounts must be non-zero integer cents")
        totals[leg.layer] += leg.amount_cents
    if any(totals.values()):
        raise LedgerRuleViolation("entries must sum to zero in each layer")


def _require_single_currency(locked: Iterable[accounts.Account]) -> None:
    if len({account.currency for account in locked}) > 1:
        raise CurrencyMismatch("all accounts in a transaction must use the same currency")


def _require_available_funds(conn: psycopg.Connection, locked: dict[str, accounts.Account],
                             legs: list[Leg]) -> None:
    debited = {leg.account_id for leg in legs if leg.amount_cents < 0}
    for account_id in sorted(debited):
        if locked[account_id].allow_negative:
            continue
        if balance(conn, account_id).available_cents < 0:
            raise InsufficientFunds(f"account {account_id} has insufficient available funds")


def _insert_transaction(conn: psycopg.Connection, kind: str, description: str,
                        related_id: int | None) -> LedgerTransaction:
    row = conn.execute(
        "INSERT INTO ledger_transactions (kind, description, related_transaction_id)"
        " VALUES (%s, %s, %s) RETURNING id, kind, created_at",
        (kind, description, related_id),
    ).fetchone()
    return LedgerTransaction(**row)


def _insert_entries(conn: psycopg.Connection, transaction_id: int, legs: list[Leg]) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO ledger_entries (transaction_id, account_id, layer, amount_cents)"
            " VALUES (%s, %s, %s, %s)",
            [(transaction_id, leg.account_id, leg.layer, leg.amount_cents) for leg in legs],
        )


def _entries_of(conn: psycopg.Connection, transaction_id: int,
                expected_kind: str | tuple[str, ...]) -> list[_Entry]:
    kinds = (expected_kind,) if isinstance(expected_kind, str) else expected_kind
    row = conn.execute(
        "SELECT kind FROM ledger_transactions WHERE id = %s", (transaction_id,)
    ).fetchone()
    if row is None or row["kind"] not in kinds:
        raise LedgerRuleViolation(f"transaction {transaction_id} is not a {' or '.join(kinds)}")
    rows = conn.execute(
        "SELECT account_id, amount_cents, layer FROM ledger_entries"
        " WHERE transaction_id = %s ORDER BY id",
        (transaction_id,),
    ).fetchall()
    return [_Entry(**r) for r in rows]


def _negated(entries: list[_Entry], layer: str) -> list[Leg]:
    return [Leg(e.account_id, -e.amount_cents, layer) for e in entries if e.layer == layer]


def _post_related(conn: psycopg.Connection, kind: str, legs: list[Leg], related_id: int,
                  description: str) -> LedgerTransaction:
    """Post a transaction that resolves or reverses another one, at most once."""
    try:
        with conn.transaction():  # savepoint, so a duplicate does not poison the caller
            return post_transaction(conn, kind, legs, description, related_id)
    except psycopg.errors.UniqueViolation:
        raise LedgerRuleViolation(
            f"transaction {related_id} was already captured, released or reversed"
        ) from None
