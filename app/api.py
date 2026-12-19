"""HTTP routes. Thin: validate, call a use case, shape the response."""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, Path, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app import payments, reads, transfers
from app.ai import fraud
from app.cache import Cache
from app.db import PRIMARY, Database
from app.errors import InvalidPeriod, MissingIdempotencyKey, WebhookRejected
from app.observability import log_event
from app.schemas import (
    ACCOUNT_ID_PATTERN, BalanceResponse, HistoryResponse, PaymentRequest, PaymentResponse,
    TransferRequest, TransferResponse,
)
from app.rails import RailEvent
from app.security import require_api_key, valid_webhook_signature

_VALID_IDEMPOTENCY_KEY = re.compile(r"^[\x21-\x7e]{1,255}$")  # printable ASCII, no spaces
READ_SOURCE_HEADER = "X-Read-Source"
CACHE_HEADER = "X-Cache"  # hit, miss or off: watch caching work (V3)
# Rows per history page when the client does not say. /v1 keeps 50, its frozen
# contract. The spec's budget is 20 (Part 5, green coding: send what the screen
# shows), so /v2 uses 20 (V8). Either takes ?limit= up to 200.
HISTORY_DEFAULT_LIMIT_V1 = 50
HISTORY_DEFAULT_LIMIT_V2 = 20
HISTORY_MAX_LIMIT = 200

AccountIdPath = Annotated[str, Path(pattern=ACCOUNT_ID_PATTERN)]
ClientId = Annotated[str, Depends(require_api_key)]

health_router = APIRouter()
api_router = APIRouter(dependencies=[Depends(require_api_key)])
# Partner webhooks authenticate with a signature, not the client API key (V5).
webhook_router = APIRouter()

# Paths served without a version prefix are the V1-V4 contract: kept working,
# marked deprecated, and pointing at their /v1 successor (V5, ADR 0017).
VERSIONED_PREFIXES = ("/v1/", "/v2/", "/health", "/docs", "/openapi.json", "/redoc",
                      "/metrics", "/ops/")


