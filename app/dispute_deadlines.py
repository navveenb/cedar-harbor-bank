"""Dispute deadlines are RULES, not AI (V6, Part 23).

A simplified reading of Regulation E (12 CFR 1005.11) for debit card disputes,
for teaching only; check the course's regulatory companion before relying on it:

* investigate within 10 business days of the customer's notice (20 for an
  account opened less than 30 days before the notice); if the bank needs
  longer, it gives provisional credit by that day;
* finish within 45 calendar days, or 90 for a point-of-sale debit card
  payment (every card payment in this simulator), a foreign payment, or a
  new account.

The disputes agent never sets or changes these dates: they are computed here
when a case opens, and a database trigger refuses any later change.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

# US federal holidays used to count business days (observed dates, 2026 and 2027).
FEDERAL_HOLIDAYS = {date(*d) for d in [
    (2026, 1, 1), (2026, 1, 19), (2026, 2, 16), (2026, 5, 25), (2026, 6, 19), (2026, 7, 3),
    (2026, 9, 7), (2026, 10, 12), (2026, 11, 11), (2026, 11, 26), (2026, 12, 25),
    (2027, 1, 1), (2027, 1, 18), (2027, 2, 15), (2027, 5, 31), (2027, 6, 18), (2027, 7, 5),
    (2027, 9, 6), (2027, 10, 11), (2027, 11, 11), (2027, 11, 25), (2027, 12, 24)]}
RULE_NAME = "reg-e-simplified-v1"


@dataclass(frozen=True)
class Deadlines:
    provisional_credit_due: date
    investigation_due: date
    rule: str
    explanation: str


def business_days_after(start: date, days: int) -> date:
    current = start
    while days:
        current += timedelta(days=1)
        if current.weekday() < 5 and current not in FEDERAL_HOLIDAYS:
            days -= 1
    return current


def reg_e_deadlines(notice: date, account_opened: date, point_of_sale: bool = True,
                    foreign: bool = False) -> Deadlines:
    new_account = (notice - account_opened).days < 30
    business_days = 20 if new_account else 10
    calendar_days = 90 if (new_account or point_of_sale or foreign) else 45
    why = (f"{business_days} business days to investigate or give provisional credit"
           f"{' (new account)' if new_account else ''}; {calendar_days} calendar days to finish"
           f"{' (point-of-sale debit card payment)' if point_of_sale and not new_account else ''}")
    return Deadlines(business_days_after(notice, business_days),
                     notice + timedelta(days=calendar_days), RULE_NAME, why)
