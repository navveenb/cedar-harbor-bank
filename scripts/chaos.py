"""Part 30 on screen: chaos experiments with the tools the bank already has.

    CHB_DATABASE_URL=... python3 -m scripts.chaos                # five experiments, about 45 s
    CHB_DATABASE_URL=... python3 -m scripts.chaos --no-regions   # skip the two-region one

A chaos experiment is a test with a hypothesis, not random breakage:

1. state the steady state: what "working" means in numbers (here: every
   payment ends settled exactly once, the ledger sums to zero, the business
   checks are clean, no acknowledged write is lost);
2. inject one failure, small and with a way to stop it;
3. watch the steady state; 4. stop the failure; 5. write down what happened.

Real processes: the bank API, the rail gateway (a MOCK network, with its
simulator-only PUT /v1/chaos), and the payment worker, on a fresh database
(cedar_harbor_chaos). The last experiment builds two real PostgreSQL servers
with the V7 RegionLink between them. Every process and server is stopped by
its own process id; the scratch folders are deleted.

    experiment                 injected with
    rail gateway slow          PUT /v1/chaos {"latency_ms": 1500}, worker read timeout 0.5 s
    rail gateway down          PUT /v1/chaos {"failure_rate": 1.0} for 3 s
    webhooks lost              PUT /v1/chaos {"deliver_webhooks": false}
    worker stopped             the worker process is stopped, then started again
    region link slow, then cut RegionLink latency 15 -> 60 ms, then cut() and heal()
"""

from __future__ import annotations

import argparse
import logging
import threading
import time
from dataclasses import dataclass

import httpx

from app import accounts, business_checks, cli, ledger, outbox
from app.db import Database
from scripts import lab

CUSTOMERS = 40


@dataclass
class Result:
    name: str
    injected: str
    hypothesis: str
    observed: str
    held: bool
    money_safe: bool = True


