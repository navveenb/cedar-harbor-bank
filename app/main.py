"""Application factory. Run with: uvicorn app.main:create_app --factory"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import api_ai, api_ops, api_v2, fencing, monitoring
from app.ai.gateway import build_gateway, close_gateway
from app.api import api_router, health_router, install_deprecation_headers, webhook_router
from app.cache import build_cache
from app.config import Settings
from app.db import Database
from app.errors import BankError
from app.observability import configure_logging, install_request_context, log_event
from telemetry import tracing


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
        router = build_region_router(settings)
        app.state.router = router
        app.state.db = Database(
            settings.database_url, settings.db_pool_size,
            # One region: the replica serves history. Several: the writer moves, so
            # this V7 setup reads everything from the writer (see ADR 0026).
            None if router else settings.replica_database_url, router=router,
        )
        # Shared cache (Redis) when CHB_REDIS_URL is set, otherwise no cache.
        # Never an in-process cache here: instances must stay stateless (ADR 0014).
        app.state.cache = build_cache(settings.redis_url)
        # V6: every AI call goes through this gateway (all models SIMULATED).
        app.state.gateway = build_gateway(settings.database_url, settings.ai_providers_down,
                                          settings.ai_faults, router=router)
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
        version="v8",
        lifespan=lifespan,
    )
    app.state.settings = settings
    # V7 (Part 31): this instance's metrics and its tracer (spans to a file when set).
    app.state.metrics = monitoring.build_registry()
    app.state.tracer = tracing.Tracer("bank-api", tracing.exporter_from_env(settings.traces_path))
    install_deprecation_headers(app)
    install_request_context(app)
    app.add_exception_handler(BankError, _bank_error_handler)
    app.include_router(health_router)
    app.include_router(api_ops.router)  # V7: /metrics and /ops/status
    # V5: versioned API. /v1 is the V1-V4 contract, frozen; /v2 changes payments.
    app.include_router(api_router, prefix="/v1")
    app.include_router(webhook_router, prefix="/v1")
    app.include_router(api_v2.router, prefix="/v2")
    app.include_router(api_ai.router, prefix="/v2")  # V6: AI use cases, new in v2 only
    # The same v1 routes without a prefix, so existing clients keep working;
    # deprecated, with a Link header to their /v1 successor.
    app.include_router(api_router, deprecated=True)
    return app


def build_region_router(settings: Settings) -> fencing.RegionRouter | None:
    """V7: with CHB_REGION_DATABASE_URLS and CHB_WITNESS_PATH, follow the writer region."""
    urls = settings.region_urls()
    if not urls or not settings.witness_path:
        return None
    return fencing.RegionRouter(fencing.Witness(settings.witness_path), urls, settings.lease_ttl_s)


async def _bank_error_handler(_: Request, exc: BankError) -> JSONResponse:
    return JSONResponse(exc.to_body(), status_code=exc.status_code, headers=exc.headers)
