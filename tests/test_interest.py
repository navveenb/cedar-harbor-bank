"""V8 (Part 28): property tests for daily interest, then the job through the ledger.

Part 28's challenge was "write property tests for interest calculation". The
rounding rule is in app/interest.py. Each property below must hold for every
balance, rate and run of days, not just the examples someone thought of.
"""

from __future__ import annotations

from datetime import date
from fractions import Fraction

import psycopg
import pytest

from app import interest, ledger
from app.interest import UNITS_PER_CENT, accrue_period, daily_interest
from tests.conftest import available
from tests.proptest import find_failure, for_all, ints, lists

BALANCES = ints(-5_000_000, 10**12)        # -$50,000 to $10 billion, in cents
RATES = ints(0, interest.MAX_RATE_BP)      # 0% to 20%
CARRIES = ints(0, UNITS_PER_CENT - 1)


# ---------------------------------------------------------------- properties


@for_all(balance=BALANCES, rate=RATES, carry=CARRIES)
def test_pays_whole_cents_never_negative_and_carries_less_than_a_cent(balance, rate, carry):
    day = daily_interest(balance, rate, carry)
    assert isinstance(day.interest_cents, int) and day.interest_cents >= 0
    assert isinstance(day.carry_units, int) and 0 <= day.carry_units < UNITS_PER_CENT


@for_all(balances=lists(BALANCES, 1, 60), rate=RATES, carry=CARRIES)
def test_nothing_is_created_or_lost_over_any_run_of_days(balances, rate, carry):
    """Conservation: what is paid plus what is carried equals the exact interest, to the unit."""
    paid, final_carry = accrue_period(balances, rate, carry)
    exact_units = carry + sum(max(b, 0) * rate for b in balances)
    assert sum(paid) * UNITS_PER_CENT + final_carry == exact_units


@for_all(balances=lists(BALANCES, 1, 60), rate=RATES)
def test_never_more_than_exact_and_less_than_one_cent_short(balances, rate):
    paid, _ = accrue_period(balances, rate)
    exact = Fraction(sum(max(b, 0) * rate for b in balances), UNITS_PER_CENT)
    assert sum(paid) <= exact < sum(paid) + 1


@for_all(low=BALANCES, extra=ints(0, 10**9), rate=RATES, carry=CARRIES)
def test_a_bigger_balance_never_earns_less(low, extra, rate, carry):
    assert (daily_interest(low + extra, rate, carry).interest_cents
            >= daily_interest(low, rate, carry).interest_cents)


@for_all(balance=BALANCES, rate=RATES, extra_bp=ints(0, 500))
def test_a_higher_rate_never_earns_less(balance, rate, extra_bp):
    higher = min(rate + extra_bp, interest.MAX_RATE_BP)
    assert daily_interest(balance, higher).interest_cents >= daily_interest(balance, rate).interest_cents


@for_all(balance=ints(-5_000_000, 0), rate=RATES, carry=CARRIES)
def test_no_interest_on_a_zero_or_negative_balance_and_the_carry_is_kept(balance, rate, carry):
    assert daily_interest(balance, rate, carry) == interest.DailyInterest(0, carry)


@for_all(first=lists(BALANCES, 0, 30), second=lists(BALANCES, 0, 30), rate=RATES)
def test_two_batches_give_the_same_result_as_one_run(first, second, rate):
    """A job that stops after day 10 and resumes must pay what one run would have paid."""
    paid_once, carry_once = accrue_period(first + second, rate)
    paid_a, carry_a = accrue_period(first, rate)
    paid_b, carry_b = accrue_period(second, rate, carry_a)
    assert (paid_a + paid_b, carry_b) == (paid_once, carry_once)


def test_one_worked_example():
    """$10,000.00 at 4.25%: 1,000,000 x 425 / 3,650,000 = 116.4383... cents a day."""
    paid, carry = accrue_period([1_000_000] * 3, 425)
    assert paid == [116, 116, 117]  # day 3: three carried fractions make a whole cent
    assert carry == 3 * 1_000_000 * 425 - 349 * UNITS_PER_CENT
    year, _ = accrue_period([1_000_000] * 365, 425)
    assert sum(year) == 42_500 and year.count(117) == 160  # exactly 4.25% of $10,000.00


@pytest.mark.parametrize("bad", [10.5, "1050", True, None])
def test_money_must_be_integer_cents(bad):
    with pytest.raises(interest.InterestError):
        daily_interest(bad, 425)


