"""Operations endpoints (V7, Part 31). Not part of the customer API, so not versioned.

    GET /metrics      Prometheus text format: this instance's counters and
                      histograms, plus gauges read from the database. No API
                      key, like /health, and no customer data: counts only.
                      (In production: on an internal port, scraped by Prometheus
                      or an OpenTelemetry collector, never on the public internet.)
    GET /ops/status   JSON for people and the dashboard: SLOs and error budgets,
                      business checks, alerts with warn and page levels. Needs the
                      API key: it lists payment ids.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse

from app import monitoring
from app.security import require_api_key

router = APIRouter()


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics(request: Request) -> PlainTextResponse:
    text = await run_in_threadpool(monitoring.render_with_gauges, request.app.state.metrics,
                                   request.app.state.db)
    return PlainTextResponse(text, media_type="text/plain; version=0.0.4")


@router.get("/ops/status", dependencies=[Depends(require_api_key)])
def ops_status(request: Request) -> dict:
    settings = request.app.state.settings
    status = monitoring.ops_status(request.app.state.db, request.app.state.metrics,
                                   settings.ops_stuck_after_s, settings.ops_duplicate_window_s)
    status["instance"] = settings.instance_name
    return status
