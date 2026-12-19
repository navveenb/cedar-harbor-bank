"""V7 (Part 31): traces, metrics, SLOs and error budgets, business checks, alerts.

Part 31's key idea, tested: "a successful API response can still be a failed
banking transaction" (test_a_202_can_still_be_a_failed_payment).
"""

from __future__ import annotations

import json
import logging
import random
from types import SimpleNamespace

import pytest

from app import alerts, business_checks, monitoring, slo
from app.circuit_breaker import CircuitBreaker
from app.observability import JsonFormatter, route_template
from app.rail_client import HttpRailClient
from app.worker import Worker, payment_handlers
from scripts import dashboard
from telemetry import tracing
from telemetry.metrics import Registry
from tests.conftest import GATEWAY_KEY, WEBHOOK_SECRET, transfer_body

# ---------------------------------------------------------------- W3C trace context


def test_traceparent_round_trip_and_invalid_values():
    ctx = tracing.SpanContext("4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7")
    assert ctx.traceparent() == "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    assert tracing.parse_traceparent(ctx.traceparent()) == ctx
    for bad in ("", "garbage", "01-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
                "00-" + "0" * 32 + "-00f067aa0ba902b7-01", "00-4BF92F3577B34DA6A3CE929D0E0E4736-00f067aa0ba902b7-01"):
        assert tracing.parse_traceparent(bad) is None


def test_spans_nest_carry_errors_and_continue_a_remote_parent():
    exporter = tracing.MemoryExporter()
    tracer = tracing.Tracer("svc", exporter)
    remote = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    with tracer.span("server", tracing.SERVER, parent=remote) as server:
        with tracing.span("child"):
            pass
        with pytest.raises(ValueError):
            with tracing.span("fails"):
                raise ValueError("boom")
    by_name = {s["name"]: s for s in exporter.spans}
    assert {s["trace_id"] for s in exporter.spans} == {"4bf92f3577b34da6a3ce929d0e0e4736"}
    assert by_name["server"]["parent_span_id"] == "00f067aa0ba902b7"
    assert by_name["child"]["parent_span_id"] == server.context.span_id
    assert by_name["child"]["service"] == "svc"                     # children use the parent's tracer
    assert by_name["fails"]["status"] == "error" and "ValueError: boom" in by_name["fails"]["status_message"]
    assert tracing.current_span() is None


def test_log_lines_carry_the_trace_and_span_ids():
    tracer = tracing.Tracer("svc")
    record = logging.LogRecord("cedar_harbor", logging.INFO, __file__, 1, "hello", None, None)
    with tracer.span("work") as span:
        line = json.loads(JsonFormatter("bank-1").format(record))
    assert (line["trace_id"], line["span_id"]) == (span.context.trace_id, span.context.span_id)
    assert "trace_id" not in json.loads(JsonFormatter("bank-1").format(record))   # no span, no ids


def test_route_templates_never_hold_account_ids():
    scope = {"route": object(), "path": "/v1/accounts/acc_000042/balance",
             "path_params": {"account_id": "acc_000042"}}
    assert route_template(scope) == "/v1/accounts/{account_id}/balance"
    assert route_template({"path": "/nope"}) == "unmatched"


@pytest.fixture
def traced(client_for, gateway_for, db):
    """Bank, rail gateway and worker in one process, each with its own tracer, one exporter."""
    exporter = tracing.MemoryExporter()
    bank = client_for(rail_webhook_secret=WEBHOOK_SECRET)
    bank.app.state.tracer = tracing.Tracer("bank-api", exporter)

    def deliver(body: bytes, headers: dict) -> None:
        bank.post("/v1/webhooks/payment-rail", content=body, headers=headers).raise_for_status()

    gateway = gateway_for(deliver)
    gateway.app.state.tracer = tracing.Tracer("rail-gateway", exporter)
    rail = HttpRailClient("http://gateway", GATEWAY_KEY, http=gateway,
                          breaker=CircuitBreaker("rail-gateway", failure_threshold=3))
    previous = tracing.default_tracer()
    tracing.configure("bank-worker", exporter)
    worker = Worker(db, payment_handlers(db, rail), worker_id="trace-test", base_delay_s=0,
                    rng=random.Random(1))
    yield SimpleNamespace(bank=bank, worker=worker, spans=exporter.spans, db=db)
    tracing.configure(previous.service, previous.exporter)


