"""Payments module: money to payees at other banks, over a payment rail (V4, V5).

The flow, asynchronous from the customer's point of view:

1. ``submit_payment`` (POST /payments) runs ONE database transaction:
   idempotency key, a ledger hold for the amount (money reserved, not moved),
   the payment row, the first saga step, and a ``payment.submitted`` event in
   the outbox. It answers 202 Accepted: "we have it", not "it has arrived".
2. A worker takes the event and runs the saga (app/payment_saga.py): send the
   instruction to the rail, then settle or compensate.
3. The rail reports the outcome as an event (``receive_rail_event``, the V5
   webhook calls it), which goes through the same outbox.

Only the ledger module writes ledger entries (course ADR-006). Every step is
safe to run twice: the outbox delivers at least once, and rails deliver their
webhooks at least once.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

import psycopg

from app import accounts, idempotency, ledger, outbox
from app.db import Database
from app.errors import REMEMBERED_OUTCOMES, PaymentNotFound, QueueBusy
from app.idempotency import StoredResponse
from app.observability import log_event
from app.rails import RailEvent
from app.schemas import PaymentRequest

SUBMITTED_TOPIC = "payment.submitted"
RAIL_OUTCOME_TOPIC = "rail.outcome"

# V6: an optional fraud screen run before the hold. In SHADOW mode (the default,
# app/ai/fraud.py) it records a decision and never changes what happens next.
Screen = Callable[[psycopg.Connection, PaymentRequest], object]

# Status moves only forward: pending -> sent -> settled | failed. An outcome may
# arrive before "sent" is recorded (events can arrive out of order), so
# pending -> settled | failed is allowed too. Nothing leaves a final state.
FINAL_STATES = ("settled", "failed")


@dataclass(frozen=True)
class PaymentResult:
    status_code: int
    body: dict
    replayed: bool


@dataclass(frozen=True)
class Payment:
    id: int
    from_account_id: str
    rail: str
    beneficiary_id: str
    amount_cents: int
    currency: str
    description: str
    status: str
    hold_transaction_id: int
    rail_reference: str | None
    failure_reason: str | None
    created_at: datetime
    updated_at: datetime

    @property
    def payment_ref(self) -> str:
        """Our idempotency key at the rail: one payment, one reference, forever."""
        return f"pay_{self.id}"

    def to_body(self) -> dict:
        return {"payment_id": self.id, "status": self.status,
                "from_account_id": self.from_account_id, "rail": self.rail,
                "beneficiary_id": self.beneficiary_id, "amount_cents": self.amount_cents,
                "currency": self.currency, "description": self.description,
                "rail_reference": self.rail_reference, "failure_reason": self.failure_reason,
                "created_at": self.created_at.isoformat(),
                "updated_at": self.updated_at.isoformat()}


# ---------------------------------------------------------------- API side


def submit_payment(db: Database, client_id: str, idempotency_key: str,
                   request: PaymentRequest, max_queue_depth: int,
                   screen: Screen | None = None) -> PaymentResult:
    """Accept a payment once per idempotency key: hold + payment + event, one transaction."""
    request_hash = idempotency.fingerprint({"operation": "payment", **request.model_dump()})
    with db.primary.connection() as conn:
        # Backpressure: when the queue is this deep the workers or the rail are
        # behind. Refuse before anything is written, so nothing is reserved and
        # the client can retry later with the same Idempotency-Key.
        if outbox.pending_depth(conn, max_queue_depth) > max_queue_depth:
            raise QueueBusy("payments are queued faster than they are sent; retry shortly")
        with conn.transaction():
            stored = idempotency.claim(conn, client_id, idempotency_key, request_hash)
            if stored is not None:
                return PaymentResult(stored.status_code, stored.body, replayed=True)
            if screen is not None:
                _shadow_screen(conn, screen, request)
            response = _accept(conn, request)
            idempotency.remember(conn, client_id, idempotency_key, response)
    return PaymentResult(response.status_code, response.body, replayed=False)


def get_payment(db: Database, payment_id: int) -> Payment:
    """Current state, from the primary (customers act on it, like a balance)."""
    with db.primary.connection() as conn:
        return load(conn, payment_id)


def _shadow_screen(conn: psycopg.Connection, screen: Screen, request: PaymentRequest) -> None:
    """Shadow scoring must never affect a payment: a failure is logged, not raised."""
    try:
        with conn.transaction():  # savepoint: a failed screen leaves nothing behind
            screen(conn, request)
    except Exception as exc:  # noqa: BLE001
        log_event("fraud shadow screen failed", logging.WARNING, error=type(exc).__name__)


def _accept(conn: psycopg.Connection, request: PaymentRequest) -> StoredResponse:
    try:
        with conn.transaction():  # savepoint: a rejection leaves nothing behind
            hold = ledger.place_hold(conn, request.from_account_id, accounts.OUTBOUND_ACCOUNT_ID,
                                     request.amount_cents, f"Payment to {request.beneficiary_id}")
            payment_id = conn.execute(
                "INSERT INTO payments (from_account_id, rail, beneficiary_id, amount_cents,"
                " description, status, hold_transaction_id)"
                " VALUES (%s, %s, %s, %s, %s, 'pending', %s) RETURNING id",
                (request.from_account_id, request.rail, request.beneficiary_id,
                 request.amount_cents, request.description, hold.id),
            ).fetchone()["id"]
            record_step(conn, payment_id, "reserve_funds", "done", f"hold {hold.id}")
            outbox.add(conn, SUBMITTED_TOPIC, {"payment_id": payment_id})
            payment = load(conn, payment_id)
    except REMEMBERED_OUTCOMES as err:
        return StoredResponse(err.status_code, err.to_body())
    return StoredResponse(202, payment.to_body())


# ---------------------------------------------------------------- inbound


def receive_rail_event(db: Database, event: RailEvent) -> bool:
    """Inbound webhook from a rail: queue it, dropping a redelivery of the same event.

    The rail's event id is the deduplication key (the "inbox" check). Returns
    False for a duplicate. The webhook answers quickly; the work happens in
    the worker, so a slow ledger never makes the rail resend.
    """
    with db.primary.connection() as conn, conn.transaction():
        event_id = outbox.add(conn, RAIL_OUTCOME_TOPIC, event.to_dict(),
                              dedupe_key=f"rail:{event.event_id}")
    return event_id is not None


# ---------------------------------------------------------------- saga log


def record_step(conn: psycopg.Connection, payment_id: int, step: str, outcome: str,
                detail: str = "") -> None:
    """Append one line to the payment's saga log (V5). Never updated or deleted."""
    conn.execute(
        "INSERT INTO payment_saga_steps (payment_id, step, outcome, detail)"
        " VALUES (%s, %s, %s, %s)", (payment_id, step, outcome, detail[:500]))


def saga_steps(conn: psycopg.Connection, payment_id: int) -> list[dict]:
    return conn.execute(
        "SELECT step, outcome, detail, created_at FROM payment_saga_steps"
        " WHERE payment_id = %s ORDER BY id", (payment_id,)).fetchall()


# ---------------------------------------------------------------- helpers


def load(conn: psycopg.Connection, payment_id: int, lock: bool = False) -> Payment:
    row = conn.execute(
        "SELECT id, from_account_id, rail, beneficiary_id, amount_cents, currency, description,"
        " status, hold_transaction_id, rail_reference, failure_reason, created_at, updated_at"
        f" FROM payments WHERE id = %s{' FOR UPDATE' if lock else ''}",
        (payment_id,),
    ).fetchone()
    if row is None:
        raise PaymentNotFound(f"payment {payment_id} does not exist")
    return Payment(**row)


def payment_id_from_ref(payment_ref: str) -> int:
    if not payment_ref.startswith("pay_") or not payment_ref[4:].isdigit():
        raise outbox.PoisonEvent(f"not one of our payment references: {payment_ref!r}")
    return int(payment_ref[4:])
