"""Health, request ids, balances, history and logging."""

from __future__ import annotations

import json
import logging

from app import accounts, ledger
from app.observability import JsonFormatter, request_id_var
from tests.conftest import transfer_body


def test_health(client):
    response = client.get("/health", headers={"X-API-Key": ""})
    assert response.status_code == 200
    assert response.json()["databases"] == {"primary": "ok", "replica": "not_configured"}
    assert response.headers["X-Served-By"] == response.json()["instance"]


def test_request_id_is_echoed_or_generated(client):
    echoed = client.get("/health", headers={"X-Request-ID": "trace-abc_123"})
    assert echoed.headers["X-Request-ID"] == "trace-abc_123"
    generated = client.get("/health", headers={"X-Request-ID": "bad id with spaces"})
    assert len(generated.headers["X-Request-ID"]) == 32


def test_balance_shows_posted_pending_available(client, db, make_account):
    account_id = make_account(10_000)
    with db.primary.connection() as conn, conn.transaction():
        ledger.place_hold(conn, account_id, accounts.MERCHANT_ACCOUNT_ID, 2_000)
    body = client.get(f"/accounts/{account_id}/balance").json()
    assert body == {"account_id": account_id, "currency": "USD", "posted_cents": 10_000,
                    "pending_cents": -2_000, "available_cents": 8_000}


def test_unknown_account_is_404_and_bad_id_is_422(client):
    assert client.get("/accounts/acc_nobody/balance").status_code == 404
    assert client.get("/accounts/DROP TABLE/balance").status_code == 422


def test_history_is_newest_first_and_paginated(client, make_account):
    sender, receiver = make_account(10_000), make_account()
    for n in range(5):
        client.post("/transfers", json=transfer_body(sender, receiver, 100 + n),
                    headers={"Idempotency-Key": f"history-{n}"})
    first = client.get(f"/accounts/{sender}/transactions", params={"limit": 3}).json()
    assert [e["amount_cents"] for e in first["entries"]] == [-104, -103, -102]
    second = client.get(f"/accounts/{sender}/transactions",
                        params={"limit": 3, "before": first["next_before"]}).json()
    assert [e["amount_cents"] for e in second["entries"]] == [-101, -100, 10_000]


def test_logs_are_json_with_request_id():
    token = request_id_var.set("req-42")
    try:
        record = logging.LogRecord("cedar_harbor", logging.INFO, __file__, 1, "transfer", None, None)
        record.fields = {"status": 201}
        line = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(token)
    assert line["request_id"] == "req-42"
    assert line["msg"] == "transfer" and line["status"] == 201
