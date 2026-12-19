"""Small helpers shared by the V6 AI demos (screen output and synthetic customers)."""

from __future__ import annotations

import os
import uuid

from app import accounts, ledger
from app.ai import fraud
from app.ai.gateway import AIGateway, PostgresCallLog
from app.db import Database, apply_schema

WIDTH = 92


def scene(number: int, title: str) -> None:
    print(f"\n{'=' * WIDTH}\n{number}. {title}\n{'=' * WIDTH}")


def dollars(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def micros(usd_micros: int) -> str:
    """Micro-dollars as money: 1,000,000 = $1.00."""
    return f"${usd_micros / 1_000_000:,.6f}"


def wrap(text: str, indent: str = "      ", width: int = WIDTH) -> str:
    words, lines, line = text.split(), [], indent
    for word in words:
        if len(line) + len(word) + 1 > width and line.strip():
            lines.append(line)
            line = indent
        line += ("" if line == indent else " ") + word
    return "\n".join(lines + [line])


def connect() -> tuple[Database, AIGateway, str]:
    """The demo database (schema applied, idempotent) and a gateway logging to ai_calls."""
    conninfo = os.environ["CHB_DATABASE_URL"]
    apply_schema(conninfo)
    db = Database(conninfo, pool_size=4)
    with db.primary.connection() as conn, conn.transaction():
        accounts.ensure_internal_accounts(conn)
    return db, AIGateway(PostgresCallLog(conninfo)), uuid.uuid4().hex[:6]


def customer(db: Database, run: str, name: str, opening_cents: int,
             usual_card_cents: int | None = 5_000, age_days: int = 400) -> str:
    """A synthetic customer with money and (simulated) nightly fraud features."""
    customer_id, account_id = f"cus_{run}_{name}", f"acc_{run}_{name}"
    with db.primary.connection() as conn, conn.transaction():
        accounts.create_customer(conn, customer_id, f"Demo {name.title()}",
                                 f"{customer_id}@example.invalid")
        accounts.open_account(conn, account_id, "Demo checking", customer_id)
        ledger.deposit(conn, account_id, opening_cents, "Synthetic deposit")
        fraud.store_batch_features(conn, account_id, usual_card_cents, age_days)
    return account_id
