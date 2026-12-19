"""V7 (Part 26): leases, epochs and the database fence, without a second server.

The witness runs on a fake clock; the fence trigger runs in the test database.
tests/test_failover.py does the same with two real regions.
"""

from __future__ import annotations

import time

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app import fencing
from app.db import Database, apply_schema
from tests.conftest import transfer_body


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def witness(tmp_path):
    clock = FakeClock()
    w = fencing.Witness(tmp_path / "witness.json", clock)
    w.initialise("east", ttl_s=10)
    return w, clock


# ---------------------------------------------------------------- the witness (lease store)


def test_a_new_writer_waits_until_the_old_lease_has_run_out(witness):
    w, clock = witness
    with pytest.raises(fencing.LeaseStillValid):
        w.grant("west", 10, expected_epoch=1)            # East still holds it
    w.revoke("east is down")
    with pytest.raises(fencing.LeaseStillValid):
        w.grant("west", 10, expected_epoch=1)            # revoked, but it may still be in use
    clock.now += 10 + fencing.SAFETY_MARGIN_S
    lease = w.grant("west", 10, expected_epoch=1)
    assert (lease.epoch, lease.leader) == (2, "west")


def test_after_a_revoke_nobody_can_renew(witness):
    w, clock = witness
    w.renew("east", 1, 10)
    w.revoke("failover")
    with pytest.raises(fencing.LeaseNotRenewed):
        w.renew("east", 1, 10)


def test_an_old_epoch_cannot_be_renewed_after_a_new_grant(witness):
    w, clock = witness
    w.revoke("failover")
    clock.now += 11
    w.grant("west", 10, expected_epoch=1)
    with pytest.raises(fencing.LeaseNotRenewed):
        w.renew("east", 1, 10)                           # the old writer wakes up


def test_the_unsafe_grant_hands_out_a_second_valid_lease(witness):
    """What a hurried failover does: two regions hold a valid lease at once."""
    w, clock = witness
    old = w.read()
    new = w.grant("west", 10, expected_epoch=1, wait_out_old_lease=False)
    assert old.valid(clock()) and new.valid(clock()) and old.leader != new.leader
    assert "WITHOUT waiting" in w.history()[-1]["event"]


def test_a_partitioned_app_keeps_its_lease_only_until_it_runs_out(witness):
    w, clock = witness
    router = fencing.RegionRouter(w, {"east": "url-east", "west": "url-west"}, ttl_s=10,
                                  renew=False, clock=clock)
    assert router.current()[0] == "east"
    router.reachable = False                             # cut off from the witness
    clock.now += 5
    assert router.current()[0] == "east"                 # still inside its lease
    clock.now += 5
    with pytest.raises(fencing.NoWriter, match="ran out"):
        router.current()


def test_during_a_failover_there_is_no_writer(witness):
    w, _ = witness
    router = fencing.RegionRouter(w, {"east": "e", "west": "w"}, ttl_s=10, clock=w.clock)
    w.revoke("failover")
    with pytest.raises(fencing.NoWriter, match="failover in progress"):
        router.current()


# ---------------------------------------------------------------- the database fence


def _write(url: str, epoch: int | None, lease_until: float | None) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        if epoch is not None:
            conn.execute("SELECT set_config('chb.fence_epoch', %s, false),"
                         " set_config('chb.lease_until', %s, false)", (str(epoch), repr(lease_until)))
        conn.execute("INSERT INTO customers (id, full_name, email)"
                     " VALUES ('cus_fence', 'Fence Test', 'f@example.invalid')")


def test_without_a_fence_row_writes_work_as_before(clean_db):
    _write(clean_db, None, None)  # V1 to V6 behaviour: no token needed


@pytest.mark.parametrize("epoch, lease_offset_s, refusal", [
    (None, None, "carries no fencing token"),
    (1, 60, "token epoch 1 does not match database east at epoch 2"),   # a stale writer
    (3, 60, "token epoch 3 does not match database east at epoch 2"),   # an old primary
    (2, -1, "lease for epoch 2 ran out"),                                # a paused process
])
def test_the_database_refuses_writes_with_a_wrong_or_expired_token(clean_db, epoch,
                                                                   lease_offset_s, refusal):
    with psycopg.connect(clean_db, autocommit=True) as conn:
        fencing.init_fence(conn, "east", 2)
    lease_until = None if lease_offset_s is None else time.time() + lease_offset_s
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction, match=refusal):
        _write(clean_db, epoch, lease_until)
    _write(clean_db, 2, time.time() + 60)                # the right token works


