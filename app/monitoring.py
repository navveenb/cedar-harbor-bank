"""What the bank measures, and the one status that alerts and the dashboard read (V7, Part 31).

Three kinds of signal, kept apart on purpose:

* **Technical metrics, counted in each app instance** as requests happen:
  requests by SLI group, route and status class; latency histograms; errors
  by kind; cache hits and misses. ``GET /metrics`` serves them for scraping.
* **Gauges read from the database** when someone asks: queue depth, dead
  letters, replica lag, AI calls and cost (from ``ai_calls``). Every
  instance sees the same numbers, because they live in shared state.
* **Business checks** (app/business_checks.py): is the money right? These
  are the signals an HTTP dashboard cannot give you. A request can return
  202 and the payment still fail.

``ops_status`` puts them together with the SLOs (app/slo.py) and the alert
rules (app/alerts.py). ``GET /ops/status`` returns it; scripts/dashboard.py
draws it.
"""

from __future__ import annotations

import re
import time

import psycopg

from app import alerts, business_checks, slo
from app.ai.gateway import POLICIES
from app.db import Database
from telemetry.metrics import Registry

MOVE_MONEY, BALANCE_READ, OTHER = "move_money", "balance_read", "other"

_MOVE_MONEY_ROUTES = re.compile(r"^(/v[12])?/(transfers|payments|card-authorizations)$")
_BALANCE_ROUTE = re.compile(r"^(/v1)?/accounts/\{account_id\}/balance$")


def sli_for(method: str, route: str) -> str:
    """Which SLO a request counts towards. ``route`` is the route template, not the raw path."""
    if method == "POST" and _MOVE_MONEY_ROUTES.match(route):
        return MOVE_MONEY
    if method == "GET" and _BALANCE_ROUTE.match(route):
        return BALANCE_READ
    return OTHER


def build_registry() -> Registry:
    """The bank's metric definitions. One registry per app instance."""
    registry = Registry()
    registry.counter("chb_http_requests", "HTTP requests by SLI group, route and status class",
                     ("sli", "route", "method", "status_class"))
    registry.histogram("chb_http_request_duration_ms", "HTTP request latency in milliseconds",
                       ("sli",))
    registry.counter("chb_errors", "Errors by where they happened and their kind",
                     ("where", "kind"))
    registry.counter("chb_cache_requests", "History cache lookups by result", ("result",))
    return registry


def record_request(registry: Registry, method: str, route: str, status: int,
                   duration_ms: float) -> None:
    sli = sli_for(method, route)
    registry.metrics["chb_http_requests"].inc(sli=sli, route=route, method=method,
                                              status_class=f"{status // 100}xx")
    registry.metrics["chb_http_request_duration_ms"].observe(duration_ms, sli=sli)
    if status >= 500:
        registry.metrics["chb_errors"].inc(where="api", kind=f"http_{status}")


def record_error(registry: Registry, where: str, kind: str) -> None:
    registry.metrics["chb_errors"].inc(where=where, kind=kind)


def record_cache(registry: Registry, result: str) -> None:
    if result in ("hit", "miss"):
        registry.metrics["chb_cache_requests"].inc(result=result)


# ---------------------------------------------------------------- read at request time


