"""The extracted rail gateway service on its own (V5): API, idempotency, webhooks, chaos."""

from __future__ import annotations

import json

import pytest

from app.security import valid_webhook_signature
from tests.conftest import WEBHOOK_SECRET

INSTRUCTION = {"payment_ref": "pay_7", "rail": "rtp", "beneficiary_id": "ben_landlord",
               "amount_cents": 50_000, "currency": "USD"}


@pytest.fixture
def webhooks() -> list[tuple[bytes, dict]]:
    return []


@pytest.fixture
def gateway(gateway_for, webhooks):
    return gateway_for(lambda body, headers: webhooks.append((body, headers)))


def test_service_key_is_required(gateway):
    response = gateway.post("/v1/rail-payments", json=INSTRUCTION, headers={"X-Service-Key": "wrong"})
    assert response.status_code == 401


def test_accepts_once_and_reports_a_signed_outcome(gateway, webhooks):
    first = gateway.post("/v1/rail-payments", json=INSTRUCTION)
    again = gateway.post("/v1/rail-payments", json=INSTRUCTION)
    assert first.status_code == again.status_code == 202
    assert first.json()["rail_reference"] == again.json()["rail_reference"]  # idempotent
    body, headers = webhooks[0]
    # The bank's own check (app/security.py) accepts the gateway's signature.
    assert valid_webhook_signature(WEBHOOK_SECRET, body, headers["X-Rail-Signature"])
    assert json.loads(body)["outcome"] == "settled"
    assert json.loads(webhooks[1][0])["event_id"] == json.loads(body)["event_id"]  # a resend


def test_closed_accounts_are_rejected(gateway, webhooks):
    gateway.post("/v1/rail-payments", json=INSTRUCTION | {"beneficiary_id": "ben_closed_1"})
    assert json.loads(webhooks[0][0])["outcome"] == "rejected"


def test_status_says_what_the_rail_knows(gateway):
    assert gateway.get("/v1/rail-payments/pay_7").status_code == 404
    gateway.post("/v1/rail-payments", json=INSTRUCTION)
    status = gateway.get("/v1/rail-payments/pay_7").json()
    assert status["outcome"] == "settled" and status["event_id"].endswith("-outcome")


def test_chaos_failing_duplicating_and_silent(gateway, webhooks):
    gateway.put("/v1/chaos", json={"failure_rate": 1.0})
    assert gateway.post("/v1/rail-payments", json=INSTRUCTION).status_code == 503
    gateway.put("/v1/chaos", json={"failure_rate": 0.0, "duplicate_rate": 1.0})
    gateway.post("/v1/rail-payments", json=INSTRUCTION)
    assert len(webhooks) == 2
    gateway.put("/v1/chaos", json={"duplicate_rate": 0.0, "deliver_webhooks": False})
    gateway.post("/v1/rail-payments", json=INSTRUCTION | {"payment_ref": "pay_8"})
    assert len(webhooks) == 2  # the outcome was never pushed: a lost webhook


def test_invalid_instruction_is_refused(gateway):
    assert gateway.post("/v1/rail-payments", json=INSTRUCTION | {"amount_cents": 10.5}).status_code == 422
    assert gateway.post("/v1/rail-payments", json=INSTRUCTION | {"currency": "EUR"}).status_code == 422
