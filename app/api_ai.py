"""HTTP routes for the AI use cases (V6, Parts 19 to 23), under /v2.

New endpoints go into the current API version; /v1 stays frozen (ADR 0017).
Every model behind these routes is SIMULATED. Thin, like the other routes:
validate, call a use case, shape the answer.
"""

from __future__ import annotations

import threading
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app import card_authorizations
from app.ai import disputes, gateway as ai_gateway, kyc, support
from app.api import ClientId, require_idempotency_key
from app.api_v2 import Money
from app.errors import BankError
from app.schemas import AccountId
from app.security import require_api_key

router = APIRouter(dependencies=[Depends(require_api_key)])
_support_lock = threading.Lock()

MerchantId = Annotated[str, StringConstraints(pattern=r"^mrc_[a-z0-9_]{1,40}$")]
ShortText = Annotated[str, StringConstraints(min_length=1, max_length=1000,
                                             pattern=r"^[^\x00-\x08\x0b-\x1f\x7f]*$")]


class NotFound(BankError):
    code = "not_found"
    status_code = 404


class Rejected(BankError):
    code = "invalid_request"
    status_code = 422


# ---------------------------------------------------------------- Part 20: card authorisations


class CardAuthorizationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: AccountId
    merchant_id: MerchantId
    amount: Money
    channel: Literal["chip", "contactless", "online"]
    location: Annotated[str, StringConstraints(min_length=2, max_length=60)]


@router.post("/card-authorizations", status_code=201)
def post_card_authorization(
    body: CardAuthorizationRequest, request: Request, client_id: ClientId,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """MOCK card network: may this debit card pay? Fraud rules decide, with one model score."""
    key = require_idempotency_key(idempotency_key)
    state = request.app.state
    result = card_authorizations.authorize(
        state.db, state.gateway, client_id, key,
        card_authorizations.CardAuthorization(body.account_id, body.merchant_id,
                                              body.amount.value_cents, body.channel, body.location),
        state.settings.fraud_feature_max_age_s)
    headers = {"Idempotent-Replayed": "true"} if result.replayed else {}
    return JSONResponse(result.body, status_code=result.status_code, headers=headers)


# ---------------------------------------------------------------- Part 21: KYC


class Applicant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: Annotated[str, StringConstraints(min_length=2, max_length=80)]
    date_of_birth: date
    address: Annotated[str, StringConstraints(min_length=5, max_length=120)]


class KycApplicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    applicant: Applicant
    document_text: Annotated[str, StringConstraints(min_length=10, max_length=4000)] = Field(
        description="SYNTHETIC identity document, as text (what OCR of a scan would give)")


@router.post("/kyc/applications", status_code=201)
def post_kyc_application(body: KycApplicationRequest, request: Request) -> JSONResponse:
    state = request.app.state
    applicant = kyc.Applicant(body.applicant.full_name, body.applicant.date_of_birth,
                              body.applicant.address)
    with state.db.primary.connection() as conn, conn.transaction():
        result = kyc.submit_application(conn, state.gateway, applicant, body.document_text,
                                        state.settings.kyc_ai_mode)
    return JSONResponse(_kyc_body(result), status_code=201)


@router.get("/kyc/applications/{application_ref}")
def get_kyc_application(application_ref: Annotated[str, Path(pattern=r"^kyc_[0-9]{1,18}$")],
                        request: Request) -> dict:
    with request.app.state.db.primary.connection() as conn:
        try:
            return _kyc_body(kyc.load(conn, int(application_ref[4:])))
        except kyc.KycError as exc:
            raise NotFound(str(exc)) from None


def _kyc_body(row: dict) -> dict:
    extraction = row["extraction"] or {}
    return {"id": f"kyc_{row['id']}", "status": row["status"], "decided_by": row["decided_by"],
            "reasons": row["reasons"], "mode": row["mode"],
            "read_by_model": extraction.get("model")}


# ---------------------------------------------------------------- Part 22: support assistant


class SupportQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: Annotated[str, StringConstraints(min_length=3, max_length=500)]


@router.post("/support/questions")
def post_support_question(
    body: SupportQuestion, request: Request,
    customer_id: Annotated[str | None, Header(alias="X-Demo-Customer-ID",
                                              pattern=r"^cus_[a-z0-9_]{1,40}$")] = None,
) -> dict:
    """DEMO ONLY: the customer comes from a header. A real bank takes it from the
    signed-in session, never from anything the caller can type."""
    state = request.app.state
    with _support_lock:
        if getattr(state, "support", None) is None:
            state.support = support.SupportAssistant(state.gateway)
    with state.db.primary.connection() as conn, conn.transaction():
        return state.support.ask(conn, support.Asker(customer_id=customer_id), body.question)


# ---------------------------------------------------------------- Part 23: disputes


class DisputeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: AccountId
    authorization_id: Annotated[str, StringConstraints(pattern=r"^auth_[0-9]{1,18}$")]
    statement: ShortText


@router.post("/disputes", status_code=202)
def post_dispute(body: DisputeRequest, request: Request) -> JSONResponse:
    """Open a case: rules set the deadlines now; the worker's agent prepares the file."""
    with request.app.state.db.primary.connection() as conn, conn.transaction():
        try:
            case_id = disputes.open_case(conn, body.account_id, int(body.authorization_id[5:]),
                                         body.statement)
        except disputes.DisputeError as exc:
            raise Rejected(str(exc)) from None
        return JSONResponse(_dispute_body(disputes.load(conn, case_id)), status_code=202)


@router.get("/disputes/{case_ref}")
def get_dispute(case_ref: Annotated[str, Path(pattern=r"^dsp_[0-9]{1,18}$")],
                request: Request) -> dict:
    with request.app.state.db.primary.connection() as conn:
        try:
            return _dispute_body(disputes.load(conn, int(case_ref[4:])))
        except disputes.DisputeError as exc:
            raise NotFound(str(exc)) from None


def _dispute_body(case: dict) -> dict:
    return {"id": f"dsp_{case['id']}", "status": case["status"],
            "account_id": case["account_id"], "authorization_id": f"auth_{case['authorization_id']}",
            "provisional_credit_due": case["provisional_credit_due"].isoformat(),
            "investigation_due": case["investigation_due"].isoformat(),
            "deadline_rule": case["deadline_rule"], "case_file": case["case_file"],
            "decided_by": case["decided_by"], "decision": case["decision"]}


# ---------------------------------------------------------------- Part 19: the AI bill


@router.get("/ai/usage")
def get_ai_usage(request: Request) -> dict:
    """Calls, outcomes, tokens, simulated cost and energy per use case and model, last 24 h."""
    with request.app.state.db.primary.connection() as conn:
        return {"since_hours": 24, "simulated": True, "rows": ai_gateway.call_summary(conn)}