def test_the_rate_and_carry_are_range_checked():
    for kwargs in ({"annual_rate_bp": -1}, {"annual_rate_bp": 2_001},
                   {"annual_rate_bp": 425, "carry_units": UNITS_PER_CENT}):
        with pytest.raises(interest.InterestError):
            daily_interest(100, **kwargs)


def test_the_helper_finds_the_bug_in_a_floating_point_version():
    """What the properties are for: the tempting float version breaks conservation.

    Each day: round(balance * rate / 10_000 / 365, 2) dollars, no carry. The
    helper searches for a counterexample and shrinks it to a small one.
    """
    def float_version(balances, rate):
        return [int(round(b / 100 * rate / 10_000 / 365, 2) * 100) if b > 0 else 0 for b in balances]

    def property_(balances, rate):
        paid = float_version(balances, rate)
        exact = Fraction(sum(max(b, 0) * rate for b in balances), UNITS_PER_CENT)
        assert sum(paid) <= exact < sum(paid) + 1

    failure = find_failure(property_, {"balances": lists(BALANCES, 1, 30), "rate": RATES},
                           runs=300, seed=2026)
    assert failure is not None, "the float version should break the rule"
    case, _, _ = failure
    assert len(case["balances"]) <= 3  # shrunk to a case a person can read


# ---------------------------------------------------------------- the daily job (database)


def _savings(make_account, db, cents: int, rate_bp: int = 425) -> str:
    account_id = make_account(cents)
    with db.primary.connection() as conn, conn.transaction():
        interest.open_savings(conn, account_id, rate_bp)
    return account_id


def test_job_pays_through_the_ledger_and_balances(db, make_account):
    saver = _savings(make_account, db, 1_000_000)
    with db.primary.connection() as conn:
        result = interest.accrue_day(conn, date(2026, 12, 1))
        entries = conn.execute(
            "SELECT e.account_id, e.amount_cents FROM ledger_entries e JOIN ledger_transactions t"
            " ON t.id = e.transaction_id WHERE t.kind = 'interest' ORDER BY e.amount_cents").fetchall()
        total = conn.execute("SELECT SUM(amount_cents) AS s FROM ledger_entries").fetchone()["s"]
    assert result[0]["interest_cents"] == 116
    assert [(e["account_id"], e["amount_cents"]) for e in entries] == [
        ("acc_interest_expense", -116), (saver, 116)]
    assert total == 0
    assert available(db, saver) == 1_000_116


def test_job_run_twice_for_a_day_pays_once(db, make_account):
    saver = _savings(make_account, db, 1_000_000)
    with db.primary.connection() as conn:
        interest.accrue_day(conn, date(2026, 12, 1))
        again = interest.accrue_day(conn, date(2026, 12, 1))
        earlier = interest.accrue_day(conn, date(2026, 11, 30))
    assert again[0]["skipped"] and earlier[0]["skipped"]
    assert available(db, saver) == 1_000_116


def test_job_carries_the_fraction_from_day_to_day(db, make_account):
    saver = _savings(make_account, db, 1_000, rate_bp=500)  # $10.00 at 5%: 0.137 cents a day
    with db.primary.connection() as conn:
        for day in range(1, 9):
            interest.accrue_day(conn, date(2026, 12, day))
        rows = conn.execute("SELECT interest_cents, carry_units FROM interest_accruals"
                            " WHERE account_id = %s ORDER BY accrual_date", (saver,)).fetchall()
    assert [r["interest_cents"] for r in rows] == [0, 0, 0, 0, 0, 0, 0, 1]  # day 8: 1.096 cents
    assert rows[-1]["carry_units"] == 8 * 1_000 * 500 - UNITS_PER_CENT


def test_job_accruals_are_append_only_and_only_customers_earn(db, make_account):
    _savings(make_account, db, 1_000_000)
    with db.primary.connection() as conn:
        interest.accrue_day(conn, date(2026, 12, 1))
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute("UPDATE interest_accruals SET interest_cents = 0")
        with pytest.raises(interest.InterestError), conn.transaction():
            interest.open_savings(conn, "acc_bank_funding", 425)


def test_job_wrong_payment_is_corrected_by_a_reversal_never_an_edit(db, make_account):
    saver = _savings(make_account, db, 1_000_000)
    with db.primary.connection() as conn:
        paid = interest.accrue_day(conn, date(2026, 12, 1))[0]
        with conn.transaction():
            ledger.reverse(conn, paid["ledger_transaction_id"], "Interest paid in error")
    assert available(db, saver) == 1_000_000
