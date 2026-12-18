"""Against a real PostgreSQL streaming replica (skipped if none is running).

Covers the spec's failure segment for Part 14: "A customer sees an outdated
balance". We pause replay on the replica to create replication lag on purpose.
"""

from __future__ import annotations

import time
from contextlib import contextmanager

import psycopg
import pytest

from tests.conftest import transfer_body, wait_for_replica


@contextmanager
def paused_replay(replica_url: str):
    """Freeze the replica in the past, as heavy load or a slow network would."""
    with psycopg.connect(replica_url, autocommit=True) as conn:
        conn.execute("SELECT pg_wal_replay_pause()")
        try:
            _wait_until_paused(conn)
            yield
        finally:
            conn.execute("SELECT pg_wal_replay_resume()")


def _wait_until_paused(conn: psycopg.Connection, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while conn.execute("SELECT pg_get_wal_replay_pause_state()").fetchone()[0] != "paused":
        if time.monotonic() > deadline:
            raise TimeoutError("replica did not pause")
        time.sleep(0.02)


@pytest.fixture
def replica_client(client_for, replica_url):
    return client_for(replica_database_url=replica_url)


def _history_amounts(client, account_id: str) -> list[int]:
    response = client.get(f"/accounts/{account_id}/transactions")
    assert response.headers["X-Read-Source"] == "replica"
    return [entry["amount_cents"] for entry in response.json()["entries"]]


def test_history_is_served_by_the_streaming_replica(replica_client, clean_db, replica_url,
                                                     make_account):
    sender, receiver = make_account(10_000), make_account()
    replica_client.post("/transfers", json=transfer_body(sender, receiver, 2_500),
                        headers={"Idempotency-Key": "replica-1"})
    wait_for_replica(clean_db, replica_url)
    assert _history_amounts(replica_client, sender) == [-2_500, 10_000]


def test_replication_lag_never_produces_a_stale_balance(replica_client, clean_db, replica_url,
                                                        make_account):
    sender, receiver = make_account(10_000), make_account()
    wait_for_replica(clean_db, replica_url)  # the accounts exist on the replica

    with paused_replay(replica_url):
        sent = replica_client.post("/transfers", json=transfer_body(sender, receiver, 2_500),
                                   headers={"Idempotency-Key": "lag-1"})
        assert sent.status_code == 201

        balance = replica_client.get(f"/accounts/{sender}/balance")
        assert balance.headers["X-Read-Source"] == "primary"
        assert balance.json()["available_cents"] == 7_500  # correct, despite the lag

        assert _history_amounts(replica_client, sender) == [10_000]  # stale, and that is OK

    wait_for_replica(clean_db, replica_url)
    assert _history_amounts(replica_client, sender) == [-2_500, 10_000]
