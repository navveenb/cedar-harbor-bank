"""A small load test for the simulator.

    CHB_API_KEY=... python3 -m scripts.load --base-url http://127.0.0.1:8000 \
        --duration 20 --concurrency 20 --accounts 1000

Mixes transfers (each with a fresh Idempotency-Key) with balance and history
reads, then prints requests per second and p50 / p95 / p99 latency per
operation. Run it from the repository root against a seeded database.

V8 (Part 30) adds two ways to run it, both with an ARRIVAL RATE (requests
arrive on schedule whether or not earlier ones have finished, as customers
do), and a result table per stage:

    # ramp to a target in four equal steps: 25%, 50%, 75%, 100%
    python3 -m scripts.load --ramp 200 --stage-seconds 5 --profile payday
    # stress: raise the rate by half each step until a stage fails, and say why
    python3 -m scripts.load --stress --start-rps 50 --max-rps 2000

A stage passes when the bank keeps up (achieved at least 95% of the target),
server errors stay at or under 0.1%, and the P99 targets from Part 3 hold:
move money 2 s, balance 300 ms. ``--profile payday`` is the 9 AM payday mix
from docs/testing/payday-load-test-plan.md. Numbers depend entirely on your
machine; compare runs, not absolute values.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import random
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import httpx

from app.cli import account_id_for

# Share of each operation. "default" is the V1 to V7 mix (30% transfers).
PROFILES = {
    "default": {"transfer": 0.30, "balance": 0.35, "history": 0.35},
    # 9 AM on payday: salaries just landed, so people check balances and move money.
    "payday": {"transfer": 0.35, "balance": 0.45, "history": 0.20},
}
# Stage pass criteria (Part 3 targets; 0.1% server errors for a short stage).
P99_TARGET_MS = {"transfer": 2_000.0, "balance": 300.0}
MAX_SERVER_ERROR_SHARE = 0.001
MIN_ACHIEVED_SHARE = 0.95
MAX_IN_FLIGHT_TEXT = "too many requests already waiting for an answer"


@dataclass
class Stats:
    latencies: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    statuses: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))

    def record(self, op: str, status: int | str, seconds: float) -> None:
        self.latencies[op].append(seconds)
        self.statuses[op][status] += 1

    @property
    def requests(self) -> int:
        return sum(len(v) for v in self.latencies.values())

    @property
    def successes(self) -> int:
        return sum(n for c in self.statuses.values() for s, n in c.items()
                   if isinstance(s, int) and 200 <= s < 300)

    @property
    def server_errors(self) -> int:
        """5xx answers and requests that got no answer at all."""
        return sum(n for c in self.statuses.values() for s, n in c.items()
                   if not isinstance(s, int) or s >= 500)

    def p99_ms(self, op: str) -> float | None:
        values = sorted(self.latencies.get(op, []))
        return percentile(values, 99) * 1000 if values else None


def percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile of an already sorted list."""
    rank = max(0, math.ceil(pct / 100 * len(sorted_values)) - 1)
    return sorted_values[rank]


def pick(rng: random.Random, profile: dict[str, float]) -> str:
    roll, total = rng.random(), 0.0
    for op, share in profile.items():
        total += share
        if roll < total:
            return op
    return next(reversed(profile))


async def call(client: httpx.AsyncClient, op: str, rng: random.Random, accounts: int):
    account = account_id_for(rng.randint(1, accounts))
    if op == "balance":
        return await client.get(f"/accounts/{account}/balance")
    if op == "history":
        return await client.get(f"/accounts/{account}/transactions", params={"limit": 20})
    other = account_id_for(rng.randint(1, accounts))
    while other == account:
        other = account_id_for(rng.randint(1, accounts))
    body = {"from_account_id": account, "to_account_id": other,
            "amount_cents": rng.randint(1, 500), "description": "load test"}
    return await client.post("/transfers", json=body,
                             headers={"Idempotency-Key": uuid.uuid4().hex})


async def timed_call(client: httpx.AsyncClient, op: str, rng: random.Random, accounts: int,
                     stats: Stats) -> None:
    started = time.perf_counter()
    try:
        status: int | str = (await call(client, op, rng, accounts)).status_code
    except httpx.HTTPError as exc:
        status = type(exc).__name__
    stats.record(op, status, time.perf_counter() - started)


async def worker(client: httpx.AsyncClient, args: argparse.Namespace, deadline: float,
                 stats: Stats, seed: int) -> None:
    """Closed model (V1 to V7): each client sends its next request when the last one answers."""
    rng = random.Random(seed)
    mix = PROFILES[args.profile]
    while time.perf_counter() < deadline:
        await timed_call(client, pick(rng, mix), rng, args.accounts, stats)


