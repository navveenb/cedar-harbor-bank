"""Part 30 on screen: the payday load test, scaled down, then a stress run to the breaking point.

    CHB_DATABASE_URL=... python3 -m scripts.load_lab                  # about 40 s
    CHB_DATABASE_URL=... python3 -m scripts.load_lab --target-rps 200 --stage-seconds 5

The plan is docs/testing/payday-load-test-plan.md. This script runs it
against one bank process on a fresh database (cedar_harbor_load_lab, 1,000
synthetic customers), with scripts/load.py:

1. RAMP to the target arrival rate in four steps, with the payday mix
   (45% balance checks, 35% transfers, 20% history), and check each step
   against the pass criteria: keep up, server errors at or under 0.1%, move
   money p99 under 2 s, balance p99 under 300 ms.
2. STRESS: keep raising the rate by a quarter until a step fails, and say which
   signal failed first. That is this machine's breaking point for this setup.
3. What the test itself cost: CPU seconds of the bank and the database during
   the run, turned into energy and carbon with app/footprint.py.

The machine runs the load generator, the bank and PostgreSQL together, so
the numbers describe this machine, not production. Compare runs, not values.
"""

from __future__ import annotations

import argparse
import asyncio
import logging

from app import footprint
from scripts import lab, load
from scripts.quality.perf_smoke import cpu_seconds

CUSTOMERS = 1_000


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target-rps", type=float, default=160)
    parser.add_argument("--stage-seconds", type=float, default=3)
    parser.add_argument("--max-rps", type=float, default=3_000)
    args = parser.parse_args()
    logging.getLogger("cedar_harbor").setLevel(logging.CRITICAL)
    with lab.Lab("cedar_harbor_load_lab", customers=CUSTOMERS) as load_lab:
        bank = load_lab.start_bank("bank-1", CHB_DB_POOL_SIZE="20")
        asyncio.run(load.run_fixed(bank.url, lab.API_KEY, 300, 8, CUSTOMERS))  # warm up
        used_before = cpu_seconds(bank.pid)

        print(f"1. Ramp to {args.target_rps:.0f} requests/s in 4 steps of {args.stage_seconds:g} s"
              " (payday mix: 45% balance, 35% transfers, 20% history)")
        ramp = asyncio.run(load.run_ramp(bank.url, lab.API_KEY, args.target_rps, 4,
                                         args.stage_seconds, CUSTOMERS, "payday"))
        print("\n".join("   " + line for line in load.stage_table(ramp)))
        failed = [n for n, r in enumerate(ramp, start=1) if r.failures()]
        print(f"   -> {'PASS: every step met the criteria' if not failed else f'FAIL at step {failed[0]}'}")

        start = args.target_rps / 2
        print(f"\n2. Stress: from {start:.0f}/s, x1.25 per step, until a step fails")
        stress = asyncio.run(load.run_stress(bank.url, lab.API_KEY, start, args.max_rps, factor=1.25,
                                             stage_seconds=args.stage_seconds, accounts=CUSTOMERS))
        print("\n".join("   " + line for line in load.stage_table(stress)))
        print(f"   -> {load.breaking_point(stress)}")

        used = cpu_seconds(bank.pid) - used_before
        requests = sum(r.stats.requests for r in ramp + stress)
        energy_mwh = footprint.cpu_energy_mwh(used)
        print(f"\n3. What the test cost: {requests:,} requests, {used:.1f} CPU-seconds (bank and"
              f" PostgreSQL), about {energy_mwh:.0f} mWh and {footprint.carbon_mg(energy_mwh):.0f}"
              f" mg CO2e (ILLUSTRATIVE: {footprint.WATTS_PER_BUSY_CORE:g} W per busy core,"
              f" {footprint.GRID_G_CO2E_PER_KWH:g} g/kWh)")


if __name__ == "__main__":
    main()
