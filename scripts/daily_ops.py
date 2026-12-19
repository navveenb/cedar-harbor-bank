"""Part 32 on screen: running the bank every day. Five reports an operations team reads.

    CHB_DATABASE_URL=... python3 -m scripts.daily_ops             # all five, against your database
    python3 -m scripts.daily_ops reconciliation                  # or one of: stuck, dead-letters,
                                                                 #   ai-drift, footprint
    python3 -m scripts.daily_ops --demo                          # a fresh demo database with a day's
                                                                 #   traffic, including problems

1. RECONCILIATION: the ledger sums to zero; payments agree with their holds;
   every payment agrees with the partner's record (invariant 7, Part 5); what
   we confirmed is what we moved. Every difference needs an explanation
   within one business day.
2. STUCK PAYMENTS: accepted, and nothing has happened since.
3. DEAD LETTERS: events that gave up; the money is still on hold.
4. AI DRIFT: today's fraud inputs against the training data (PSI), and AI
   calls that failed.
5. COST AND CARBON per successful transaction (app/footprint.py, SCI).

SIMULATED: the partner's settlement records are the mock networks' own
tables (mock_rail_payments, and rail_gateway.rail_payments when the gateway
ran), standing in for the files a real partner sends. A real reconciliation
reads those files; it never reaches into a partner's database.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from datetime import date

import psycopg
from psycopg.rows import dict_row

from app import business_checks, footprint, outbox
from app.ai import evaluation, fraud
from app.ai.fraud_training import HOLDOUT, ROWS, synthetic_transactions
from scripts.ai_demo_helpers import micros

REPORTS = ("reconciliation", "stuck", "dead-letters", "ai-drift", "footprint")
MIN_DECISIONS_FOR_DRIFT = 200


@dataclass
class Report:
    name: str
    ok: bool
    lines: list[str] = field(default_factory=list)
    numbers: dict = field(default_factory=dict)


# ---------------------------------------------------------------- 1. reconciliation


def partner_records(conn: psycopg.Connection) -> dict[str, dict]:
    """The partners' view of each payment (SIMULATED settlement records)."""
    sources = ["SELECT payment_ref, amount_cents, outcome FROM mock_rail_payments"]
    if conn.execute("SELECT to_regclass('rail_gateway.rail_payments') IS NOT NULL AS ok").fetchone()["ok"]:
        sources.append("SELECT payment_ref, amount_cents, outcome FROM rail_gateway.rail_payments")
    return {row["payment_ref"]: row for sql in sources for row in conn.execute(sql).fetchall()}


def reconciliation(conn: psycopg.Connection) -> Report:
    layers = conn.execute("SELECT layer, COALESCE(SUM(amount_cents), 0)::bigint AS total FROM ledger_entries"
                          " GROUP BY layer ORDER BY layer").fetchall()
    ours = {f"pay_{r['id']}": r for r in conn.execute(
        "SELECT id, amount_cents, status FROM payments ORDER BY id").fetchall()}
    theirs = partner_records(conn)
    differences = []
    for ref, payment in ours.items():
        partner = theirs.get(ref)
        if partner is None:
            if payment["status"] in ("settled", "sent"):
                differences.append(f"{ref}: {payment['status']} here, unknown to the partner")
            continue
        if partner["amount_cents"] != payment["amount_cents"]:
            differences.append(f"{ref}: {payment['amount_cents']} cents here,"
                               f" {partner['amount_cents']} at the partner")
        expected = {"settled": "settled", "rejected": "failed"}[partner["outcome"]]
        if payment["status"] != expected and payment["status"] != "sent":
            differences.append(f"{ref}: {payment['status']} here, {partner['outcome']} at the partner")
    differences += [f"{ref}: at the partner, not in our payments" for ref in theirs.keys() - ours.keys()]
    checks = [business_checks.unbalanced_ledger(conn), business_checks.unreconciled_entries(conn),
              business_checks.confirmed_amount_mismatch(conn)]
    interest_paid = conn.execute(
        "SELECT count(*) AS days, COALESCE(SUM(interest_cents), 0)::bigint AS cents FROM interest_accruals"
        " WHERE accrual_date = (SELECT MAX(accrual_date) FROM interest_accruals)").fetchone()
    lines = ["ledger by layer: " + ", ".join(f"{r['layer']} {r['total']:+d}" for r in layers)
             + "  (each must be 0)",
             f"payments: {len(ours)} ours, {len(theirs)} at the partners,"
             f" {len(differences)} difference(s) to explain within one business day"]
    lines += [f"  difference: {d}" for d in differences[:10]]
    lines += [f"{c.name}: {c.count}" + (f"  e.g. {c.examples[0]}" if c.examples else "") for c in checks]
    lines.append(f"interest on the last accrual day: {interest_paid['days']} accounts,"
                 f" {interest_paid['cents']} cents paid")
    ok = all(r["total"] == 0 for r in layers) and not differences and all(c.ok for c in checks)
    return Report("reconciliation", ok, lines, {"differences": len(differences),
                                                 "checks": {c.name: c.count for c in checks}})