def test_a_fenced_database_refuses_even_a_valid_token(clean_db):
    with psycopg.connect(clean_db, autocommit=True) as conn:
        fencing.init_fence(conn, "east", 1)
        conn.execute("UPDATE write_fence SET accepting_writes = false")
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction, match="was fenced at epoch 1"):
        _write(clean_db, 1, time.time() + 60)


def test_every_table_is_fenced(clean_db):
    """The trigger sits under every write path: every table but the fence itself has it."""
    with psycopg.connect(clean_db, autocommit=True) as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
        fenced = {r[0] for r in conn.execute(
            "SELECT DISTINCT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
            " WHERE t.tgname LIKE '%_write_fence'")}
    assert tables - fenced == {"write_fence"}
    assert {"ledger_entries", "ledger_transactions", "payments", "idempotency_keys",
            "outbox_events", "ai_calls"} <= fenced


# ---------------------------------------------------------------- the app follows the writer


@pytest.fixture
def second_region(clean_db):
    """A second database on the same server, standing in for West."""
    url = make_conninfo(clean_db, dbname="chb_test_west")
    with psycopg.connect(make_conninfo(clean_db, dbname="postgres"), autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS chb_test_west WITH (FORCE)")
        conn.execute("CREATE DATABASE chb_test_west")
    apply_schema(url)
    yield url
    with psycopg.connect(make_conninfo(clean_db, dbname="postgres"), autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS chb_test_west WITH (FORCE)")


def test_the_pool_stamps_every_write_and_repoints_when_the_writer_moves(clean_db, second_region,
                                                                        tmp_path):
    for url, region in ((clean_db, "east"), (second_region, "west")):
        with psycopg.connect(url, autocommit=True) as conn:
            fencing.init_fence(conn, region, 1 if region == "east" else 2)
    w = fencing.Witness(tmp_path / "witness.json")
    w.initialise("east", ttl_s=0.6)
    router = fencing.RegionRouter(w, {"east": clean_db, "west": second_region}, ttl_s=0.6)
    db = Database(None, 2, router=router)
    with db.primary.connection() as conn, conn.transaction():
        conn.execute("INSERT INTO customers (id, full_name, email)"
                     " VALUES ('cus_e', 'E', 'e@example.invalid')")      # token stamped: accepted
        assert conn.info.dbname == psycopg.conninfo.conninfo_to_dict(clean_db)["dbname"]
    router.renew = False
    w.revoke("failover")
    time.sleep(0.6 + fencing.SAFETY_MARGIN_S)
    w.grant("west", 5, expected_epoch=1)
    with db.primary.connection() as conn, conn.transaction():
        conn.execute("INSERT INTO customers (id, full_name, email)"
                     " VALUES ('cus_w', 'W', 'w@example.invalid')")
        assert conn.info.dbname == "chb_test_west"
    assert db.primary.region == "west"
    db.close()


def test_the_api_answers_503_write_fenced_and_the_retry_is_safe(client, make_account, clean_db):
    """A write refused by the fence rolls back everything, idempotency key included."""
    source, target = make_account(10_000), make_account()
    with psycopg.connect(clean_db, autocommit=True) as conn:
        fencing.init_fence(conn, "east", 1)              # fencing on; this app sends no token
    body = transfer_body(source, target, 500)
    refused = client.post("/v1/transfers", json=body, headers={"Idempotency-Key": "fence-1"})
    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "write_fenced"
    assert refused.headers["Retry-After"] == "1"
    with psycopg.connect(clean_db, autocommit=True, row_factory=dict_row) as conn:
        assert conn.execute("SELECT count(*) AS n FROM idempotency_keys").fetchone()["n"] == 0
        conn.execute("DELETE FROM write_fence")          # back to one region
    retried = client.post("/v1/transfers", json=body, headers={"Idempotency-Key": "fence-1"})
    assert retried.status_code == 201
