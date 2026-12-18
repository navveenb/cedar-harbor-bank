"""POST /transfers: validation, idempotency and business rules over HTTP."""

from __future__ import annotations

import pytest

from tests.conftest import API_KEY, available, transfer_body


def _post(client, body: dict, key: str | None = "key-1", **headers):
    if key is not None:
        headers["Idempotency-Key"] = key
    return client.post("/transfers", json=body, headers=headers)


def test_transfer_moves_money(client, db, make_account):
    sender, receiver = make_account(10_000), make_account()
    response = _post(client, transfer_body(sender, receiver, 2_550, "Rent share"))
    assert response.status_code == 201
    assert response.json()["status"] == "posted"
    assert response.json()["amount_cents"] == 2_550
    assert (available(db, sender), available(db, receiver)) == (7_450, 2_550)


def test_idempotency_key_is_required(client, make_account):
    sender, receiver = make_account(10_000), make_account()
    response = _post(client, transfer_body(sender, receiver, 100), key=None)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "idempotency_key_required"


def test_same_key_same_body_returns_same_result(client, db, make_account):
    sender, receiver = make_account(10_000), make_account()
    body = transfer_body(sender, receiver, 1_000)
    first, second = _post(client, body), _post(client, body)
    assert (first.status_code, second.status_code) == (201, 201)
    assert first.json() == second.json()
    assert second.headers["Idempotent-Replayed"] == "true"
    assert available(db, sender) == 9_000


def test_same_key_different_body_is_rejected(client, db, make_account):
    sender, receiver = make_account(10_000), make_account()
    assert _post(client, transfer_body(sender, receiver, 1_000)).status_code == 201
    reused = _post(client, transfer_body(sender, receiver, 9_000))
    assert reused.status_code == 422
    assert reused.json()["error"]["code"] == "idempotency_key_reused"
    assert available(db, sender) == 9_000


def test_insufficient_funds_is_rejected_and_remembered(client, db, make_account):
    sender, receiver = make_account(500), make_account()
    body = transfer_body(sender, receiver, 501)
    first = _post(client, body)
    assert first.status_code == 422
    assert first.json()["error"]["code"] == "insufficient_funds"
    assert _post(client, body).json() == first.json()
    assert available(db, sender) == 500


@pytest.mark.parametrize("amount", [10.5, 100.0, "1050", 0, -100, True, 100_000_001])
def test_amount_must_be_positive_integer_cents(client, make_account, amount):
    sender, receiver = make_account(10_000), make_account()
    response = _post(client, transfer_body(sender, receiver, amount))
    assert response.status_code == 422


@pytest.mark.parametrize("change", [
    {"to_account_id": "SAME"},
    {"from_account_id": "not-an-account"},
    {"description": "line\nbreak"},
    {"unexpected": "field"},
])
def test_invalid_bodies_are_rejected(client, make_account, change):
    sender, receiver = make_account(10_000), make_account()
    body = transfer_body(sender, receiver, 100) | change
    if body["to_account_id"] == "SAME":
        body["to_account_id"] = sender
    assert _post(client, body).status_code == 422


def test_unknown_account_is_rejected(client, make_account):
    sender = make_account(10_000)
    response = _post(client, transfer_body(sender, "acc_missing", 100))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unknown_account"


@pytest.mark.parametrize("api_key", [None, "wrong-key-wrong-key"])
def test_api_key_is_required(client, make_account, api_key):
    sender, receiver = make_account(10_000), make_account()
    headers = {"X-API-Key": api_key} if api_key else {}
    if api_key is None:
        client.headers.pop("X-API-Key")
    response = _post(client, transfer_body(sender, receiver, 100), **headers)
    client.headers["X-API-Key"] = API_KEY
    assert response.status_code == 401
