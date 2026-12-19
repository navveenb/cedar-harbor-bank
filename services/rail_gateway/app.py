"""Rail gateway service. Run with:

    CHB_RAIL_DATABASE_URL=... CHB_RAIL_GATEWAY_KEY=... CHB_RAIL_WEBHOOK_SECRET=... \\
    CHB_BANK_WEBHOOK_URL=http://127.0.0.1:8000 \\
    uvicorn services.rail_gateway.app:create_gateway_app --factory --port 8100

API, version 1 (the bank's worker is its only client):

    POST /v1/rail-payments              accept a payment instruction (idempotent on payment_ref)
    GET  /v1/rail-payments/{ref}        what the rail knows: used after a timeout
    PUT  /v1/chaos                      SIMULATOR ONLY: make the network slow, failing,
                                        duplicating, or lose its webhooks
    GET  /health

After accepting an instruction, the gateway reports the outcome to the bank's
webhook, signed with HMAC-SHA256, like a payment partner would. Webhooks are
delivered at least once (a duplicating network sends them twice) and can be
lost; the bank reconciles through GET /v1/rail-payments/{ref}.

This module imports nothing from the bank's ``app`` package. V7: it uses the
shared ``telemetry`` library (a platform library, not the bank's code): each
request is a server span joined to the caller's trace through the W3C
``traceparent`` header, and each webhook carries the trace back to the bank.
Spans go to CHB_TRACES_PATH (JSON lines) when it is set.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import random
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Annotated, Callable, Literal

import httpx
import psycopg
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from telemetry import tracing

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SIGNATURE_HEADER = "X-Rail-Signature"
logger = logging.getLogger("rail_gateway")

Deliver = Callable[[bytes, dict[str, str]], None]  # (body, headers) -> raises on failure


@dataclass
class Chaos:
    """How badly the MOCK network behaves right now. Changeable at runtime."""

    latency_ms: int = 0            # extra time before answering an accepted instruction
    failure_rate: float = 0.0      # share of instructions answered 503
    duplicate_rate: float = 0.0    # share of outcome webhooks sent twice
    deliver_webhooks: bool = True  # False: outcomes are never pushed (lost webhooks)


@dataclass
class GatewaySettings:
    database_url: str
    service_key: str
    webhook_secret: str
    bank_webhook_url: str | None = None
    chaos: Chaos = field(default_factory=Chaos)
    traces_path: str | None = None   # V7: where spans go (JSON lines); None keeps none

    @classmethod
    def from_env(cls) -> "GatewaySettings":
        return cls(
            database_url=os.environ["CHB_RAIL_DATABASE_URL"],
            service_key=os.environ["CHB_RAIL_GATEWAY_KEY"],
            webhook_secret=os.environ["CHB_RAIL_WEBHOOK_SECRET"],
            bank_webhook_url=os.environ.get("CHB_BANK_WEBHOOK_URL") or None,
            traces_path=os.environ.get("CHB_TRACES_PATH") or None,
            chaos=Chaos(
                latency_ms=int(os.environ.get("CHB_RAIL_LATENCY_MS", "0")),
                failure_rate=float(os.environ.get("CHB_RAIL_FAILURE_RATE", "0")),
                duplicate_rate=float(os.environ.get("CHB_RAIL_DUPLICATE_RATE", "0")),
            ),
        )


class Instruction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payment_ref: Annotated[str, StringConstraints(pattern=r"^pay_[0-9]{1,18}$")]
    rail: Literal["ach", "rtp", "fednow"]
    beneficiary_id: Annotated[str, StringConstraints(pattern=r"^ben_[a-z0-9_]{1,40}$")]
    amount_cents: Annotated[int, Field(strict=True, gt=0)]
    currency: Literal["USD"] = "USD"


class ChaosUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    latency_ms: Annotated[int, Field(ge=0, le=60_000)] | None = None
    failure_rate: Annotated[float, Field(ge=0, le=1)] | None = None
    duplicate_rate: Annotated[float, Field(ge=0, le=1)] | None = None
    deliver_webhooks: bool | None = None


def sign(secret: str, body: bytes) -> str:
    """The signature the bank checks: proof the webhook came from us, unchanged."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def create_gateway_app(settings: GatewaySettings | None = None,
                       deliver: Deliver | None = None) -> FastAPI:
    settings = settings or GatewaySettings.from_env()
    deliver = deliver or _http_deliver(settings.bank_webhook_url)
    rng, rng_lock = random.Random(), threading.Lock()

    def roll(rate: float) -> bool:
        with rng_lock:
            return rng.random() < rate

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        with psycopg.connect(settings.database_url, autocommit=True) as conn:
            conn.execute(SCHEMA_PATH.read_text())
        yield

    app = FastAPI(title="Rail gateway (MOCK payment network)", version="v1", lifespan=lifespan)
    app.state.chaos = settings.chaos
    app.state.tracer = tracing.Tracer("rail-gateway", tracing.exporter_from_env(settings.traces_path))

    @app.middleware("http")
    async def trace_requests(request: Request, call_next):
        with app.state.tracer.span(f"{request.method} {request.url.path}", tracing.SERVER,
                         parent=request.headers.get(tracing.TRACEPARENT),
                         attributes={"http.request.method": request.method}) as span:
            response = await call_next(request)
            params = {str(v): k for k, v in (request.scope.get("path_params") or {}).items()}
            route = "/".join(f"{{{params[s]}}}" if s in params else s
                             for s in request.url.path.split("/"))
            span.name = f"{request.method} {route}"
            span.set_attribute("http.route", route)
            span.set_attribute("http.response.status_code", response.status_code)
            if response.status_code >= 500:
                span.status = "error"
            return response

    def require_service_key(x_service_key: str | None = Header(default=None)) -> None:
        if x_service_key is None or not hmac.compare_digest(
                x_service_key.encode(), settings.service_key.encode()):
            raise HTTPException(401, "missing or invalid X-Service-Key")

    Authorised = Depends(require_service_key)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "service": "rail-gateway", "chaos": asdict(app.state.chaos)}

    @app.post("/v1/rail-payments", status_code=202, dependencies=[Authorised])
    def accept(instruction: Instruction, background: BackgroundTasks) -> JSONResponse:
        chaos: Chaos = app.state.chaos
        if roll(chaos.failure_rate):  # refused: the instruction was NOT taken
            return JSONResponse({"error": "rail temporarily unavailable"}, status_code=503)
        record = _record(settings.database_url, instruction)
        event = _outcome_event(record)
        if chaos.latency_ms:
            # Slow AFTER the instruction is taken: the case where a client's
            # timeout hides a payment that did happen. The client must ask.
            time.sleep(chaos.latency_ms / 1000)
        if chaos.deliver_webhooks:
            # Sent after the answer, like a partner's callback. A duplicating
            # network sends it twice; the bank must cope.
            copies = 2 if roll(chaos.duplicate_rate) else 1
            for _ in range(copies):
                background.add_task(_send_webhook, deliver, settings.webhook_secret, event,
                                    tracer=app.state.tracer, parent=tracing.current_traceparent())
        return JSONResponse({"payment_ref": record["payment_ref"],
                             "rail_reference": record["rail_reference"], "status": "accepted"},
                            status_code=202)

    @app.get("/v1/rail-payments/{payment_ref}", dependencies=[Authorised])
    def status(payment_ref: str) -> dict:
        with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
            record = conn.execute(
                "SELECT payment_ref, rail_reference, outcome, reason"
                " FROM rail_gateway.rail_payments WHERE payment_ref = %s", (payment_ref,),
            ).fetchone()
        if record is None:
            raise HTTPException(404, "no such instruction: it never reached the rail")
        return _outcome_event(record)

    @app.put("/v1/chaos", dependencies=[Authorised])
    def set_chaos(update: ChaosUpdate) -> dict:
        changes = update.model_dump(exclude_none=True)
        app.state.chaos = Chaos(**(asdict(app.state.chaos) | changes))
        return asdict(app.state.chaos)

    return app


