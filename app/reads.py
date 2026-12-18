"""Read use cases for accounts. Each one states the consistency it needs.

* Balance: STRONG. Customers and code make money decisions from it, so it
  must never come from a lagging replica (ADR 0005).
* History: EVENTUAL. A list that is a second behind is acceptable, and it is
  the most frequent, heaviest read, so it goes to the replica.
"""

from __future__ import annotations

from typing import Generic, NamedTuple, TypeVar

from app import accounts, ledger
from app.db import Consistency, Database
from app.schemas import BalanceResponse, HistoryEntry, HistoryResponse

T = TypeVar("T")


class ReadResult(NamedTuple, Generic[T]):
    body: T
    source: str  # "primary" or "replica"


def account_balance(db: Database, account_id: str) -> ReadResult[BalanceResponse]:
    """Posted, pending and available balance, computed from the ledger on the primary."""
    with db.read(Consistency.STRONG) as read:
        account = accounts.get_account(read.conn, account_id)
        balance = ledger.balance(read.conn, account_id)
    body = BalanceResponse(
        account_id=account.id,
        currency=account.currency,
        posted_cents=balance.posted_cents,
        pending_cents=balance.pending_cents,
        available_cents=balance.available_cents,
    )
    return ReadResult(body, read.source)


def account_history(db: Database, account_id: str, limit: int,
                    before: int | None) -> ReadResult[HistoryResponse]:
    """Newest-first ledger entries for one account, one page at a time."""
    with db.read(Consistency.EVENTUAL) as read:
        accounts.get_account(read.conn, account_id)
        rows = ledger.history(read.conn, account_id, limit, before)
    entries = [HistoryEntry(**row) for row in rows]
    next_before = entries[-1].entry_id if len(entries) == limit else None
    body = HistoryResponse(account_id=account_id, entries=entries, next_before=next_before)
    return ReadResult(body, read.source)
