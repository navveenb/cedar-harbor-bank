"""The payment worker: takes events from the outbox and runs their consumer.

    CHB_DATABASE_URL=... python -m app.worker

Settings (environment variables, all optional):

    CHB_WORKER_ID            name in logs and in outbox_events.locked_by
    CHB_WORKER_BATCH         events claimed per round (default 10)
    CHB_WORKER_MAX_ATTEMPTS  deliveries before an event is dead-lettered (default 6)

    Which rail (V5): with CHB_RAIL_GATEWAY_URL set, the worker calls the rail
    gateway service over HTTP (timeouts + circuit breaker) and reconciles
    payments stuck in "sent" every 30 s:
    CHB_RAIL_GATEWAY_URL     e.g. http://127.0.0.1:8100
    CHB_RAIL_GATEWAY_KEY     the gateway's service key
    CHB_RAIL_READ_TIMEOUT_S  read timeout for gateway calls (default 2)

    Without it, the V4 in-process mock rail runs inside the worker:
    CHB_RAIL_LATENCY_MS      make the mock rail slow
    CHB_RAIL_FAILURE_RATE    share of rail calls that fail (0.0 to 1.0)
    CHB_RAIL_DUPLICATE_RATE  share of rail outcomes delivered twice (0.0 to 1.0)

    V7 (Parts 26 and 31):
    CHB_TRACES_PATH          append this worker's spans to a file (JSON lines)
    CHB_REGION_DATABASE_URLS "east=URL,west=URL", with CHB_WITNESS_PATH and
                             CHB_LEASE_TTL_S: follow the writer region (app/fencing.py)
    CHB_WORKER_RECONCILE_EVERY_S  how often reconcile runs (default 30)

    V8 (Part 30's chaos experiments):
    CHB_WORKER_RECONCILE_OLDER_THAN_S  ask the rail about payments "sent" longer than
                             this (default 60)

Run several workers to process faster: SKIP LOCKED keeps them off each
other's rows. The batch size is also a simple form of backpressure towards
the rail: a worker never has more than one batch in flight, however long the
queue grows. (The API side refuses new payments when the queue is too deep.)
"""

from __future__ import annotations

import logging
import os
import random
import signal
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from app import fencing, outbox, payment_saga, payments
from app.ai import disputes
from app.ai.gateway import AIGateway, build_gateway
from app.db import Database
from app.observability import configure_logging, log_event
from app.rail_client import HttpRailClient
from app.rails import MockRail, RailBehaviour
from telemetry import tracing

Handler = Callable[[outbox.Event], None]


@dataclass
class Worker:
    db: Database
    handlers: dict[str, Handler]
    worker_id: str = field(default_factory=lambda: f"{socket.gethostname()}-{os.getpid()}")
    batch_size: int = 10
    max_attempts: int = 6
    lease_s: float = 30.0
    base_delay_s: float = 0.5
    max_delay_s: float = 60.0
    rng: random.Random = field(default_factory=random.Random)
    # Optional housekeeping, run every periodic_every_s by run_forever (V5: reconcile).
    periodic: Callable[[], object] | None = None
    periodic_every_s: float = 30.0

    def run_once(self) -> int:
        """Claim one batch and process it. Returns how many events were claimed."""
        with self.db.primary.connection() as conn, conn.transaction():
            events = outbox.claim(conn, self.worker_id, self.batch_size, self.lease_s)
        for event in events:
            self._process(event)
        return len(events)

    def run_until_idle(self, max_rounds: int = 1_000) -> int:
        """Process until nothing is ready right now (tests and demos)."""
        total = 0
        for _ in range(max_rounds):
            claimed = self.run_once()
            if claimed == 0:
                return total
            total += claimed
        return total

    def run_forever(self, stop: threading.Event, idle_sleep_s: float = 0.5) -> None:
        next_periodic = time.monotonic() + self.periodic_every_s
        while not stop.is_set():
            try:
                if self.periodic and time.monotonic() >= next_periodic:
                    next_periodic = time.monotonic() + self.periodic_every_s
                    self.periodic()
                if self.run_once() == 0:
                    stop.wait(idle_sleep_s)
            except Exception as exc:  # noqa: BLE001 - e.g. database restarting: wait and retry
                log_event("worker round failed", logging.WARNING, error=type(exc).__name__)
                stop.wait(idle_sleep_s * 4)

    def _process(self, event: outbox.Event) -> None:
        # V7: a consumer span, child of the span that wrote the event (its traceparent).
        with tracing.span(f"worker {event.topic}", tracing.CONSUMER, parent=event.traceparent,
                          attributes={"messaging.destination.name": event.topic,
                                      "messaging.message.id": str(event.event_id),
                                      "chb.outbox.attempt": event.attempts}) as span:
            self._handle(event, span)

    def _handle(self, event: outbox.Event, span: tracing.Span) -> None:
        handler = self.handlers.get(event.topic)
        try:
            if handler is None:
                raise outbox.PoisonEvent(f"no consumer for topic {event.topic!r}")
            handler(event)
        except outbox.PoisonEvent as exc:
            span.record_error(exc)
            self._dead_letter(event, f"poison: {exc}")
        except Exception as exc:  # noqa: BLE001 - any failure: retry later or give up
            span.record_error(exc)
            error = f"{type(exc).__name__}: {exc}"
            if event.attempts >= self.max_attempts:
                self._dead_letter(event, error)
            else:
                delay = outbox.backoff_delay(event.attempts, self.base_delay_s,
                                             self.max_delay_s, self.rng)
                with self.db.primary.connection() as conn:
                    outbox.schedule_retry(conn, event, error, delay)
                log_event("event retry scheduled", logging.WARNING, topic=event.topic,
                          event_id=str(event.event_id), attempt=event.attempts,
                          delay_s=round(delay, 3), error=error)
        else:
            with self.db.primary.connection() as conn:
                outbox.mark_done(conn, event)
            log_event("event processed", topic=event.topic, event_id=str(event.event_id),
                      attempt=event.attempts)

    def _dead_letter(self, event: outbox.Event, error: str) -> None:
        with self.db.primary.connection() as conn:
            outbox.dead_letter(conn, event, error)
        log_event("event dead-lettered", logging.ERROR, topic=event.topic,
                  event_id=str(event.event_id), attempts=event.attempts, error=error)


