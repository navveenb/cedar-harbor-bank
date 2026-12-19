"""Cost, energy and carbon per successful transaction (V8, Parts 4, 10, 24 and 32).

Part 4's formulas, with the simulator's numbers:

* cost per successful transaction = cost in the period / successful transactions
* energy per successful transaction = energy in the period / successful transactions
* SCI = ((E x I) + M) per R  (Software Carbon Intensity, ISO/IEC 21031:2024):
  E energy, I grid carbon intensity, M embodied emissions, R the functional
  unit, here one successful transaction. M is not modelled.

What is measured and what is assumed. MEASURED: CPU seconds of the app and
PostgreSQL processes (from /proc, as Part 10 did), and the simulated AI
calls' cost and energy (ai_calls). ASSUMED, all ILLUSTRATIVE: the power of
a busy core, the grid's carbon intensity and the price of a vCPU hour below.
Idle servers, memory, storage, network and embodied emissions are left out,
so these numbers are a floor, not a bill. Compare runs, not absolute values.

Units stay integers where money is involved, like the ledger: micro-dollars
(1,000,000 = $1.00) and milliwatt-hours.
"""

from __future__ import annotations

from dataclasses import dataclass

WATTS_PER_BUSY_CORE = 10.0      # Part 10's illustrative assumption
GRID_G_CO2E_PER_KWH = 400.0     # Part 24's illustrative grid intensity
USD_PER_VCPU_HOUR = 0.04        # illustrative cloud price for one vCPU hour


def cpu_energy_mwh(cpu_seconds: float) -> float:
    """CPU time to energy: seconds x watts = joules; 3,600 joules = 1 Wh = 1,000 mWh."""
    return cpu_seconds * WATTS_PER_BUSY_CORE / 3.6


def cpu_cost_usd_micros(cpu_seconds: float) -> float:
    return cpu_seconds / 3600 * USD_PER_VCPU_HOUR * 1_000_000


def carbon_mg(energy_mwh: float) -> float:
    """Energy x grid intensity. 1 mWh = 0.000001 kWh; x 400 g/kWh = 0.4 mg."""
    return energy_mwh / 1_000_000 * GRID_G_CO2E_PER_KWH * 1000


@dataclass(frozen=True)
class PerSuccess:
    """One period's footprint divided by its successful transactions (R)."""

    successes: int
    cpu_ms: float
    energy_mwh: float
    carbon_mg: float
    compute_usd_micros: float
    ai_usd_micros: float = 0.0
    ai_energy_mwh: float = 0.0

    @property
    def total_usd_micros(self) -> float:
        return self.compute_usd_micros + self.ai_usd_micros

    @property
    def total_energy_mwh(self) -> float:
        return self.energy_mwh + self.ai_energy_mwh

    @property
    def sci_mg(self) -> float:
        """SCI per successful transaction, without M (embodied emissions)."""
        return carbon_mg(self.total_energy_mwh)


def per_successful_transaction(successes: int, cpu_seconds: float, ai_usd_micros: float = 0,
                               ai_energy_mwh: float = 0) -> PerSuccess:
    n = max(successes, 1)
    energy = cpu_energy_mwh(cpu_seconds) / n
    return PerSuccess(successes, cpu_seconds * 1000 / n, energy, carbon_mg(energy),
                      cpu_cost_usd_micros(cpu_seconds) / n, ai_usd_micros / n, ai_energy_mwh / n)
