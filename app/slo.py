"""SLIs, SLOs and error budgets (V7, Part 31).

* **SLI** (indicator): a ratio of good events to all events, measured.
  "Share of move-money requests answered without a server error."
* **SLO** (objective): the target for that ratio over a window. 99.95% over
  30 days. The targets below are Part 3's, illustrative for the simulator.
* **SLA** (agreement): a promise to someone else with a consequence attached.
  Usually looser than the SLO, so the SLO warns you first. The simulator has none.
* **Error budget**: what the SLO allows to fail. 99.95% over 30 days allows
  0.05% of requests to fail: by time, 0.05% of 43,200 minutes = 21.6 minutes.
* **Burn rate**: how fast the budget is going. 1.0 spends exactly the budget
  over the window; 14.4 spends 2% of a 30-day budget in one hour (the usual
  fast-burn page); 6 spends 5% in six hours (the usual slow-burn warning).
  A real system checks each rate over a long and a short window (1 h and
  5 min, 6 h and 30 min) so an alert stops soon after the problem does.
  The simulator has one window: everything since the instance started.

What counts as good:
* availability: any answer below 500. A 422 "insufficient funds" is the
  system working; a 503 "queue full" is the system failing the customer.
* latency: answered within the threshold. Counted from the latency
  histogram, whose buckets have a boundary at each threshold, so the count is exact.

Correctness is not here on purpose. "Zero duplicate debits" and "zero
unexplained ledger differences" have no error budget: a bank cannot budget
for creating money. They are business checks that page on the first case
(app/business_checks.py, app/alerts.py).
"""

from __future__ import annotations

from dataclasses import dataclass

from telemetry.metrics import Registry

PAGE_BURN_RATE = 14.4   # 2% of a 30-day budget in 1 hour
WARN_BURN_RATE = 6.0    # 5% of a 30-day budget in 6 hours


@dataclass(frozen=True)
class SLO:
    name: str
    sli: str                    # move_money or balance_read (app/monitoring.py)
    kind: str                   # availability or latency
    objective: float            # 0.9995 = 99.95%
    window_days: int
    threshold_ms: float | None  # latency SLOs only
    source: str

    @property
    def budget_fraction(self) -> float:
        return 1 - self.objective

    def budget_minutes(self) -> float:
        """The budget as time: minutes per window the service may be fully down."""
        return self.window_days * 24 * 60 * self.budget_fraction


SLOS = [
    SLO("move-money-availability", "move_money", "availability", 0.9995, 30, None,
        "Part 3: 99.95% of valid submissions succeed per 30 days"),
    SLO("move-money-latency", "move_money", "latency", 0.99, 30, 2000,
        "Part 3: 99% acknowledged within 2 s"),
    SLO("balance-read-availability", "balance_read", "availability", 0.9995, 30, None,
        "this repo (Part 3 sets no availability target for reads)"),
    SLO("balance-read-latency", "balance_read", "latency", 0.99, 30, 300,
        "Part 3: 99th percentile under 300 ms"),
]


@dataclass(frozen=True)
class Budget:
    slo: SLO
    total: int
    bad: int

    @property
    def sli(self) -> float | None:
        return None if self.total == 0 else (self.total - self.bad) / self.total

    @property
    def allowed_bad(self) -> float:
        return self.total * self.slo.budget_fraction

    @property
    def consumed(self) -> float:
        """Share of the error budget used: 1.0 means all of it, above 1.0 the SLO is missed."""
        if self.total == 0:
            return 0.0
        return self.bad / self.allowed_bad

    @property
    def remaining(self) -> float:
        return max(0.0, 1 - self.consumed)

    @property
    def burn_rate(self) -> float:
        """Observed error rate divided by the rate the SLO allows."""
        if self.total == 0:
            return 0.0
        return (self.bad / self.total) / self.slo.budget_fraction

    @property
    def level(self) -> str:
        if self.burn_rate >= PAGE_BURN_RATE:
            return "page"
        if self.burn_rate >= WARN_BURN_RATE:
            return "warn"
        return "ok"

    def to_dict(self) -> dict:
        return {"name": self.slo.name, "sli": self.slo.sli, "kind": self.slo.kind,
                "objective": self.slo.objective, "window_days": self.slo.window_days,
                "threshold_ms": self.slo.threshold_ms, "source": self.slo.source,
                "budget_minutes": round(self.slo.budget_minutes(), 1),
                "events": self.total, "bad": self.bad,
                "sli_value": None if self.sli is None else round(self.sli, 6),
                "budget_consumed": round(self.consumed, 4),
                "budget_remaining": round(self.remaining, 4),
                "burn_rate": round(self.burn_rate, 2), "level": self.level}


def evaluate(slo: SLO, registry: Registry) -> Budget:
    requests = registry.metrics["chb_http_requests"]
    latency = registry.metrics["chb_http_request_duration_ms"]
    if slo.kind == "availability":
        total = int(requests.total(sli=slo.sli))
        bad = int(requests.total(sli=slo.sli, status_class="5xx"))
    else:
        total = latency.count(sli=slo.sli)
        bad = total - latency.count_at_or_below(slo.threshold_ms, sli=slo.sli)
    return Budget(slo, total, bad)


def evaluate_all(registry: Registry) -> list[Budget]:
    return [evaluate(s, registry) for s in SLOS]
