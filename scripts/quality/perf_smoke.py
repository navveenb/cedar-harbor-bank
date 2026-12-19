"""Performance smoke test with a budget: a short, fixed run that the build gates time.

    CHB_DATABASE_URL=... python3 -m scripts.quality.perf_smoke     # about 10 s

Not a load test (that is scripts/load.py and Part 30). A smoke test answers
one question for every change: did this make the common requests slower or
more expensive? So it is short and always the same: a fresh database with
200 synthetic customers, one bank process, 200 warm-up requests, then 1,500
requests from 8 clients (30% transfers, the rest balance and history reads).

It measures latency per operation and, like Part 10, the CPU time of the app
process and every PostgreSQL process (from /proc) per successful request:
the input to the energy and carbon budget (app/footprint.py). The load
generator's own CPU is left out.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from dataclasses import dataclass
from pathlib import Path

from scripts import lab, load

DATABASE = "cedar_harbor_perf_smoke"
CUSTOMERS = 200
WARM_UP, REQUESTS, CONCURRENCY = 200, 1_500, 8


@dataclass(frozen=True)
class SmokeResult:
    requests: int
    successes: int
    server_errors: int
    seconds: float
    p99_ms: dict[str, float]
    cpu_seconds: float

    @property
    def rps(self) -> float:
        return self.requests / self.seconds

    @property
    def cpu_ms_per_success(self) -> float:
        return self.cpu_seconds * 1000 / max(1, self.successes)


def _ticks(pid: str) -> int:
    """utime + stime of one process, in clock ticks (fields 14 and 15 of /proc/PID/stat)."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[11]) + int(fields[12])
    except (OSError, IndexError, ValueError):
        return 0


def cpu_seconds(app_pid: int) -> float:
    """CPU used so far by the app process and all PostgreSQL processes on this machine."""
    ticks = _ticks(str(app_pid))
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                if (entry / "comm").read_text().strip() == "postgres":
                    ticks += _ticks(entry.name)
            except OSError:
                continue
    return ticks / os.sysconf("SC_CLK_TCK")


def _settle(smoke_lab: lab.Lab) -> None:
    """Do the background work now (vacuum, statistics, checkpoint), so the measured
    window holds the requests' own work and not housekeeping left over from seeding."""
    with smoke_lab.connect() as conn:
        conn.execute("VACUUM ANALYZE")
        conn.execute("CHECKPOINT")


def run(requests: int = REQUESTS, concurrency: int = CONCURRENCY) -> SmokeResult:
    with lab.Lab(DATABASE, customers=CUSTOMERS) as smoke_lab:
        bank = smoke_lab.start_bank("perf-smoke")
        asyncio.run(load.run_fixed(bank.url, lab.API_KEY, WARM_UP, concurrency, CUSTOMERS, seed=1))
        _settle(smoke_lab)
        before = cpu_seconds(bank.pid)
        stats, seconds = asyncio.run(load.run_fixed(bank.url, lab.API_KEY, requests, concurrency,
                                                    CUSTOMERS))
        used = cpu_seconds(bank.pid) - before
    p99 = {op: round(stats.p99_ms(op), 1) for op in ("transfer", "balance", "history")}
    return SmokeResult(stats.requests, stats.successes, stats.server_errors, seconds, p99, used)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--requests", type=int, default=REQUESTS)
    args = parser.parse_args()
    result = run(args.requests)
    print(f"{result.requests} requests in {result.seconds:.1f} s ({result.rps:.0f}/s),"
          f" {result.server_errors} server errors")
    print("p99: " + ", ".join(f"{op} {ms} ms" for op, ms in result.p99_ms.items()))
    print(f"CPU (app + PostgreSQL): {result.cpu_seconds:.2f} s,"
          f" {result.cpu_ms_per_success:.2f} ms per successful request")


if __name__ == "__main__":
    main()
