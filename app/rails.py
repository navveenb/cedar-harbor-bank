"""Payment rails: what the bank expects from one, and an in-process mock.

V5: the deployed bank reaches the rails through the rail gateway service
(services/rail_gateway) with app/rail_client.py. The in-process MockRail
below stays as a fast fake for tests, demos and single-process runs; both
offer the same two calls, submit() and status().

**Everything here is simulated.** No real ACH operator, RTP network or FedNow
service is involved, and the payees are synthetic ids like ``ben_landlord``.

How a rail talks to us in this simulator (close to how instant rails and
payment partners behave):

1. ``submit`` hands over a payment instruction. The rail answers with an
   acknowledgement (its own reference) or fails. ``payment_ref`` is our
   idempotency key at the rail: sending the same instruction twice must not
   pay twice.
2. Later, the rail reports the outcome (settled or rejected) as an event,
   delivered to us like a webhook. Partners deliver webhooks **at least
   once**, so the same event can arrive twice.

The mock can be made slow, failing or duplicating, to practise each failure:

* ``latency_s``      every submit waits this long (a slow partner)
* ``failure_rate``   share of submits that fail with RailUnavailable (an outage)
* ``fail_next``      fail exactly the next N submits (for tests and demos)
* ``duplicate_rate`` share of outcomes delivered twice (a duplicating partner)

A payee whose id starts with ``ben_closed`` is rejected ("account closed"), so
a demo can show a failed payment without randomness.

Real-world differences, on purpose: ACH works in batches with cut-off times and
returns can arrive days later; card networks authorise and capture separately.
Part 16 covers these; the mock treats every rail as instant.
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import psycopg

RAILS = ("ach", "rtp", "fednow")
SETTLED, REJECTED = "settled", "rejected"


class RailUnavailable(Exception):
    """The rail could not take the instruction (outage, 503, connection refused).

    The instruction was not accepted, so trying again later is safe.
    """


class RailOutcomeUnknown(Exception):
    """We sent the instruction but got no answer (timeout, dropped connection).

    The rail may or may not have accepted it. Never treat this as a failure and
    release the money: ask the rail (status) first. V5, ADR 0017.
    """


class RailRequestInvalid(Exception):
    """The rail refused the instruction itself (a 4xx): retrying will not help."""


@dataclass(frozen=True)
class RailAck:
    rail_reference: str


@dataclass(frozen=True)
class RailEvent:
    """The outcome of one payment, as the rail reports it."""

    event_id: str        # the rail's own id for this message; a redelivery repeats it
    payment_ref: str
    rail_reference: str
    outcome: str         # SETTLED or REJECTED
    reason: str = ""

    def to_dict(self) -> dict:
        return {"event_id": self.event_id, "payment_ref": self.payment_ref,
                "rail_reference": self.rail_reference, "outcome": self.outcome,
                "reason": self.reason}


@dataclass
class RailBehaviour:
    latency_s: float = 0.0
    failure_rate: float = 0.0
    duplicate_rate: float = 0.0
    fail_next: int = 0
    seed: int | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def should_fail(self, rng: random.Random) -> bool:
        with self._lock:
            if self.fail_next > 0:
                self.fail_next -= 1
                return True
        return rng.random() < self.failure_rate


class MockRail:
    """A pretend payment rail. Its records live in its own table, mock_rail_payments.

    In a real bank that table is the partner's database, not ours; keeping it
    in a table here means the mock remembers instructions across worker
    restarts, so its idempotency can be tested honestly.
    """

    def __init__(self, conninfo: str, deliver: Callable[[RailEvent], None],
                 behaviour: RailBehaviour | None = None) -> None:
        self._conninfo = conninfo
        self._deliver = deliver
        self.behaviour = behaviour or RailBehaviour()
        self._rng = random.Random(self.behaviour.seed)

    def submit(self, payment_ref: str, rail: str, beneficiary: str, amount_cents: int) -> RailAck:
        if self.behaviour.latency_s:
            time.sleep(self.behaviour.latency_s)
        if self.behaviour.should_fail(self._rng):
            raise RailUnavailable("mock rail: service unavailable (503)")
        outcome, reason = ((REJECTED, "account_closed") if beneficiary.startswith("ben_closed")
                           else (SETTLED, ""))
        with psycopg.connect(self._conninfo, autocommit=True) as conn:
            # The rail's idempotency: the same payment_ref is recorded once; a
            # repeat gets the original reference and outcome back.
            rail_reference, outcome, reason = conn.execute(
                """
                INSERT INTO mock_rail_payments
                       (payment_ref, rail, beneficiary, amount_cents, rail_reference, outcome, reason)
                VALUES (%(ref)s, %(rail)s, %(ben)s, %(amount)s,
                        'rr_' || substr(md5(%(ref)s), 1, 12), %(outcome)s, %(reason)s)
                ON CONFLICT (payment_ref) DO UPDATE
                   SET times_received = mock_rail_payments.times_received + 1
                RETURNING rail_reference, outcome, reason
                """,
                {"ref": payment_ref, "rail": rail, "ben": beneficiary, "amount": amount_cents,
                 "outcome": outcome, "reason": reason},
            ).fetchone()
        event = RailEvent(f"{rail_reference}-outcome", payment_ref, rail_reference, outcome, reason)
        # The rail (re)sends the outcome every time it is asked; a duplicating
        # rail sends it twice. The bank must cope with both.
        self._deliver(event)
        if self._rng.random() < self.behaviour.duplicate_rate:
            self._deliver(event)
        return RailAck(rail_reference)

    def status(self, payment_ref: str) -> RailEvent | None:
        """What the rail knows about an instruction; None if it never arrived."""
        with psycopg.connect(self._conninfo, autocommit=True) as conn:
            row = conn.execute(
                "SELECT rail_reference, outcome, reason FROM mock_rail_payments"
                " WHERE payment_ref = %s", (payment_ref,)).fetchone()
        if row is None:
            return None
        rail_reference, outcome, reason = row
        return RailEvent(f"{rail_reference}-outcome", payment_ref, rail_reference, outcome, reason)
