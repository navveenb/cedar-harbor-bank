"""API versioning (V5): /v1 frozen, /v2 beside it, unversioned paths deprecated. V8: v2 history."""

from __future__ import annotations

from tests.conftest import transfer_body

# The v1 payment contract as V4 shipped it. Changing this list is a breaking change.
V1_PAYMENT_FIELDS = {"payment_id", "status", "from_account_id", "rail", "beneficiary_id",
                     "amount_cents", "currency", "description", "rail_reference",
                     "failure_reason", "created_at", "updated_at"}
V1_TRANSFER_FIELDS = {"transfer_id", "status", "from_account_id", "to_account_id",
                      "amount_cents", "currency", "description", "created_at"}


def v1_payment(account_id, cents=1_000):
    return {"from_account_id": account_id, "rail": "ach", "beneficiary_id": "ben_landlord",
            "amount_cents": cents}


def v2_payment(account_id, cents=1_000, currency="USD"):
    return {"from_account_id": account_id, "amount": {"value_cents": cents, "currency": currency},
            "payee": {"beneficiary_id": "ben_landlord", "rail": "ach"}}


def test_v1_contract_is_unchanged(client, make_account):
    sender, receiver = make_account(10_000), make_account()
    payment = client.post("/v1/payments", json=v1_payment(sender), headers={"Idempotency-Key": "a"})
    transfer = client.post("/v1/transfers", json=transfer_body(sender, receiver, 100),
                           headers={"Idempotency-Key": "b"})
    assert set(payment.json()) == V1_PAYMENT_FIELDS
    assert set(transfer.json()) == V1_TRANSFER_FIELDS
    assert set(client.get(f"/v1/payments/{payment.json()['payment_id']}").json()) == V1_PAYMENT_FIELDS


def test_unversioned_paths_still_work_and_say_they_are_deprecated(client, make_account):
    account_id = make_account(10_000)
    old = client.get(f"/accounts/{account_id}/balance")
    new = client.get(f"/v1/accounts/{account_id}/balance")
    assert old.json() == new.json()
    assert old.headers["Deprecation"] == "true"
    assert old.headers["Link"] == f'</v1/accounts/{account_id}/balance>; rel="successor-version"'
    assert "Deprecation" not in new.headers
    assert "Deprecation" not in client.get("/health").headers


def test_v2_payment_shape(client, make_account):
    account_id = make_account(10_000)
    created = client.post("/v2/payments", json=v2_payment(account_id), headers={"Idempotency-Key": "c"})
    body = created.json()
    assert created.status_code == 202
    assert body["id"].startswith("pay_") and body["amount"] == {"value_cents": 1_000, "currency": "USD"}
    assert body["payee"] == {"beneficiary_id": "ben_landlord", "rail": "ach"}
    read = client.get(f"/v2/payments/{body['id']}").json()
    assert read["steps"][0]["step"] == "reserve_funds"


def test_one_payment_two_representations(client, make_account):
    account_id = make_account(10_000)
    via_v2 = client.post("/v2/payments", json=v2_payment(account_id), headers={"Idempotency-Key": "d"})
    number = int(via_v2.json()["id"].removeprefix("pay_"))
    via_v1 = client.get(f"/v1/payments/{number}").json()
    assert via_v1["amount_cents"] == 1_000 and via_v1["payment_id"] == number


def test_same_key_across_versions_is_one_payment(client, make_account):
    account_id = make_account(10_000)
    first = client.post("/v1/payments", json=v1_payment(account_id), headers={"Idempotency-Key": "e"})
    again = client.post("/v2/payments", json=v2_payment(account_id), headers={"Idempotency-Key": "e"})
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == f"pay_{first.json()['payment_id']}"
    assert client.get(f"/v1/accounts/{account_id}/balance").json()["available_cents"] == 9_000


def test_v2_requires_a_currency_and_only_usd_exists(client, make_account):
    account_id = make_account(10_000)
    missing = v2_payment(account_id)
    del missing["amount"]["currency"]
    for body in (missing, v2_payment(account_id, currency="EUR")):
        assert client.post("/v2/payments", json=body, headers={"Idempotency-Key": "f"}).status_code == 422


def test_v2_history_sends_20_rows_by_default_and_v1_keeps_50(client, make_account):
    """V8: the spec's data budget (20 rows) in v2; v1's frozen contract keeps 50."""
    sender, receiver = make_account(1_000_000), make_account()
    for n in range(60):
        client.post("/v1/transfers", json=transfer_body(sender, receiver, 100 + n),
                    headers={"Idempotency-Key": f"hist-{n}"})
    v2 = client.get(f"/v2/accounts/{sender}/transactions")
    v1 = client.get(f"/v1/accounts/{sender}/transactions")
    assert v2.status_code == 200 and len(v2.json()["entries"]) == 20
    assert len(v1.json()["entries"]) == 50
    assert v2.json()["entries"] == v1.json()["entries"][:20]
    more = client.get(f"/v2/accounts/{sender}/transactions", params={"limit": 100}).json()
    assert len(more["entries"]) == 61 and more["next_before"] is None
    assert client.get(f"/v2/accounts/{sender}/transactions", params={"limit": 201}).status_code == 422
    assert "Deprecation" not in v2.headers and v2.headers["X-Release"] == "v8"
