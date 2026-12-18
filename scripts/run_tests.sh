#!/usr/bin/env bash
# Start a throwaway PostgreSQL in /tmp, run the test suite, stop the server.
set -euo pipefail
cd "$(dirname "$0")/.."

bash scripts/dev_postgres.sh start
trap 'bash scripts/dev_postgres.sh stop' EXIT

export CHB_TEST_DATABASE_URL="$(bash scripts/dev_postgres.sh url)"
python3 -m pytest "$@"
