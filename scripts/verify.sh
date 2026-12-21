#!/usr/bin/env bash
# One command to check the book's claims on your own machine (Chapter 32, Appendix A).
#
#     bash scripts/verify.sh
#
# It records your environment, starts a throwaway PostgreSQL primary and replica,
# runs the nine build gates (the whole test suite and the seven financial
# invariants included), passes their results to the go-live review, and stops
# PostgreSQL again. The full report is saved in /tmp/chb-verify/report.txt.
#
# Exit codes: 0 every gate passed; 1 a correctness, security or code-quality gate
# failed (a real problem); 2 only performance or cost and carbon failed. Those two
# budgets were set on the reference environment in docs/reference-environment.md,
# so a slower machine can miss them with the code unchanged.
set -uo pipefail
cd "$(dirname "$0")/.."

OUT="${CHB_VERIFY_DIR:-/tmp/chb-verify}"
mkdir -p "$OUT"
REPORT="$OUT/report.txt"
GATES_JSON="$OUT/gates.json"
: > "$REPORT"
say() { echo "$@" | tee -a "$REPORT"; }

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
if [ ${#missing[@]} -gt 0 ]; then
    say ""; say "Cannot run yet (see README, Verify the book on your machine). Missing:"
    for m in "${missing[@]}"; do say "  - $m"; done
    exit 3
fi
say "postgresql:  $("$PG_INITDB" --version 2>&1)"
say ""

trap 'bash scripts/dev_postgres.sh stop >/dev/null 2>&1' EXIT
bash scripts/dev_postgres.sh start >/dev/null
bash scripts/dev_postgres.sh start-replica >/dev/null
export CHB_DATABASE_URL="$(bash scripts/dev_postgres.sh url)"
export CHB_TEST_DATABASE_URL="$CHB_DATABASE_URL"
export CHB_TEST_REPLICA_URL="$(bash scripts/dev_postgres.sh replica-url)"

say "Step 1 of 2: the nine build gates (about 3 minutes)"
python3 -m scripts.gates --json-out "$GATES_JSON" 2>&1 | tee -a "$REPORT"
say ""
say "Step 2 of 2: the go-live review, with the gate results above as its evidence"
python3 -m scripts.go_live_review --gates-json "$GATES_JSON" 2>&1 | tee -a "$REPORT"

status=$(python3 - "$GATES_JSON" <<'PY'
import json, sys
gates = {g["name"]: g["result"] for g in json.load(open(sys.argv[1]))["gates"]}
env_dependent = {"performance smoke", "cost and carbon"}
failed = {name for name, result in gates.items() if result == "FAIL"}
print(0 if not failed else 2 if failed <= env_dependent else 1)
PY
)
say ""
case "$status" in
  0) say "RESULT: every gate passed on this machine." ;;
  2) say "RESULT: correctness, security and code quality passed. Performance or cost and carbon"
     say "missed budgets set on the reference environment (docs/reference-environment.md)."
     say "Compare your numbers with the reference before concluding the code is slower." ;;
  *) say "RESULT: a correctness, security or code-quality gate failed. See the table above." ;;
esac
say "Full report: $REPORT"
exit "$status"
