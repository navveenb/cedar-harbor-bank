"""The outbox as a queue: SKIP LOCKED claiming, leases and backoff (V4)."""

from __future__ import annotations

import random
import threading

import pytest

from app import outbox
from app.worker import Worker


def _add(db, n: int) -> None:
    with db.primary.connection() as conn, conn.transaction():
        for i in range(n):
            outbox.add(conn, "test.topic", {"n": i})


def test_add_requires_the_callers_transaction(db):
    with db.primary.connection() as conn:
        with pytest.raises(RuntimeError, match="inside the transaction"):
            outbox.add(conn, "test.topic", {})


def test_dedupe_key_drops_a_redelivery(db):
    with db.primary.connection() as conn, conn.transaction():
        first = outbox.add(conn, "rail.outcome", {"x": 1}, dedupe_key="rail:abc")
        second = outbox.add(conn, "rail.outcome", {"x": 1}, dedupe_key="rail:abc")
    assert first is not None and second is None


def test_two_workers_never_claim_the_same_event(db):
    _add(db, 200)
    seen: list[int] = []
    lock = threading.Lock()

    def handle(event):
        with lock:
            seen.append(event.payload["n"])

    workers = [Worker(db, {"test.topic": handle}, worker_id=f"w{i}", batch_size=7)
               for i in range(4)]
    threads = [threading.Thread(target=w.run_until_idle) for w in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(seen) == list(range(200))  # every event once, none twice


def test_a_leased_event_is_invisible_until_the_lease_runs_out(db):
    _add(db, 1)
    with db.primary.connection() as conn:
        assert len(outbox.claim(conn, "a", 10, lease_s=30)) == 1
        assert outbox.claim(conn, "b", 10, lease_s=30) == []
        conn.execute("UPDATE outbox_events SET locked_until = now() - interval '1 second'")
        again = outbox.claim(conn, "b", 10, lease_s=30)
    assert len(again) == 1 and again[0].attempts == 2


def test_pending_depth_is_bounded(db):
    _add(db, 50)
    with db.primary.connection() as conn:
        assert outbox.pending_depth(conn, cap=10) == 11
        assert outbox.pending_depth(conn, cap=100) == 50


@pytest.mark.parametrize("attempt, ceiling", [(1, 0.5), (2, 1.0), (3, 2.0), (6, 16.0), (20, 60.0)])
def test_backoff_grows_exponentially_up_to_a_cap(attempt, ceiling):
    rng = random.Random(1)
    delays = [outbox.backoff_delay(attempt, 0.5, 60.0, rng) for _ in range(500)]
    assert all(0 <= d <= ceiling for d in delays)
    assert max(delays) > ceiling * 0.9  # full jitter uses the whole range...
    assert min(delays) < ceiling * 0.1  # ...so retries spread out instead of arriving together


def test_unknown_topic_is_dead_lettered(db):
    _add(db, 1)
    Worker(db, {}, worker_id="w").run_until_idle()
    with db.primary.connection() as conn:
        assert outbox.queue_stats(conn) == {"pending": 0, "done": 0, "dead": 1}
