"""The payment worker: takes events from the outbox and runs their consumer.

    CHB_DATABASE_URL=... python -m app.worker

Settings (environment variables, all optional):

    CHB_WORKER_ID            name in logs and in outbox_events.locked_by
    CHB_WORKER_BATCH         events claimed per round (default 10)
    CHB_WORKER_MAX_ATTEMPTS  deliveries before an event is dead-lettered (default 6)
    CHB_RAIL_LATENCY_MS      make the mock rail slow
    CHB_RAIL_FAILURE_RATE    share of rail calls that fail (0.0 to 1.0)
    CHB_RAIL_DUPLICATE_RATE  share of rail outcomes delivered twice (0.0 to 1.0)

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
from dataclasses import dataclass, field
from typing import Callable

from app import outbox, payments
from app.db import Database
from app.observability import configure_logging, log_event
from app.rails import MockRail, RailBehaviour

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
        while not stop.is_set():
            try:
                if self.run_once() == 0:
                    stop.wait(idle_sleep_s)
            except Exception as exc:  # noqa: BLE001 - e.g. database restarting: wait and retry
                log_event("worker round failed", logging.WARNING, error=type(exc).__name__)
                stop.wait(idle_sleep_s * 4)

    def _process(self, event: outbox.Event) -> None:
        handler = self.handlers.get(event.topic)
        try:
            if handler is None:
                raise outbox.PoisonEvent(f"no consumer for topic {event.topic!r}")
            handler(event)
        except outbox.PoisonEvent as exc:
            self._dead_letter(event, f"poison: {exc}")
        except Exception as exc:  # noqa: BLE001 - any failure: retry later or give up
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

    def _dead_letter(self, event: outbox.Event, error: str) -> None:
        with self.db.primary.connection() as conn:
            outbox.dead_letter(conn, event, error)
        log_event("event dead-lettered", logging.ERROR, topic=event.topic,
                  event_id=str(event.event_id), attempts=event.attempts, error=error)


def payment_handlers(db: Database, rail) -> dict[str, Handler]:
    """Which consumer handles which topic."""
    return {
        payments.SUBMITTED_TOPIC: lambda event: payments.send_to_rail(db, rail, event),
        payments.RAIL_OUTCOME_TOPIC: lambda event: payments.apply_rail_outcome(db, event),
    }


def build_mock_rail(db: Database, conninfo: str, behaviour: RailBehaviour) -> MockRail:
    """The V4 mock rail runs inside the worker and delivers outcomes straight into
    the inbound path (in V5 the rail moves to its own service and calls a webhook)."""
    return MockRail(conninfo, lambda event: payments.receive_rail_event(db, event), behaviour)


def main() -> None:
    conninfo = os.environ["CHB_DATABASE_URL"]
    configure_logging(os.environ.get("CHB_LOG_LEVEL", "INFO").upper(),
                      os.environ.get("CHB_WORKER_ID", "worker"))
    db = Database(conninfo, pool_size=4)
    behaviour = RailBehaviour(
        latency_s=float(os.environ.get("CHB_RAIL_LATENCY_MS", "0")) / 1000,
        failure_rate=float(os.environ.get("CHB_RAIL_FAILURE_RATE", "0")),
        duplicate_rate=float(os.environ.get("CHB_RAIL_DUPLICATE_RATE", "0")),
    )
    rail = build_mock_rail(db, conninfo, behaviour)
    worker = Worker(db, payment_handlers(db, rail),
                    worker_id=os.environ.get("CHB_WORKER_ID") or f"worker-{os.getpid()}",
                    batch_size=int(os.environ.get("CHB_WORKER_BATCH", "10")),
                    max_attempts=int(os.environ.get("CHB_WORKER_MAX_ATTEMPTS", "6")))
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    log_event("worker started", worker=worker.worker_id, rail=str(behaviour))
    worker.run_forever(stop)
    db.close()
    log_event("worker stopped", worker=worker.worker_id)


if __name__ == "__main__":
    main()