def payment_handlers(db: Database, rail) -> dict[str, Handler]:
    """Which consumer handles which topic: the steps of the payment saga."""
    return {
        payments.SUBMITTED_TOPIC: lambda event: payment_saga.send_to_rail(db, rail, event),
        payments.RAIL_OUTCOME_TOPIC: lambda event: payment_saga.apply_rail_outcome(db, event),
    }


def ai_handlers(db: Database, gateway: AIGateway) -> dict[str, Handler]:
    """V6: the disputes agent prepares case files off the request path."""
    return {disputes.PREPARE_TOPIC: lambda event: disputes.run_agent(db, gateway,
                                                                    event.payload["case_id"])}


def build_mock_rail(db: Database, conninfo: str, behaviour: RailBehaviour) -> MockRail:
    """The V4 mock rail runs inside the worker and delivers outcomes straight into
    the inbound path (in V5 the rail moves to its own service and calls a webhook)."""
    return MockRail(conninfo, lambda event: payments.receive_rail_event(db, event), behaviour)


def main() -> None:
    conninfo = os.environ["CHB_DATABASE_URL"]
    configure_logging(os.environ.get("CHB_LOG_LEVEL", "INFO").upper(),
                      os.environ.get("CHB_WORKER_ID", "worker"))
    # V7: spans to CHB_TRACES_PATH (JSON lines) when it is set.
    tracing.configure("bank-worker", tracing.exporter_from_env(os.environ.get("CHB_TRACES_PATH")))
    # V7: with CHB_REGION_DATABASE_URLS and CHB_WITNESS_PATH, follow the writer region
    # (use the rail gateway then: the V4 in-process mock rail writes without a token).
    router = fencing.router_from_env()
    db = Database(conninfo, pool_size=4, router=router)
    gateway_url = os.environ.get("CHB_RAIL_GATEWAY_URL")
    if gateway_url:  # V5: the rail gateway service
        rail = HttpRailClient(gateway_url, os.environ["CHB_RAIL_GATEWAY_KEY"],
                              read_timeout_s=float(os.environ.get("CHB_RAIL_READ_TIMEOUT_S", "2")))
        rail_name = f"gateway {gateway_url}"
    else:  # V4: the in-process mock
        behaviour = RailBehaviour(
            latency_s=float(os.environ.get("CHB_RAIL_LATENCY_MS", "0")) / 1000,
            failure_rate=float(os.environ.get("CHB_RAIL_FAILURE_RATE", "0")),
            duplicate_rate=float(os.environ.get("CHB_RAIL_DUPLICATE_RATE", "0")),
        )
        rail = build_mock_rail(db, conninfo, behaviour)
        rail_name = f"in-process mock {behaviour}"
    gateway = build_gateway(conninfo, os.environ.get("CHB_AI_PROVIDERS_DOWN", ""),
                            os.environ.get("CHB_AI_FAULTS", ""), router=router)
    worker = Worker(db, payment_handlers(db, rail) | ai_handlers(db, gateway),
                    worker_id=os.environ.get("CHB_WORKER_ID") or f"worker-{os.getpid()}",
                    batch_size=int(os.environ.get("CHB_WORKER_BATCH", "10")),
                    max_attempts=int(os.environ.get("CHB_WORKER_MAX_ATTEMPTS", "6")),
                    periodic=lambda: payment_saga.reconcile(db, rail, older_than_s=float(
                        os.environ.get("CHB_WORKER_RECONCILE_OLDER_THAN_S", "60"))),
                    periodic_every_s=float(os.environ.get("CHB_WORKER_RECONCILE_EVERY_S", "30")))
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    log_event("worker started", worker=worker.worker_id, rail=rail_name)
    worker.run_forever(stop)
    db.close()
    log_event("worker stopped", worker=worker.worker_id)


if __name__ == "__main__":
    main()
