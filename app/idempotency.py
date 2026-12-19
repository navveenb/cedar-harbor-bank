"""Idempotency keys: the same request, sent twice, has one effect and one answer.

The key row is written in the same database transaction as the ledger
entries. Either both commit or neither does, so there is no window where
money moved but the key was not recorded (or the other way round).
See docs/adr/0011-idempotency-keys-and-immutable-entries.md.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

import psycopg
from psycopg.types.json import Jsonb

from app.errors import IdempotencyKeyReused


@dataclass(frozen=True)
class StoredResponse:
    status_code: int
    body: dict


def fingerprint(payload: dict) -> str:
    """Stable hash of a request body, used to detect a reused key."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def claim(conn: psycopg.Connection, client_id: str, key: str,
          request_hash: str) -> StoredResponse | None:
    """Claim a key for this request, or return the answer already given for it.

    If another request with the same key is still running, the INSERT waits
    for it to finish (unique index lock), then we read its stored answer.
    """
    inserted = conn.execute(
        "INSERT INTO idempotency_keys (client_id, key, request_hash) VALUES (%s, %s, %s)"
        " ON CONFLICT (client_id, key) DO NOTHING RETURNING key",
        (client_id, key, request_hash),
    ).fetchone()
    if inserted is not None:
        return None
    row = conn.execute(
        "SELECT request_hash, status_code, response_body FROM idempotency_keys"
        " WHERE client_id = %s AND key = %s",
        (client_id, key),
    ).fetchone()
    if row["request_hash"] != request_hash:
        raise IdempotencyKeyReused(
            "this Idempotency-Key was already used with a different request body"
        )
    return StoredResponse(row["status_code"], row["response_body"])


def remember(conn: psycopg.Connection, client_id: str, key: str,
             response: StoredResponse) -> None:
    """Store the answer for a claimed key (same transaction as the claim)."""
    conn.execute(
        "UPDATE idempotency_keys SET status_code = %s, response_body = %s"
        " WHERE client_id = %s AND key = %s",
        (response.status_code, Jsonb(response.body), client_id, key),
    )
