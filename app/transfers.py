"""Transfers module: the money transfer use case.

One database transaction holds: the idempotency key claim, the ledger
entries and the stored answer. A crash before commit leaves nothing behind;
a crash after commit leaves an answer that a retry will receive.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from app import idempotency, ledger
from app.cache import TRANSACTION_HISTORY, Cache, NoCache
from app.db import Database
from app.errors import REMEMBERED_OUTCOMES
from app.idempotency import StoredResponse
from app.schemas import TransferRequest


@dataclass(frozen=True)
class TransferResult:
    status_code: int
    body: dict
    replayed: bool


def create_transfer(db: Database, client_id: str, idempotency_key: str,
                    request: TransferRequest, cache: Cache | None = None,
                    faults: frozenset[str] = frozenset()) -> TransferResult:
    """Execute a transfer once per idempotency key, and return its answer.

    The funds check reads the ledger under a row lock in this transaction.
    The cache is used for one thing only: after the commit, cached history
    pages of both accounts are invalidated (ADR 0015).
    """
    request_hash = idempotency.fingerprint(request.model_dump())
    with db.primary.connection() as conn, conn.transaction():
        stored = idempotency.claim(conn, client_id, idempotency_key, request_hash)
        if stored is not None:
            return TransferResult(stored.status_code, stored.body, replayed=True)
        response = _execute(conn, request, faults)
        idempotency.remember(conn, client_id, idempotency_key, response)
    if response.status_code == 201:
        # After the commit, never before: invalidating first would let a reader
        # cache the old page again before our entries are visible. If Redis is
        # down this does nothing, and the 30-second TTL is the safety net.
        _invalidate_history(cache or NoCache(), request.from_account_id, request.to_account_id)
    return TransferResult(response.status_code, response.body, replayed=False)


def _invalidate_history(cache: Cache, *account_ids: str) -> None:
    for account_id in account_ids:
        cache.invalidate(TRANSACTION_HISTORY, account_id)


def _execute(conn: psycopg.Connection, request: TransferRequest,
             faults: frozenset[str] = frozenset()) -> StoredResponse:
    """Post the ledger transaction; business rejections become a stored answer."""
    # V8: a SIMULATED bad release (CHB_RELEASE_FAULTS, demos only) moves twice the
    # amount it confirms. Every HTTP number stays green; only a business check
    # (confirmed_amount_mismatch) sees it. scripts/canary.py and
    # scripts/bad_deploy_demo.py switch it on to show that.
    amount = request.amount_cents * (2 if "transfer_double_amount" in faults else 1)
    try:
        with conn.transaction():  # savepoint: a rejection leaves no ledger rows
            txn = ledger.transfer(
                conn, request.from_account_id, request.to_account_id,
                amount, request.description,
            )
    except REMEMBERED_OUTCOMES as err:
        return StoredResponse(err.status_code, err.to_body())
    body = {
        "transfer_id": txn.id,
        "status": "posted",
        "from_account_id": request.from_account_id,
        "to_account_id": request.to_account_id,
        "amount_cents": request.amount_cents,
        "currency": "USD",
        "description": request.description,
        "created_at": txn.created_at.isoformat(),
    }
    return StoredResponse(201, body)
