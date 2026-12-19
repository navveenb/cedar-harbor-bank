"""Payments module: money to payees at other banks, over a payment rail (V4).

The flow, asynchronous from the customer's point of view:

1. ``submit_payment`` (POST /payments) runs ONE database transaction:
   idempotency key, a ledger hold for the amount (money reserved, not moved),
   the payment row, and a ``payment.submitted`` event in the outbox. It
   answers 202 Accepted: "we have it", not "it has arrived".
2. A worker takes the event and calls the rail (``send_to_rail``).
3. The rail reports the outcome as an event (``receive_rail_event``), which
   goes through the same outbox.
4. ``apply_rail_outcome`` captures the hold (settled) or releases it
   (rejected). Only the ledger module writes ledger entries (course ADR-006).

Every step is safe to run twice: the outbox delivers at least once, and rails
deliver their webhooks at least once.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import psycopg

from app import accounts, idempotency, ledger, outbox
from app.db import Database
from app.errors import REMEMBERED_OUTCOMES, PaymentNotFound, QueueBusy
from app.idempotency import StoredResponse
from app.rails import SETTLED, RailEvent
from app.schemas import PaymentRequest

SUBMITTED_TOPIC = "payment.submitted"
RAIL_OUTCOME_TOPIC = "rail.outcome"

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
                   request: PaymentRequest, max_queue_depth: int) -> PaymentResult:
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
            response = _accept(conn, request)
            idempotency.remember(conn, client_id, idempotency_key, response)
    return PaymentResult(response.status_code, response.body, replayed=False)


def get_payment(db: Database, payment_id: int) -> Payment:
    """Current state, from the primary (customers act on it, like a balance)."""
    with db.primary.connection() as conn:
        return _load(conn, payment_id)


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
            outbox.add(conn, SUBMITTED_TOPIC, {"payment_id": payment_id})
            payment = _load(conn, payment_id)
    except REMEMBERED_OUTCOMES as err:
        return StoredResponse(err.status_code, err.to_body())
    return StoredResponse(202, payment.to_body())


# ---------------------------------------------------------------- worker side


def send_to_rail(db: Database, rail, event: outbox.Event) -> None:
    """Consumer of payment.submitted: hand the instruction to the rail.

    The rail call happens outside any database transaction (never hold locks
    while waiting on a partner). If we crash after the rail accepted but
    before we record it, the event is delivered again and we call the rail
    again with the same payment_ref: the rail's idempotency makes that safe.
    """
    with db.primary.connection() as conn:
        payment = _load(conn, event.payload["payment_id"])
    if payment.status != "pending":
        return  # already sent or finished: a duplicate delivery
    ack = rail.submit(payment.payment_ref, payment.rail, payment.beneficiary_id,
                      payment.amount_cents)  # RailUnavailable -> the worker retries later
    with db.primary.connection() as conn, conn.transaction():
        if outbox.consume_once(conn, "send_to_rail", event.event_id):
            conn.execute(
                "UPDATE payments SET status = 'sent', rail_reference = %s, updated_at = now()"
                " WHERE id = %s AND status = 'pending'", (ack.rail_reference, payment.id))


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


def apply_rail_outcome(db: Database, event: outbox.Event) -> None:
    """Consumer of rail.outcome: capture or release the hold, exactly once.

    Three guards, each enough on its own for one kind of duplicate:
    * consume_once: the same outbox event delivered twice;
    * the status check under a row lock: two different events about the same
      payment (the rail sent "settled" twice with different ids);
    * the ledger: a hold can be captured or released only once (unique index).
    """
    outcome = event.payload
    payment_id = _payment_id_from_ref(outcome["payment_ref"])
    with db.primary.connection() as conn, conn.transaction():
        if not outbox.consume_once(conn, "apply_rail_outcome", event.event_id):
            return
        payment = _load(conn, payment_id, lock=True)
        if payment.status in FINAL_STATES:
            return  # already settled or failed: nothing to change
        if outcome["outcome"] == SETTLED:
            ledger.capture_hold(conn, payment.hold_transaction_id)
            new_status, reason = "settled", None
        else:
            ledger.release_hold(conn, payment.hold_transaction_id)
            new_status, reason = "failed", outcome.get("reason") or "rejected by rail"
        conn.execute(
            "UPDATE payments SET status = %s, failure_reason = %s,"
            " rail_reference = COALESCE(rail_reference, %s), updated_at = now() WHERE id = %s",
            (new_status, reason, outcome["rail_reference"], payment.id))


# ---------------------------------------------------------------- helpers


def _load(conn: psycopg.Connection, payment_id: int, lock: bool = False) -> Payment:
    row = conn.execute(
        "SELECT id, from_account_id, rail, beneficiary_id, amount_cents, currency, description,"
        " status, hold_transaction_id, rail_reference, failure_reason, created_at, updated_at"
        f" FROM payments WHERE id = %s{' FOR UPDATE' if lock else ''}",
        (payment_id,),
    ).fetchone()
    if row is None:
        raise PaymentNotFound(f"payment {payment_id} does not exist")
    return Payment(**row)


def _payment_id_from_ref(payment_ref: str) -> int:
    if not payment_ref.startswith("pay_") or not payment_ref[4:].isdigit():
        raise outbox.PoisonEvent(f"not one of our payment references: {payment_ref!r}")
    return int(payment_ref[4:])
