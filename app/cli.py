"""Command line tasks.

    python -m app.cli migrate
    python -m app.cli seed --customers N
    python -m app.cli queue                    # outbox: pending, done, dead (V4)
    python -m app.cli dead-letters [--all]     # inspect events that gave up (V4)
    python -m app.cli replay-dead-letter ID    # put one back in the queue (V4)
    python -m app.cli payment-log ID           # a payment's saga steps (V5)

V6 (AI, all models SIMULATED):

    python -m app.cli ai-usage                 # AI calls, cost and energy, last 24 hours
    python -m app.cli fraud-features           # the nightly batch feature job, run now
    python -m app.cli kyc-queue                # applications waiting for a person
    python -m app.cli kyc-decide ID --reviewer NAME --decision approved|rejected|more_info_needed
    python -m app.cli dispute-log ID           # a dispute case: deadlines, steps, case file
    python -m app.cli dispute-decide ID --reviewer NAME --decision accept_claim|deny_claim
    python -m app.cli compliance-summary ACCOUNT_ID

V7: with CHB_REGION_DATABASE_URLS and CHB_WITNESS_PATH set, every command except
migrate connects to the current writer region and carries its fencing token.

V8 (interest on savings accounts, rounding rule in app/interest.py):

    python -m app.cli open-savings ACCOUNT_ID --rate-bp 425   # 4.25% a year
    python -m app.cli accrue-interest [--date YYYY-MM-DD]     # the daily job (default: yesterday)
"""

from __future__ import annotations

import argparse
import json
import os
import random
from datetime import date, timedelta

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app import accounts, fencing, interest, ledger, outbox, payments
from app.ai import compliance, disputes, fraud, gateway, kyc
from app.db import apply_schema

FIRST_NAMES = ["Avery", "Jordan", "Riley", "Casey", "Morgan", "Quinn", "Rowan", "Sage",
               "Taylor", "Emerson", "Harper", "Kai", "Logan", "Parker", "Reese", "Skyler"]
LAST_NAMES = ["Alder", "Birch", "Cedar", "Dune", "Elm", "Fern", "Grove", "Harbor",
              "Iris", "Juniper", "Kestrel", "Linden", "Maple", "North", "Oak", "Pine"]
BATCH_SIZE = 500


def account_id_for(number: int) -> str:
    """Deterministic synthetic account ids: acc_000001, acc_000002, ..."""
    return f"acc_{number:06d}"


def seed(conninfo: str, customers: int, rng_seed: int = 42) -> int:
    """Create synthetic customers with an opening deposit. Safe to re-run."""
    rng = random.Random(rng_seed)
    created = 0
    with psycopg.connect(conninfo, autocommit=True, row_factory=dict_row) as conn:
        with conn.transaction():
            accounts.ensure_internal_accounts(conn)
        for start in range(1, customers + 1, BATCH_SIZE):
            with conn.transaction():
                for number in range(start, min(start + BATCH_SIZE, customers + 1)):
                    created += _seed_customer(conn, number, rng)
    return created


def _seed_customer(conn: psycopg.Connection, number: int, rng: random.Random) -> int:
    name = f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}"
    opening_cents = rng.randint(100, 5_000) * 100
    customer_id = f"cus_{number:06d}"
    account_id = account_id_for(number)
    accounts.create_customer(conn, customer_id, name, f"{customer_id}@example.invalid")
    if not accounts.open_account(conn, account_id, f"{name} checking", customer_id):
        return 0
    ledger.deposit(conn, account_id, opening_cents)
    if number % 10 == 0:  # some customers have a pending card authorisation
        ledger.place_hold(conn, account_id, accounts.MERCHANT_ACCOUNT_ID, 1_234)
    return 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="create or update the schema")
    seed_parser = sub.add_parser("seed", help="create synthetic customers")
    seed_parser.add_argument("--customers", type=int, default=1_000)
    sub.add_parser("queue", help="count outbox events by status")
    dead_parser = sub.add_parser("dead-letters", help="list dead-lettered events")
    dead_parser.add_argument("--all", action="store_true", help="include replayed ones")
    replay_parser = sub.add_parser("replay-dead-letter", help="send one back to the queue")
    replay_parser.add_argument("id", type=int)
    log_parser = sub.add_parser("payment-log", help="show a payment's saga steps")
    log_parser.add_argument("id", type=int)
    sub.add_parser("ai-usage", help="AI calls, cost and energy (simulated), last 24 hours")
    sub.add_parser("fraud-features", help="refresh the fraud batch features now")
    sub.add_parser("kyc-queue", help="KYC applications waiting for a person")
    kyc_parser = sub.add_parser("kyc-decide", help="a person decides a KYC review")
    dispute_log = sub.add_parser("dispute-log", help="show a dispute case and its audit trail")
    dispute_parser = sub.add_parser("dispute-decide", help="a person decides a dispute")
    for decide, choices in ((kyc_parser, ("approved", "rejected", "more_info_needed")),
                            (dispute_parser, ("accept_claim", "deny_claim"))):
        decide.add_argument("id", type=int)
        decide.add_argument("--reviewer", required=True)
        decide.add_argument("--decision", required=True, choices=choices)
        decide.add_argument("--note", default="")
    dispute_log.add_argument("id", type=int)
    sub.add_parser("compliance-summary", help="summarise an account's alerts").add_argument("account")
    savings = sub.add_parser("open-savings", help="V8: make an account earn interest")
    savings.add_argument("account")
    savings.add_argument("--rate-bp", type=int, required=True, help="annual rate, 425 = 4.25%%")
    accrue = sub.add_parser("accrue-interest", help="V8: the daily interest job")
    accrue.add_argument("--date", type=date.fromisoformat,
                        default=date.today() - timedelta(days=1))
    args = parser.parse_args()

    conninfo = os.environ["CHB_DATABASE_URL"]
    router = fencing.router_from_env()
    if router is not None and args.command != "migrate":
        # V7: two regions. Connect to the writer and carry its fencing token.
        _, url, token = router.current()
        conninfo = make_conninfo(url, options=f"-c chb.fence_epoch={token.epoch}"
                                              f" -c chb.lease_until={token.lease_until!r}")
    if args.command == "migrate":
        apply_schema(conninfo)
        print("schema applied")
    elif args.command == "seed":
        print(f"created {seed(conninfo, args.customers)} synthetic customers")
    else:
        with psycopg.connect(conninfo, autocommit=True, row_factory=dict_row) as conn:
            try:
                handled = _ai_command(conn, args, conninfo)
            except (kyc.KycError, disputes.DisputeError) as exc:
                raise SystemExit(str(exc)) from None
            if not handled and not _interest_command(conn, args):
                _ops_command(conn, args)


