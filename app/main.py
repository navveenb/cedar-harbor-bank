"""Application factory. Run with: uvicorn app.main:create_app --factory"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api import api_router, health_router
from app.config import Settings
from app.db import Database
from app.errors import BankError
from app.observability import configure_logging, install_request_context, log_event


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI app.

    The app is stateless: idempotency keys, balances and history all live in
    PostgreSQL, so any instance behind the load balancer can serve any request,
    including a retry of a request another instance handled (ADR 0006).
    """
    settings = settings or Settings.from_env()
    configure_logging(settings.log_level, settings.instance_name)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db = Database(
            settings.database_url, settings.db_pool_size, settings.replica_database_url
        )
        log_event("startup")
        yield
        app.state.db.close()
        log_event("shutdown")

    app = FastAPI(
        title="Cedar Harbor Bank (educational simulator)",
        description="Synthetic data and mock integrations only. Not a real bank.",
        version="v2",
        lifespan=lifespan,
    )
    app.state.settings = settings
    install_request_context(app)
    app.add_exception_handler(BankError, _bank_error_handler)
    app.include_router(health_router)
    app.include_router(api_router)
    return app


async def _bank_error_handler(_: Request, exc: BankError) -> JSONResponse:
    return JSONResponse(exc.to_body(), status_code=exc.status_code)
