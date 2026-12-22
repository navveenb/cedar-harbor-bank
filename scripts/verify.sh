#!/usr/bin/env bash
# One command to check the book's claims on your own machine (Chapter 32, Appendix A).
#
#     bash scripts/verify.sh
#
# It records your environment, starts a throwaway PostgreSQL primary and replica,
# runs the nine build gates (the whole test suite and the seven financial
# invariants included), passes their results to the go-live review, and stops
# PostgreSQL again. The report is saved in /tmp/chb-verify/report.txt.
#
# It trusts only evidence from this run: results from an earlier run are moved
# aside first, every step's exit status is checked, and the gate results must be
# new, complete (all nine gates, none skipped) and agree with the gates' own
# exit status. Anything else is reported as a failure, never as a pass.
#
# Exit codes: 0 every gate passed; 1 a correctness, security or code-quality gate
# failed, or the run could not produce complete evidence; 2 only performance or
# cost and carbon failed (their budgets were set on the reference environment in
# docs/reference-environment.md, so a slower machine can miss them with the code
# unchanged); 3 a prerequisite is missing.
set -uo pipefail
cd "$(dirname "$0")/.."

OUT="${CHB_VERIFY_DIR:-/tmp/chb-verify}"
mkdir -p "$OUT"
if [ -e "$OUT/gates.json" ] || [ -e "$OUT/report.txt" ]; then
    old="$OUT/previous-$(date -u +%Y%m%dT%H%M%SZ)"
    mkdir -p "$old"
    mv -f "$OUT/gates.json" "$OUT/report.txt" "$old/" 2>/dev/null
fi
REPORT="$OUT/report.txt"
GATES_JSON="$OUT/gates.json"
: > "$REPORT"
say() { echo "$@" | tee -a "$REPORT"; }
finish() {  # finish CODE MESSAGE...
    local code="$1"; shift
    say ""
    for line in "$@"; do say "$line"; done
    say "Full report: $REPORT"
    exit "$code"
}
STARTED="$(python3 -c 'import time; print(time.time())')"

say "Cedar Harbor Bank: reader verification"
say "======================================"
say "commit:      $(git rev-parse --short HEAD 2>/dev/null || echo unknown) $(git describe --tags --always 2>/dev/null || true)"
say "date:        $(date -u +%Y-%m-%dT%H:%M:%SZ)"
say "os:          $(uname -srm)"
say "cpu:         $( (lscpu 2>/dev/null | sed -n 's/^Model name: *//p' | head -1) || sysctl -n machdep.cpu.brand_string 2>/dev/null || echo unknown)"
say "cores:       $(getconf _NPROCESSORS_ONLN 2>/dev/null || echo unknown)"
say "python:      $(python3 --version 2>&1)"

missing=()
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || missing+=("Python 3.11 or later")
python3 -c 'import fastapi, psycopg, pydantic, httpx, pytest' 2>/dev/null \
    || missing+=("Python packages: python3 -m pip install -r requirements.txt")
