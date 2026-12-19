# Observability in the simulator (V7, Part 31)

Three questions, three kinds of signal:

| Question | Signal | Where |
|---|---|---|
| Is the service healthy for customers? | SLIs and SLOs with error budgets | `app/slo.py`, from request metrics |
| Where did the time or the error go? | Traces with spans across processes, logs with trace ids | `telemetry/tracing.py`, `app/observability.py` |
| Is the money right? | Business checks on the bank's own records | `app/business_checks.py` |

Alerts (`app/alerts.py`) read all three; `GET /ops/status` returns them together and
`scripts/dashboard.py` draws them.

## No OpenTelemetry or Prometheus package is installed

The repo adds no packages, so `telemetry/` is a small hand-written library that follows the
same models. Moving to the real libraries is a rename, not a redesign:

| Here | OpenTelemetry / Prometheus |
|---|---|
| `telemetry.tracing.Tracer("bank-api", exporter)` | `TracerProvider(resource=Resource({"service.name": "bank-api"}))` |
| `tracer.span(name, kind, parent=traceparent)` | `tracer.start_as_current_span(name, kind=SpanKind.SERVER, context=extract(headers))` |
| `tracing.inject(headers)` | `TraceContextTextMapPropagator().inject(headers)` |
| `span.set_attribute`, `span.add_event`, `span.record_error` | the same names; `record_exception` + `Status(StatusCode.ERROR)` |
| `JsonlExporter(path)` (one file, JSON lines) | `BatchSpanProcessor(OTLPSpanExporter())` to a collector |
| `outbox_events.traceparent` column | trace context in message headers (OpenTelemetry messaging conventions) |
| AI span attributes `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` | OpenTelemetry GenAI semantic conventions (cost, `chb.ai.usd_micros`, is our own) |
| `telemetry.metrics.Counter / Gauge / Histogram`, `Registry.render()` | `prometheus_client` types and `generate_latest()`, or OpenTelemetry metric instruments |
| `Histogram.quantile(0.99)` | PromQL `histogram_quantile(0.99, rate(chb_http_request_duration_ms_bucket[5m]))` |

The W3C `traceparent` header is the real standard: any OpenTelemetry service would join
these traces.

## What is measured

Per app instance, as requests happen (`GET /metrics`):
- `chb_http_requests_total{sli, route, method, status_class}`; the route is a template
  (`/v1/accounts/{account_id}/balance`), never a raw path, so no account id becomes a label.
- `chb_http_request_duration_ms` histogram per SLI group, buckets with boundaries at the SLO
  thresholds (300 ms, 2,000 ms).
- `chb_errors_total{where, kind}`: 5xx answers, `write_fenced`, `database_unavailable`.
- `chb_cache_requests_total{result}`: the history cache's hit ratio.

From the database, when asked: outbox queue depth and its oldest event, dead letters,
replica lag (`pg_stat_replication`), AI calls, failures, cost and energy today (`ai_calls`)
and the worst use case's share of its daily AI budget.

## SLOs (illustrative, Part 3)

| SLO | Objective | Good event |
|---|---|---|
| move-money-availability | 99.95% over 30 days (21.6 min of budget) | answered below 500 |
| move-money-latency | 99% within 2 s | answered within 2,000 ms |
| balance-read-availability | 99.95% (this repo's choice) | answered below 500 |
| balance-read-latency | 99% within 300 ms | answered within 300 ms |

Burn rate = observed error rate / allowed error rate. Page at 14.4 (2% of a 30-day budget
in an hour), warn at 6 (5% in six hours). The simulator has one window, since the instance
started; a real system checks a long and a short window together. Correctness has no
budget: the business checks page on the first case.

## Business checks

| Check | Finds |
|---|---|
| `unbalanced_ledger` | ledger transactions whose entries do not sum to zero |
| `unreconciled_entries` | payments whose status and ledger hold disagree |
| `payments_stuck` | pending or sent longer than `CHB_OPS_STUCK_AFTER_S` (900 s) |
| `duplicate_attempts` | same account, payee and amount within `CHB_OPS_DUPLICATE_WINDOW_S` (600 s), two keys |
| `accepted_but_failed` | the API answered 2xx (from `idempotency_keys`) but the payment failed, was dead-lettered or is stuck, or a confirmed transfer has no ledger transaction |

## Alert rules

Warn and page thresholds per signal, with the first runbook step: see `app/alerts.py` and
the "All alert rules" table on the dashboard. Page on what customers feel and on money being
wrong; warn on causes.

## Simulated, not built

No Prometheus server, collector, tracing backend or paging tool runs: the dashboard is a
static page and alerts are evaluated when `/ops/status` is read. Metrics are per instance
and reset on restart; Prometheus would scrape every instance and sum them. Log storage,
retention and tamper evidence are out of scope (see the security table in the README).
Incident response and blameless postmortems are taught in Part 31, not simulated.
