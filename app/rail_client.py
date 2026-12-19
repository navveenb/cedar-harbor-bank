"""The bank's client for the rail gateway service (V5, ADR 0017).

Every call to another service needs three things decided up front:

1. **Timeouts.** Connect 0.5 s, read 2 s (settable). Without them one slow
   gateway holds every worker forever.
2. **What a failure means.** The type of error says whether the instruction
   could have been accepted:
   * connection refused / connect timeout / 503 -> RailUnavailable: it was
     not accepted; retry later.
   * read timeout / dropped connection / other 5xx -> RailOutcomeUnknown: it
     may have been accepted; ask (status) before doing anything else.
   * other 4xx -> RailRequestInvalid: retrying will not help.
3. **A circuit breaker**, so a dead gateway costs nothing but a fast error.

The same payment_ref is sent on every attempt, so the gateway pays once.
"""

from __future__ import annotations

import httpx

from app.circuit_breaker import CircuitBreaker, CircuitOpen
from telemetry import tracing
from app.rails import RailAck, RailEvent, RailOutcomeUnknown, RailRequestInvalid, RailUnavailable

_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_MAYBE_SENT = (httpx.ReadTimeout, httpx.WriteTimeout, httpx.ReadError, httpx.WriteError,
               httpx.RemoteProtocolError)


class HttpRailClient:
    def __init__(self, base_url: str, service_key: str, connect_timeout_s: float = 0.5,
                 read_timeout_s: float = 2.0, breaker: CircuitBreaker | None = None,
                 http: httpx.Client | None = None) -> None:
        self.breaker = breaker or CircuitBreaker("rail-gateway", failure_threshold=5,
                                                 reset_after_s=10.0)
        # Timeouts live on the client, so every call has them. (A client passed
        # in, such as a test client, brings its own.)
        timeout = httpx.Timeout(read_timeout_s, connect=connect_timeout_s)
        self._http = http or httpx.Client(base_url=base_url, timeout=timeout)
        self._headers = {"X-Service-Key": service_key}

    def submit(self, payment_ref: str, rail: str, beneficiary: str, amount_cents: int) -> RailAck:
        body = {"payment_ref": payment_ref, "rail": rail, "beneficiary_id": beneficiary,
                "amount_cents": amount_cents, "currency": "USD"}
        response = self._call("POST", "/v1/rail-payments", json=body)
        if response.status_code != 202:
            raise RailRequestInvalid(f"gateway refused the instruction: {response.status_code}")
        return RailAck(response.json()["rail_reference"])

    def status(self, payment_ref: str) -> RailEvent | None:
        response = self._call("GET", f"/v1/rail-payments/{payment_ref}")
        if response.status_code == 404:
            return None  # it never reached the rail: sending it again is safe
        if response.status_code != 200:
            raise RailRequestInvalid(f"unexpected status answer: {response.status_code}")
        return RailEvent(**response.json())

    def close(self) -> None:
        self._http.close()

    def _call(self, method: str, path: str, **kwargs) -> httpx.Response:
        """One HTTP call, as a client span whose traceparent goes in the headers (V7)."""
        template = "/v1/rail-payments/{payment_ref}" if method == "GET" else path
        with tracing.span(f"rail-gateway {method} {template}", tracing.CLIENT,
                          attributes={"http.request.method": method, "url.template": template,
                                      "server.address": "rail-gateway"}) as span:
            response = self._call_inner(method, path, **kwargs)
            span.set_attribute("http.response.status_code", response.status_code)
            return response

    def _call_inner(self, method: str, path: str, **kwargs) -> httpx.Response:
        """One HTTP call through the breaker, with errors sorted by what they mean."""
        try:
            self.breaker.before_call()
        except CircuitOpen as exc:
            raise RailUnavailable(str(exc)) from None
        try:
            response = self._http.request(method, path, headers=tracing.inject(dict(self._headers)),
                                          **kwargs)
        except _NOT_SENT as exc:
            self.breaker.record_failure()
            raise RailUnavailable(f"gateway unreachable: {type(exc).__name__}") from exc
        except _MAYBE_SENT as exc:
            self.breaker.record_failure()
            raise RailOutcomeUnknown(f"no answer from the gateway: {type(exc).__name__}") from exc
        if response.status_code in (429, 503):
            self.breaker.record_failure()
            raise RailUnavailable(f"gateway busy or down: {response.status_code}")
        if response.status_code >= 500:
            self.breaker.record_failure()
            raise RailOutcomeUnknown(f"gateway error after receiving: {response.status_code}")
        self.breaker.record_success()
        return response