def test_one_payment_is_one_trace_across_api_worker_gateway_and_webhook(traced, make_account):
    account = make_account(60_000)
    incoming = "00-11112222333344445555666677778888-1111222233334444-01"
    response = traced.bank.post(
        "/v2/payments", headers={"Idempotency-Key": "trace-1", "traceparent": incoming},
        json={"from_account_id": account, "amount": {"value_cents": 2_500, "currency": "USD"},
              "payee": {"beneficiary_id": "ben_landlord", "rail": "rtp"}})
    assert response.status_code == 202
    trace_id = response.headers["X-Trace-ID"]
    assert trace_id == "11112222333344445555666677778888"         # the caller's trace, continued
    traced.worker.run_until_idle()
    spans = [s for s in traced.spans if s["trace_id"] == trace_id]
    names = [s["name"] for s in spans]
    for expected in ("POST /v2/payments", "ledger.hold", "outbox.add payment.submitted",
                     "worker payment.submitted", "rail-gateway POST /v1/rail-payments",
                     "POST /v1/rail-payments", "webhook POST /v1/webhooks/payment-rail",
                     "POST /v1/webhooks/payment-rail", "worker rail.outcome", "ledger.hold_capture"):
        assert expected in names, (expected, names)
    assert {s["service"] for s in spans} == {"bank-api", "bank-worker", "rail-gateway"}
    ids = {s["span_id"]: s for s in spans}
    def parent(name):
        return ids[next(s for s in spans if s["name"] == name)["parent_span_id"]]["name"]
    assert parent("worker payment.submitted") == "outbox.add payment.submitted"     # via the outbox
    assert parent("POST /v1/rail-payments") == "rail-gateway POST /v1/rail-payments"  # via traceparent
    assert parent("POST /v1/webhooks/payment-rail") == "webhook POST /v1/webhooks/payment-rail"
    assert parent("ledger.hold_capture") == "worker rail.outcome"
    with traced.db.primary.connection() as conn:
        rows = conn.execute("SELECT traceparent FROM outbox_events ORDER BY id").fetchall()
    assert all(tracing.parse_traceparent(r["traceparent"]).trace_id == trace_id for r in rows)


def test_ai_calls_are_spans_with_model_tokens_and_cost(traced, make_account):
    from app.ai import fraud
    account = make_account(60_000)
    with traced.db.primary.connection() as conn:
        fraud.refresh_batch_features(conn, [account])       # fresh features: the model is used
    traced.bank.post("/v2/card-authorizations", headers={"Idempotency-Key": "card-trace"},
                     json={"account_id": account, "merchant_id": "mrc_gadget_hub",
                           "amount": {"value_cents": 2_000, "currency": "USD"},
                           "channel": "online", "location": "online"})
    ai = next(s for s in traced.spans if s["name"] == "ai fraud.score")
    assert ai["kind"] == "client" and ai["attributes"]["gen_ai.request.model"] == "fraud-lr-v1"
    assert ai["attributes"]["gen_ai.usage.input_tokens"] > 0
    assert "chb.ai.usd_micros" in ai["attributes"]
    assert ai["events"][0]["attributes"] == {"model": "fraud-lr-v1", "outcome": "ok"}


# ---------------------------------------------------------------- metrics


