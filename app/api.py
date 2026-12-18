"""HTTP routes. Thin: validate, call a use case, shape the response."""

from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from fastapi.responses import JSONResponse

from app import reads, transfers
from app.db import PRIMARY, Database
from app.errors import MissingIdempotencyKey
from app.observability import log_event
from app.schemas import (
    ACCOUNT_ID_PATTERN, BalanceResponse, HistoryResponse, TransferRequest, TransferResponse,
)
from app.security import require_api_key

_VALID_IDEMPOTENCY_KEY = re.compile(r"^[\x21-\x7e]{1,255}$")  # printable ASCII, no spaces
READ_SOURCE_HEADER = "X-Read-Source"

AccountIdPath = Annotated[str, Path(pattern=ACCOUNT_ID_PATTERN)]
ClientId = Annotated[str, Depends(require_api_key)]

health_router = APIRouter()
api_router = APIRouter(dependencies=[Depends(require_api_key)])


def _db(request: Request) -> Database:
    return request.app.state.db


@health_router.get("/health")
def health(request: Request) -> JSONResponse:
    """Liveness and database reachability. No authentication, no customer data.

    503 only when the primary is down: without a replica the app still works
    (history reads fall back to the primary), so it stays in the load balancer.
    """
    databases = _db(request).ping()
    primary_ok = databases[PRIMARY] == "ok"
    all_ok = all(state in ("ok", "not_configured") for state in databases.values())
    body = {"status": "ok" if all_ok else "degraded",
            "instance": request.app.state.settings.instance_name,
            "databases": databases}
    return JSONResponse(body, status_code=200 if primary_ok else 503)


@api_router.post("/transfers", status_code=201, response_model=TransferResponse)
def post_transfer(
    body: TransferRequest,
    request: Request,
    client_id: ClientId,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """Move money between two accounts, exactly once per Idempotency-Key."""
    key = _require_idempotency_key(idempotency_key)
    result = transfers.create_transfer(_db(request), client_id, key, body)
    log_event("transfer", status=result.status_code, replayed=result.replayed,
              transfer_id=result.body.get("transfer_id"))
    headers = {"Idempotent-Replayed": "true"} if result.replayed else {}
    return JSONResponse(result.body, status_code=result.status_code, headers=headers)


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
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[int | None, Query(ge=1, description="Entry id to page before")] = None,
) -> HistoryResponse:
    result = reads.account_history(_db(request), account_id, limit, before)
    response.headers[READ_SOURCE_HEADER] = result.source
    return result.body


def _require_idempotency_key(value: str | None) -> str:
    if value is None or not _VALID_IDEMPOTENCY_KEY.match(value):
        raise MissingIdempotencyKey(
            "an Idempotency-Key header (1-255 printable characters) is required"
        )
    return value
