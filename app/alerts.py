"""Alert rules: when to warn, when to page (V7, Part 31).

How the rules are designed:

* **Page on what customers feel, or on money being wrong.** Error budget
  burning fast, move money slow, a ledger that does not balance, payments we
  accepted and did not complete. A page wakes someone up, so every page
  needs an action.
* **Warn on causes and early signs.** A growing queue, one dead letter,
  replica lag, the AI budget filling up, a falling cache hit ratio. Someone
  looks during working hours.
* **Every rule names its runbook step**, so the person paged knows the first
  thing to do.
* Thresholds below are illustrative, tied to Part 3's targets where there is
  one (history within 5 s, move money P99 under 2 s, a queue that refuses
  new payments at 1,000).

Some rules page on the first case (warn and page both 1): correctness has no
error budget.
"""

from __future__ import annotations

from dataclasses import dataclass

OK, WARN, PAGE = "ok", "warn", "page"


@dataclass(frozen=True)
class Rule:
    name: str
    signal: str
    warn: float | None
    page: float | None
    below: bool          # True: alert when the value falls to or below the threshold
    why: str
    runbook: str


RULES = [
    Rule("Move money error budget burning", "move_money_availability_burn", 6.0, 14.4, False,
         "customers cannot move money", "check /health, the database and the queue; consider failover"),
    Rule("Move money too slow", "move_money_latency_burn", 6.0, 14.4, False,
         "submissions over 2 s", "check database latency, locks and the AI gateway timeout"),
    Rule("Balance reads failing", "balance_read_availability_burn", 6.0, 14.4, False,
         "customers cannot see their balance", "check the primary database"),
    Rule("Balance reads too slow", "balance_read_latency_burn", 6.0, 14.4, False,
         "balances over 300 ms", "check slow queries (Part 15) and primary load"),
    Rule("Move money P99 latency (ms)", "move_money_p99_ms", 1000, 2000, False,
         "the slowest 1% of submissions", "same as above; the burn rate decides the page"),
    Rule("Payment queue depth", "queue_depth", 500, 900, False,
         "payments wait; at 1,000 new ones are refused", "scale workers; check the rail gateway"),
    Rule("Dead letters", "dead_letters", 1, 10, False,
         "payments that gave up; money stays on hold", "python -m app.cli dead-letters, then replay"),
    Rule("Replica lag (s)", "replica_lag_s", 5, 30, False,
         "history older than the 5 s target", "check the replica and the network; reads fall back"),
    Rule("Cache hit ratio", "cache_hit_ratio", 0.5, None, True,
         "more history reads reach the database", "check Redis; it fails open, so no page"),
    Rule("AI budget used today (worst use case)", "ai_budget_used", 0.8, 1.0, False,
         "the gateway refuses calls at 100%", "find the use case; rules or people take over"),
    Rule("AI calls failing (share today)", "ai_failed_share", 0.05, 0.25, False,
         "providers down or timing out", "check providers; fallbacks keep money safe"),
    Rule("Unbalanced ledger transactions", "unbalanced_ledger", 1, 1, False,
         "money created or destroyed", "stop money movement; page the ledger owner"),
    Rule("Ledger and payments disagree", "unreconciled_entries", 1, 1, False,
         "the books do not match the payments", "freeze the payments; reconcile by hand"),
    Rule("Payments stuck", "payments_stuck", 1, 10, False,
         "customers told 'accepted', nothing happened", "check the worker and the rail; reconcile"),
    Rule("Possible duplicate payments", "duplicate_attempts", 1, 5, False,
         "same payment under two keys", "hold the second one for the customer to confirm"),
    Rule("Accepted, then failed", "accepted_but_failed", 1, 5, False,
         "a 2xx answer, no completed transaction", "tell the customers; find the cause"),
    Rule("Ledger moved a different amount", "confirmed_amount_mismatch", 1, 1, False,
         "customers charged more or less than confirmed", "roll back the release (V8 runbook)"),
]


@dataclass(frozen=True)
class Alert:
    rule: Rule
    value: float | None
    level: str

    def to_dict(self) -> dict:
        return {"name": self.rule.name, "signal": self.rule.signal, "value": self.value,
                "level": self.level, "warn": self.rule.warn, "page": self.rule.page,
                "below": self.rule.below, "why": self.rule.why, "runbook": self.rule.runbook}


def level_for(rule: Rule, value: float | None) -> str:
    if value is None:
        return OK
    def crossed(threshold: float | None) -> bool:
        if threshold is None:
            return False
        return value <= threshold if rule.below else value >= threshold
    if crossed(rule.page):
        return PAGE
    if crossed(rule.warn):
        return WARN
    return OK


def evaluate(signals: dict[str, float | None]) -> list[Alert]:
    return [Alert(rule, signals.get(rule.signal), level_for(rule, signals.get(rule.signal)))
            for rule in RULES]


def signals_from(requests: dict, gauges: dict, checks: list, budgets: list) -> dict:
    """Flatten everything the rules look at into one dict of numbers."""
    signals: dict[str, float | None] = {
        "move_money_p99_ms": requests["move_money"]["p99_ms"],
        "balance_read_p99_ms": requests["balance_read"]["p99_ms"],
        "cache_hit_ratio": requests["cache_hit_ratio"],
        "queue_depth": gauges["queue_depth"],
        "dead_letters": gauges["dead_letters"],
        "replica_lag_s": gauges["replica_lag_s"],
        "ai_budget_used": gauges["ai_budget_used"],
        "ai_failed_share": round(gauges["ai_failed_share"], 4),
    }
    for budget in budgets:
        signals[f"{budget.slo.sli}_{budget.slo.kind}_burn"] = round(budget.burn_rate, 2)
    for check in checks:
        signals[check.name] = check.count
    return signals
