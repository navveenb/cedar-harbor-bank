"""Part 26 on screen: two regions, a lost region, and the split brain we prevent.

    python3 -m scripts.failover_demo            # about 20 s, needs PostgreSQL binaries

No CHB_DATABASE_URL needed: each scene builds its own two-region cluster on
free ports in /tmp (scripts/two_regions.py) and deletes it afterwards. The
link between the regions adds 15 ms each way (illustrative). Leases last 2 s
and health checks run every 0.25 s, so a failover fits on screen; the real
numbers are in docs/resilience/recovery-targets.md.

1. Asynchronous replication: commit latency, then East is lost. RTO and RPO.
2. Synchronous replication: the same failure. RPO zero, and what it costs.
3. Two regions accept conflicting writes: a failover without fencing.
4. The same failover with the lease, the epoch and the fence: refused.
5. The $500 retry across a failover: one debit.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator

import psycopg
from psycopg.rows import dict_row

from app import accounts, fencing, ledger, transfers
from app.db import Database
from app.schemas import TransferRequest
from scripts.failover import detect_failure, run_failover
from scripts.two_regions import EAST, WEST, TwoRegionCluster, scratch_cluster

CLIENT = "demo-client"
LATENCY_MS = 15.0
LEASE_TTL_S = 2.0


def say(text: str = "") -> None:
    print(text, flush=True)


def dollars(cents: int) -> str:
    return f"${cents / 100:,.2f}"


@contextmanager
def cluster(synchronous: bool, latency_ms: float = LATENCY_MS) -> Iterator[TwoRegionCluster]:
    c = scratch_cluster(synchronous, latency_ms, LEASE_TTL_S)
    try:
        yield c
    finally:
        c.destroy()


def open_accounts(db: Database, *pairs: tuple[str, int]) -> None:
    with db.primary.connection() as conn, conn.transaction():
        for account_id, cents in pairs:
            customer = "cus_" + account_id[4:]
            accounts.create_customer(conn, customer, "Synthetic Customer", f"{customer}@example.invalid")
            accounts.open_account(conn, account_id, "Demo checking", customer)
            if cents:
                ledger.deposit(conn, account_id, cents, "Synthetic deposit")


def transfer(db: Database, key: str, from_id: str, to_id: str, cents: int) -> transfers.TransferResult:
    request = TransferRequest(from_account_id=from_id, to_account_id=to_id, amount_cents=cents,
                              description="demo")
    return transfers.create_transfer(db, CLIENT, key, request)


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))]


def measure_commit_latency(db: Database, n: int = 60) -> dict[str, float]:
    """Sequential $0.01 transfers: what one customer waits for at the database."""
    times = []
    for i in range(n):
        started = time.perf_counter()
        transfer(db, f"lat-{i}", "acc_busy", "acc_shop", 1)
        times.append((time.perf_counter() - started) * 1000)
    return {"p50": percentile(times, 0.50), "p95": percentile(times, 0.95),
            "p99": percentile(times, 0.99)}


# ---------------------------------------------------------------- region loss


@dataclass
class Ack:
    key: str
    at: float
    region: str   # where the write was acknowledged


@dataclass
class LossResult:
    synchronous: bool
    acked: list[Ack] = field(default_factory=list)
    lost: list[Ack] = field(default_factory=list)
    cut_at: float = 0.0         # when the link to West broke
    crash_at: float = 0.0
    first_success_after: float | None = None
    detection_s: float = 0.0
    failover_s: float = 0.0
    stalled_writes: int = 0     # writes waiting for West when East died (synchronous only)

    @property
    def rto_s(self) -> float:
        return (self.first_success_after or float("nan")) - self.crash_at

    @property
    def rpo_s(self) -> float:
        """Time between the last write that survived and the last acknowledged one."""
        if not self.lost:
            return 0.0
        lost = {a.key for a in self.lost}
        before = [a.at for a in self.acked if a.key not in lost and a.at <= self.crash_at]
        return max(a.at for a in self.lost) - (max(before) if before else self.crash_at)


def region_loss(c: TwoRegionCluster, writers: int = 4, partition_first_s: float = 0.5,
                checks: int = 3, interval_s: float = 0.25, quiet: bool = False) -> LossResult:
    """Writers move money; the link to West breaks; then East dies; we fail over.

    Each writer retries a failed request with the SAME idempotency key until it
    succeeds, as the mobile app does, then moves on to its next payment.
    """
    result = LossResult(c.synchronous)
    db = Database(None, writers + 2, router=c.router())
    stop = threading.Event()
    lock = threading.Lock()
    in_flight: dict[int, float] = {}

    def writer(n: int) -> None:
        i = 0
        while not stop.is_set():
            key = f"loss-{n}-{i}"
            while not stop.is_set():
                in_flight[n] = time.monotonic()
                try:
                    transfer(db, key, "acc_busy", "acc_shop", 1)
                except Exception:  # noqa: BLE001 - unavailable, fenced, connection lost: retry
                    in_flight.pop(n, None)
                    time.sleep(0.05)
                    continue
                in_flight.pop(n, None)
                now = time.monotonic()
                region = db.primary.region   # the pool only ever moves East -> West
                with lock:
                    result.acked.append(Ack(key, now, region))
                    if region == WEST and result.first_success_after is None:
                        result.first_success_after = now
                break
            i += 1

    threads = [threading.Thread(target=writer, args=(n,), daemon=True) for n in range(writers)]
    for t in threads:
        t.start()
    time.sleep(0.5)
    result.cut_at = time.monotonic()
    c.cut_link()                      # the network to West breaks first ...
    time.sleep(partition_first_s)
    now = time.monotonic()
    result.stalled_writes = sum(1 for started in list(in_flight.values()) if now - started > 0.2)
    result.crash_at = time.monotonic()
    c.crash(EAST)                     # ... then East is lost
    log = (lambda _: None) if quiet else (lambda line: say(line))
    result.detection_s = detect_failure(c, EAST, checks, interval_s, say=log)
    report = run_failover(c, WEST, old_reachable=False, say=log)
    result.failover_s = report.total_s
    deadline = time.monotonic() + 15
    while result.first_success_after is None and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.2)
    stop.set()
    for t in threads:
        t.join(timeout=5)
    db.close()
    with psycopg.connect(c.url(WEST), autocommit=True) as conn:
        kept = {row[0] for row in conn.execute(
            "SELECT key FROM idempotency_keys WHERE client_id = %s", (CLIENT,))}
    result.lost = [a for a in result.acked if a.key not in kept]
    return result


def scene_replication(synchronous: bool) -> tuple[dict, LossResult]:
    mode = "synchronous" if synchronous else "asynchronous"
    with cluster(synchronous) as c:
        db = Database(None, 4, router=c.router())
        open_accounts(db, ("acc_busy", 10_000_000), ("acc_shop", 0))
        latency = measure_commit_latency(db)
        db.close()
        say(f"  {mode}: a transfer takes P50 {latency['p50']:.1f} ms, P95 {latency['p95']:.1f} ms,"
            f" P99 {latency['p99']:.1f} ms (link {LATENCY_MS:g} ms each way)")
        say("  The link to West breaks; East keeps running for 0.5 s; then East is lost.")
        loss = region_loss(c)
    say(f"  Writes acknowledged before East died, missing in West: {len(loss.lost)}")
    say(f"  RPO (data lost): {loss.rpo_s:.2f} s of acknowledged transfers")
    if synchronous:
        say(f"  Writers stuck waiting for West while the link was down: {loss.stalled_writes}"
            " (none acknowledged, so none lost)")
    say(f"  RTO (East died -> first transfer in West): {loss.rto_s:.2f} s"
        f" = detection {loss.detection_s:.2f} s + failover {loss.failover_s:.2f} s + first retry")
    return latency, loss


# ---------------------------------------------------------------- conflicting writes


def split_brain(safe: bool, quiet: bool = False) -> dict:
    """East is cut off from West and from the witness, and its app keeps working.

    Returns what each region said to a $500 payment from a $600 account.
    """
    out: dict = {}
    log = (lambda _: None) if quiet else say
    with cluster(synchronous=False) as c:
        east_router = c.router()
        east_app = Database(None, 2, router=east_router)
        open_accounts(east_app, ("acc_alice", 60_000), ("acc_shop", 0))
        c.wait_for_streaming()
        time.sleep(0.3)                                  # let West replay the accounts
        east_router.reachable = False                     # East's app loses the witness ...
        c.cut_link()                                      # ... and West; East itself is fine
        log(f"  Partition: East cannot see West or the witness. East's app holds a lease"
            f" for {east_router._last.lease_until - time.time():.1f} s more.")
        if safe:
            done = threading.Event()
            timeline: list[str] = []

            def failover() -> None:
                run_failover(c, WEST, old_reachable=False, say=lambda line: timeline.append(line))
                done.set()

            threading.Thread(target=failover, daemon=True).start()
            started = time.monotonic()
            east_answers = []
            while not done.is_set():
                try:
                    transfer(east_app, f"east-{len(east_answers)}", "acc_alice", "acc_shop", 1)
                    east_answers.append((time.monotonic() - started, "accepted"))
                except Exception as exc:  # noqa: BLE001
                    east_answers.append((time.monotonic() - started, _reason(exc)))
                time.sleep(0.1)
            accepted = [t for t, a in east_answers if a == "accepted"]
            refused = [(t, a) for t, a in east_answers if a != "accepted"]
            for line in timeline:
                log(line)
            log(f"  East's app: last write accepted at {max(accepted):.2f} s; from"
                f" {refused[0][0]:.2f} s refused: {refused[0][1]}")
            out["east_only_writes"] = len(accepted)
            log(f"  Those {len(accepted)} one-cent transfers East accepted during the partition never"
                " reached West: the RPO of asynchronous replication, to reconcile by hand.")
            out["east_last_accept_s"] = max(accepted)
            out["east_first_refusal"] = refused[0][1]
            out["west_lease_at_s"] = time.monotonic() - started
            log(f"  West got the lease (epoch 2) at {out['west_lease_at_s']:.2f} s, "
                f"{out['west_lease_at_s'] - max(accepted):.2f} s after East's last write. No overlap.")
        else:
            run_failover(c, WEST, unsafe_skip_fencing=True, say=log)
        west_app = Database(None, 2, router=c.router())
        out["east"] = _pay(east_app, "pay-500-east")
        out["west"] = _pay(west_app, "pay-500-west")
        log(f"  $500 from Alice ($600) through East: {out['east']}")
        log(f"  $500 from Alice ($600) through West: {out['west']}")
        out["balances"] = {region: _balance(c, region, "acc_alice") for region in (EAST, WEST)}
        log(f"  Alice's available balance: East says {dollars(out['balances'][EAST])},"
            f" West says {dollars(out['balances'][WEST])}")
        if safe:
            c.heal_link()
            out["stale_token_on_west"] = _write_with_token(c, WEST, epoch=1)
            out["expired_lease_on_east"] = _write_with_token(c, EAST, epoch=1,
                                                             lease_until=time.time() - 1)
            out["new_token_on_east"] = _write_with_token(c, EAST, epoch=2)
            with psycopg.connect(c.url(EAST), autocommit=True) as conn:
                fencing.fence_database(conn)
            out["after_fence_on_east"] = _write_with_token(c, EAST, epoch=1)
            log("  The partition heals. East is still running, so we test it:")
            log(f"    a paused app wakes with epoch 1 and writes to West: {out['stale_token_on_west']}")
            log(f"    a paused app wakes with epoch 1 and writes to East: {out['expired_lease_on_east']}")
            log(f"    an app with epoch 2 writes to East:                 {out['new_token_on_east']}")
            log(f"    after the procedure fences East, any write there:    {out['after_fence_on_east']}")
        east_app.close()
        west_app.close()
    return out


def _pay(db: Database, key: str) -> str:
    try:
        result = transfer(db, key, "acc_alice", "acc_shop", 50_000)
    except Exception as exc:  # noqa: BLE001
        return f"refused ({_reason(exc)})"
    return "accepted" if result.status_code == 201 else f"declined: {result.body['error']['code']}"


def _reason(exc: Exception) -> str:
    text = str(exc).splitlines()[0]
    return text.removeprefix("fenced: ")


def _balance(c: TwoRegionCluster, region: str, account_id: str) -> int:
    with psycopg.connect(c.url(region), autocommit=True, row_factory=dict_row) as conn:
        return ledger.balance(conn, account_id).available_cents


def _write_with_token(c: TwoRegionCluster, region: str, epoch: int,
                      lease_until: float | None = None) -> str:
    """A raw write with a hand-made token, as a buggy or paused process would send."""
    try:
        with psycopg.connect(c.url(region), autocommit=True, connect_timeout=2) as conn:
            conn.execute("SET synchronous_commit = local")
            conn.execute("SELECT set_config('chb.fence_epoch', %s, false),"
                         " set_config('chb.lease_until', %s, false)",
                         (str(epoch), repr(lease_until or time.time() + 60)))
            conn.execute("INSERT INTO customers (id, full_name, email) VALUES"
                         " ('cus_probe', 'Probe', 'probe@example.invalid')")
        return "accepted"
    except psycopg.Error as exc:
        return f"refused ({_reason(exc)})"


# ---------------------------------------------------------------- the $500 retry


def retry_across_failover(quiet: bool = False) -> dict:
    """Synchronous replication. Two customers each send $500 and lose the answer."""
    log = (lambda _: None) if quiet else say
    out: dict = {}
    with cluster(synchronous=True) as c:
        db = Database(None, 4, router=c.router())
        open_accounts(db, ("acc_alice", 60_000), ("acc_bob", 60_000), ("acc_shop", 0))
        # Alice: committed and replicated, but her phone never got the answer.
        transfer(db, "alice-500", "acc_alice", "acc_shop", 50_000)
        # Bob: sent while the link to West is down; East waits for West to confirm.
        c.cut_link()
        bob: dict = {}

        def send() -> None:
            try:
                bob["first"] = transfer(db, "bob-500", "acc_bob", "acc_shop", 50_000).status_code
            except Exception as exc:  # noqa: BLE001
                bob["first"] = f"error: {type(exc).__name__}"

        thread = threading.Thread(target=send, daemon=True)
        thread.start()
        thread.join(timeout=0.6)
        out["bob_waiting"] = thread.is_alive()
        log(f"  Bob's $500 is waiting for West to confirm: {out['bob_waiting']}")
        c.crash(EAST)
        thread.join(timeout=5)
        out["bob_first"] = bob.get("first")
        log(f"  East is lost. Bob's app gets: {out['bob_first']}. Alice's app got nothing.")
        run_failover(c, WEST, old_reachable=False, say=lambda _: None)
        alice = transfer(db, "alice-500", "acc_alice", "acc_shop", 50_000)
        bob_retry = transfer(db, "bob-500", "acc_bob", "acc_shop", 50_000)
        out["alice_retry"] = "replayed" if alice.replayed else f"executed ({alice.status_code})"
        out["bob_retry"] = "replayed" if bob_retry.replayed else f"executed ({bob_retry.status_code})"
        out["balances"] = {a: _balance(c, WEST, a) for a in ("acc_alice", "acc_bob")}
        log(f"  Both retry with the same Idempotency-Key, now in West:")
        log(f"    Alice: {out['alice_retry']}; balance {dollars(out['balances']['acc_alice'])}")
        log(f"    Bob:   {out['bob_retry']}; balance {dollars(out['balances']['acc_bob'])}")
        db.close()
    return out


def main() -> None:
    say("Scene 1. Asynchronous replication to West")
    async_latency, async_loss = scene_replication(synchronous=False)
    say("\nScene 2. Synchronous replication to West")
    sync_latency, sync_loss = scene_replication(synchronous=True)
    say("\n  Summary (simulator, illustrative):")
    say(f"    {'':14}{'P99 commit':>12}{'RPO':>10}{'lost writes':>13}{'RTO':>9}")
    for name, lat, loss in (("asynchronous", async_latency, async_loss),
                            ("synchronous", sync_latency, sync_loss)):
        say(f"    {name:14}{lat['p99']:>9.1f} ms{loss.rpo_s:>8.2f} s{len(loss.lost):>13}"
            f"{loss.rto_s:>7.2f} s")
    say("\nScene 3. What could go wrong: two regions accept conflicting writes")
    unsafe = split_brain(safe=False)
    say(f"  Both regions said yes: {dollars(100_000)} left a {dollars(60_000)} account."
        if unsafe["east"] == unsafe["west"] == "accepted" else "  (unexpected: see above)")
    say("\nScene 4. The guard: lease, epoch and fence")
    split_brain(safe=True)
    say("\nScene 5. The $500 retry, across a failover")
    retry_across_failover()


if __name__ == "__main__":
    main()