def test_histogram_percentiles_are_estimated_like_prometheus():
    h = Registry().histogram("lat_ms", "latency", ("sli",))
    for value in [3] * 90 + [40] * 9 + [1500]:
        h.observe(value, sli="x")
    assert h.count(sli="x") == 100
    assert 2 < h.quantile(0.50, sli="x") <= 5           # inside the (2, 5] bucket
    assert 25 < h.quantile(0.95, sli="x") <= 50
    assert 25 < h.quantile(0.99, sli="x") <= 50          # the 99th of 100 is a 40
    assert h.count_at_or_below(300, sli="x") == 99       # exact: 300 is a bucket boundary
    assert h.quantile(0.5, sli="other") is None


def test_metrics_endpoint_serves_prometheus_text_without_customer_ids(client, make_account):
    account = make_account(10_000)
    for _ in range(3):
        client.get(f"/v1/accounts/{account}/balance")
    client.post("/v1/transfers", json=transfer_body(account, make_account(), 100),
                headers={"Idempotency-Key": "m-1"})
    text = client.get("/metrics").text
    assert "# TYPE chb_http_request_duration_ms histogram" in text
    assert ('chb_http_requests_total{sli="balance_read",route="/v1/accounts/{account_id}/balance",'
            'method="GET",status_class="2xx"} 3') in text
    assert 'chb_http_request_duration_ms_bucket{sli="move_money",le="2000"} 1' in text
    assert "chb_outbox_queue_depth 0" in text and "chb_dead_letters 0" in text
    assert account not in text


# ---------------------------------------------------------------- SLOs and error budgets


def test_error_budget_arithmetic():
    move = slo.SLOS[0]
    assert move.objective == 0.9995 and round(move.budget_minutes(), 1) == 21.6     # Part 3
    budget = slo.Budget(move, total=100_000, bad=25)      # 50 allowed
    assert budget.allowed_bad == pytest.approx(50)
    assert budget.consumed == pytest.approx(0.5) and budget.remaining == pytest.approx(0.5)
    assert budget.burn_rate == pytest.approx(0.5) and budget.level == "ok"
    assert slo.Budget(move, 10_000, 30).level == "warn"   # burn rate 6
    assert slo.Budget(move, 10_000, 72).level == "page"   # burn rate 14.4
    assert slo.Budget(move, 0, 0).burn_rate == 0


def test_slos_are_computed_from_the_request_metrics():
    registry = monitoring.build_registry()
    for _ in range(98):
        monitoring.record_request(registry, "POST", "/v2/payments", 202, 40)
    monitoring.record_request(registry, "POST", "/v2/payments", 503, 5)
    monitoring.record_request(registry, "POST", "/v2/payments", 422, 2500)   # slow but not an error
    monitoring.record_request(registry, "GET", "/v1/accounts/{account_id}/balance", 200, 350)
    budgets = {b.slo.name: b for b in slo.evaluate_all(registry)}
    assert (budgets["move-money-availability"].total, budgets["move-money-availability"].bad) == (100, 1)
    assert budgets["move-money-availability"].burn_rate == pytest.approx(20)
    assert budgets["move-money-availability"].level == "page"
    assert budgets["move-money-latency"].bad == 1
    assert budgets["balance-read-latency"].bad == 1      # 350 ms is over the 300 ms target


def test_alert_levels_for_above_and_below_rules():
    rules = {r.signal: r for r in alerts.RULES}
    assert alerts.level_for(rules["queue_depth"], 499) == "ok"
    assert alerts.level_for(rules["queue_depth"], 500) == "warn"
    assert alerts.level_for(rules["queue_depth"], 950) == "page"
    assert alerts.level_for(rules["cache_hit_ratio"], 0.4) == "warn"   # below: warn only
    assert alerts.level_for(rules["unbalanced_ledger"], 1) == "page"    # correctness: first case pages
    assert alerts.level_for(rules["replica_lag_s"], None) == "ok"


# ---------------------------------------------------------------- business checks


def _payment(client, account, key, payee="ben_landlord", cents=2_500):
    return client.post("/v2/payments", headers={"Idempotency-Key": key}, json={
        "from_account_id": account, "amount": {"value_cents": cents, "currency": "USD"},
        "payee": {"beneficiary_id": payee, "rail": "rtp"}})


