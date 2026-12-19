"""Corrections (V8, Part 32): how the bank fixes money that moved wrongly. Never an edit.

A wrong ledger transaction is corrected with two NEW transactions, both
through the ledger module (course ADR-006, ADR-011):

1. a reversal of the wrong transaction (it points at the original), and
2. a re-post of what the customer was told, the confirmed amount.

The history keeps all three, so an auditor sees what happened, when, and
what was done about it. Used after a bad release (scripts/canary.py,
scripts/bad_deploy_demo.py), always after the release is rolled back:
correcting while the bug still runs only makes more work.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from app import business_checks, ledger
from app.errors import InsufficientFunds


@dataclass(frozen=True)
class Correction:
    transfer_id: int
    reversal_id: int
    repost_id: int
    confirmed_cents: int
    moved_cents: int


def correct_amount_mismatches(conn: psycopg.Connection,
                              reason: str) -> tuple[list[Correction], list[str]]:
    """Reverse and re-post every confirmed transfer whose ledger amount is wrong.

    Returns the corrections made, and the transfers a person must handle: a
    reversal takes money back from the receiver, who may have spent it. The
    ledger refuses to overdraw them (InsufficientFunds), and nothing is posted
    for that transfer: an operations person contacts the customers.
    """
    done, for_a_person = [], []
    for row in business_checks.amount_mismatches(conn, limit=10_000):
        try:
            with conn.transaction():
                reversal = ledger.reverse(conn, row["transfer_id"], f"Correction: {reason}")
                repost = ledger.transfer(conn, row["from_account_id"], row["to_account_id"],
                                         row["confirmed"], f"Re-post of {row['transfer_id']}: {reason}")
        except InsufficientFunds as exc:
            for_a_person.append(f"transfer {row['transfer_id']}: {exc}")
            continue
        done.append(Correction(row["transfer_id"], reversal.id, repost.id, row["confirmed"],
                               row["moved"]))
    return done, for_a_person
