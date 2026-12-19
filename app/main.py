"""Application factory. Run with: uvicorn app.main:create_app --factory"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import api_ai, api_v2
from app.ai.gateway import build_gateway, close_gateway
from app.api import api_router, health_router, install_deprecation_headers, webhook_router
from app.cache import build_cache
from app.config import Settings
from app.db import Database
from app.errors import BankError
from app.observability import configure_logging, install_request_context, log_event


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI app.

    The app is stateless: idempotency keys, balances and history all live in
    PostgreSQL, so any instance behind the load balancer can serve any request,
    including a retry of a request another instance handled (ADR 0014). The
    optional cache (V3) is shared Redis, so it does not break that rule.
    """
    settings = settings or Settings.from_env()
    configure_logging(settings.log_level, settings.instance_name)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db = Database(
            settings.database_url, settings.db_pool_size, settings.replica_database_url
        )
        # Shared cache (Redis) when CHB_REDIS_URL is set, otherwise no cache.
        # Never an in-process cache here: instances must stay stateless (ADR 0014).
        app.state.cache = build_cache(settings.redis_url)
        # V6: every AI call goes through this gateway (all models SIMULATED).
        app.state.gateway = build_gateway(settings.database_url, settings.ai_providers_down,
                                          settings.ai_faults)
        app.state.support = None  # the support assistant's index, built on first question
        log_event("startup", cache=app.state.cache.name)
        yield
        app.state.db.close()
        app.state.cache.close()
        close_gateway(app.state.gateway)
        log_event("shutdown")

    app = FastAPI(
        title="Cedar Harbor Bank (educational simulator)",
        description="Synthetic data and mock integrations only. Not a real bank.",
        version="v6",
        lifespan=lifespan,
    )
    app.state.settings = settings
    install_deprecation_headers(app)
    install_request_context(app)
    app.add_exception_handler(BankError, _bank_error_handler)
    app.include_router(health_router)
    # V5: versioned API. /v1 is the V1-V4 contract, frozen; /v2 changes payments.
    app.include_router(api_router, prefix="/v1")
    app.include_router(webhook_router, prefix="/v1")
    app.include_router(api_v2.router, prefix="/v2")
    app.include_router(api_ai.router, prefix="/v2")  # V6: AI use cases, new in v2 only
    # The same v1 routes without a prefix, so existing clients keep working;
    # deprecated, with a Link header to their /v1 successor.
    app.include_router(api_router, deprecated=True)
    return app


async def _bank_error_handler(_: Request, exc: BankError) -> JSONResponse:
    return JSONResponse(exc.to_body(), status_code=exc.status_code, headers=exc.headers)
