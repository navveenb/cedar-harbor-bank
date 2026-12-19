"""Daily interest on savings accounts (V8, Part 28's property tests run against it).

The rounding rule. People own it; tests/test_interest.py checks it with
property tests (many random cases, not three hand-picked ones):

* Interest accrues once a day on the account's posted balance, at an annual
  rate in basis points (425 = 4.25%), over a 365-day year, leap years too.
  (Illustrative: a real product states its own day count in its terms.)
* The exact interest for one day is a fraction of a cent:
  balance_cents x rate_bp / 3,650,000. No floating point, ever (ADR-005).
* We pay whole cents, rounded DOWN, and carry the remainder to the next day
  as an exact integer ("carry units", always less than 3,650,000). Over any
  run of days the customer receives exactly the whole-cent part of the exact
  total: never more, and less than one cent short. That cent arrives later.
* A zero or negative posted balance earns nothing that day; the carry stays.

The daily job (``accrue_day``) pays through the ledger module only
(``ledger.post_interest``, course ADR-006): this module writes its own two
tables, savings_accounts and interest_accruals, and no ledger rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import psycopg

from app import accounts, ledger

DAYS_IN_YEAR = 365
BASIS_POINTS = 10_000
UNITS_PER_CENT = BASIS_POINTS * DAYS_IN_YEAR  # 3,650,000 carry units make one cent
MAX_RATE_BP = 2_000                           # 20%: anything above is a typing mistake


class InterestError(ValueError):
    pass


@dataclass(frozen=True)
class DailyInterest:
    interest_cents: int   # paid today, whole cents
    carry_units: int      # the fraction of a cent carried to tomorrow


def daily_interest(balance_cents: int, annual_rate_bp: int, carry_units: int = 0) -> DailyInterest:
    """One day's interest under the rounding rule above. Integers in, integers out."""
    for name, value in (("balance_cents", balance_cents), ("annual_rate_bp", annual_rate_bp),
                        ("carry_units", carry_units)):
        if not isinstance(value, int) or isinstance(value, bool):
            raise InterestError(f"{name} must be an integer, not {type(value).__name__}")
    if not 0 <= annual_rate_bp <= MAX_RATE_BP:
        raise InterestError(f"annual_rate_bp must be between 0 and {MAX_RATE_BP}")
    if not 0 <= carry_units < UNITS_PER_CENT:
        raise InterestError(f"carry_units must be between 0 and {UNITS_PER_CENT - 1}")
    earned_units = balance_cents * annual_rate_bp if balance_cents > 0 else 0
    total = carry_units + earned_units
    return DailyInterest(total // UNITS_PER_CENT, total % UNITS_PER_CENT)


def accrue_period(daily_balances: list[int], annual_rate_bp: int,
                  carry_units: int = 0) -> tuple[list[int], int]:
    """Run the rule over consecutive days. Returns (cents paid each day, final carry)."""
    paid = []
    for balance in daily_balances:
        day = daily_interest(balance, annual_rate_bp, carry_units)
        paid.append(day.interest_cents)
        carry_units = day.carry_units
    return paid, carry_units


# ---------------------------------------------------------------- the daily job


def open_savings(conn: psycopg.Connection, account_id: str, annual_rate_bp: int) -> None:
    """Mark an existing customer account as a savings account with this rate."""
    daily_interest(0, annual_rate_bp)  # validates the rate
    account = accounts.get_account(conn, account_id)
    if account.kind != "customer":
        raise InterestError("only customer accounts earn interest")
    conn.execute("INSERT INTO savings_accounts (account_id, annual_rate_bp) VALUES (%s, %s)"
                 " ON CONFLICT (account_id) DO NOTHING", (account_id, annual_rate_bp))


def accrue_day(conn: psycopg.Connection, accrual_date: date) -> list[dict]:
    """Accrue one day for every savings account. Safe to run twice for the same day.

    Each account is its own database transaction: the accrual row and the
    ledger entries commit together, or not at all. The job runs after the
    end of the day, so the posted balance now stands for the end-of-day
    balance (a real job reads the balance as of the cut-off time).
    """
    results = []
    rows = conn.execute("SELECT account_id, annual_rate_bp FROM savings_accounts"
                        " ORDER BY account_id").fetchall()
    for row in rows:
        with conn.transaction():
            results.append(_accrue_account(conn, row["account_id"], row["annual_rate_bp"],
                                           accrual_date))
    return results


def _accrue_account(conn: psycopg.Connection, account_id: str, rate_bp: int,
                    accrual_date: date) -> dict:
    accounts.lock_accounts(conn, {account_id})  # one job at a time per account
    last = conn.execute(
        "SELECT accrual_date, carry_units FROM interest_accruals WHERE account_id = %s"
        " ORDER BY accrual_date DESC LIMIT 1", (account_id,)).fetchone()
    if last is not None and last["accrual_date"] >= accrual_date:
        return {"account_id": account_id, "accrual_date": accrual_date, "skipped": True,
                "reason": f"already accrued up to {last['accrual_date']}"}
    balance = ledger.balance(conn, account_id).posted_cents
    day = daily_interest(balance, rate_bp, last["carry_units"] if last else 0)
    txn_id = None
    if day.interest_cents:
        txn_id = ledger.post_interest(conn, account_id, day.interest_cents,
                                      f"Interest for {accrual_date.isoformat()}").id
    conn.execute(
        "INSERT INTO interest_accruals (account_id, accrual_date, balance_cents, annual_rate_bp,"
        " interest_cents, carry_units, ledger_transaction_id) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (account_id, accrual_date, balance, rate_bp, day.interest_cents, day.carry_units, txn_id))
    return {"account_id": account_id, "accrual_date": accrual_date, "skipped": False,
            "balance_cents": balance, "interest_cents": day.interest_cents,
            "carry_units": day.carry_units, "ledger_transaction_id": txn_id}
