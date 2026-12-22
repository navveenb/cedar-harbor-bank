"""V7 (Part 26): two real PostgreSQL regions on this machine, a lost region, a failover.

Each test builds its own pair (East primary, West streaming standby, a link
with 15 ms of latency each way) on free ports under /tmp and deletes it at the
end (scripts/two_regions.py). Leases last 2 s so a failover takes seconds.

Failure segment (spec section 13): "Multi-region: two regions accept
conflicting writes": test_without_fencing_two_regions_accept_conflicting_writes
shows it, test_with_fencing_the_old_region_stops_before_the_new_one_starts
shows the guard.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from scripts import failover_demo as demo
from scripts.two_regions import EAST, WEST, free_port_block, pg_bin

ROOT = Path(__file__).resolve().parent.parent

try:
    pg_bin()
    HAVE_PG = (pg_bin() / "initdb").exists()
except RuntimeError:
    HAVE_PG = False
pytestmark = pytest.mark.skipif(not HAVE_PG, reason="PostgreSQL binaries (initdb) not found")


def test_failover_promotes_west_fences_east_and_repoints_the_app():
    with demo.cluster(synchronous=False) as c:
        db = demo.Database(None, 2, router=c.router())
        demo.open_accounts(db, ("acc_alice", 60_000), ("acc_shop", 0))
        demo.transfer(db, "before", "acc_alice", "acc_shop", 100)
        c.wait_for_streaming()
        report = demo.run_failover(c, WEST, say=lambda _: None)  # East reachable: fenced
        steps = [name for name, _, _ in report.steps]
        assert steps == ["revoke the lease", "fence east", "wait out the old lease", "promote west",
                         "raise the epoch on west", "grant the lease to west", "repoint the apps"]
        assert report.epoch == 2
        assert not c.is_up(EAST)                                   # stopped
        assert db.primary.region == EAST
        demo.transfer(db, "after", "acc_alice", "acc_shop", 100)   # the same app, now in West
        assert db.primary.region == WEST
        assert demo._balance(c, WEST, "acc_alice") == 59_800
        db.close()
        # East's fence survives a restart: read-only by default and the fence row.
        c._pg_ctl(EAST, "start")
        assert "read-only" in demo._write_with_token(c, EAST, epoch=1)
        assert "read-only" in demo._write_with_token(c, EAST, epoch=2)


def test_without_fencing_two_regions_accept_conflicting_writes():
    """The failure segment: a hurried failover, and $1,000 leaves a $600 account."""
    out = demo.split_brain(safe=False, quiet=True)
    assert out["east"] == "accepted" and out["west"] == "accepted"
    assert out["balances"] == {EAST: 10_000, WEST: 10_000}     # each region thinks $100 is left


def test_with_fencing_the_old_region_stops_before_the_new_one_starts():
    out = demo.split_brain(safe=True, quiet=True)
    assert out["east"].startswith("refused") and out["west"] == "accepted"
    assert out["west_lease_at_s"] > out["east_last_accept_s"]  # never both at once
    assert "ran out" in out["east_first_refusal"]
    assert out["balances"][WEST] == 10_000
    # The database itself checks the token, whatever the app does:
    assert "token epoch 1 does not match database west at epoch 2" in out["stale_token_on_west"]
    assert "lease for epoch 1 ran out" in out["expired_lease_on_east"]
    assert "token epoch 2 does not match database east at epoch 1" in out["new_token_on_east"]
    assert out["after_fence_on_east"].startswith("refused")
    assert out["east_only_writes"] > 0   # accepted in East during the partition: never reached West


@pytest.mark.parametrize("synchronous", [False, True], ids=["async", "sync"])
def test_rpo_and_rto_of_a_lost_region(synchronous):
    """The link breaks, East runs on for 0.5 s, then East is lost.

    Asynchronous: East kept acknowledging writes West never received (RPO > 0).
    Synchronous: those writes waited for West and were never acknowledged (RPO 0).
    """
    with demo.cluster(synchronous) as c:
        db = demo.Database(None, 2, router=c.router())
        demo.open_accounts(db, ("acc_busy", 10_000_000), ("acc_shop", 0))
        latency = demo.measure_commit_latency(db, n=20)
        db.close()
        loss = demo.region_loss(c, writers=3, quiet=True)
    # Assertions about time compare the run with itself and with the simulated link rather than
    # with fixed timings, so they depend far less on this machine's speed. One limit remains: an
    # asynchronous commit must finish within one simulated round trip (30 ms), so a machine that
    # takes longer than that to commit locally will still fail this test.
    round_trip_ms = 2 * demo.LATENCY_MS
    if synchronous:
        # The price of RPO 0: every commit waits for West, one round trip on the simulated link.
        assert latency["p50"] > round_trip_ms, latency
    else:
        # Asynchronous commits never wait for the round trip. If this fails, the machine took
        # longer than a full round trip to commit locally: see docs/reference-environment.md.
        assert latency["p50"] < round_trip_ms, latency
    assert loss.first_success_after is not None                  # writing again, in West
    assert loss.rto_s > 0
    # Recovery is detection plus the failover steps plus the first retry that lands in West.
    assert loss.rto_s <= loss.detection_s + loss.failover_s + 5, (loss.rto_s, loss.detection_s,
                                                                  loss.failover_s)
    if synchronous:
        assert loss.lost == [] and loss.rpo_s == 0
        assert loss.stalled_writes > 0
    else:
        assert len(loss.lost) > 0
        # Every lost write was acknowledged by East, no earlier than half a second before the link
        # to West broke: a write acknowledged just before the cut may not have reached West yet,
        # and the half second also absorbs thread scheduling on a busy machine.
        assert all(a.region == demo.EAST and a.at >= loss.cut_at - 0.5 for a in loss.lost)
        assert 0 < loss.rpo_s <= (loss.crash_at - loss.cut_at) + 0.5


def test_the_500_retry_across_a_failover_debits_once():
    out = demo.retry_across_failover(quiet=True)
    assert out["bob_waiting"] is True                             # synchronous: waiting for West
    assert out["alice_retry"] == "replayed"                       # committed in both: replay
    assert out["bob_retry"] == "executed (201)"                   # never committed: runs once
    assert out["balances"] == {"acc_alice": 10_000, "acc_bob": 10_000}


def test_the_failover_procedure_runs_from_the_command_line():
    """up, crash, failover, status, down: the scripts an operator runs."""
    # Directly under /tmp: the postgres user must be able to reach the data directories.
    regions = Path(f"/tmp/chb-regions-cli-{uuid.uuid4().hex[:8]}")
    env = os.environ | {"CHB_REGIONS_DIR": str(regions),
                        "CHB_REGIONS_BASE_PORT": str(free_port_block())}
    def run(*args: str) -> str:
        result = subprocess.run([sys.executable, "-m", *args], cwd=ROOT, env=env, text=True,
                                capture_output=True, timeout=120)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout
    try:
        up = run("scripts.two_regions", "up", "--lease-ttl-s", "2")
        assert "export CHB_WITNESS_PATH=" in up
        run("scripts.two_regions", "crash", "east")
        out = run("scripts.failover", "--to", "west", "--old-primary-unreachable")
        assert "west is the primary at epoch 2" in out
        assert '"leader": "west"' in run("scripts.two_regions", "status")
    finally:
        subprocess.run([sys.executable, "-m", "scripts.two_regions", "down"], cwd=ROOT, env=env,
                       capture_output=True, timeout=60)
    assert not regions.exists()


def test_the_api_follows_the_writer_and_says_so():
    """The HTTP app with CHB_REGION_DATABASE_URLS + CHB_WITNESS_PATH, across a failover."""
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app

    with demo.cluster(synchronous=True) as c:
        settings = Settings(database_url=c.url(EAST), api_key="regions-test-key-0001",
                            log_level="WARNING", lease_ttl_s=c.lease_ttl_s,
                            witness_path=str(c.witness_path),
                            region_database_urls=f"east={c.url(EAST)},west={c.url(WEST)}")
        with TestClient(create_app(settings), headers={"X-API-Key": settings.api_key}) as client:
            db = client.app.state.db
            demo.open_accounts(db, ("acc_alice", 60_000), ("acc_shop", 0))
            body = {"from_account_id": "acc_alice", "to_account_id": "acc_shop", "amount_cents": 100}
            first = client.post("/v1/transfers", json=body, headers={"Idempotency-Key": "t1"})
            assert first.status_code == 201 and first.headers["X-Primary-Region"] == EAST
            assert client.get("/health").json()["writer"] == {"region": EAST, "epoch": 1}
            c.crash(EAST)
            c.witness().revoke("test")                            # failover starts
            during = client.post("/v1/transfers", json=body, headers={"Idempotency-Key": "t2"})
            assert during.status_code == 503
            demo.run_failover(c, WEST, old_reachable=False, say=lambda _: None)
            again = client.post("/v1/transfers", json=body, headers={"Idempotency-Key": "t2"})
            assert again.status_code == 201 and again.headers["X-Primary-Region"] == WEST
            replay = client.post("/v1/transfers", json=body, headers={"Idempotency-Key": "t1"})
            assert replay.headers.get("Idempotent-Replayed") == "true"   # RPO 0: t1 survived
            assert client.get("/health").json()["writer"] == {"region": WEST, "epoch": 2}