# ---------------------------------------------------------------- V8: fixed count, ramp, stress


async def run_fixed(base_url: str, api_key: str, requests: int, concurrency: int,
                    accounts: int, profile: str = "default", seed: int = 7) -> tuple[Stats, float]:
    """Exactly ``requests`` requests by ``concurrency`` clients: the gates' performance smoke."""
    stats, counter = Stats(), iter(range(requests))
    mix = PROFILES[profile]

    async def client_loop(client: httpx.AsyncClient, client_seed: int) -> None:
        rng = random.Random(client_seed)
        for _ in counter:
            await timed_call(client, pick(rng, mix), rng, accounts, stats)

    async with _client(base_url, api_key, concurrency) as client:
        started = time.perf_counter()
        await asyncio.gather(*(client_loop(client, seed + n) for n in range(concurrency)))
        return stats, time.perf_counter() - started


@dataclass
class StageResult:
    target_rps: float
    seconds: float
    stats: Stats
    elapsed: float
    dropped: int = 0  # arrivals the load generator could not send (too many in flight)

    @property
    def achieved_rps(self) -> float:
        return self.stats.requests / self.elapsed if self.elapsed else 0.0

    def failures(self) -> list[str]:
        """Why this stage failed, in plain words; empty when it passed."""
        reasons = []
        if self.achieved_rps < MIN_ACHIEVED_SHARE * self.target_rps:
            reasons.append(f"kept up with {self.achieved_rps:.0f}/s of {self.target_rps:.0f}/s")
        if self.dropped:
            reasons.append(f"{self.dropped} arrivals not sent ({MAX_IN_FLIGHT_TEXT})")
        share = self.stats.server_errors / max(1, self.stats.requests)
        if share > MAX_SERVER_ERROR_SHARE:
            reasons.append(f"server errors {share:.2%} > {MAX_SERVER_ERROR_SHARE:.1%}")
        for op, target in P99_TARGET_MS.items():
            p99 = self.stats.p99_ms(op)
            if p99 is not None and p99 > target:
                reasons.append(f"{op} p99 {p99:.0f} ms > {target:.0f} ms")
        return reasons


async def run_stage(client: httpx.AsyncClient, rps: float, seconds: float, accounts: int,
                    profile: str, rng: random.Random, max_in_flight: int) -> StageResult:
    """Open model: a request arrives every 1/rps seconds, answered or not."""
    stats, tasks, dropped = Stats(), set(), 0
    mix = PROFILES[profile]
    started = time.perf_counter()
    for n in range(int(rps * seconds)):
        delay = started + n / rps - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        if len(tasks) >= max_in_flight:  # the bank is not answering fast enough
            dropped += 1
            continue
        task = asyncio.create_task(timed_call(client, pick(rng, mix), rng, accounts, stats))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    if tasks:
        await asyncio.gather(*tasks)
    return StageResult(rps, seconds, stats, time.perf_counter() - started, dropped)


async def run_ramp(base_url: str, api_key: str, target_rps: float, steps: int = 4,
                   stage_seconds: float = 5.0, accounts: int = 1_000, profile: str = "payday",
                   max_in_flight: int = 256, seed: int = 11) -> list[StageResult]:
    rates = [target_rps * (n + 1) / steps for n in range(steps)]
    return await _stages(base_url, api_key, rates, stage_seconds, accounts, profile,
                         max_in_flight, seed, stop_on_failure=False)


async def run_stress(base_url: str, api_key: str, start_rps: float, max_rps: float,
                     factor: float = 1.5, stage_seconds: float = 4.0, accounts: int = 1_000,
                     profile: str = "payday", max_in_flight: int = 256,
                     seed: int = 13) -> list[StageResult]:
    """Raise the rate until a stage fails: that stage is the breaking point."""
    rates, rate = [], start_rps
    while rate <= max_rps:
        rates.append(rate)
        rate *= factor
    return await _stages(base_url, api_key, rates, stage_seconds, accounts, profile,
                         max_in_flight, seed, stop_on_failure=True)


async def _stages(base_url: str, api_key: str, rates: list[float], seconds: float, accounts: int,
                  profile: str, max_in_flight: int, seed: int,
                  stop_on_failure: bool) -> list[StageResult]:
    rng, results = random.Random(seed), []
    async with _client(base_url, api_key, max_in_flight) as client:
        for rate in rates:
            result = await run_stage(client, rate, seconds, accounts, profile, rng, max_in_flight)
            results.append(result)
            if stop_on_failure and result.failures():
                break
    return results


