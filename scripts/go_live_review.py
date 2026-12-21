"""Part 32 on screen: the go-live review, generated from real checks.

    CHB_DATABASE_URL=... python3 -m scripts.go_live_review                  # about 15 s
    python3 -m scripts.go_live_review --gates-json /tmp/chb-gates/result.json
        (after python3 -m scripts.gates --json-out /tmp/chb-gates/result.json)

A go-live review is a list of questions with evidence, not a meeting where
people say "looks good". Each item below is answered by running something:
the tests, the gates' checkers, the AI evaluations, the red team, a rehearsal
day with the daily operations reports, or by reading the repo. What a script
cannot prove (a named on-call rota, a model validator's sign-off, screens
tested with a screen reader) is MANUAL: a named person must answer it, and
the review says so instead of pretending.

Areas follow the scorecard. Correctness and security are must-pass (*): one
FAIL there is a NO-GO whatever else passes. A check that needs the build gates'
measurements (performance, cost and carbon) is NO EVIDENCE when no recent gate
results were supplied, and missing evidence is a NO-GO too: a system is never
declared ready because the evidence that could challenge it is missing.
The verdict is given twice:
for the learning environment, and for production, where the controls in the
README's security table are not built, so the answer is NO-GO by design.
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from app import alerts, slo
from scripts import ai_red_team, daily_ops, evaluate_ai, lab
from scripts.quality import migration_safety, secrets_scan
from scripts.quality.complexity import ROOT

PASS, FAIL, MANUAL, NO_EVIDENCE = "PASS", "FAIL", "MANUAL", "NO EVIDENCE"
MUST_PASS = {"correctness", "security"}
GATES_JSON = Path("/tmp/chb-gates/result.json")
GATES_MAX_AGE_S = 24 * 3600


@dataclass
class Item:
    area: str
    check: str
    result: str
    evidence: str
    production_only: bool = False


def pytest_marker(marker: str, path: str = "tests") -> tuple[bool, str]:
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-m",
                           marker, path], cwd=ROOT, capture_output=True, text=True)
    return done.returncode == 0, (done.stdout.strip().splitlines() or ["no output"])[-1].strip("= ")


def gates_result(path: Path) -> dict[str, dict] | None:
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    if time.time() - data["at"] > GATES_MAX_AGE_S:
        return None
    return {gate["name"]: gate for gate in data["gates"]}


def from_gates(gates: dict | None, name: str) -> tuple[str, str]:
    if gates is None or name not in gates or gates[name]["result"] == "skipped":
        return NO_EVIDENCE, (f"no gate result: run python3 -m scripts.gates --json-out {GATES_JSON},"
                             " then pass it with --gates-json")
    gate = gates[name]
    return (PASS if gate["result"] == "PASS" else FAIL), f"gate '{name}': {gate['measured']}"


def review(gates_json: Path) -> list[Item]:
    gates = gates_result(gates_json)
    items: list[Item] = []

    def add(area: str, check: str, result: str, evidence: str, production_only: bool = False):
        items.append(Item(area, check, result, evidence, production_only))

    # Correctness
    ok, summary = pytest_marker("invariant")
    add("correctness", "the seven financial invariants hold", PASS if ok else FAIL, summary)
    ok, summary = pytest_marker("not invariant", "tests/acceptance")
    # A failure is a FAIL even when other scenarios were skipped; skips alone need a person.
    add("correctness", "send-money acceptance scenarios (people's tests)",
        FAIL if not ok else MANUAL if "skipped" in summary else PASS,
        f"{summary}; 2 NOT BUILT (fraud hold, ACH cut-off): the product owner accepts or blocks")
    with lab.Lab("cedar_harbor_go_live", customers=20) as rehearsal:
        daily_ops.demo_day(rehearsal.conninfo, problems=False)
        with rehearsal.connect() as conn:
            reports = {r.name: r for r in daily_ops.run_all(conn, stuck_after_s=3600)}
    recon = reports["reconciliation"]
    add("correctness", "rehearsal day reconciles (ledger, payments, partner records)",
        PASS if recon.ok else FAIL, f"{recon.numbers['differences']} differences;"
        f" checks {recon.numbers['checks']}")
    findings = migration_safety.check_files(migration_safety.default_files())
    add("correctness", "no migration rewrites the ledger or switches triggers off",
        PASS if not findings else FAIL, f"{len(findings)} findings in app/schema.sql and migrations/")
    add("correctness", "point-in-time restore rehearsed, with the restore time recorded", MANUAL,
        "run python3 -m scripts.bad_deploy_demo; a person records the time in the release record")

    # Security
    files = secrets_scan.committed_files()
    leaks = secrets_scan.scan(files)
    add("security", "no secrets in the repository", PASS if not leaks else FAIL,
        f"{len(leaks)} findings in {len(files)} files")
    attempts = ai_red_team.run()
    stopped = sum(a.stopped for a in attempts)
    add("security", "AI red team: every attack stopped by a control outside the model",
        PASS if stopped == len(attempts) else FAIL, f"{stopped} of {len(attempts)} stopped")
    add("security", "production controls: customer sign-in with MFA, mTLS between services,"
        " KMS, least-privilege roles, WAF and DoS protection", FAIL,
        "not built in the simulator (README, Security table); a penetration test by an"
        " independent team", production_only=True)

    # Reliability
    targets = (ROOT / "docs" / "resilience" / "recovery-targets.md").read_text()
    add("reliability", "recovery targets written down and measured",
        PASS if "RTO" in targets and "RPO" in targets else FAIL,
        "docs/resilience/recovery-targets.md (move money RTO 30 min, RPO 0; measured in V7)")
    add("reliability", "failover drill run this quarter", MANUAL,
        "python3 -m scripts.failover_demo; the incident commander signs the drill record")
    add("reliability", "chaos experiments run; open findings have an owner", MANUAL,
        "python3 -m scripts.chaos; V8's run found payments dead-lettered after a 3 s rail"
        " outage (retry budget shorter than the breaker cool-down)")

    # Performance
    result, evidence = from_gates(gates, "performance smoke")
    add("performance", "performance smoke within budget", result, evidence)
    add("performance", "payday load test passed at the planned rate", MANUAL,
        "docs/testing/payday-load-test-plan.md; python3 -m scripts.load_lab")

    # Operations
    add("operations", "SLOs and error budgets defined", PASS if slo.SLOS else FAIL,
        f"{len(slo.SLOS)} SLOs in app/slo.py")
    no_step = [rule.name for rule in alerts.RULES if not rule.runbook.strip()]
    add("operations", "every alert has a first runbook step", PASS if not no_step else FAIL,
        f"{len(alerts.RULES)} alert rules; {len(no_step)} without a step")
    plan = ROOT / "docs" / "operations" / "first-hour-incident-plan.md"
    add("operations", "first-hour incident plan written", PASS if plan.exists() else FAIL,
        str(plan.relative_to(ROOT)))
    add("operations", "daily operations reports run clean on the rehearsal day",
        PASS if all(r.ok for r in reports.values()) else FAIL,
        ", ".join(f"{n} {'ok' if r.ok else 'NEEDS ACTION'}" for n, r in reports.items()))
    add("operations", "named on-call rota, incident commander and escalation path", MANUAL,
        "people, not code: names go in the incident plan before go-live")

    # AI
    results = evaluate_ai.run()
    failing = [r.use_case for r in results if not r.passed]
    add("AI", "every AI use case meets its evaluation thresholds",
        PASS if not failing else FAIL, f"{len(results) - len(failing)} of {len(results)} pass"
        + (f"; failing {failing}" if failing else ""))
    add("AI", "drift monitoring in place", PASS if "ai-drift" in reports else FAIL,
        "scripts/daily_ops.py ai-drift (PSI against the training data)")
    add("AI", "fraud model validated independently (model risk management)", MANUAL,
        "a validator who did not build it signs off; fairness and evaluations are the evidence")

    # Economics and sustainability
    result, evidence = from_gates(gates, "cost and carbon")
    add("economics", "cost, energy and carbon per successful transaction within budget",
        result, evidence)

    # Responsibility
    owners = (ROOT / ".github" / "CODEOWNERS").exists()
    add("responsibility", "every change reviewed by a person who is not its author",
        MANUAL if owners else FAIL, ".github/CODEOWNERS names the owners; the code host enforces it")
    add("responsibility", "customer screens meet WCAG 2.1 AA", MANUAL,
        "no screens in the simulator; tested with a screen reader before go-live")
    return items


def verdict(items: list[Item], include_production: bool) -> tuple[str, dict[str, int]]:
    """GO only when nothing fails and no measured evidence is missing."""
    counted = [i for i in items if include_production or not i.production_only]
    counts = {"must-pass fail(s)": sum(i.result == FAIL and i.area in MUST_PASS for i in counted),
              "other fail(s)": sum(i.result == FAIL and i.area not in MUST_PASS for i in counted),
              "item(s) with no evidence": sum(i.result == NO_EVIDENCE for i in counted),
              "manual item(s) for a named person": sum(i.result == MANUAL for i in counted)}
    blocked = counts["must-pass fail(s)"] or counts["other fail(s)"] or counts["item(s) with no evidence"]
    return ("NO-GO" if blocked else "GO"), counts


def print_review(items: list[Item]) -> None:
    print(f"{'#':<4}{'area':<16}{'check':<70}{'result':<12}evidence")
    for number, item in enumerate(items, start=1):
        must = " *" if item.area in MUST_PASS else ""
        print(f"{number:<4}{item.area + must:<16}{item.check[:68]:<70}{item.result:<12}{item.evidence}")
    for target, include in (("the learning environment", False), ("production", True)):
        result, counts = verdict(items, include)
        print(f"\nVerdict for {target}: {result}: " + ", ".join(f"{n} {k}" for k, n in counts.items()))
    if any(i.result == NO_EVIDENCE for i in items):
        print("\nNo recent gate results were supplied, so performance and cost cannot be judged."
              "\nRun the gates with --json-out and pass the file with --gates-json"
              " (bash scripts/verify.sh does both).")
    print("* must pass (correctness, security)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gates-json", type=Path, default=GATES_JSON)
    args = parser.parse_args()
    logging.getLogger("cedar_harbor").setLevel(logging.CRITICAL)
    print("Go-live review: Cedar Harbor Bank, release v8 (each line from a check run now)\n")
    print_review(review(args.gates_json))


if __name__ == "__main__":
    main()