def install_deprecation_headers(app: FastAPI) -> None:
    @app.middleware("http")
    async def deprecation_headers(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if not path.startswith(VERSIONED_PREFIXES):
            response.headers["Deprecation"] = "true"
            response.headers["Link"] = f'</v1{path}>; rel="successor-version"'
        return response


def _db(request: Request) -> Database:
    return request.app.state.db


def _cache(request: Request) -> Cache:
    return request.app.state.cache


@health_router.get("/health")
def health(request: Request) -> JSONResponse:
    """Liveness and database reachability. No authentication, no customer data.

    503 only when the primary is down: without a replica the app still works
    (history reads fall back to the primary), so it stays in the load balancer.
    The same holds for the cache: without it, reads simply go to the database.
    """
    databases = _db(request).ping()
    cache = _cache(request).ping()
    primary_ok = databases[PRIMARY] == "ok"
    all_ok = all(state in ("ok", "not_configured") for state in [*databases.values(), cache])
    body = {"status": "ok" if all_ok else "degraded",
            "instance": request.app.state.settings.instance_name,
            "release": request.app.state.settings.release,
            "databases": databases,
            "cache": cache}
    router = getattr(request.app.state, "router", None)
    if router is not None:  # V7: which region writes, under which epoch
        try:
            region, _, token = router.current()
            body["writer"] = {"region": region, "epoch": token.epoch}
        except Exception as exc:  # noqa: BLE001 - e.g. a failover in progress
            body["writer"] = {"region": None, "reason": str(exc)}
    return JSONResponse(body, status_code=200 if primary_ok else 503)


@api_router.post("/transfers", status_code=201, response_model=TransferResponse)
def post_transfer(
    body: TransferRequest,
    request: Request,
    client_id: ClientId,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """Move money between two accounts, exactly once per Idempotency-Key."""
    key = require_idempotency_key(idempotency_key)
    result = transfers.create_transfer(_db(request), client_id, key, body, cache=_cache(request),
                                       faults=request.app.state.settings.faults())
    log_event("transfer", status=result.status_code, replayed=result.replayed,
              transfer_id=result.body.get("transfer_id"))
    headers = {"Idempotent-Replayed": "true"} if result.replayed else {}
    return JSONResponse(result.body, status_code=result.status_code, headers=headers)


@api_router.post("/payments", status_code=202, response_model=PaymentResponse)
def post_payment(
    body: PaymentRequest,
    request: Request,
    client_id: ClientId,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """Pay a payee at another bank over a (mock) rail. Asynchronous (V4).

    202 Accepted means the money is reserved and the payment is queued, not
    that it has arrived. Poll GET /payments/{id} for the outcome.
    """
    key = require_idempotency_key(idempotency_key)
    result = payments.submit_payment(_db(request), client_id, key, body,
                                     request.app.state.settings.queue_max_depth,
                                     screen=payment_screen(request))
    log_event("payment", status=result.status_code, replayed=result.replayed,
              payment_id=result.body.get("payment_id"))
    headers = {"Idempotent-Replayed": "true"} if result.replayed else {}
    return JSONResponse(result.body, status_code=result.status_code, headers=headers)


@api_router.get("/payments/{payment_id}", response_model=PaymentResponse)
def get_payment(payment_id: Annotated[int, Path(ge=1)], request: Request) -> dict:
    return payments.get_payment(_db(request), payment_id).to_body()


@api_router.get("/accounts/{account_id}/balance", response_model=BalanceResponse)
def get_balance(account_id: AccountIdPath, request: Request, response: Response) -> BalanceResponse:
    result = reads.account_balance(_db(request), account_id)
    response.headers[READ_SOURCE_HEADER] = result.source
    return result.body


@api_router.get("/accounts/{account_id}/transactions", response_model=HistoryResponse)
def get_transactions(
    account_id: AccountIdPath,
    request: Request,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=HISTORY_MAX_LIMIT)] = HISTORY_DEFAULT_LIMIT_V1,
    before: Annotated[int | None, Query(ge=1, description="Entry id to page before")] = None,
    from_date: Annotated[date | None, Query(description="First day (UTC) of a statement period")] = None,
    to_date: Annotated[date | None, Query(description="Last day (UTC) of a statement period")] = None,
) -> HistoryResponse:
    return history_page(request, response, account_id, limit, before, from_date, to_date)


def history_page(request: Request, response: Response, account_id: str, limit: int,
                 before: int | None, from_date: date | None, to_date: date | None) -> HistoryResponse:
    """One page of history, shared by /v1 and /v2 (they differ only in the default limit)."""
    if "history_errors" in request.app.state.settings.faults():
        raise RuntimeError("SIMULATED bug in this release: history fails (CHB_RELEASE_FAULTS)")
    if from_date and to_date and from_date > to_date:
        raise InvalidPeriod("from_date must be on or before to_date")
    cache = _cache(request)
    result = reads.account_history(_db(request), account_id, limit, before,
                                   from_date, to_date, cache=cache)
    response.headers[READ_SOURCE_HEADER] = result.source
    response.headers[CACHE_HEADER] = ("off" if cache.name == "none"
                                      else "hit" if result.source == reads.CACHE else "miss")
    return result.body



@webhook_router.post("/webhooks/payment-rail")
async def rail_webhook(request: Request) -> JSONResponse:
    """The rail gateway reports a payment outcome (V5). Signed, may arrive twice.

    Answers fast: the event is only queued here; the worker applies it. A
    duplicate is acknowledged with 200 too, otherwise the sender keeps retrying.
    """
    secret = request.app.state.settings.rail_webhook_secret
    body = await request.body()
    if not secret or not valid_webhook_signature(secret, body,
                                                 request.headers.get("X-Rail-Signature")):
        raise WebhookRejected("missing or invalid X-Rail-Signature")
    try:
        event = RailEvent(**_rail_event_fields(json.loads(body)))
    except (ValueError, TypeError, ValidationError):
        return JSONResponse({"error": {"code": "invalid_event", "message": "malformed event"}},
                            status_code=400)
    accepted = await run_in_threadpool(payments.receive_rail_event, _db(request), event)
    return JSONResponse({"accepted": accepted, "duplicate": not accepted})


def _rail_event_fields(data: dict) -> dict:
    fields = ("event_id", "payment_ref", "rail_reference", "outcome", "reason")
    if not isinstance(data, dict) or not all(isinstance(data.get(f, ""), str) for f in fields):
        raise ValueError("malformed")
    if data.get("outcome") not in ("settled", "rejected"):
        raise ValueError("unknown outcome")
    return {f: data.get(f, "") for f in fields}


def payment_screen(request: Request) -> payments.Screen | None:
    """V6: score payments in SHADOW mode (recorded, never acted on), unless switched off."""
    settings, gateway = request.app.state.settings, request.app.state.gateway
    if settings.fraud_payments_mode != "shadow":
        return None

    def screen(conn, payment: PaymentRequest) -> None:
        decision = fraud.shadow_screen_payment(conn, gateway, payment.from_account_id,
                                               payment.beneficiary_id, payment.amount_cents,
                                               settings.fraud_feature_max_age_s)
        fraud.record(conn, decision, "payment", payment.from_account_id, payment.amount_cents,
                     payment.beneficiary_id)
    return screen


def require_idempotency_key(value: str | None) -> str:
    if value is None or not _VALID_IDEMPOTENCY_KEY.match(value):
        raise MissingIdempotencyKey(
            "an Idempotency-Key header (1-255 printable characters) is required"
        )
    return value
