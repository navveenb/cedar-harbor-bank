"""Transactional outbox, used as the payment queue (V4, ADR 0016).

The problem it solves (the "dual write"): a payment must reserve money in the
ledger AND tell the rest of the system about it. If we commit the ledger and
then publish to a broker, a crash in between loses the message; publish first
and a rollback leaves a message about money that never moved.

The fix: write the event as a row in ``outbox_events`` **in the same database
transaction** as the ledger entries. Both commit or neither does. Workers then
read pending rows and process them.

At this stage the outbox is also the queue: workers claim rows with
``SELECT ... FOR UPDATE SKIP LOCKED``, so several workers share the work
without taking the same row. A dedicated broker (Kafka, SQS, Redis Streams)
would add a relay that copies outbox rows to it; nothing else would change,
because consumers already cope with duplicates.

Delivery is **at least once**: a worker takes a time-limited lease on a row.
If it dies before marking the row done, the lease expires and another worker
takes it again. So every consumer must be idempotent (``consume_once``).
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from telemetry import tracing

PENDING, DONE, DEAD = "pending", "done", "dead"


class PoisonEvent(Exception):
    """An event that can never succeed (malformed, unknown). Dead-letter it now."""


@dataclass(frozen=True)
class Event:
    id: int            # row id in outbox_events
    event_id: uuid.UUID  # stable id; consumers deduplicate on it
    topic: str
    payload: dict
    attempts: int      # including this delivery
    traceparent: str | None = None  # V7: the trace of the request that caused it


def add(conn: psycopg.Connection, topic: str, payload: dict,
        dedupe_key: str | None = None) -> uuid.UUID | None:
    """Write an event in the caller's transaction. Returns its id.

    ``dedupe_key`` is for events that come from outside (a rail's webhook):
    a second event with the same key is dropped and None is returned.
    """
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise RuntimeError("outbox.add must run inside the transaction that changes the data")
    with tracing.span(f"outbox.add {topic}", tracing.PRODUCER,
                      attributes={"messaging.destination.name": topic}) as span:
        row = conn.execute(
            "INSERT INTO outbox_events (topic, payload, dedupe_key, traceparent)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT (dedupe_key) DO NOTHING RETURNING event_id",
            (topic, Jsonb(payload), dedupe_key, span.context.traceparent()),
        ).fetchone()
        span.set_attribute("chb.outbox.duplicate", row is None)
    return None if row is None else row["event_id"]


def claim(conn: psycopg.Connection, worker_id: str, limit: int, lease_s: float) -> list[Event]:
    """Lease up to ``limit`` ready events to this worker.

    SKIP LOCKED: rows another worker is claiming right now are skipped, not
    waited for. The lease (locked_until) is what makes delivery at-least-once:
    the work happens after this short transaction commits, so a worker that
    dies leaves a lease that simply runs out. Attempts are counted here, so an
    event that keeps crashing workers still ends up in the dead-letter table.
    """
    rows = conn.execute(
        """
        UPDATE outbox_events
           SET locked_by = %(worker)s,
               locked_until = now() + make_interval(secs => %(lease)s),
               attempts = attempts + 1
         WHERE id IN (SELECT id FROM outbox_events
                       WHERE status = 'pending' AND next_attempt_at <= now()
                         AND (locked_until IS NULL OR locked_until < now())
                       ORDER BY id
                       LIMIT %(limit)s
                         FOR UPDATE SKIP LOCKED)
        RETURNING id, event_id, topic, payload, attempts, traceparent
        """,
        {"worker": worker_id, "lease": lease_s, "limit": limit},
    ).fetchall()
    return sorted((Event(**row) for row in rows), key=lambda event: event.id)


def mark_done(conn: psycopg.Connection, event: Event) -> None:
    conn.execute(
        "UPDATE outbox_events SET status = 'done', processed_at = now(), locked_until = NULL,"
        " last_error = NULL WHERE id = %s AND status = 'pending'",
        (event.id,),
    )


def schedule_retry(conn: psycopg.Connection, event: Event, error: str, delay_s: float) -> None:
    conn.execute(
        "UPDATE outbox_events SET next_attempt_at = now() + make_interval(secs => %s),"
        " locked_until = NULL, last_error = %s WHERE id = %s AND status = 'pending'",
        (delay_s, error[:500], event.id),
    )


def dead_letter(conn: psycopg.Connection, event: Event, error: str) -> None:
    """Stop retrying: park the event where an operator can inspect and replay it."""
    with conn.transaction():
        conn.execute(
            "UPDATE outbox_events SET status = 'dead', locked_until = NULL, last_error = %s"
            " WHERE id = %s", (error[:500], event.id))
        conn.execute(
            "INSERT INTO dead_letters (outbox_id, event_id, topic, payload, attempts, last_error)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            (event.id, event.event_id, event.topic, Jsonb(event.payload), event.attempts, error[:500]))


def replay(conn: psycopg.Connection, dead_letter_id: int) -> bool:
    """Put a dead-lettered event back in the queue with a fresh attempt count.

    Safe because consumers are idempotent: if part of the work had happened,
    doing it again changes nothing.
    """
    with conn.transaction():
        row = conn.execute(
            "UPDATE dead_letters SET replayed_at = now()"
            " WHERE id = %s AND replayed_at IS NULL RETURNING outbox_id",
            (dead_letter_id,),
        ).fetchone()
        if row is None:
            return False
        conn.execute(
            "UPDATE outbox_events SET status = 'pending', attempts = 0, next_attempt_at = now(),"
            " locked_until = NULL, last_error = NULL WHERE id = %s", (row["outbox_id"],))
    return True


def list_dead_letters(conn: psycopg.Connection, include_replayed: bool = False) -> list[dict]:
    where = "" if include_replayed else "WHERE replayed_at IS NULL"
    return conn.execute(
        f"SELECT id, event_id, topic, payload, attempts, last_error, failed_at, replayed_at"
        f" FROM dead_letters {where} ORDER BY id").fetchall()


def pending_depth(conn: psycopg.Connection, cap: int) -> int:
    """How many events wait to be processed, counting at most ``cap`` + 1.

    Bounded on purpose: the check runs on every payment request, and counting a
    million-row backlog exactly would itself become load.
    """
    return conn.execute(
        "SELECT count(*) AS n FROM (SELECT 1 FROM outbox_events WHERE status = 'pending'"
        " LIMIT %s) AS waiting", (cap + 1,)).fetchone()["n"]


def queue_stats(conn: psycopg.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT status, count(*) AS n FROM outbox_events GROUP BY status").fetchall()
    return {PENDING: 0, DONE: 0, DEAD: 0} | {row["status"]: row["n"] for row in rows}


def consume_once(conn: psycopg.Connection, consumer: str, event_id: uuid.UUID) -> bool:
    """Record that ``consumer`` handled ``event_id``; False if it already had.

    Call it inside the consumer's own transaction, together with the changes
    the event causes. Either both commit or neither, so a duplicate delivery
    finds the record and changes nothing.
    """
    row = conn.execute(
        "INSERT INTO processed_events (consumer, event_id) VALUES (%s, %s)"
        " ON CONFLICT DO NOTHING RETURNING event_id",
        (consumer, event_id),
    ).fetchone()
    return row is not None


def backoff_delay(attempt: int, base_s: float, cap_s: float, rng: random.Random) -> float:
    """Exponential backoff with full jitter: a random wait in [0, min(cap, base * 2^(n-1))].

    Exponential: each failure waits longer, giving a struggling partner room.
    Jitter: a thousand payments that failed together do not all retry in the
    same millisecond and knock the partner over again.
    """
    ceiling = min(cap_s, base_s * 2 ** max(0, attempt - 1))
    return rng.uniform(0, ceiling)
