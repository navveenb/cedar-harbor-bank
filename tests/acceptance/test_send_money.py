"""Acceptance tests for send money: Part 5's challenge, Part 6's answer. Owned by people.

Each test is one scenario, written as Given, When, Then, with the expected
results read from expected_results.json (people own both). The scenarios use
the public API, as a client would.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from tests.conftest import API_KEY, available, transfer_body

EXPECTED = json.loads((Path(__file__).with_name("expected_results.json")).read_text())
SEND = EXPECTED["send_money"]


def _entries(db, transaction_id: int) -> list[dict]:
    with db.primary.connection() as conn:
        return conn.execute("SELECT account_id, layer, amount_cents FROM ledger_entries"
                            " WHERE transaction_id = %s ORDER BY amount_cents", (transaction_id,)).fetchall()


def _count(db, sql: str) -> int:
    with db.primary.connection() as conn:
        return conn.execute(sql).fetchone()["n"]


def test_scenario_1_a_normal_send(client, db, make_account):
    """Given Alice's available balance is $1,200.00 and Bob is another Cedar Harbor customer
    When Alice sends $500.00 to Bob with idempotency key K1
    Then a debit of $500.00 to Alice and a credit of $500.00 to Bob post in one transaction,
         summing to zero
    And Alice's available balance is $700.00
    And the status is completed, acknowledged within 2 seconds
    And an audit record shows who sent it and when"""
    alice, bob = make_account(SEND["alice_opening_cents"]), make_account()
    started = time.perf_counter()
    answer = client.post("/v1/transfers", json=transfer_body(alice, bob, SEND["amount_cents"]),
                         headers={"Idempotency-Key": "K1"})
    elapsed_ms = (time.perf_counter() - started) * 1000
    body = answer.json()
    assert answer.status_code == 201 and body["status"] == SEND["status"]
    assert elapsed_ms < SEND["acknowledged_within_ms"]
    entries = _entries(db, body["transfer_id"])
    assert [(e["account_id"], e["amount_cents"]) for e in entries] == [
        (alice, -SEND["amount_cents"]), (bob, SEND["amount_cents"])]
    assert sum(e["amount_cents"] for e in entries) == 0
    assert available(db, alice) == SEND["alice_after_cents"]
    assert available(db, bob) == SEND["bob_after_cents"]
    with db.primary.connection() as conn:  # who (the client) and when, kept with the key
        audit = conn.execute("SELECT client_id, created_at, response_body FROM idempotency_keys"
                             " WHERE key = 'K1'").fetchone()
    assert audit["client_id"] and audit["created_at"] and audit["response_body"] == body
    # Not simulated: the device. The demo API key identifies the client, not a device.


def test_scenario_2_a_retry_with_the_same_idempotency_key(client, db, make_account):
    """Given scenario 1 has completed
    When the same request with key K1 arrives again
    Then no new ledger entries are posted
    And the response is the original result
    And Alice's available balance is still $700.00
    And the same key with a different amount is rejected"""
    alice, bob = make_account(SEND["alice_opening_cents"]), make_account()
    request = transfer_body(alice, bob, SEND["amount_cents"])
    first = client.post("/v1/transfers", json=request, headers={"Idempotency-Key": "K1"})
    entries_before = _count(db, "SELECT count(*) AS n FROM ledger_entries")
    again = client.post("/v1/transfers", json=request, headers={"Idempotency-Key": "K1"})
    assert _count(db, "SELECT count(*) AS n FROM ledger_entries") == entries_before
    assert again.json() == first.json() and again.headers["Idempotent-Replayed"] == "true"
    assert available(db, alice) == SEND["alice_after_cents"]
    other = client.post("/v1/transfers", json=transfer_body(alice, bob, SEND["amount_cents"] + 1),
                        headers={"Idempotency-Key": "K1"})
    rule = SEND["retry_same_key_other_amount"]
    assert (other.status_code, other.json()["error"]["code"]) == (rule["status_code"], rule["code"])
    assert available(db, alice) == SEND["alice_after_cents"]


def test_scenario_3_insufficient_available_balance(client, db, make_account):
    """Given Alice's available balance is $300.00 and the account has no overdraft limit
    When Alice sends $500.00 to Bob
    Then the payment is declined ("Not enough available balance" in the app)
    And no ledger entries and no hold are posted
    And the status is failed, and a retry gets the same answer"""
    rule = SEND["insufficient"]
    alice, bob = make_account(rule["alice_opening_cents"]), make_account()
    entries_before = _count(db, "SELECT count(*) AS n FROM ledger_entries")
    answer = client.post("/v1/transfers", json=transfer_body(alice, bob, SEND["amount_cents"]),
                         headers={"Idempotency-Key": "K3"})
    assert (answer.status_code, answer.json()["error"]["code"]) == (rule["status_code"], rule["code"])
    assert _count(db, "SELECT count(*) AS n FROM ledger_entries") == entries_before
    assert available(db, alice) == rule["alice_opening_cents"]
    retry = client.post("/v1/transfers", json=transfer_body(alice, bob, SEND["amount_cents"]),
                        headers={"Idempotency-Key": "K3"})
    assert retry.json() == answer.json()


def test_scenario_4_a_payment_held_for_fraud_review():
    """Given the fraud rules hold payments above $400.00 to a payee added today (illustrative)
    When Alice sends $500.00 to a payee added an hour ago
    Then a hold of $500.00 reduces Alice's available balance and no money leaves
    And the status is "pending", shown as "held for review"
    And a case is assigned to a fraud analyst
    And if the analyst rejects it, the hold is released and the status is "failed" """
    pytest.skip("NOT BUILT: " + EXPECTED["not_built"]["scenario_4"])


def test_scenario_5_an_ach_payment_after_the_cut_off():
    """Given today is a business day and our ACH cut-off is 2:00 PM Eastern (illustrative)
    When Alice sends $500.00 at 4:30 PM to an account at another bank
    Then the review screen shows the next business day as the expected date before Alice confirms
    And the payment goes in the next business day's ACH file
    And the status is "pending" until it settles"""
    pytest.skip("NOT BUILT: " + EXPECTED["not_built"]["scenario_5"])


def test_the_api_key_identifies_the_client_in_the_audit_record(client, db, make_account):
    """Part of scenario 1's audit line: the record names the client that sent it."""
    alice, bob = make_account(SEND["alice_opening_cents"]), make_account()
    client.post("/v1/transfers", json=transfer_body(alice, bob, 100), headers={"Idempotency-Key": "K9"})
    with db.primary.connection() as conn:
        row = conn.execute("SELECT client_id FROM idempotency_keys WHERE key = 'K9'").fetchone()
    assert row["client_id"] and API_KEY not in row["client_id"]  # never the key itself