def _record(database_url: str, instruction: Instruction) -> dict:
    """Store the instruction once. A repeat returns the original record (idempotency)."""
    outcome, reason = (("rejected", "account_closed")
                       if instruction.beneficiary_id.startswith("ben_closed") else ("settled", ""))
    with psycopg.connect(database_url, autocommit=True, row_factory=dict_row) as conn:
        return conn.execute(
            """
            INSERT INTO rail_gateway.rail_payments
                   (payment_ref, rail, beneficiary_id, amount_cents, currency,
                    rail_reference, outcome, reason)
            VALUES (%(payment_ref)s, %(rail)s, %(beneficiary_id)s, %(amount_cents)s, %(currency)s,
                    'rr_' || substr(md5(%(payment_ref)s), 1, 12), %(outcome)s, %(reason)s)
            ON CONFLICT (payment_ref) DO UPDATE
               SET times_received = rail_gateway.rail_payments.times_received + 1
            RETURNING payment_ref, rail_reference, outcome, reason
            """,
            instruction.model_dump() | {"outcome": outcome, "reason": reason},
        ).fetchone()


def _outcome_event(record: dict) -> dict:
    """The outcome message. Its event_id is stable, so a resend is recognisable."""
    return {"event_id": f"{record['rail_reference']}-outcome",
            "payment_ref": record["payment_ref"], "rail_reference": record["rail_reference"],
            "outcome": record["outcome"], "reason": record["reason"]}


def _send_webhook(deliver: Deliver, secret: str, event: dict, attempts: int = 3,
                  tracer: tracing.Tracer | None = None, parent: str | None = None) -> None:
    """Push one outcome to the bank, retrying briefly. If it still fails, give up:
    the bank's reconciliation will ask for it (GET /v1/rail-payments/{ref}).

    V7: a client span in the trace of the request that accepted the payment;
    its traceparent travels in the webhook's headers."""
    body = json.dumps(event, separators=(",", ":")).encode()
    tracer = tracer or tracing.default_tracer()
    with tracer.span("webhook POST /v1/webhooks/payment-rail", tracing.CLIENT, parent=parent,
                     attributes={"chb.rail.event_id": event["event_id"]}) as span:
        headers = tracing.inject({"Content-Type": "application/json",
                                  SIGNATURE_HEADER: sign(secret, body)})
        for attempt in range(1, attempts + 1):
            try:
                deliver(body, headers)
                span.set_attribute("chb.webhook.attempts", attempt)
                return
            except Exception as exc:  # noqa: BLE001 - any failure: retry, then give up
                logger.warning("webhook delivery failed (attempt %s): %s", attempt, exc)
                span.add_event("delivery failed", attempt=attempt, error=type(exc).__name__)
                time.sleep(0.2 * attempt)
        span.status = "error"


def _http_deliver(bank_webhook_url: str | None) -> Deliver:
    def deliver(body: bytes, headers: dict[str, str]) -> None:
        if not bank_webhook_url:
            raise RuntimeError("CHB_BANK_WEBHOOK_URL is not set")
        response = httpx.post(f"{bank_webhook_url}/v1/webhooks/payment-rail", content=body,
                              headers=headers, timeout=2.0)
        response.raise_for_status()
    return deliver
