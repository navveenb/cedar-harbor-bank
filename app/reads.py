"""Read use cases for accounts: balance and transaction history."""

from __future__ import annotations

from app import accounts, ledger
from app.db import Database
from app.schemas import BalanceResponse, HistoryEntry, HistoryResponse


def account_balance(db: Database, account_id: str) -> BalanceResponse:
    """Posted, pending and available balance, computed from the ledger."""
    with db.primary.connection() as conn:
        account = accounts.get_account(conn, account_id)
        balance = ledger.balance(conn, account_id)
    return BalanceResponse(
        account_id=account.id,
        currency=account.currency,
        posted_cents=balance.posted_cents,
        pending_cents=balance.pending_cents,
        available_cents=balance.available_cents,
    )


def account_history(db: Database, account_id: str, limit: int,
                    before: int | None) -> HistoryResponse:
    """Newest-first ledger entries for one account, one page at a time."""
    with db.primary.connection() as conn:
        accounts.get_account(conn, account_id)
        rows = ledger.history(conn, account_id, limit, before)
    entries = [HistoryEntry(**row) for row in rows]
    next_before = entries[-1].entry_id if len(entries) == limit else None
    return HistoryResponse(account_id=account_id, entries=entries, next_before=next_before)