def _ai_command(conn: psycopg.Connection, args: argparse.Namespace, conninfo: str) -> bool:
    """V6 operator commands. Returns False for commands that are not about AI."""
    if args.command == "ai-usage":
        for row in gateway.call_summary(conn):
            print(json.dumps(row, default=str))
    elif args.command == "fraud-features":
        print(f"refreshed batch features for {fraud.refresh_batch_features(conn)} accounts")
    elif args.command == "kyc-queue":
        for row in kyc.open_reviews(conn):
            print(f"kyc_{row['application_id']}  {row['full_name']}: {'; '.join(row['reasons'])}")
    elif args.command == "kyc-decide":
        with conn.transaction():
            row = kyc.decide_review(conn, args.id, args.reviewer, args.decision, args.note)
        print(f"kyc_{row['id']}: {row['status']} by {row['decided_by']}")
    elif args.command == "dispute-log":
        case = disputes.load(conn, args.id)
        print(f"dsp_{case['id']}: {case['status']}; provisional credit due"
              f" {case['provisional_credit_due']}, investigation due {case['investigation_due']}"
              f" ({case['deadline_rule']})")
        for step in disputes.steps(conn, args.id):
            print(f"  {step['step_no']:>3} {step['actor']:<7}{step['action']:<32}"
                  f"{json.dumps(step['detail'])[:90]}")
        print(json.dumps(case["case_file"], indent=2, default=str))
    elif args.command == "dispute-decide":
        row = disputes.decide_case(conn, args.id, args.reviewer, args.decision, args.note)
        print(f"dsp_{row['id']}: {row['decision']} by {row['decided_by']}")
    elif args.command == "compliance-summary":
        ai = gateway.build_gateway(conninfo)
        with conn.transaction():
            summary = compliance.summarise_account(conn, ai, args.account)
        gateway.close_gateway(ai)
        print(json.dumps(summary, indent=2))
    else:
        return False
    return True


def _interest_command(conn: psycopg.Connection, args: argparse.Namespace) -> bool:
    """V8: savings accounts and the daily interest job. False for other commands."""
    if args.command == "open-savings":
        with conn.transaction():
            interest.open_savings(conn, args.account, args.rate_bp)
        print(f"{args.account} earns {args.rate_bp / 100:.2f}% a year (daily, whole cents)")
    elif args.command == "accrue-interest":
        for row in interest.accrue_day(conn, args.date):
            print(json.dumps(row, default=str))
    else:
        return False
    return True


def _ops_command(conn: psycopg.Connection, args: argparse.Namespace) -> None:
    """Operator commands for the payment queue (V4) and the payment saga (V5)."""
    if args.command == "queue":
        print(json.dumps(outbox.queue_stats(conn)))
    elif args.command == "dead-letters":
        rows = outbox.list_dead_letters(conn, include_replayed=args.all)
        for row in rows:
            print(json.dumps(row, default=str))
        print(f"{len(rows)} dead letter(s)")
    elif args.command == "payment-log":
        try:
            payment = payments.load(conn, args.id)
        except payments.PaymentNotFound as exc:
            raise SystemExit(str(exc)) from None
        print(f"pay_{payment.id}: {payment.status} {payment.amount_cents} cents via {payment.rail}")
        for step in payments.saga_steps(conn, args.id):
            print(f"  {step['created_at']:%H:%M:%S.%f}  {step['step']:<26}{step['outcome']:<16}"
                  f"{step['detail']}")
    elif outbox.replay(conn, args.id):
        print(f"dead letter {args.id} is back in the queue")
    else:
        raise SystemExit(f"dead letter {args.id} not found or already replayed")


if __name__ == "__main__":
    main()
