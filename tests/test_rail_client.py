"""The bank's HTTP client for the rail gateway: timeouts, error meaning, breaker (V5).

httpx.MockTransport plays the network, so every failure is exact and instant.
"""

from __future__ import annotations

import httpx
import pytest

from app.circuit_breaker import OPEN, CircuitBreaker
from app.rail_client import HttpRailClient
from app.rails import RailOutcomeUnknown, RailRequestInvalid, RailUnavailable


def client_with(handler, threshold: int = 5) -> tuple[HttpRailClient, list]:
    calls: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    http = httpx.Client(base_url="http://gateway", transport=httpx.MockTransport(transport))
    breaker = CircuitBreaker("test", failure_threshold=threshold, reset_after_s=60)
    return HttpRailClient("http://gateway", "key", breaker=breaker, http=http), calls


def submit(client):
    return client.submit("pay_1", "rtp", "ben_landlord", 50_000)


def raise_(exc):
    def handler(request):
        raise exc
    return handler


def test_accepted_instruction():
    client, calls = client_with(lambda r: httpx.Response(202, json={"rail_reference": "rr_1"}))
    assert submit(client).rail_reference == "rr_1"
    assert calls[0].headers["X-Service-Key"] == "key"


@pytest.mark.parametrize("handler, error", [
    (raise_(httpx.ConnectError("refused")), RailUnavailable),       # never reached the gateway
    (raise_(httpx.ConnectTimeout("slow connect")), RailUnavailable),
    (lambda r: httpx.Response(503), RailUnavailable),               # the gateway said "not now"
    (raise_(httpx.ReadTimeout("no answer")), RailOutcomeUnknown),   # sent; did it arrive?
    (raise_(httpx.RemoteProtocolError("dropped")), RailOutcomeUnknown),
    (lambda r: httpx.Response(500), RailOutcomeUnknown),
    (lambda r: httpx.Response(422), RailRequestInvalid),            # retrying will not help
])
def test_each_failure_says_whether_the_instruction_may_have_arrived(handler, error):
    client, _ = client_with(handler)
    with pytest.raises(error):
        submit(client)


def test_breaker_opens_and_stops_calling_the_gateway():
    client, calls = client_with(raise_(httpx.ConnectError("refused")), threshold=3)
    for _ in range(3):
        with pytest.raises(RailUnavailable):
            submit(client)
    assert client.breaker.state == OPEN
    with pytest.raises(RailUnavailable, match="circuit"):
        submit(client)
    assert len(calls) == 3  # the fourth call never touched the network


def test_client_errors_do_not_open_the_breaker():
    client, _ = client_with(lambda r: httpx.Response(422), threshold=1)
    with pytest.raises(RailRequestInvalid):
        submit(client)
    assert client.breaker.state != OPEN


def test_status_lookup():
    def handler(request):
        if request.url.path.endswith("pay_404"):
            return httpx.Response(404)
        return httpx.Response(200, json={"event_id": "rr_1-outcome", "payment_ref": "pay_1",
                                         "rail_reference": "rr_1", "outcome": "settled",
                                         "reason": ""})
    client, _ = client_with(handler)
    assert client.status("pay_404") is None
    assert client.status("pay_1").outcome == "settled"