PG_INITDB="$(command -v initdb || ls /usr/lib/postgresql/*/bin/initdb 2>/dev/null | tail -1 || true)"
[ -n "$PG_INITDB" ] || missing+=("PostgreSQL 16 server binaries (initdb, pg_ctl)")
command -v redis-server >/dev/null || missing+=("redis-server (Redis 7): without it the cache tests are skipped")
if [ ${#missing[@]} -gt 0 ]; then
    say ""; say "Cannot run yet (see README, Verify the book on your machine). Missing:"
    for m in "${missing[@]}"; do say "  - $m"; done
    exit 3
fi
say "postgresql:  $("$PG_INITDB" --version 2>&1)"
say "redis:       $(redis-server --version 2>&1 | cut -d' ' -f1-3)"
say ""

trap 'bash scripts/dev_postgres.sh stop >/dev/null 2>&1' EXIT
bash scripts/dev_postgres.sh start >/dev/null && bash scripts/dev_postgres.sh start-replica >/dev/null \
    || finish 1 "RESULT: FAILED. PostgreSQL did not start, so nothing was verified."
export CHB_DATABASE_URL="$(bash scripts/dev_postgres.sh url)"
export CHB_TEST_DATABASE_URL="$CHB_DATABASE_URL"
export CHB_TEST_REPLICA_URL="$(bash scripts/dev_postgres.sh replica-url)"

say "Step 1 of 2: the nine build gates (about 3 minutes)"
python3 -m scripts.gates --json-out "$GATES_JSON" 2>&1 | tee -a "$REPORT"
GATES_EXIT=${PIPESTATUS[0]}
say ""
say "Step 2 of 2: the go-live review, with the gate results above as its evidence"
python3 -m scripts.go_live_review --gates-json "$GATES_JSON" 2>&1 | tee -a "$REPORT"
REVIEW_EXIT=${PIPESTATUS[0]}

# Judge only fresh, complete evidence. The checker prints a status and the reason.
VERDICT="$(python3 - "$GATES_JSON" "$STARTED" "$GATES_EXIT" "$REVIEW_EXIT" "$REPORT" <<'PY'
import json, re, sys
path, started, gates_exit, review_exit, report = sys.argv[1], float(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), sys.argv[5]
EXPECTED = ["tests", "invariant tests", "duplication", "complexity", "secrets", "migration safety",
            "AI evaluations", "performance smoke", "cost and carbon"]
ENV_DEPENDENT = {"performance smoke", "cost and carbon"}
NOT_BUILT_SKIPS = 2      # the two NOT BUILT acceptance scenarios (tests/acceptance/README.md)

def out(code, *lines):
    print(code); print("\n".join(lines)); sys.exit(0)

if gates_exit not in (0, 1):
    out(1, f"RESULT: FAILED. The gates crashed (exit status {gates_exit}), so there is no evidence.")
try:
    data = json.load(open(path))
except (OSError, ValueError) as error:
    out(1, f"RESULT: FAILED. No readable gate results from this run ({error.__class__.__name__}).")
if not isinstance(data.get("at"), (int, float)) or data["at"] < started:
    out(1, "RESULT: FAILED. The gate results are older than this run, so they are not evidence.")
gates = {g.get("name"): g.get("result") for g in data.get("gates", [])}
if sorted(gates) != sorted(EXPECTED):
    out(1, "RESULT: FAILED. The gate results do not list exactly the nine gates.",
        f"Missing: {sorted(set(EXPECTED) - set(gates)) or 'none'}; unexpected: {sorted(set(gates) - set(EXPECTED)) or 'none'}")
not_run = sorted(n for n, r in gates.items() if r not in ("PASS", "FAIL"))
if not_run:
    out(1, f"RESULT: FAILED. These gates did not run: {', '.join(not_run)}.")
failed = {n for n, r in gates.items() if r == "FAIL"}
if (gates_exit == 0) != (not failed):
    out(1, "RESULT: FAILED. The gates' exit status and their results disagree.")
tests = next(g for g in data["gates"] if g["name"] == "tests")
skipped = re.search(r"(\d+) skipped", tests.get("measured", ""))
if skipped and int(skipped.group(1)) > NOT_BUILT_SKIPS:
    out(1, f"RESULT: INCOMPLETE. {skipped.group(1)} tests were skipped; only the {NOT_BUILT_SKIPS} NOT BUILT"
        " scenarios should be. Check the prerequisites above and the skip reasons in the report.")
if review_exit != 0:
    out(1, f"RESULT: FAILED. The go-live review crashed (exit status {review_exit}).")
text = open(report).read()
if not re.search(r"Verdict for the learning environment: (GO|NO-GO)", text):
    out(1, "RESULT: FAILED. The go-live review gave no verdict.")
if not failed:
    out(0, "RESULT: every gate passed on this machine, with fresh results from this run.")
if failed <= ENV_DEPENDENT:
    out(2, "RESULT: correctness, security and code quality passed. Performance or cost and carbon",
        "missed budgets set on the reference environment (docs/reference-environment.md).",
        "Compare your numbers with the reference before concluding the code is slower.")
out(1, f"RESULT: these gates failed: {', '.join(sorted(failed))}. See the table above.")
PY
)" || VERDICT="1
RESULT: FAILED. The result checker itself did not run."
STATUS="$(printf '%s\n' "$VERDICT" | head -1)"
case "$STATUS" in 0|1|2) ;; *) STATUS=1 ;; esac
MESSAGE="$(printf '%s\n' "$VERDICT" | tail -n +2)"
finish "$STATUS" "$MESSAGE"
