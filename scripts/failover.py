"""The regional failover procedure, as a script (V7, Part 26, ADR 0026).

    python3 -m scripts.failover --to west                       # East reachable: fence it
    python3 -m scripts.failover --to west --old-primary-unreachable
    python3 -m scripts.failover --to west --unsafe-skip-fencing # DEMO ONLY: the split brain

Run against the cluster from ``python3 -m scripts.two_regions up``. In the
story a person declares the regional disaster (ADR 0026); from then on every
step is this script, the same every time, with each step timed:

1. Revoke the lease in the witness. Nobody can renew it from now on.
2. Fence the old primary, if we can reach it: the fence row (every write
   refused) and read-only by default (survives a restart), then stop it.
   If we cannot reach it, the lease is what stops it: its writers' tokens
   run out at the lease's end, and the database refuses expired tokens.
3. Wait out the old lease (plus a safety margin for clock differences).
   After this moment no write with the old epoch can succeed anywhere.
4. Promote the standby.
5. Give the new primary the next epoch (its fence row), then grant the lease
   to its region with that epoch.
6. Repoint the apps. Apps that run with a RegionRouter follow the witness on
   their next connection; nothing to restart. The script prints the new
   primary's URL for anything configured by hand.

``--unsafe-skip-fencing`` skips steps 1 to 3 and forces the grant: the
hurried failover that lets two regions accept conflicting writes.
"""

from __future__ import annotations

import argparse
import time
from dataclasses import dataclass, field
from typing import Callable

import psycopg
from psycopg.rows import dict_row

from app import fencing
from scripts.two_regions import DEFAULT_DIR, EAST, WEST, TwoRegionCluster

Say = Callable[[str], None]


@dataclass
class FailoverReport:
    old: str
    new: str
    epoch: int = 0
    steps: list[tuple[str, float, str]] = field(default_factory=list)  # (step, seconds, detail)
    started: float = field(default_factory=time.monotonic)

    @property
    def total_s(self) -> float:
        return sum(seconds for _, seconds, _ in self.steps)


def detect_failure(cluster: TwoRegionCluster, region: str, checks: int = 3,
                   interval_s: float = 0.5, say: Say = print) -> float:
    """Health checks until ``checks`` fail in a row. Returns the seconds it took.

    Detection is part of every recovery time. Fewer, faster checks detect
    sooner and fail over on a hiccup; this is the trade-off to tune.
    """
    started = time.monotonic()
    failures = 0
    while failures < checks:
        if cluster.is_up(region, timeout_s=interval_s):
            failures = 0
        else:
            failures += 1
            say(f"  health check {failures}/{checks}: {region} not answering")
        if failures < checks:
            time.sleep(interval_s)
    return time.monotonic() - started


def run_failover(cluster: TwoRegionCluster, new: str, *, old_reachable: bool | None = None,
                 unsafe_skip_fencing: bool = False, say: Say = print) -> FailoverReport:
    old = EAST if new == WEST else WEST
    report = FailoverReport(old, new)
    witness = cluster.witness()

    def step(name: str, action: Callable[[], str]) -> None:
        started = time.monotonic()
        detail = action()
        seconds = time.monotonic() - started
        report.steps.append((name, seconds, detail))
        say(f"  {len(report.steps)}. {name:<34}{seconds:6.2f} s  {detail}")

    lease = witness.read()
    if unsafe_skip_fencing:
        say(f"  UNSAFE: no revoke, no fence, no wait. {old} may still be writing.")
    else:
        step("revoke the lease", lambda: _revoke(witness, new))
        reachable = cluster.is_up(old) if old_reachable is None else old_reachable
        step(f"fence {old}", lambda: _fence(cluster, old) if reachable
             else "unreachable: its writers stop when their lease runs out")
        step("wait out the old lease", lambda: _wait_out(witness))
    step(f"promote {new}", lambda: _promote(cluster, new))
    next_epoch = lease.epoch + 1
    step(f"raise the epoch on {new}", lambda: _raise_epoch(cluster, new, next_epoch))
    step(f"grant the lease to {new}", lambda: _grant(cluster, witness, new, lease.epoch,
                                                       not unsafe_skip_fencing))
    report.epoch = next_epoch
    step("repoint the apps", lambda: f"apps follow the witness; by hand: {cluster.url(new)}")
    return report


def _revoke(witness: fencing.Witness, new: str) -> str:
    lease = witness.revoke(f"failover to {new}")
    return f"epoch {lease.epoch}: no more renewals"


def _fence(cluster: TwoRegionCluster, region: str) -> str:
    with psycopg.connect(cluster.url(region), autocommit=True, row_factory=dict_row,
                         connect_timeout=2) as conn:
        fencing.fence_database(conn)
    cluster.stop(region)
    return "fence row set, read-only by default, stopped"


def _wait_out(witness: fencing.Witness) -> str:
    lease = witness.read()
    remaining = lease.lease_until + fencing.SAFETY_MARGIN_S - witness.clock()
    if remaining > 0:
        time.sleep(remaining)
    return f"epoch {lease.epoch} cannot write anywhere now"


def _promote(cluster: TwoRegionCluster, region: str) -> str:
    cluster.promote(region)
    deadline = time.monotonic() + 30
    while cluster.in_recovery(region):
        if time.monotonic() > deadline:
            raise TimeoutError(f"{region} did not finish promotion")
        time.sleep(0.05)
    return "accepts writes"


def _raise_epoch(cluster: TwoRegionCluster, region: str, epoch: int) -> str:
    with psycopg.connect(cluster.url(region), autocommit=True) as conn:
        fencing.init_fence(conn, region, epoch)
    return f"write_fence: {region}, epoch {epoch}"


def _grant(cluster: TwoRegionCluster, witness: fencing.Witness, region: str, old_epoch: int,
           wait: bool) -> str:
    lease = witness.grant(region, cluster.lease_ttl_s, expected_epoch=old_epoch,
                          wait_out_old_lease=wait)
    return f"epoch {lease.epoch}, valid {cluster.lease_ttl_s:g} s, renewed while healthy"


def main() -> None:
    parser = argparse.ArgumentParser(description="Fail over to the other region")
    parser.add_argument("--to", choices=[EAST, WEST], required=True)
    parser.add_argument("--old-primary-unreachable", action="store_true",
                        help="do not try to fence the old primary (it cannot be reached)")
    parser.add_argument("--unsafe-skip-fencing", action="store_true",
                        help="DEMO ONLY: skip revoke, fence and wait (allows a split brain)")
    parser.add_argument("--dir", default=DEFAULT_DIR)
    args = parser.parse_args()
    cluster = TwoRegionCluster.load(args.dir)
    print(f"Failover to {args.to}:")
    report = run_failover(cluster, args.to,
                          old_reachable=False if args.old_primary_unreachable else None,
                          unsafe_skip_fencing=args.unsafe_skip_fencing)
    print(f"Done in {report.total_s:.2f} s. {args.to} is the primary at epoch {report.epoch}.")


if __name__ == "__main__":
    main()
