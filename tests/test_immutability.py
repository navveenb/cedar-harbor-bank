"""Ledger rows are append-only: UPDATE, DELETE and TRUNCATE all fail."""

from __future__ import annotations

import psycopg
import pytest

from app import ledger

ATTEMPTS = [
    "UPDATE ledger_entries SET amount_cents = amount_cents * 2",
    "DELETE FROM ledger_entries",
    "TRUNCATE ledger_entries CASCADE",
    "UPDATE ledger_transactions SET description = 'edited'",
    "DELETE FROM ledger_transactions",
]


@pytest.mark.parametrize("statement", ATTEMPTS)
def test_ledger_rows_cannot_be_changed(db, make_account, statement):
    account_id = make_account(10_000)
    with db.primary.connection() as conn:
        with pytest.raises(psycopg.errors.RestrictViolation, match="immutable"):
            conn.execute(statement)
        assert ledger.balance(conn, account_id).posted_cents == 10_000
