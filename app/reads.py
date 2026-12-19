"""Read use cases for accounts. Each one states the consistency it needs.

* Balance: STRONG. Customers and code make money decisions from it, so it
  must never come from a lagging replica (ADR 0005) or from a cache
  (ADR 0015). This function does not even receive the cache.
* History: EVENTUAL. A list that is a second behind is acceptable, and it is
  the most frequent, heaviest read, so it goes to the replica, and (V3) its
  pages may be cached for a few seconds.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Generic, NamedTuple, TypeVar

from app import accounts, ledger
from app.cache import TRANSACTION_HISTORY, Cache, NoCache
from app.db import Consistency, Database
from app.schemas import BalanceResponse, HistoryEntry, HistoryResponse

T = TypeVar("T")
CACHE = "cache"  # the X-Read-Source value for an answer served from the cache
NO_CACHE = NoCache()


class ReadResult(NamedTuple, Generic[T]):
    body: T
    source: str  # "primary", "replica" or "cache"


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


def account_history(db: Database, account_id: str, limit: int, before: int | None,
                    from_date: date | None = None, to_date: date | None = None,
                    cache: Cache = NO_CACHE) -> ReadResult[HistoryResponse]:
    """Newest-first ledger entries for one account, one page at a time.

    ``from_date`` and ``to_date`` are inclusive UTC dates (a statement period).
    Pages are cached under the account's current version; a transfer bumps
    the version (app/transfers.py), so the next read misses and reloads.
    """
    version = cache.version(TRANSACTION_HISTORY, account_id)
    key = (account_id, f"v{version}", limit, before, from_date, to_date)
    cached = cache.get(TRANSACTION_HISTORY, key)
    if cached is not None:
        return ReadResult(HistoryResponse.model_validate(cached), CACHE)

    from_ts = _start_of_day(from_date) if from_date else None
    to_ts = _start_of_day(to_date + timedelta(days=1)) if to_date else None
    with db.read(Consistency.EVENTUAL) as read:
        accounts.get_account(read.conn, account_id)
        rows = ledger.history(read.conn, account_id, limit, before, from_ts, to_ts)
    entries = [HistoryEntry(**row) for row in rows]
    next_before = entries[-1].entry_id if len(entries) == limit else None
    body = HistoryResponse(account_id=account_id, entries=entries, next_before=next_before)
    cache.put(TRANSACTION_HISTORY, key, body.model_dump(mode="json"))
    return ReadResult(body, read.source)


def _start_of_day(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=timezone.utc)