def test_a_202_can_still_be_a_failed_payment(traced, make_account):
    """Part 31's key idea: every HTTP number green, the banking transaction failed."""
    account = make_account(60_000)
    assert _payment(traced.bank, account, "k-ok").status_code == 202
    assert _payment(traced.bank, account, "k-closed", payee="ben_closed_9").status_code == 202
    traced.worker.run_until_idle()
    status = traced.bank.get("/ops/status").json()
    move = next(s for s in status["slos"] if s["name"] == "move-money-availability")
    assert move["sli_value"] == 1.0 and move["level"] == "ok"            # HTTP: 100% success
    check = next(c for c in status["business_checks"] if c["name"] == "accepted_but_failed")
    assert check["count"] == 1 and "failed: account_closed" in check["examples"][0]
    alert = next(a for a in status["alerts"] if a["signal"] == "accepted_but_failed")
    assert alert["level"] == "warn"


def test_stuck_payments_and_duplicates_are_found(client_for, make_account):
    client = client_for(ops_stuck_after_s=0, ops_duplicate_window_s=600)
    account = make_account(60_000)
    _payment(client, account, "dup-1", cents=7_777)
    _payment(client, account, "dup-1", cents=7_777)                 # same key: a safe replay
    _payment(client, account, "dup-2", cents=7_777)                 # new key: a second payment
    status = client.get("/ops/status").json()
    checks = {c["name"]: c for c in status["business_checks"]}
    assert checks["duplicate_attempts"]["count"] == 1
    assert checks["payments_stuck"]["count"] == 2                   # nobody ran the worker
    assert checks["accepted_but_failed"]["count"] == 2              # accepted, never completed
    assert {a["signal"]: a["level"] for a in status["alerts"]}["payments_stuck"] == "warn"


def test_unreconciled_and_unbalanced_checks_catch_what_should_never_happen(db, make_account,
                                                                           client):
    account = make_account(60_000)
    assert _payment(client, account, "rec-1").status_code == 202
    with db.primary.connection() as conn:
        assert all(c.ok for c in business_checks.run_all(conn, 900, 600))
        # A bug marks the payment settled without capturing the hold:
        conn.execute("UPDATE payments SET status = 'settled'")
        # and someone disables the balance trigger and posts half a transaction:
        conn.execute("ALTER TABLE ledger_entries DISABLE TRIGGER ledger_entries_balanced")
        txn = conn.execute("INSERT INTO ledger_transactions (kind) VALUES ('transfer')"
                           " RETURNING id").fetchone()["id"]
        conn.execute("INSERT INTO ledger_entries (transaction_id, account_id, layer, amount_cents)"
                     " VALUES (%s, %s, 'posted', 100)", (txn, account))
        conn.execute("ALTER TABLE ledger_entries ENABLE TRIGGER ledger_entries_balanced")
        checks = {c.name: c for c in business_checks.run_all(conn, 900, 600)}
    assert checks["unreconciled_entries"].count == 1
    assert checks["unreconciled_entries"].examples == ["pay_1 settled / hold open"]
    assert checks["unbalanced_ledger"].count == 1


def test_ops_status_needs_the_api_key_and_metrics_does_not(client):
    assert client.get("/ops/status", headers={"X-API-Key": "wrong-key-wrong-key"}).status_code == 401
    assert client.get("/metrics", headers={"X-API-Key": ""}).status_code == 200
    assert "Deprecation" not in client.get("/metrics").headers


def test_the_dashboard_renders_html_and_terminal_views(client, make_account):
    account = make_account(10_000)
    client.get(f"/v1/accounts/{account}/balance")
    status = client.get("/ops/status").json()
    page = dashboard.render(status)
    assert page.startswith("<!DOCTYPE html>") and "Is the money right?" in page
    assert "SIMULATED" in page and "<script" not in page
    from html.parser import HTMLParser
    HTMLParser().feed(page)                                          # parses
    text = dashboard.terminal(status)
    assert "IS THE MONEY RIGHT?" in text and "balance-read-latency" in text
