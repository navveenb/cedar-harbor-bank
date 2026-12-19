"""The build gates (V8, Parts 9 and 32, ADR 0010): every change passes all of them, in order.

    bash scripts/dev_postgres.sh start && bash scripts/dev_postgres.sh start-replica
    export CHB_DATABASE_URL="$(bash scripts/dev_postgres.sh url)"
    export CHB_TEST_DATABASE_URL="$CHB_DATABASE_URL"
    export CHB_TEST_REPLICA_URL="$(bash scripts/dev_postgres.sh replica-url)"
    python3 -m scripts.gates                    # all gates, about 2 minutes
    python3 -m scripts.gates --skip tests       # when the suite already ran in this pipeline

Start the replica with the primary and keep it running: a replica left stopped while the
primary runs the suite falls too far behind to catch up, and tests/test_replica.py fails
with "replica did not catch up" (``bash scripts/dev_postgres.sh destroy`` resets both).

Step 7 of the build loop (Part 9): the AI coding agent's change, after AI
review and human review, must pass these before a small release:

 1. tests              the whole suite, and the acceptance tests unchanged (manifest)
 2. invariant tests    the seven financial invariants from the spec (Part 5)
 3. duplication        no copied blocks (scripts/quality/duplication.py)
 4. complexity         no function over the limit (scripts/quality/complexity.py)
 5. secrets            nothing secret-like in the files git would commit
 6. migration safety   no SQL that rewrites the ledger, switches triggers off or locks
 7. AI evaluations     every AI use case meets its thresholds (evals/, Part 29)
 8. performance smoke  p99 and errors within budget on a fixed short run
 9. cost and carbon    CPU, energy, SCI and AI cost per successful outcome within budget

Correctness (1, 2) and security (5, 6) are must-pass, as the scorecard says:
a high score elsewhere never makes up for them. Budgets and limits live in
budgets.json and evals/thresholds.json, which people own (CODEOWNERS).
Exit code 0 only when every gate that ran passed. ``--json-out`` saves the
table for scripts/go_live_review.py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from app import footprint
from scripts.quality import complexity, duplication, migration_safety, secrets_scan
from scripts.quality.complexity import ROOT

ACCEPTANCE = ROOT / "tests" / "acceptance"
MANIFEST = ACCEPTANCE / "MANIFEST.sha256"
ORDER = ("tests", "invariant tests", "duplication", "complexity", "secrets", "migration safety",
         "AI evaluations", "performance smoke", "cost and carbon")
MUST_PASS = {"tests", "invariant tests", "secrets", "migration safety"}


@dataclass
class Gate:
    name: str
    passed: bool | None          # None: skipped
    measured: str
    limit: str
    seconds: float = 0.0
    details: list[str] | None = None

    @property
    def result(self) -> str:
        return "skipped" if self.passed is None else "PASS" if self.passed else "FAIL"


def budgets() -> dict:
    return json.loads((ROOT / "budgets.json").read_text())


# ---------------------------------------------------------------- the gates


def acceptance_manifest() -> dict[str, str]:
    """sha256 of every file in tests/acceptance, the manifest itself left out."""
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(ACCEPTANCE.rglob("*"))
            if p.is_file() and p != MANIFEST and "__pycache__" not in p.parts}


def manifest_problems() -> list[str]:
    recorded = dict(line.split("  ", 1)[::-1] for line in MANIFEST.read_text().splitlines() if line)
    actual = acceptance_manifest()
    changed = sorted(p for p in actual.keys() | recorded.keys() if actual.get(p) != recorded.get(p))
    return [f"{path} changed without an approved manifest update" for path in changed]


def write_manifest() -> None:
    """For the people who own tests/acceptance: run after an approved change."""
    MANIFEST.write_text("".join(f"{digest}  {path}\n" for path, digest in acceptance_manifest().items()))


def gate_pytest(name: str, marker: str) -> Gate:
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-m", marker]
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    summary = (done.stdout.strip().splitlines() or ["no output"])[-1].strip("= ")
    summary = re.sub(r"(, \d+ deselected)? in [\d.]+s.*$", "", summary)  # keep the counts
    details = [line for line in done.stdout.splitlines() if line.startswith(("FAILED", "ERROR"))]
    passed = done.returncode == 0
    if name == "tests":
        problems = manifest_problems()
        details += problems
        passed = passed and not problems
        summary += "; acceptance manifest " + ("changed" if problems else "matches")
    return Gate(name, passed, summary, "0 failed", details=details)


def gate_duplication(limits: dict) -> Gate:
    clones = duplication.find_clones(complexity.python_files(limits["folders"]),
                                     limits["window_statements"])
    return Gate("duplication", len(clones) <= limits["max_duplicated_blocks"],
                f"{len(clones)} duplicated block(s)",
                f"<= {limits['max_duplicated_blocks']} of {limits['window_statements']}+ statements",
                details=[str(c) for c in clones])


def gate_complexity(limits: dict) -> Gate:
    results = complexity.measure(complexity.python_files())
    known = limits["known_exceptions"]
    bad = []
    for item in complexity.over_limit(results, limits["limit_per_function"]):
        allowed = known.get(f"{item.path} {item.name}")
        if allowed is None or item.complexity > allowed:
            bad.append(f"{item} (limit {allowed or limits['limit_per_function']})")
    return Gate("complexity", not bad,
                f"highest {results[0].complexity}; {len(bad)} new or grown",
                f"<= {limits['limit_per_function']} per function ({len(known)} known exceptions)",
                details=bad)


def gate_secrets() -> Gate:
    files = secrets_scan.committed_files()
    findings = secrets_scan.scan(files)
    return Gate("secrets", not findings, f"{len(findings)} in {len(files)} files", "0",
                details=[str(f) for f in findings])


def gate_migrations() -> Gate:
    paths = migration_safety.default_files()
    findings = migration_safety.check_files(paths)
    statements = sum(len(migration_safety.split_statements(p.read_text())) for p in paths)
    return Gate("migration safety", not findings,
                f"{len(findings)} finding(s) in {statements} statements", "0",
                details=[str(f) for f in findings])


def gate_ai(evaluations: list) -> Gate:
    failing = [r.use_case for r in evaluations if not r.passed]
    return Gate("AI evaluations", not failing,
                f"{len(evaluations) - len(failing)} of {len(evaluations)} use cases pass",
                "all thresholds (evals/thresholds.json)",
                details=[f"{r.use_case}: {c.line()}" for r in evaluations for c in r.checks
                         if not c.passed])


def gate_performance(smoke, limits: dict) -> Gate:
    p99 = smoke.p99_ms
    checks = [(f"transfer p99 {p99['transfer']} ms", p99["transfer"] <= limits["transfer_p99_ms_max"]),
              (f"balance p99 {p99['balance']} ms", p99["balance"] <= limits["balance_p99_ms_max"]),
              (f"history p99 {p99['history']} ms", p99["history"] <= limits["history_p99_ms_max"]),
              (f"{smoke.server_errors} server errors", smoke.server_errors <= limits["server_errors_max"])]
    return Gate("performance smoke", all(ok for _, ok in checks),
                f"{', '.join(text for text, _ in checks[:2])}; {smoke.server_errors} errors",
                f"<= {limits['transfer_p99_ms_max']} / {limits['balance_p99_ms_max']} ms; 0 errors",
                details=[text for text, ok in checks if not ok])


def gate_cost_and_carbon(smoke, evaluations: list, limits: dict) -> Gate:
    energy = limits["energy"]
    ceiling = energy["baseline_cpu_ms_per_successful_request"] * (1 + energy["allowed_increase"])
    per = footprint.per_successful_transaction(smoke.successes, smoke.cpu_seconds)
    problems = []
    if per.cpu_ms > ceiling:
        problems.append(f"CPU {per.cpu_ms:.2f} ms per successful request > {ceiling:.2f} ms"
                        " (baseline + 10%): write an ADR or make it cheaper")
    for result in evaluations:
        budget = limits["ai_per_successful_outcome"].get(result.use_case)
        if budget is None:
            continue
        if result.usd_micros_per_success is None:
            problems.append(f"{result.use_case}: no successful outcome")
            continue
        if result.usd_micros_per_success > budget["usd_micros_max"]:
            problems.append(f"{result.use_case}: {result.usd_micros_per_success:.0f} micro-dollars"
                            f" per success > {budget['usd_micros_max']}")
        if result.mwh_per_success > budget["mwh_max"]:
            problems.append(f"{result.use_case}: {result.mwh_per_success:.1f} mWh per success"
                            f" > {budget['mwh_max']}")
    measured = (f"{per.cpu_ms:.2f} ms CPU, {per.energy_mwh * 1000:.1f} uWh,"
                f" SCI {per.sci_mg * 1000:.1f} ug CO2e per request")
    return Gate("cost and carbon", not problems, measured,
                f"<= {ceiling:.2f} ms CPU; AI budgets", details=problems)


# ---------------------------------------------------------------- running


def run(skip: set[str]) -> list[Gate]:
    limits = budgets()
    gates: list[Gate] = []

    def timed(name: str, make) -> None:
        if name in skip:
            gates.append(Gate(name, None, "-", "-"))
            return
        started = time.perf_counter()
        gate = make()
        gate.seconds = time.perf_counter() - started
        gates.append(gate)
        print(f"  {gate.result:<7} {name}  ({gate.seconds:.1f} s)", flush=True)

    timed("tests", lambda: gate_pytest("tests", "not invariant"))
    timed("invariant tests", lambda: gate_pytest("invariant tests", "invariant"))
    timed("duplication", lambda: gate_duplication(limits["duplication"]))
    timed("complexity", lambda: gate_complexity(limits["complexity"]))
    timed("secrets", gate_secrets)
    timed("migration safety", gate_migrations)
    measured: dict = {}  # each slow measurement runs once, for the gate that needs it first

    def evaluations() -> list:
        if "evaluations" not in measured:
            from scripts import evaluate_ai
            measured["evaluations"] = evaluate_ai.run()
        return measured["evaluations"]

    def smoke():
        if "smoke" not in measured:
            from scripts.quality import perf_smoke
            measured["smoke"] = perf_smoke.run()
        return measured["smoke"]

    timed("AI evaluations", lambda: gate_ai(evaluations()))
    timed("performance smoke", lambda: gate_performance(smoke(), limits["performance_smoke"]))
    timed("cost and carbon", lambda: gate_cost_and_carbon(smoke(), evaluations(), limits))
    return gates


def table(gates: list[Gate]) -> list[str]:
    lines = [f"{'#':<3}{'gate':<19}{'result':<9}{'measured':<62}limit"]
    for number, gate in enumerate(gates, start=1):
        must = " *" if gate.name in MUST_PASS else ""
        lines.append(f"{number:<3}{gate.name + must:<19}{gate.result:<9}{gate.measured[:60]:<62}"
                     f"{gate.limit}")
        for detail in (gate.details or [])[:5]:
            lines.append(f"{'':<12}- {detail}")
    skipped = sum(g.passed is None for g in gates)
    verdict = ("BLOCKED" if any(g.passed is False for g in gates)
               else f"PASS, but {skipped} gate(s) skipped" if skipped else "ALL GATES PASS")
    lines.append(f"* must pass (correctness, security). Verdict: {verdict}")
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--skip", default="", help=f"comma-separated gate names: {', '.join(ORDER)}")
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--write-acceptance-manifest", action="store_true",
                        help="people only: record the approved acceptance tests")
    args = parser.parse_args()
    if args.write_acceptance_manifest:
        write_manifest()
        print(f"wrote {MANIFEST.relative_to(ROOT)}")
        return
    if not os.environ.get("CHB_TEST_DATABASE_URL"):
        os.environ["CHB_TEST_DATABASE_URL"] = os.environ.get("CHB_DATABASE_URL", "")
    skip = {part.strip() for part in args.skip.split(",") if part.strip()}
    print("Running the build gates in order (Part 9, step 7):")
    gates = run(skip)
    print()
    print("\n".join(table(gates)))
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps({"at": time.time(), "gates": [
            asdict(g) | {"result": g.result} for g in gates]}, indent=1))
    raise SystemExit(0 if all(g.passed is not False for g in gates) else 1)


if __name__ == "__main__":
    main()
