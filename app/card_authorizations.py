"""Debit card authorisations (V6, Part 20): fraud screening, then a ledger hold.

A MOCK card network asks "may this card pay $X at merchant M?". One database
transaction holds the idempotency key, the fraud decision (rules, with one
model score) and, when approved, a ledger hold. The card network gets an
answer either way, so declines are answers too (201), remembered under the
Idempotency-Key like any other.

Fraud screening reads and scores; it never writes ledger entries. The hold is
placed here, through the ledger module (course ADR-006), only after the rules
said approve.
"""

from __future__ import annotations

from dataclasses import dataclass

from app import accounts, idempotency, ledger
from app.ai import fraud
from app.ai.gateway import AIGateway
from app.db import Database
from app.errors import InsufficientFunds
from app.idempotency import StoredResponse

DECLINE_CODES = {fraud.DECLINE: "suspected_fraud", fraud.REVIEW: "confirm_in_app"}


@dataclass(frozen=True)
class CardAuthorization:
    account_id: str
    merchant_id: str
    amount_cents: int
    channel: str        # chip, contactless or online
    location: str


@dataclass(frozen=True)
class AuthorizationResult:
    status_code: int
    body: dict
    replayed: bool


def authorize(db: Database, gateway: AIGateway, client_id: str, idempotency_key: str,
              request: CardAuthorization,
              feature_max_age_s: int = fraud.DEFAULT_FEATURE_MAX_AGE_S) -> AuthorizationResult:
    request_hash = idempotency.fingerprint({"operation": "card_authorization", **request.__dict__})
    with db.primary.connection() as conn, conn.transaction():
        stored = idempotency.claim(conn, client_id, idempotency_key, request_hash)
        if stored is not None:
            return AuthorizationResult(stored.status_code, stored.body, replayed=True)
        accounts.get_account(conn, request.account_id)  # 404 for an unknown account
        decision = fraud.screen_card(conn, gateway, request.account_id, request.merchant_id,
                                     request.amount_cents, request.channel, feature_max_age_s)
        decision_id = fraud.record(conn, decision, "card_authorization", request.account_id,
                                   request.amount_cents, request.merchant_id)
        code = "declined_by_rule" if decision.decided_by == "hard_rule" else \
            DECLINE_CODES.get(decision.outcome)
        status, hold_id = "declined", None
        if decision.outcome == fraud.APPROVE:
            try:
                with conn.transaction():  # savepoint: no money, no hold
                    hold = ledger.place_hold(conn, request.account_id, accounts.MERCHANT_ACCOUNT_ID,
                                             request.amount_cents,
                                             f"Card payment at {request.merchant_id}")
                status, hold_id = "approved", hold.id
            except InsufficientFunds:
                code = "insufficient_funds"
        auth_id = conn.execute(
            "INSERT INTO card_authorizations (account_id, merchant_id, amount_cents, channel,"
            " location, status, decline_code, fraud_decision_id, hold_transaction_id)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (request.account_id, request.merchant_id, request.amount_cents, request.channel,
             request.location, status, code, decision_id, hold_id)).fetchone()["id"]
        body = {"id": f"auth_{auth_id}", "status": status, "decline_code": code,
                "account_id": request.account_id, "merchant_id": request.merchant_id,
                "amount": {"value_cents": request.amount_cents, "currency": "USD"},
                "hold_transaction_id": hold_id,
                # Internal API: a card network would see only the status and the code.
                "fraud": {"decision_id": decision_id, "outcome": decision.outcome,
                          "decided_by": decision.decided_by, "score": decision.score,
                          "model_version": decision.model_version, "reasons": decision.reasons}}
        idempotency.remember(conn, client_id, idempotency_key, StoredResponse(201, body))
    return AuthorizationResult(201, body, replayed=False)
