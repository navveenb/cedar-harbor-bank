"""A small load test for the simulator.

    CHB_API_KEY=... python3 -m scripts.load --base-url http://127.0.0.1:8000 \
        --duration 20 --concurrency 20 --accounts 1000

Mixes transfers (each with a fresh Idempotency-Key) with balance and history
reads, then prints requests per second and p50 / p95 / p99 latency per
operation. Run it from the repository root against a seeded database.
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


@dataclass
class Stats:
    latencies: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    statuses: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))

    def record(self, op: str, status: int | str, seconds: float) -> None:
        self.latencies[op].append(seconds)
        self.statuses[op][status] += 1


def percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile of an already sorted list."""
    rank = max(0, math.ceil(pct / 100 * len(sorted_values)) - 1)
    return sorted_values[rank]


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


async def worker(client: httpx.AsyncClient, args: argparse.Namespace, deadline: float,
                 stats: Stats, seed: int) -> None:
    rng = random.Random(seed)
    while time.perf_counter() < deadline:
        op = "transfer" if rng.random() < args.write_ratio else rng.choice(["balance", "history"])
        started = time.perf_counter()
        try:
            status: int | str = (await call(client, op, rng, args.accounts)).status_code
        except httpx.HTTPError as exc:
            status = type(exc).__name__
        stats.record(op, status, time.perf_counter() - started)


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
    parser.add_argument("--write-ratio", type=float, default=0.3, help="share of transfers")
    args = parser.parse_args()

    headers = {"X-API-Key": os.environ["CHB_API_KEY"]}
    limits = httpx.Limits(max_connections=args.concurrency)
    async with httpx.AsyncClient(base_url=args.base_url, headers=headers, limits=limits,
                                 timeout=10.0) as client:
        stats, started = Stats(), time.perf_counter()
        deadline = started + args.duration
        await asyncio.gather(*(worker(client, args, deadline, stats, seed)
                               for seed in range(args.concurrency)))
        report(stats, time.perf_counter() - started)


if __name__ == "__main__":
    asyncio.run(main())
