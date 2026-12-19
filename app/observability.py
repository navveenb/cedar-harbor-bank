"""Structured (JSON) logging, a request id, a trace and metrics on every request.

Logs carry ids, never names, emails or other customer details.

V7 (Part 31): every log line also carries the ``trace_id`` and ``span_id`` of
the span it was written in, so one id finds the log lines of a payment in the
API, the worker and the rail gateway. Each request is a server span (its
parent comes from an incoming W3C ``traceparent`` header, if any), its trace
id is returned in ``X-Trace-ID``, and it is counted in the instance's metrics
(app/monitoring.py).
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

from app import fencing, monitoring
from app.db import PoolTimeout
from telemetry import tracing

REQUEST_ID_HEADER = "X-Request-ID"
SERVED_BY_HEADER = "X-Served-By"
RELEASE_HEADER = "X-Release"  # V8: which release answered (canary or stable)
TRACE_ID_HEADER = "X-Trace-ID"
PRIMARY_REGION_HEADER = "X-Primary-Region"  # V7: which region took this request's writes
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
            **_trace_fields(),
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def _trace_fields() -> dict:
    current = tracing.current_span()
    if current is None:
        return {}
    return {"trace_id": current.context.trace_id, "span_id": current.context.span_id}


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
    """Add request ids, a server span, metrics, one access log line, and safe 5xx answers."""
    instance = app.state.settings.instance_name
    release = app.state.settings.release

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = _incoming_request_id(request)
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        tracer: tracing.Tracer = app.state.tracer
        with tracer.span(f"{request.method} {request.url.path}", tracing.SERVER,
                         parent=request.headers.get(tracing.TRACEPARENT),
                         attributes={"http.request.method": request.method,
                                     "url.path": request.url.path,
                                     "chb.request_id": request_id}) as span:
            try:
                response = await call_next(request)
            except Exception as exc:  # noqa: BLE001 - last line of defence
                response = _unexpected_error_response(exc, app)
            route = route_template(request.scope)
            span.name = f"{request.method} {route}"
            span.set_attribute("http.route", route)
            span.set_attribute("http.response.status_code", response.status_code)
            if response.status_code >= 500:
                span.status = "error"
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            monitoring.record_request(app.state.metrics, request.method, route,
                                      response.status_code, duration_ms)
            cache_result = response.headers.get("X-Cache")
            if cache_result:
                monitoring.record_cache(app.state.metrics, cache_result)
            response.headers[REQUEST_ID_HEADER] = request_id
            response.headers[SERVED_BY_HEADER] = instance
            response.headers[RELEASE_HEADER] = release
            response.headers[TRACE_ID_HEADER] = span.context.trace_id
            region = getattr(getattr(app.state, "db", None), "primary", None)
            if getattr(region, "region", None):
                response.headers[PRIMARY_REGION_HEADER] = region.region
            logger.info("request", extra={"fields": {
                "method": request.method, "path": request.url.path, "route": route,
                "status": response.status_code, "duration_ms": duration_ms,
            }})
        request_id_var.reset(token)
        return response


def route_template(scope: dict) -> str:
    """The route as a template ("/v1/accounts/{account_id}/balance"), never the raw path:
    a raw path would put every account id in a metric label (one series per customer)."""
    if scope.get("route") is None:
        return "unmatched"
    params = {str(v): k for k, v in (scope.get("path_params") or {}).items()}
    return "/".join(f"{{{params[s]}}}" if s in params else s for s in scope["path"].split("/"))


def _incoming_request_id(request: Request) -> str:
    candidate = request.headers.get(REQUEST_ID_HEADER, "")
    return candidate if _VALID_REQUEST_ID.match(candidate) else uuid.uuid4().hex


def _unexpected_error_response(exc: Exception, app: FastAPI | None = None) -> JSONResponse:
    if fencing.is_fenced_error(exc):
        # V7: a write reached a fenced or old primary, or a failover is under way.
        # Nothing was written; the client retries with the same Idempotency-Key.
        logger.warning("write refused by the fence", extra={"fields": {"error": str(exc)[:200]}})
        if app is not None:
            monitoring.record_error(app.state.metrics, "api", "write_fenced")
        response = _error(503, "write_fenced", "writes are moving to another region; retry shortly")
        response.headers["Retry-After"] = "1"
        return response
    if isinstance(exc, (psycopg.OperationalError, PoolTimeout)):
        if app is not None:
            monitoring.record_error(app.state.metrics, "api", "database_unavailable")
        logger.warning("database unavailable", extra={"fields": {"error": type(exc).__name__}})
        return _error(503, "database_unavailable", "the database is unavailable; retry later")
    logger.error("unhandled error", exc_info=exc)
    return _error(500, "internal_error", "unexpected error; the request id identifies it in logs")


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)