def _client(base_url: str, api_key: str, connections: int) -> httpx.AsyncClient:
    limits = httpx.Limits(max_connections=connections, max_keepalive_connections=connections)
    return httpx.AsyncClient(base_url=base_url, headers={"X-API-Key": api_key}, limits=limits,
                             timeout=10.0)


def stage_table(results: list[StageResult]) -> list[str]:
    lines = [f"{'stage':<6}{'target':>9}{'achieved':>10}{'requests':>10}{'errors':>8}"
             f"{'not sent':>9}{'transfer p99':>14}{'balance p99':>13}{'history p99':>13}  verdict"]
    for number, r in enumerate(results, start=1):
        p99 = [r.stats.p99_ms(op) for op in ("transfer", "balance", "history")]
        cells = "".join(f"{(f'{v:.1f} ms' if v is not None else '-'):>{w}}"
                        for v, w in zip(p99, (14, 13, 13)))
        verdict = ("FAIL: " + "; ".join(r.failures())) if r.failures() else "pass"
        lines.append(f"{number:<6}{r.target_rps:>7.0f}/s{r.achieved_rps:>8.0f}/s"
                     f"{r.stats.requests:>10}{r.stats.server_errors:>8}{r.dropped:>9}{cells}  {verdict}")
    return lines


def breaking_point(results: list[StageResult]) -> str:
    failed = next((r for r in results if r.failures()), None)
    passed = [r for r in results if not r.failures()]
    if failed is None:
        top = results[-1].target_rps if results else 0
        return f"no breaking point up to {top:.0f}/s: raise --max-rps"
    last_good = f"{passed[-1].target_rps:.0f}/s" if passed else "none"
    return (f"broke at {failed.target_rps:.0f}/s (last good stage {last_good}):"
            f" {'; '.join(failed.failures())}")


# ---------------------------------------------------------------- reports and entry point


def report(stats: Stats, elapsed: float) -> None:
    print(f"\nduration {elapsed:.1f}s")
    print(f"{'operation':<10}{'requests':>10}{'req/s':>9}{'p50 ms':>9}{'p95 ms':>9}"
          f"{'p99 ms':>9}  statuses")
    all_latencies: list[float] = []
    for op in sorted(stats.latencies):
        values = sorted(stats.latencies[op])
        all_latencies += values
        _row(op, values, elapsed, dict(stats.statuses[op]))
    _row("all", sorted(all_latencies), elapsed, {})


def _row(name: str, values: list[float], elapsed: float, statuses: dict) -> None:
    if not values:
        return
    ms = [percentile(values, p) * 1000 for p in (50, 95, 99)]
    print(f"{name:<10}{len(values):>10}{len(values) / elapsed:>9.1f}"
          f"{ms[0]:>9.1f}{ms[1]:>9.1f}{ms[2]:>9.1f}  {statuses or ''}")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--duration", type=float, default=15.0, help="seconds")
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--accounts", type=int, default=1_000, help="seeded accounts to use")
    parser.add_argument("--write-ratio", type=float, default=None,
                        help="share of transfers in the default mix (0.3)")
    parser.add_argument("--profile", choices=sorted(PROFILES), default="default")
    parser.add_argument("--ramp", type=float, metavar="TARGET_RPS",
                        help="V8: ramp to this arrival rate in --steps equal steps")
    parser.add_argument("--steps", type=int, default=4)
    parser.add_argument("--stress", action="store_true", help="V8: raise the rate until it breaks")
    parser.add_argument("--start-rps", type=float, default=50)
    parser.add_argument("--max-rps", type=float, default=2_000)
    parser.add_argument("--stage-seconds", type=float, default=5.0)
    args = parser.parse_args()
    if args.write_ratio is not None:
        reads = (1 - args.write_ratio) / 2
        PROFILES["default"] = {"transfer": args.write_ratio, "balance": reads, "history": reads}

    api_key = os.environ["CHB_API_KEY"]
    if args.ramp or args.stress:
        if args.stress:
            results = await run_stress(args.base_url, api_key, args.start_rps, args.max_rps,
                                       stage_seconds=args.stage_seconds, accounts=args.accounts,
                                       profile=args.profile)
        else:
            results = await run_ramp(args.base_url, api_key, args.ramp, args.steps,
                                     args.stage_seconds, args.accounts, args.profile)
        print("\n".join(stage_table(results)))
        if args.stress:
            print(breaking_point(results))
        return

    async with _client(args.base_url, api_key, args.concurrency) as client:
        stats, started = Stats(), time.perf_counter()
        deadline = started + args.duration
        await asyncio.gather(*(worker(client, args, deadline, stats, seed)
                               for seed in range(args.concurrency)))
        report(stats, time.perf_counter() - started)


if __name__ == "__main__":
    asyncio.run(main())