def database_gauges(db: Database) -> dict:
    """Shared state, read from the primary: queue, dead letters, replication, AI."""
    with db.primary.connection() as conn:
        queue = dict(conn.execute(
            "SELECT count(*) FILTER (WHERE status = 'pending') AS depth,"
            " COALESCE(EXTRACT(EPOCH FROM now() - min(created_at) FILTER"
            " (WHERE status = 'pending')), 0)::float AS oldest_s FROM outbox_events").fetchone())
        dead = conn.execute("SELECT count(*) AS n FROM dead_letters WHERE replayed_at IS NULL"
                            ).fetchone()["n"]
        replicas = conn.execute(
            "SELECT application_name AS name, state,"
            " COALESCE(EXTRACT(EPOCH FROM replay_lag), 0)::float AS lag_s,"
            " COALESCE(pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn), 0)::bigint AS lag_bytes"
            " FROM pg_stat_replication").fetchall()
        ai = conn.execute(
            "SELECT use_case, count(*) AS calls, count(*) FILTER (WHERE outcome <> 'ok') AS failed,"
            " COALESCE(SUM(usd_micros), 0)::bigint AS usd_micros,"
            " COALESCE(SUM(energy_mwh), 0)::bigint AS energy_mwh"
            " FROM ai_calls WHERE created_at >= date_trunc('day', now()) GROUP BY use_case"
            " ORDER BY use_case").fetchall()
    budget_used = max((row["usd_micros"] / POLICIES[row["use_case"]].max_day_usd_micros
                       for row in ai if row["use_case"] in POLICIES), default=0.0)
    calls = sum(row["calls"] for row in ai)
    return {
        "queue_depth": queue["depth"],
        "queue_oldest_s": round(queue["oldest_s"], 1),
        "dead_letters": dead,
        "replicas": [dict(r) for r in replicas],
        "replica_lag_s": max((r["lag_s"] for r in replicas), default=0.0),
        "ai_by_use_case": [dict(r) for r in ai],
        "ai_calls_today": calls,
        "ai_failed_share": (sum(r["failed"] for r in ai) / calls) if calls else 0.0,
        "ai_usd_today": sum(r["usd_micros"] for r in ai) / 1_000_000,
        "ai_budget_used": round(budget_used, 4),
    }


def request_metrics(registry: Registry) -> dict:
    """Per SLI group: counts, errors and estimated percentiles, from this instance."""
    requests = registry.metrics["chb_http_requests"]
    latency = registry.metrics["chb_http_request_duration_ms"]
    out = {}
    for sli in (MOVE_MONEY, BALANCE_READ, OTHER):
        total = requests.total(sli=sli)
        out[sli] = {
            "requests": int(total),
            "errors_5xx": int(requests.total(sli=sli, status_class="5xx")),
            "p50_ms": _round(latency.quantile(0.50, sli=sli)),
            "p95_ms": _round(latency.quantile(0.95, sli=sli)),
            "p99_ms": _round(latency.quantile(0.99, sli=sli)),
        }
    cache = registry.metrics["chb_cache_requests"]
    hits, misses = cache.get(result="hit"), cache.get(result="miss")
    out["cache_hit_ratio"] = round(hits / (hits + misses), 3) if hits + misses else None
    out["errors"] = {f"{k[0]}:{k[1]}": int(v)
                     for k, v in sorted(registry.metrics["chb_errors"].values.items())}
    return out


def ops_status(db: Database, registry: Registry, stuck_after_s: float = 900,
               duplicate_window_s: float = 600) -> dict:
    """Everything one screen needs: metrics, SLOs, business checks, alerts."""
    started = time.perf_counter()
    reqs = request_metrics(registry)
    gauges = database_gauges(db)
    with db.primary.connection() as conn:
        checks = business_checks.run_all(conn, stuck_after_s, duplicate_window_s)
    budgets = slo.evaluate_all(registry)
    signals = alerts.signals_from(reqs, gauges, checks, budgets)
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "requests": reqs,
        "database": gauges,
        "slos": [b.to_dict() for b in budgets],
        "business_checks": [c.to_dict() for c in checks],
        "signals": signals,
        "alerts": [a.to_dict() for a in alerts.evaluate(signals)],
        "took_ms": round((time.perf_counter() - started) * 1000, 1),
    }


def render_with_gauges(registry: Registry, db: Database) -> str:
    """GET /metrics: the instance's own metrics plus the shared database gauges."""
    text = registry.render()
    try:
        g = database_gauges(db)
    except (psycopg.Error, Exception):  # noqa: BLE001 - /metrics must answer even then
        return text + "# database gauges unavailable\n"
    extra = Registry()
    extra.gauge("chb_outbox_queue_depth", "Payment events waiting in the outbox").set(g["queue_depth"])
    extra.gauge("chb_dead_letters", "Dead-lettered events not yet replayed").set(g["dead_letters"])
    extra.gauge("chb_replica_lag_seconds", "Worst replica replay lag").set(g["replica_lag_s"])
    calls = extra.gauge("chb_ai_calls_today", "AI gateway calls today", ("use_case",))
    cost = extra.gauge("chb_ai_cost_usd_micros_today", "AI cost today, micro-dollars", ("use_case",))
    for row in g["ai_by_use_case"]:
        calls.set(row["calls"], use_case=row["use_case"])
        cost.set(row["usd_micros"], use_case=row["use_case"])
    return text + extra.render()


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 1)
