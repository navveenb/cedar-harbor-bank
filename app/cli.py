"""Command line tasks.

    python -m app.cli migrate
    python -m app.cli seed --customers N
    python -m app.cli queue                    # outbox: pending, done, dead (V4)
    python -m app.cli dead-letters [--all]     # inspect events that gave up (V4)
    python -m app.cli replay-dead-letter ID    # put one back in the queue (V4)
    python -m app.cli payment-log ID           # a payment's saga steps (V5)
"""

from __future__ import annotations

import argparse
import json
import os
import random

import psycopg
from psycopg.rows import dict_row

from app import accounts, ledger, outbox, payments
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
    args = parser.parse_args()

    conninfo = os.environ["CHB_DATABASE_URL"]
    if args.command == "migrate":
        apply_schema(conninfo)
        print("schema applied")
    elif args.command == "seed":
        print(f"created {seed(conninfo, args.customers)} synthetic customers")
    else:
        with psycopg.connect(conninfo, autocommit=True, row_factory=dict_row) as conn:
            _ops_command(conn, args)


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