# ---------------------------------------------------------------- 2 and 3. stuck payments, dead letters


def stuck(conn: psycopg.Connection, older_than_s: float = 900) -> Report:
    check = business_checks.payments_stuck(conn, older_than_s)
    queue = outbox.queue_stats(conn)
    lines = [f"payments pending or sent for more than {older_than_s:g} s: {check.count}",
             *[f"  {example}" for example in check.examples[:10]],
             f"queue: {json.dumps(queue)}"]
    if check.count:
        lines.append("action: check the worker and the rail gateway; the worker's reconcile asks"
                     " the rail about each one (Part 17)")
    return Report("stuck", check.ok, lines, {"stuck": check.count, "queue": queue})


def dead_letters(conn: psycopg.Connection) -> Report:
    rows = outbox.list_dead_letters(conn)
    lines = [f"dead letters waiting: {len(rows)}"]
    for row in rows[:10]:
        lines.append(f"  #{row['id']} {row['topic']} payment {row['payload'].get('payment_id')}:"
                     f" {row['attempts']} attempts, last error {str(row['last_error'])[:60]}")
    if rows:
        lines.append("action: fix the cause, then python3 -m app.cli replay-dead-letter ID;"
                     " the money stays on hold until then")
    return Report("dead-letters", not rows, lines, {"dead_letters": len(rows)})


# ---------------------------------------------------------------- 4. AI drift


def ai_drift(conn: psycopg.Connection, days: int = 1) -> Report:
    decisions = conn.execute(
        "SELECT features FROM fraud_decisions WHERE created_at > now() - make_interval(days => %s)"
        " AND decided_by <> 'hard_rule'", (days,)).fetchall()
    calls = conn.execute(
        "SELECT use_case, count(*) AS calls, count(*) FILTER (WHERE outcome <> 'ok') AS failed,"
        " COALESCE(SUM(usd_micros), 0)::bigint AS usd FROM ai_calls"
        " WHERE created_at > now() - make_interval(days => %s) GROUP BY use_case ORDER BY use_case",
        (days,)).fetchall()
    lines = [f"AI calls today, {row['use_case']}: {row['calls']} calls, {row['failed']} failed,"
             f" {micros(row['usd'])}" for row in calls]
    limits = evaluation.thresholds()["drift"]
    worst = 0.0
    if len(decisions) < MIN_DECISIONS_FOR_DRIFT:
        lines.append(f"fraud drift: {len(decisions)} scored decisions today; a drift check needs"
                     f" {MIN_DECISIONS_FOR_DRIFT}. (Synthetic example: python3 -m scripts.evaluate_ai --drift)")
    else:
        training = [fraud.model_inputs(r["raw"]) for r in synthetic_transactions(ROWS, 2026)[HOLDOUT:]]
        recent = [fraud.model_inputs(r["features"]) for r in decisions]
        for i, name in enumerate(fraud.FEATURES):
            value = evaluation.psi([t[i] for t in training], [r[i] for r in recent])
            worst = max(worst, value)
            lines.append(f"fraud input {name:<22} PSI {value:.3f}  {evaluation.drift_level(value, limits)}")
    failed_share = evaluation.ratio(sum(r["failed"] for r in calls), sum(r["calls"] for r in calls))
    ok = worst <= limits["psi_act"] and failed_share <= 0.05
    lines.append(f"AI calls failed today: {failed_share:.1%} (alert at 5%)")
    return Report("ai-drift", ok, lines, {"worst_psi": round(worst, 3), "decisions": len(decisions),
                                          "ai_failed_share": round(failed_share, 4)})


