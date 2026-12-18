"""Structured (JSON) logging and a request id on every request.

Logs carry ids, never names, emails or other customer details.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.db import PoolTimeout

REQUEST_ID_HEADER = "X-Request-ID"
SERVED_BY_HEADER = "X-Served-By"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

logger = logging.getLogger("cedar_harbor")


class JsonFormatter(logging.Formatter):
    """One JSON object per line, ready for a log pipeline."""

    def __init__(self, instance: str = "-") -> None:
        super().__init__()
        self.instance = instance

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "instance": self.instance,
            "msg": record.getMessage(),
            "request_id": request_id_var.get(),
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str, instance: str = "-") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(instance))
    logger.handlers[:] = [handler]
    logger.setLevel(level)
    logger.propagate = False


def log_event(message: str, level: int = logging.INFO, **fields: object) -> None:
    """Log a message with structured fields."""
    logger.log(level, message, extra={"fields": fields})


def install_request_context(app: FastAPI) -> None:
    """Add request ids, one access log line per request, and safe 5xx answers."""
    instance = app.state.settings.instance_name

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = _incoming_request_id(request)
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:  # noqa: BLE001 - last line of defence
            response = _unexpected_error_response(exc)
        finally:
            request_id_var.reset(token)
        response.headers[REQUEST_ID_HEADER] = request_id
        response.headers[SERVED_BY_HEADER] = instance
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        logger.info("request", extra={"fields": {
            "method": request.method, "path": request.url.path,
            "status": response.status_code, "duration_ms": duration_ms,
        }})
        return response


def _incoming_request_id(request: Request) -> str:
    candidate = request.headers.get(REQUEST_ID_HEADER, "")
    return candidate if _VALID_REQUEST_ID.match(candidate) else uuid.uuid4().hex


def _unexpected_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, (psycopg.OperationalError, PoolTimeout)):
        logger.warning("database unavailable", extra={"fields": {"error": type(exc).__name__}})
        return _error(503, "database_unavailable", "the database is unavailable; retry later")
    logger.error("unhandled error", exc_info=exc)
    return _error(500, "internal_error", "unexpected error; the request id identifies it in logs")


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)