class Chaos:
    """The bank, the gateway and a worker, and the levers to break them."""

    def __init__(self, chaos_lab: lab.Lab) -> None:
        self.lab = chaos_lab
        self.bank = chaos_lab.start_bank("bank-1")
        chaos_lab.start_gateway(self.bank.url)
        self.worker = self.start_worker()
        self.http = httpx.Client(base_url=self.bank.url, headers={"X-API-Key": lab.API_KEY}, timeout=10)
        self.gateway = httpx.Client(base_url=chaos_lab.gateway_url, timeout=10,
                                    headers={"X-Service-Key": lab.GATEWAY_KEY})
        self.sent = 0

    def start_worker(self):
        return self.lab.start_worker(CHB_RAIL_READ_TIMEOUT_S="0.5", CHB_WORKER_RECONCILE_EVERY_S="1",
                                     CHB_WORKER_RECONCILE_OLDER_THAN_S="1")

    def set_chaos(self, **changes) -> None:
        self.gateway.put("/v1/chaos", json=changes).raise_for_status()

    def calm(self) -> None:
        self.set_chaos(latency_ms=0, failure_rate=0.0, duplicate_rate=0.0, deliver_webhooks=True)

    def payments(self, count: int) -> list[str]:
        refs = []
        for _ in range(count):
            self.sent += 1
            n = self.sent
            answer = self.http.post("/v2/payments", headers={"Idempotency-Key": f"chaos-{n}"}, json={
                "from_account_id": cli.account_id_for(n % CUSTOMERS + 1),
                "amount": {"value_cents": 1_000 + n, "currency": "USD"},  # distinct: not duplicates
                "payee": {"beneficiary_id": "ben_landlord", "rail": "rtp"}})
            refs.append(answer.json()["id"])
        return refs

    def statuses(self, refs: list[str]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for ref in refs:
            status = self.http.get(f"/v2/payments/{ref}").json()["status"]
            counts[status] = counts.get(status, 0) + 1
        return counts

    def wait_settled(self, refs: list[str], timeout_s: float = 40) -> float:
        started = time.monotonic()
        while time.monotonic() - started < timeout_s:
            if self.statuses(refs).get("settled", 0) == len(refs):
                return time.monotonic() - started
            time.sleep(0.25)
        raise TimeoutError(f"payments did not settle: {self.statuses(refs)}")

    def steady_state(self, refs: list[str]) -> tuple[bool, str]:
        """Settled exactly once each, the books balance, every business check clean."""
        with self.lab.connect() as conn:
            captures = conn.execute(
                "SELECT count(*) AS n FROM payments p JOIN ledger_transactions r"
                " ON r.related_transaction_id = p.hold_transaction_id AND r.kind = 'hold_capture'"
                " WHERE 'pay_' || p.id = ANY(%s)", (refs,)).fetchone()["n"]
            received = conn.execute(
                "SELECT COALESCE(MAX(times_received), 0) AS n FROM rail_gateway.rail_payments"
                " WHERE payment_ref = ANY(%s)", (refs,)).fetchone()["n"]
            failing = [c.name for c in business_checks.run_all(conn, stuck_after_s=60) if not c.ok]
        ok = captures == len(refs) and not failing
        text = (f"{captures} of {len(refs)} captured once"
                + (f"; the rail saw one instruction up to {received} times, paid once" if received > 1 else "")
                + ("; checks clean" if not failing else f"; FAILING {failing}"))
        return ok, text


def rail_slow(chaos: Chaos) -> Result:
    chaos.set_chaos(latency_ms=1_500)
    refs = chaos.payments(5)
    time.sleep(2.5)
    chaos.calm()
    seconds = chaos.wait_settled(refs)
    ok, text = chaos.steady_state(refs)
    return Result("rail gateway slow", "1.5 s latency; the worker waits 0.5 s",
                  "timeouts mean 'unknown': ask, never pay twice",
                  f"{text}; all settled {seconds:.1f} s after the latency stopped", ok)


def rail_down(chaos: Chaos) -> Result:
    chaos.set_chaos(failure_rate=1.0)
    refs = chaos.payments(8)
    time.sleep(3)
    during = chaos.statuses(refs)
    chaos.calm()
    try:
        seconds, replayed = chaos.wait_settled(refs, timeout_s=20), 0
    except TimeoutError:
        # What this experiment found (V8): the worker's retry budget (6 tries, backoff from
        # 0.5 s with jitter) can run out while the circuit breaker cools down (10 s), so a
        # 3-second outage leaves payments in the dead-letter table, money still held.
        # The runbook: fix the cause, then replay them (python3 -m app.cli replay-dead-letter).
        with chaos.lab.connect() as conn:
            dead = [row["id"] for row in outbox.list_dead_letters(conn)]
            for dead_letter in dead:
                outbox.replay(conn, dead_letter)
        seconds, replayed = chaos.wait_settled(refs), len(dead)
    ok, text = chaos.steady_state(refs)
    finding = (f"; FINDING: {replayed} dead-lettered after the outage ended, settled only after a"
               " person replayed them (retry budget shorter than the breaker cool-down)"
               if replayed else "")
    return Result("rail gateway down", "every instruction refused (503) for 3 s",
                  "money stays reserved; nothing lost; all settle after, without a person",
                  f"during: {during}; {text}; settled {seconds:.1f} s after"
                  f" {'the replay' if replayed else 'the outage'}{finding}",
                  ok and not replayed, money_safe=ok)


def webhooks_lost(chaos: Chaos) -> Result:
    chaos.set_chaos(deliver_webhooks=False)
    refs = chaos.payments(5)
    seconds = chaos.wait_settled(refs)
    chaos.calm()
    ok, text = chaos.steady_state(refs)
    return Result("webhooks lost", "the gateway sends no outcome webhooks",
                  "reconciliation asks the rail and finishes each payment",
                  f"{text}; all settled by reconcile in {seconds:.1f} s", ok)


def worker_stopped(chaos: Chaos) -> Result:
    chaos.lab.stop(chaos.worker)
    refs = chaos.payments(10)
    time.sleep(1)
    with chaos.lab.connect() as conn:
        depth = conn.execute("SELECT count(*) AS n FROM outbox_events WHERE status = 'pending'"
                             ).fetchone()["n"]
    waiting = chaos.statuses(refs)
    chaos.worker = chaos.start_worker()
    seconds = chaos.wait_settled(refs)
    ok, text = chaos.steady_state(refs)
    return Result("worker stopped", "the worker process stopped; 10 payments sent",
                  "accepted payments wait in the queue; none lost when it returns",
                  f"while stopped: {waiting}, queue depth {depth}; {text};"
                  f" drained {seconds:.1f} s after restart", ok and waiting.get("pending") == 10)


def region_link() -> Result:
    """Synchronous replication through the simulated link: slow, then cut (V7, ADR 0026)."""
    from scripts.two_regions import EAST, WEST, scratch_cluster
    cluster = scratch_cluster(synchronous=True, latency_ms=15)
    db = Database(cluster.url(EAST), pool_size=2, router=cluster.router())
    try:
        with db.primary.connection() as conn, conn.transaction():
            accounts.create_customer(conn, "cus_chaos", "Chaos Test", "cus_chaos@example.invalid")
            accounts.open_account(conn, "acc_chaos", "Chaos checking", "cus_chaos")

        def deposit_ms() -> float:
            started = time.perf_counter()
            with db.primary.connection() as conn, conn.transaction():
                ledger.deposit(conn, "acc_chaos", 100, "chaos")
            return (time.perf_counter() - started) * 1000

        near = sorted(deposit_ms() for _ in range(5))[2]
        cluster.link.latency_s = 0.060
        far = sorted(deposit_ms() for _ in range(5))[2]
        cluster.link.latency_s = 0.015
        cluster.cut_link()
        done = threading.Event()
        thread = threading.Thread(target=lambda: (deposit_ms(), done.set()), daemon=True)
        thread.start()
        blocked = not done.wait(2.0)
        cluster.heal_link()
        finished = done.wait(15.0)
        with db.primary.connection() as conn:
            east = conn.execute("SELECT count(*) AS n FROM ledger_entries").fetchone()["n"]
        cluster.wait_for_streaming()
        import psycopg
        with psycopg.connect(cluster.url(WEST)) as west_conn:
            west = west_conn.execute("SELECT count(*) FROM ledger_entries").fetchone()[0]
        held = blocked and finished and east == west
        return Result("region link slow, then cut", "RegionLink 15 -> 60 ms, then cut for 2 s",
                      "every commit waits for West: slower, never lost",
                      f"commit p50 {near:.0f} ms at 15 ms, {far:.0f} ms at 60 ms; cut: the commit"
                      f" {'waited' if blocked else 'did NOT wait'}, finished after heal;"
                      f" East {east} entries, West {west}", held)
    finally:
        db.close()
        cluster.destroy()


EXPERIMENTS = {"rail-slow": rail_slow, "rail-down": rail_down, "webhooks-lost": webhooks_lost,
               "worker-stopped": worker_stopped, "region-link": None}


def run(only: list[str]) -> list[Result]:
    logging.getLogger("cedar_harbor").setLevel(logging.CRITICAL)
    results = []
    with lab.Lab("cedar_harbor_chaos", customers=CUSTOMERS) as chaos_lab:
        chaos = Chaos(chaos_lab)
        baseline = chaos.payments(3)
        chaos.wait_settled(baseline)
        print(f"Steady state first: {chaos.steady_state(baseline)[1]}")
        for name in only:
            if EXPERIMENTS[name] is not None:
                results.append(EXPERIMENTS[name](chaos))
                print(f"  done: {results[-1].name}", flush=True)
        chaos.http.close()
        chaos.gateway.close()
    if "region-link" in only:
        results.append(region_link())
        print(f"  done: {results[-1].name}")
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--no-regions", action="store_true")
    parser.add_argument("--only", default="", help=f"comma-separated: {', '.join(EXPERIMENTS)}")
    args = parser.parse_args()
    only = [n.strip() for n in args.only.split(",") if n.strip()] or list(EXPERIMENTS)
    if args.no_regions and "region-link" in only:
        only.remove("region-link")
    results = run(only)
    print()
    for number, r in enumerate(results, start=1):
        verdict = "HELD" if r.held else "BROKEN (money safe)" if r.money_safe else "BROKEN"
        print(f"{number}. {r.name}: {verdict}")
        print(f"   injected:   {r.injected}")
        print(f"   hypothesis: {r.hypothesis}")
        print(f"   observed:   {r.observed}")
    print(f"\n{sum(r.held for r in results)} of {len(results)} hypotheses held;"
          f" money safe in {sum(r.money_safe for r in results)} of {len(results)}."
          " A broken hypothesis is a finding to fix, not a failed demo.")
    raise SystemExit(0 if all(r.money_safe for r in results) else 1)


if __name__ == "__main__":
    main()