# ---------------------------------------------------------------- 5. cost and carbon


def successful_transactions(conn: psycopg.Connection, days: int = 1) -> dict[str, int]:
    """Completed money movements: posted transfers, settled payments, approved card payments."""
    row = conn.execute(
        """
        SELECT count(*) FILTER (WHERE kind = 'transfer') AS transfers,
               count(*) FILTER (WHERE kind = 'hold_capture') AS settled_payments,
               count(*) FILTER (WHERE kind = 'interest') AS interest_payments
          FROM ledger_transactions WHERE created_at > now() - make_interval(days => %s)
        """, (days,)).fetchone()
    cards = conn.execute("SELECT count(*) AS n FROM card_authorizations WHERE status = 'approved'"
                         " AND created_at > now() - make_interval(days => %s)", (days,)).fetchone()["n"]
    return dict(row) | {"card_payments": cards}


def footprint_report(conn: psycopg.Connection, cpu_ms_per_request: float, days: int = 1) -> Report:
    counts = successful_transactions(conn, days)
    successes = sum(counts.values())
    ai = conn.execute("SELECT COALESCE(SUM(usd_micros), 0)::bigint AS usd, COALESCE(SUM(energy_mwh), 0)::bigint AS mwh"
                      " FROM ai_calls WHERE created_at > now() - make_interval(days => %s)",
                      (days,)).fetchone()
    per = footprint.per_successful_transaction(successes, cpu_ms_per_request * successes / 1000,
                                               ai["usd"], ai["mwh"])
    lines = [f"successful transactions: {successes} ({', '.join(f'{k} {v}' for k, v in counts.items())})",
             f"compute: {per.cpu_ms:.2f} ms CPU each (ESTIMATE: the performance smoke's measured CPU per"
             " request; this report cannot see CPU)",
             f"cost per successful transaction: compute {per.compute_usd_micros:.3f}"
             f" + AI {per.ai_usd_micros:.3f} = {per.total_usd_micros:.3f} micro-dollars"
             f" (1,000,000 = $1.00)",
             f"energy per successful transaction: {per.total_energy_mwh:.3f} mWh"
             f" (AI {per.ai_energy_mwh:.3f})",
             f"SCI per successful transaction: {per.sci_mg:.4f} mg CO2e"
             f" (E x I at {footprint.GRID_G_CO2E_PER_KWH:g} g/kWh; M not modelled)",
             "all ILLUSTRATIVE: power, grid intensity and prices are assumptions (app/footprint.py)"]
    return Report("footprint", True, lines, {"successes": successes,
                                            "usd_micros": round(per.total_usd_micros, 3),
                                            "sci_mg": round(per.sci_mg, 5)})


# ---------------------------------------------------------------- running


def run_all(conn: psycopg.Connection, only: tuple[str, ...] = REPORTS,
            stuck_after_s: float = 900, cpu_ms_per_request: float | None = None) -> list[Report]:
    if cpu_ms_per_request is None:
        from scripts.gates import budgets
        cpu_ms_per_request = budgets()["energy"]["baseline_cpu_ms_per_successful_request"]
    makers = {"reconciliation": lambda: reconciliation(conn),
              "stuck": lambda: stuck(conn, stuck_after_s),
              "dead-letters": lambda: dead_letters(conn),
              "ai-drift": lambda: ai_drift(conn),
              "footprint": lambda: footprint_report(conn, cpu_ms_per_request)}
    return [makers[name]() for name in only]


