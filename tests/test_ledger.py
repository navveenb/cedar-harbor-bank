"""Ledger rules: double entry, balances, holds and reversals."""

from __future__ import annotations

import random

import psycopg
import pytest

from app import accounts, ledger
from app.errors import InsufficientFunds, LedgerRuleViolation
from tests.conftest import available


def _sum(conn, where: str = "TRUE", group_by: str | None = None) -> list:
    group = f" GROUP BY {group_by}" if group_by else ""
    sql = f"SELECT COALESCE(SUM(amount_cents), 0) AS total FROM ledger_entries WHERE {where}{group}"
    return [row["total"] for row in conn.execute(sql).fetchall()]


def test_invariant_all_entries_sum_to_zero(db, make_account):
    """After mixed activity the whole ledger, each layer and each transaction sum to zero."""
    ids = [make_account(50_000) for _ in range(6)]
    rng = random.Random(7)
    with db.primary.connection() as conn:
        for _ in range(60):
            src, dst = rng.sample(ids, 2)
            try:
                with conn.transaction():
                    ledger.transfer(conn, src, dst, rng.randint(1, 20_000))
            except InsufficientFunds:
                pass
        with conn.transaction():
            hold = ledger.place_hold(conn, ids[0], accounts.MERCHANT_ACCOUNT_ID, 1_000)
            ledger.capture_hold(conn, hold.id)
            other = ledger.place_hold(conn, ids[1], accounts.MERCHANT_ACCOUNT_ID, 2_000)
            ledger.release_hold(conn, other.id)
            ledger.place_hold(conn, ids[2], accounts.MERCHANT_ACCOUNT_ID, 3_000)  # stays open
            ledger.reverse(conn, ledger.deposit(conn, ids[3], 500).id)

        assert _sum(conn) == [0]
        assert set(_sum(conn, group_by="layer")) == {0}
        assert set(_sum(conn, group_by="transaction_id")) == {0}


def test_database_rejects_unbalanced_transaction(db, make_account):
    """Even if application code had a bug, the deferred trigger refuses it at commit."""
    account_id = make_account()
    with db.primary.connection() as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            with conn.transaction():
                txn_id = conn.execute(
                    "INSERT INTO ledger_transactions (kind) VALUES ('deposit') RETURNING id"
                ).fetchone()["id"]
                conn.execute(
                    "INSERT INTO ledger_entries (transaction_id, account_id, layer, amount_cents)"
                    " VALUES (%s, %s, 'posted', 100000)", (txn_id, account_id))
        assert available(db, account_id) == 0


def test_hold_affects_available_not_posted(db, make_account):
    account_id = make_account(10_000)
    with db.primary.connection() as conn:
        with conn.transaction():
            hold = ledger.place_hold(conn, account_id, accounts.MERCHANT_ACCOUNT_ID, 3_000)
        assert ledger.balance(conn, account_id) == ledger.Balance(10_000, -3_000, 7_000)

        with conn.transaction():
            ledger.capture_hold(conn, hold.id)
        assert ledger.balance(conn, account_id) == ledger.Balance(7_000, 0, 7_000)

        with conn.transaction():
            second = ledger.place_hold(conn, account_id, accounts.MERCHANT_ACCOUNT_ID, 2_000)
            ledger.release_hold(conn, second.id)
        assert ledger.balance(conn, account_id) == ledger.Balance(7_000, 0, 7_000)


def test_hold_cannot_exceed_available(db, make_account):
    account_id = make_account(1_000)
    with db.primary.connection() as conn:
        with pytest.raises(InsufficientFunds), conn.transaction():
            ledger.place_hold(conn, account_id, accounts.MERCHANT_ACCOUNT_ID, 1_001)


def test_hold_resolved_only_once(db, make_account):
    account_id = make_account(5_000)
    with db.primary.connection() as conn:
        with conn.transaction():
            hold = ledger.place_hold(conn, account_id, accounts.MERCHANT_ACCOUNT_ID, 1_000)
            ledger.capture_hold(conn, hold.id)
        with pytest.raises(LedgerRuleViolation), conn.transaction():
            ledger.release_hold(conn, hold.id)
    assert available(db, account_id) == 4_000


def test_reversal_is_a_new_transaction_and_happens_once(db, make_account):
    sender, receiver = make_account(10_000), make_account()
    with db.primary.connection() as conn:
        with conn.transaction():
            original = ledger.transfer(conn, sender, receiver, 2_500)
            reversal = ledger.reverse(conn, original.id)
        assert reversal.id != original.id
        assert ledger.balance(conn, sender).posted_cents == 10_000
        assert ledger.balance(conn, receiver).posted_cents == 0
        with pytest.raises(LedgerRuleViolation), conn.transaction():
            ledger.reverse(conn, original.id)


def test_reversal_cannot_overdraw_the_receiver(db, make_account):
    """If the receiver already spent the money, the reversal is refused, not forced."""
    sender, receiver, shop = make_account(10_000), make_account(), make_account()
    with db.primary.connection() as conn:
        with conn.transaction():
            original = ledger.transfer(conn, sender, receiver, 2_500)
            ledger.transfer(conn, receiver, shop, 2_000)
        with pytest.raises(InsufficientFunds), conn.transaction():
            ledger.reverse(conn, original.id)


def test_ledger_writes_require_a_transaction(db, make_account):
    sender, receiver = make_account(1_000), make_account()
    with db.primary.connection() as conn:
        with pytest.raises(RuntimeError, match="inside conn.transaction"):
            ledger.transfer(conn, sender, receiver, 100)
