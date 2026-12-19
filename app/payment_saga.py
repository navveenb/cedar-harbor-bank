"""The payment saga: one payment, several steps, two services (V5, ADR 0017).

A database transaction cannot span the bank and the rail gateway, which are
now separate services with separate data. A saga replaces it: a sequence of
local steps, each committed on its own, with a compensating action that
undoes an earlier step when a later one fails for good.

    step 1  reserve_funds   (bank)     ledger hold          app/payments.py, at submit
    step 2  send_to_rail    (gateway)  instruction accepted  over HTTP, with timeout + breaker
    step 3a settle          (bank)     capture the hold     when the rail says settled
    step 3b compensate      (bank)     release the hold     when the rail says rejected

Orchestrated, not choreographed: this module decides what happens next, and
every step is written to ``payment_saga_steps`` so anyone can see where a
payment is and why (``python -m app.cli payment-log ID``).

The rule that keeps money safe: **compensate only on a definite "no".** A
timeout is not a "no"; the rail may have paid. On a timeout we ask the rail
(status). If it has the instruction, the saga carries on; if it does not,
sending again is safe because payment_ref is the rail's idempotency key.
Payments stuck in "sent" (a lost webhook) are found by ``reconcile``.
"""

from __future__ import annotations

import logging

from app import ledger, outbox, payments
from app.db import Database
from app.observability import log_event
from app.rails import SETTLED, RailAck, RailOutcomeUnknown, RailRequestInvalid, RailUnavailable

RESERVE, SEND, SETTLE, COMPENSATE = "reserve_funds", "send_to_rail", "settle", "compensate_release_funds"


record_step = payments.record_step  # the saga log is part of the payment's record


def send_to_rail(db: Database, rail, event: outbox.Event) -> None:
    """Step 2, consumer of payment.submitted. Runs outside any database transaction."""
    with db.primary.connection() as conn:
        payment = payments.load(conn, event.payload["payment_id"])
    if payment.status != "pending":
        return  # already sent or finished: a duplicate delivery
    try:
        ack = rail.submit(payment.payment_ref, payment.rail, payment.beneficiary_id,
                          payment.amount_cents)
        detail = f"accepted as {ack.rail_reference}"
    except RailOutcomeUnknown as exc:
        _log_attempt(db, payment.id, "outcome_unknown", str(exc))
        ack = _ask_the_rail(db, rail, payment)  # raises to retry later if still unknown
        detail = f"found at the rail as {ack.rail_reference} after a timeout"
    except RailUnavailable as exc:
        _log_attempt(db, payment.id, "unavailable", str(exc))
        raise  # not accepted: the worker retries with backoff
    except RailRequestInvalid as exc:
        _log_attempt(db, payment.id, "invalid", str(exc))
        raise outbox.PoisonEvent(str(exc)) from exc  # retrying cannot help: dead-letter it
    with db.primary.connection() as conn, conn.transaction():
        if outbox.consume_once(conn, "send_to_rail", event.event_id):
            conn.execute(
                "UPDATE payments SET status = 'sent', rail_reference = %s, updated_at = now()"
                " WHERE id = %s AND status = 'pending'", (ack.rail_reference, payment.id))
            record_step(conn, payment.id, SEND, "accepted", detail)


def apply_rail_outcome(db: Database, event: outbox.Event) -> None:
    """Step 3, consumer of rail.outcome: settle, or compensate. Exactly once.

    Three guards, each enough on its own for one kind of duplicate:
    * consume_once: the same outbox event delivered twice;
    * the status check under a row lock: two different events about the same
      payment (the rail sent "settled" twice with different ids);
    * the ledger: a hold can be captured or released only once (unique index).
    """
    outcome = event.payload
    payment_id = payments.payment_id_from_ref(outcome["payment_ref"])
    with db.primary.connection() as conn, conn.transaction():
        if not outbox.consume_once(conn, "apply_rail_outcome", event.event_id):
            return
        payment = payments.load(conn, payment_id, lock=True)
        if payment.status in payments.FINAL_STATES:
            return  # already settled or failed: nothing to change
        if outcome["outcome"] == SETTLED:
            ledger.capture_hold(conn, payment.hold_transaction_id)
            new_status, reason = "settled", None
            record_step(conn, payment.id, SETTLE, "done", "hold captured")
        else:
            # The compensating action for step 1: the rail said a definite no.
            ledger.release_hold(conn, payment.hold_transaction_id)
            new_status, reason = "failed", outcome.get("reason") or "rejected by rail"
            record_step(conn, payment.id, COMPENSATE, "done", f"hold released: {reason}")
        conn.execute(
            "UPDATE payments SET status = %s, failure_reason = %s,"
            " rail_reference = COALESCE(rail_reference, %s), updated_at = now() WHERE id = %s",
            (new_status, reason, outcome["rail_reference"], payment.id))


def reconcile(db: Database, rail, older_than_s: float = 60.0, limit: int = 100) -> int:
    """Find payments the rail accepted but whose outcome never reached us.

    Webhooks get lost. For each payment stuck in "sent", ask the rail; a known
    outcome is queued exactly like a webhook (same event id, so if the webhook
    does arrive later it is dropped as a duplicate). Returns how many were found.
    """
    with db.primary.connection() as conn:
        stuck = conn.execute(
            "SELECT id FROM payments WHERE status = 'sent'"
            " AND updated_at < now() - make_interval(secs => %s) ORDER BY id LIMIT %s",
            (older_than_s, limit)).fetchall()
    found = 0
    for row in stuck:
        payment_ref = f"pay_{row['id']}"
        try:
            outcome = rail.status(payment_ref)
        except (RailUnavailable, RailOutcomeUnknown) as exc:
            log_event("reconcile skipped", logging.WARNING, payment_ref=payment_ref, error=str(exc))
            continue
        if outcome is not None and payments.receive_rail_event(db, outcome):
            found += 1
    return found


def _ask_the_rail(db: Database, rail, payment: payments.Payment) -> RailAck:
    """After a timeout: does the rail have our instruction?"""
    try:
        known = rail.status(payment.payment_ref)
    except (RailUnavailable, RailOutcomeUnknown) as exc:
        raise RailUnavailable(f"outcome still unknown, will ask again: {exc}") from exc
    if known is None:
        raise RailUnavailable("the rail never received it; sending again is safe")
    payments.receive_rail_event(db, known)  # queue the outcome now; a later webhook is a duplicate
    return RailAck(known.rail_reference)


def _log_attempt(db: Database, payment_id: int, outcome: str, detail: str) -> None:
    with db.primary.connection() as conn:
        record_step(conn, payment_id, SEND, outcome, detail)
