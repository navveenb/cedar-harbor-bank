"""Transfers module: the money transfer use case.

One database transaction holds: the idempotency key claim, the ledger
entries and the stored answer. A crash before commit leaves nothing behind;
a crash after commit leaves an answer that a retry will receive.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from app import idempotency, ledger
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
                    request: TransferRequest) -> TransferResult:
    """Execute a transfer once per idempotency key, and return its answer."""
    request_hash = idempotency.fingerprint(request.model_dump())
    with db.primary.connection() as conn, conn.transaction():
        stored = idempotency.claim(conn, client_id, idempotency_key, request_hash)
        if stored is not None:
            return TransferResult(stored.status_code, stored.body, replayed=True)
        response = _execute(conn, request)
        idempotency.remember(conn, client_id, idempotency_key, response)
    return TransferResult(response.status_code, response.body, replayed=False)


def _execute(conn: psycopg.Connection, request: TransferRequest) -> StoredResponse:
    """Post the ledger transaction; business rejections become a stored answer."""
    try:
        with conn.transaction():  # savepoint: a rejection leaves no ledger rows
            txn = ledger.transfer(
                conn, request.from_account_id, request.to_account_id,
                request.amount_cents, request.description,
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
