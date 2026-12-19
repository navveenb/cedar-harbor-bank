"""Read routing (ADR 0102): balances from the primary, history may use the replica.

These tests check the routing logic without replication: the "replica" here is
the same database reached through a second pool. tests/test_replica.py repeats
the important cases against a real streaming replica.
"""

from __future__ import annotations

import pytest

from app import reads, transfers
from app.db import PRIMARY, REPLICA, Consistency, Database, choose_source
from app.schemas import TransferRequest
from tests.conftest import transfer_body

UNREACHABLE = "postgresql://postgres@127.0.0.1:1/nothing?connect_timeout=1"


@pytest.mark.parametrize(("consistency", "has_replica", "expected"), [
    (Consistency.STRONG, True, PRIMARY),
    (Consistency.STRONG, False, PRIMARY),
    (Consistency.EVENTUAL, True, REPLICA),
    (Consistency.EVENTUAL, False, PRIMARY),
])
def test_routing_rule(consistency, has_replica, expected):
    assert choose_source(consistency, has_replica) == expected


def test_balance_is_read_from_primary_history_from_replica(client_for, clean_db, make_account):
    client = client_for(replica_database_url=clean_db)
    account_id = make_account(1_000)
    balance = client.get(f"/accounts/{account_id}/balance")
    history = client.get(f"/accounts/{account_id}/transactions")
    assert (balance.status_code, history.status_code) == (200, 200)
    assert balance.headers["X-Read-Source"] == PRIMARY
    assert history.headers["X-Read-Source"] == REPLICA


def test_money_decisions_never_touch_the_replica(clean_db, make_account, monkeypatch):
    """Transfers and balances must work even if every replica read would explode."""
    db = Database(clean_db, pool_size=5, replica_url=clean_db)

    def forbidden():
        raise AssertionError("a money decision tried to read from the replica")

    monkeypatch.setattr(db.replica, "connection", forbidden)
    sender, receiver = make_account(10_000), make_account()
    request = TransferRequest(**transfer_body(sender, receiver, 2_500))
    try:
        assert transfers.create_transfer(db, "demo-client", "k1", request).status_code == 201
        result = reads.account_balance(db, sender)
    finally:
        db.close()
    assert (result.source, result.body.available_cents) == (PRIMARY, 7_500)


def test_history_falls_back_to_primary_when_replica_is_down(client_for, make_account):
    client = client_for(replica_database_url=UNREACHABLE)
    account_id = make_account(1_000)
    history = client.get(f"/accounts/{account_id}/transactions")
    assert history.status_code == 200
    assert history.headers["X-Read-Source"] == PRIMARY

    health = client.get("/health")
    assert health.status_code == 200  # still serving: the primary is fine
    assert health.json()["status"] == "degraded"
    assert health.json()["databases"]["replica"] == "unreachable"


def test_a_failing_replica_trips_a_breaker_and_is_skipped(clean_db):
    """V7: after 3 failed replica connections, history reads stop waiting for it for 10 s."""
    from app.circuit_breaker import OPEN
    from app.db import PRIMARY, Consistency, Database

    db = Database(clean_db, 2, replica_url="postgresql://postgres@127.0.0.1:1/nowhere")
    for _ in range(3):
        with db.read(Consistency.EVENTUAL) as read:
            assert read.source == PRIMARY
    assert db.replica_breaker.state == OPEN

    def must_not_be_called():
        raise AssertionError("the replica was tried while the breaker is open")
    db.replica.connection = must_not_be_called
    with db.read(Consistency.EVENTUAL) as read:
        assert read.source == PRIMARY
    db.close()
