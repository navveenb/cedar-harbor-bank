"""V8 (Part 28): contract tests between the bank and the rail gateway.

One file, tests/contracts/rail_gateway_v1.json, says what the bank relies on.
Each side is tested against it ALONE, without the other running:

* provider: the gateway honours every interaction (status, fields, values,
  idempotency, and the webhook it sends: fields and signature).
* consumer: the bank's client sends only the contract's requests and copes
  with the contract's answers; the bank's webhook accepts the contract's
  event and refuses anything else.

An end-to-end test (tests/test_services_e2e.py) needs both services up and
says little about which side broke. A contract test fails on the side that
changed, before it is deployed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import httpx
import pytest

from app.rail_client import HttpRailClient
from app.rails import RailAck, RailEvent, RailRequestInvalid
from tests.conftest import GATEWAY_KEY, WEBHOOK_SECRET

CONTRACT = json.loads((Path(__file__).parent / "contracts" / "rail_gateway_v1.json").read_text())
TYPES = {"str": str, "int": int}


def _matches(body: dict, response: dict) -> list[str]:
    problems = [f"{name} is missing or not {kind}" for name, kind in response.get("fields", {}).items()
                if not isinstance(body.get(name), TYPES[kind])]
    problems += [f"{name} is {body.get(name)!r}, not {value!r}"
                 for name, value in response.get("values", {}).items() if body.get(name) != value]
    return problems


# ---------------------------------------------------------------- provider: the gateway


def test_the_gateway_honours_every_interaction(gateway_for):
    webhooks: list[tuple[bytes, dict]] = []
    gateway = gateway_for(lambda body, headers: webhooks.append((body, headers)))
    answers = []
    for interaction in CONTRACT["interactions"]:
        request, expected = interaction["request"], interaction["response"]
        headers = {"X-Service-Key": "not-the-key"} if request.get("no_service_key") else {}
        answer = gateway.request(request["method"], request["path"], json=request.get("body"),
                                 headers=headers)
        answers.append(answer)
        assert answer.status_code == expected["status"], interaction["name"]
        if expected["status"] < 300:
            assert _matches(answer.json(), expected) == [], interaction["name"]
        if "same_as" in expected:
            assert answer.json() == answers[expected["same_as"]].json(), interaction["name"]
    _check_webhooks(webhooks)


def _check_webhooks(webhooks: list[tuple[bytes, dict]]) -> None:
    contract = CONTRACT["webhook"]
    expected = {i["request"]["body"]["payment_ref"]: i["webhook"]
                for i in CONTRACT["interactions"] if "webhook" in i}
    seen = {}
    for body, headers in webhooks:
        event = json.loads(body)
        assert set(event) == set(contract["fields"])
        assert all(isinstance(event[k], TYPES[t]) for k, t in contract["fields"].items())
        assert event["outcome"] in contract["outcomes"]
        signature = "sha256=" + hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
        assert hmac.compare_digest(headers[contract["signature_header"]], signature)
        seen[event["payment_ref"]] = {"outcome": event["outcome"], "reason": event["reason"]}
    assert seen == expected


# ---------------------------------------------------------------- consumer: the bank


class ContractRail:
    """Plays the gateway from the contract only, and fails on any request it does not list."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content) if request.content else None
        for interaction in CONTRACT["interactions"]:
            wanted = interaction["request"]
            if (request.method, request.url.path) == (wanted["method"], wanted["path"]) and \
                    body == wanted.get("body") and not wanted.get("no_service_key"):
                return httpx.Response(interaction["response"]["status"],
                                      json=_example(interaction["response"], wanted))
        raise AssertionError(f"the bank sent a request the contract does not list: "
                             f"{request.method} {request.url.path} {body}")


def _example(response: dict, request: dict) -> dict:
    """A response body built from the contract: its values, and a sample for each field."""
    samples = {"str": "x", "int": 1}
    body = {name: samples[kind] for name, kind in response.get("fields", {}).items()}
    body |= {"payment_ref": request.get("body", {}).get("payment_ref", request["path"].split("/")[-1]),
             "rail_reference": "rr_contract"} if response.get("fields") else {}
    return body | response.get("values", {})


@pytest.fixture
def bank_client() -> tuple[HttpRailClient, ContractRail]:
    rail = ContractRail()
    http = httpx.Client(base_url="http://rail-gateway.test", transport=httpx.MockTransport(rail))
    return HttpRailClient("http://rail-gateway.test", GATEWAY_KEY, http=http), rail


def test_the_bank_sends_only_contract_requests_and_reads_the_answers(bank_client):
    client, rail = bank_client
    assert client.submit("pay_42", "rtp", "ben_landlord", 12_345) == RailAck("rr_contract")
    event = client.status("pay_42")
    assert isinstance(event, RailEvent) and event.outcome == "settled"
    assert client.status("pay_404") is None  # never reached the rail: safe to send again
    assert all(r.headers["X-Service-Key"] == GATEWAY_KEY for r in rail.requests)
    with pytest.raises(RailRequestInvalid):
        client.submit("pay_44", "rtp", "ben_landlord", 0)  # 422 in the contract: do not retry


def test_a_request_outside_the_contract_is_caught(bank_client):
    client, _ = bank_client
    with pytest.raises(AssertionError, match="does not list"):
        client.submit("pay_42", "rtp", "ben_landlord", 99)  # same ref, other amount


def test_the_banks_webhook_takes_the_contract_event_and_nothing_else(client_for):
    bank = client_for(rail_webhook_secret=WEBHOOK_SECRET)
    contract = CONTRACT["webhook"]

    def post(event: dict, secret: str = WEBHOOK_SECRET) -> httpx.Response:
        body = json.dumps(event).encode()
        signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return bank.post(contract["path"], content=body,
                         headers={contract["signature_header"]: signature})

    event = {"event_id": "rr_contract-outcome", "payment_ref": "pay_42",
             "rail_reference": "rr_contract", "outcome": "settled", "reason": ""}
    assert set(event) == set(contract["fields"])
    first, again = post(event), post(event)
    assert first.status_code == again.status_code == 200
    assert (first.json()["accepted"], again.json()["duplicate"]) == (True, True)  # at least once
    assert post(event | {"outcome": "maybe"}).status_code == 400
    assert post(event, secret="someone-else").status_code == 401