def print_reports(reports: list[Report]) -> None:
    print(f"Daily operations report, {date.today().isoformat()}")
    for number, report in enumerate(reports, start=1):
        print(f"\n{number}. {report.name.upper()}: {'ok' if report.ok else 'NEEDS ACTION'}")
        for line in report.lines:
            print(f"   {line}")


def demo_day(conninfo: str, problems: bool = True) -> None:
    """A SIMULATED day. With problems: a rail outage leaves a dead letter, a payment waits
    all morning, and a bad release moved double the money once. A payee's bank saying no
    (a closed account) is not a problem: the payment fails and the money is released."""
    import random

    from app import card_authorizations as cards
    from app import interest, payments, transfers
    from app.ai.gateway import build_gateway, close_gateway
    from app.db import Database
    from app.rails import RailBehaviour
    from app.schemas import PaymentRequest, TransferRequest
    from app.worker import Worker, build_mock_rail, payment_handlers

    db, gateway = Database(conninfo, pool_size=4), build_gateway(conninfo)
    try:
        for n in range(20):
            request = TransferRequest(from_account_id=f"acc_{n % 10 + 1:06d}",
                                      to_account_id=f"acc_{n % 10 + 2:06d}", amount_cents=500 + n)
            bad_release = frozenset({"transfer_double_amount"}) if problems and n == 7 else frozenset()
            transfers.create_transfer(db, "daily-ops-demo", f"t{n}", request, faults=bad_release)
        for n in range(6):
            cards.authorize(db, gateway, "daily-ops-demo", f"c{n}", cards.CardAuthorization(
                f"acc_{n + 1:06d}", "mrc_harbor_coffee", 450 + n, "chip", "Albany, NY"))

        def pay(n: int, payee: str) -> None:
            payments.submit_payment(db, "daily-ops-demo", f"p{n}", PaymentRequest(
                from_account_id=f"acc_{n + 1:06d}", rail="ach", beneficiary_id=payee,
                amount_cents=2_000 + n), 1_000)

        def worker(behaviour: RailBehaviour, attempts: int = 6) -> Worker:
            rail = build_mock_rail(db, conninfo, behaviour)
            return Worker(db, payment_handlers(db, rail), base_delay_s=0, max_attempts=attempts,
                          rng=random.Random(2))

        for n, payee in enumerate(["ben_landlord", "ben_closed_account", "ben_plumber"]):
            pay(n, payee)
        worker(RailBehaviour(seed=3)).run_until_idle()
        if problems:
            pay(3, "ben_gym")
            worker(RailBehaviour(failure_rate=1.0, seed=4), attempts=1).run_until_idle()  # outage
            pay(4, "ben_school")  # submitted, then the worker stopped
        with db.primary.connection() as conn:
            conn.execute("UPDATE payments SET created_at = now() - interval '2 hours'"
                         " WHERE id = 5")  # SIMULATED: it has waited all morning
            with conn.transaction():
                interest.open_savings(conn, "acc_000001", 425)
            interest.accrue_day(conn, date.today())
    finally:
        close_gateway(gateway)
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("report", nargs="?", choices=REPORTS)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    only = (args.report,) if args.report else REPORTS
    if args.demo:
        import logging

        from scripts import lab
        logging.getLogger("cedar_harbor").setLevel(logging.CRITICAL)
        with lab.Lab("cedar_harbor_daily_ops_demo", customers=20) as demo_lab:
            demo_day(demo_lab.conninfo)
            with demo_lab.connect() as conn:
                reports = run_all(conn, only)
    else:
        import os
        with psycopg.connect(os.environ["CHB_DATABASE_URL"], autocommit=True,
                             row_factory=dict_row) as conn:
            reports = run_all(conn, only)
    if args.json:
        print(json.dumps([{"name": r.name, "ok": r.ok, "numbers": r.numbers} for r in reports],
                         default=str, indent=1))
    else:
        print_reports(reports)
    raise SystemExit(0 if all(r.ok for r in reports) else 1)


if __name__ == "__main__":
    main()
