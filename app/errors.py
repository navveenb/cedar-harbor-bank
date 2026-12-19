"""Domain errors. Each carries a stable code and the HTTP status the API uses."""

from __future__ import annotations


class BankError(Exception):
    """Base class for errors the API turns into a JSON error response."""

    code = "bank_error"
    status_code = 400
    headers: dict[str, str] = {}

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def to_body(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}


class AccountNotFound(BankError):
    code = "account_not_found"
    status_code = 404


class UnknownAccountInTransfer(BankError):
    code = "unknown_account"
    status_code = 422


class InsufficientFunds(BankError):
    code = "insufficient_funds"
    status_code = 422


class CurrencyMismatch(BankError):
    code = "currency_mismatch"
    status_code = 422


class LedgerRuleViolation(BankError):
    """A request that would break a ledger rule (for example a double reversal)."""

    code = "ledger_rule_violation"
    status_code = 422


class IdempotencyKeyReused(BankError):
    """The same Idempotency-Key was sent with a different request body."""

    code = "idempotency_key_reused"
    status_code = 422


class PaymentNotFound(BankError):
    code = "payment_not_found"
    status_code = 404


class QueueBusy(BankError):
    """Backpressure (V4): the payment queue is too deep; nothing was reserved."""

    code = "payments_busy"
    status_code = 503
    headers = {"Retry-After": "5"}


class WebhookRejected(BankError):
    code = "webhook_rejected"
    status_code = 401


class InvalidPeriod(BankError):
    code = "invalid_period"
    status_code = 422


class MissingIdempotencyKey(BankError):
    code = "idempotency_key_required"
    status_code = 400


# Business outcomes that are remembered under an idempotency key, so a retry
# gets the same answer. Infrastructure failures are not remembered.
REMEMBERED_OUTCOMES = (UnknownAccountInTransfer, InsufficientFunds, CurrencyMismatch)


class Unauthorized(BankError):
    code = "unauthorized"
    status_code = 401
