"""Evaluation arithmetic for the AI features (V8, Part 29). No model calls, no database.

scripts/evaluate_ai.py runs the labelled case sets in evals/ through the
real V6 code and uses these functions to score the results:

* precision and recall: of the payments we flagged, how many were fraud;
  of the frauds, how many we flagged.
* agreement between two model versions run on the same inputs (shadow mode).
* the Population Stability Index (PSI): how far today's inputs have moved
  from the inputs the model was trained on (drift). Rule of thumb: under
  0.10 stable, 0.10 to 0.25 watch, over 0.25 act (evals/thresholds.json).
* a verdict against thresholds that people set.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

EVALS = Path(__file__).resolve().parents[2] / "evals"


def load_cases(name: str) -> dict:
    return json.loads((EVALS / name).read_text())


def thresholds() -> dict:
    return load_cases("thresholds.json")


def ratio(part: int | float, whole: int | float) -> float:
    return part / whole if whole else 0.0


@dataclass(frozen=True)
class Confusion:
    true_pos: int
    false_pos: int
    false_neg: int
    true_neg: int

    @property
    def precision(self) -> float:
        return ratio(self.true_pos, self.true_pos + self.false_pos)

    @property
    def recall(self) -> float:
        return ratio(self.true_pos, self.true_pos + self.false_neg)


def confusion(flagged: list[bool], labels: list[bool]) -> Confusion:
    pairs = list(zip(flagged, labels))
    return Confusion(sum(f and y for f, y in pairs), sum(f and not y for f, y in pairs),
                     sum(not f and y for f, y in pairs), sum(not f and not y for f, y in pairs))


def psi(expected: list[float], actual: list[float], bins: int = 10) -> float:
    """Population Stability Index of ``actual`` against ``expected``, on expected's deciles."""
    if not expected or not actual:
        return 0.0
    ordered = sorted(expected)
    edges = sorted({ordered[min(len(ordered) - 1, int(len(ordered) * q / bins))]
                    for q in range(1, bins)})

    def shares(values: list[float]) -> list[float]:
        counts = [0] * (len(edges) + 1)
        for value in values:
            counts[sum(value > edge for edge in edges)] += 1
        return [max(c / len(values), 1e-4) for c in counts]

    return sum((a - e) * math.log(a / e) for e, a in zip(shares(expected), shares(actual)))


def drift_level(value: float, limits: dict) -> str:
    return "act" if value > limits["psi_act"] else "watch" if value > limits["psi_watch"] else "stable"


@dataclass
class Check:
    name: str
    measured: float
    limit: float
    minimum: bool = True       # measured must be >= limit (else <= limit)
    must_pass: bool = False

    @property
    def passed(self) -> bool:
        return self.measured >= self.limit if self.minimum else self.measured <= self.limit

    def line(self) -> str:
        sign = ">=" if self.minimum else "<="
        kind = "must pass" if self.must_pass else "threshold"
        return (f"{'PASS' if self.passed else 'FAIL'}  {self.name}: {_fmt(self.measured)}"
                f" (needs {sign} {_fmt(self.limit)}, {kind})")


@dataclass
class UseCaseResult:
    use_case: str
    cases: int
    checks: list[Check] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    usd_micros_per_success: float | None = None
    mwh_per_success: float | None = None

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)

    @property
    def verdict(self) -> str:
        if all(c.passed for c in self.checks):
            return "pass"
        if any(c.must_pass and not c.passed for c in self.checks):
            return "FAIL (must-pass line)"
        return "FAIL (needs a person's sign-off)"


def _fmt(value: float) -> str:
    return f"{value:.3f}" if isinstance(value, float) and not value.is_integer() else f"{value:g}"
