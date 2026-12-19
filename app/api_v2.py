"""API version 2 (V5, Part 17): payments with money as an amount plus currency.

Why a v2 at all? v1 sends ``amount_cents`` with an implied USD. Course ADR-005
says money is whole cents **with its currency**, and open banking partners
expect payments to name their currency. Making ``currency`` required in v1
would break every v1 client, so v2 is a new contract and v1 stays exactly as
it was (tests/test_api_versions.py pins v1's shape).

Both versions are thin adapters over the same use case (app/payments.py):
one payment, two representations. A payment created through v2 can be read
through v1, and the other way round.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app import payments
from app.api import (
    HISTORY_DEFAULT_LIMIT_V2, HISTORY_MAX_LIMIT, AccountIdPath, ClientId, history_page,
    payment_screen, require_idempotency_key,
)
from app.schemas import (
    AccountId, BeneficiaryId, Description, HistoryResponse, PaymentRequest, PositiveCents,
)
from app.security import require_api_key

router = APIRouter(dependencies=[Depends(require_api_key)])


class Money(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value_cents: PositiveCents
    currency: Literal["USD"]  # the simulator holds USD only; the contract is ready for more


class Payee(BaseModel):
    model_config = ConfigDict(extra="forbid")

    beneficiary_id: BeneficiaryId
    rail: Literal["ach", "rtp", "fednow"]


class PaymentRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_account_id: AccountId
    amount: Money
    payee: Payee
    description: Description = ""


class SagaStep(BaseModel):
    step: str
    outcome: str
    detail: str
    at: datetime


class PaymentV2(BaseModel):
    id: str                      # "pay_123": an opaque string, so ids can change form later
    status: str
    from_account_id: str
    amount: Money
    payee: Payee
    description: str
    rail_reference: str | None
    failure_reason: str | None
    created_at: datetime
    updated_at: datetime
    steps: list[SagaStep] | None = None  # the saga log, on GET only


@router.post("/payments", status_code=202, response_model=PaymentV2)
def post_payment_v2(
    body: PaymentRequestV2,
    request: Request,
    client_id: ClientId,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    key = require_idempotency_key(idempotency_key)
    internal = PaymentRequest(from_account_id=body.from_account_id, rail=body.payee.rail,
                              beneficiary_id=body.payee.beneficiary_id,
                              amount_cents=body.amount.value_cents, description=body.description)
    result = payments.submit_payment(request.app.state.db, client_id, key, internal,
                                     request.app.state.settings.queue_max_depth,
                                     screen=payment_screen(request))
    content = to_v2(result.body) if result.status_code == 202 else result.body
    headers = {"Idempotent-Replayed": "true"} if result.replayed else {}
    return JSONResponse(content, status_code=result.status_code, headers=headers)


@router.get("/payments/{payment_ref}", response_model=PaymentV2)
def get_payment_v2(payment_ref: Annotated[str, Path(pattern=r"^pay_[0-9]{1,18}$")],
                   request: Request) -> dict:
    db = request.app.state.db
    with db.primary.connection() as conn:
        payment = payments.load(conn, payments.payment_id_from_ref(payment_ref))
        steps = [{"step": s["step"], "outcome": s["outcome"], "detail": s["detail"],
                  "at": s["created_at"]} for s in payments.saga_steps(conn, payment.id)]
    return to_v2(payment.to_body()) | {"steps": steps}


def to_v2(v1: dict) -> dict:
    """Render a v1 payment body in the v2 shape (one payment, two representations)."""
    return {
        "id": f"pay_{v1['payment_id']}", "status": v1["status"],
        "from_account_id": v1["from_account_id"],
        "amount": {"value_cents": v1["amount_cents"], "currency": v1["currency"]},
        "payee": {"beneficiary_id": v1["beneficiary_id"], "rail": v1["rail"]},
        "description": v1["description"], "rail_reference": v1["rail_reference"],
        "failure_reason": v1["failure_reason"],
        "created_at": v1["created_at"], "updated_at": v1["updated_at"],
    }


@router.get("/accounts/{account_id}/transactions", response_model=HistoryResponse)
def get_transactions_v2(
    account_id: AccountIdPath,
    request: Request,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=HISTORY_MAX_LIMIT)] = HISTORY_DEFAULT_LIMIT_V2,
    before: Annotated[int | None, Query(ge=1, description="Entry id to page before")] = None,
    from_date: Annotated[date | None, Query(description="First day (UTC) of a statement period")] = None,
    to_date: Annotated[date | None, Query(description="Last day (UTC) of a statement period")] = None,
) -> HistoryResponse:
    """V8: history in v2 sends 20 rows unless asked for more (the spec's data budget).

    The same use case as /v1 (app/reads.py), the same caching and read
    routing; /v1 keeps its default of 50 because changing it would break v1
    clients that page by counting rows.
    """
    return history_page(request, response, account_id, limit, before, from_date, to_date)
