#!/usr/bin/env bash
# Start a throwaway PostgreSQL primary and streaming replica in /tmp, run the
# test suite, then stop both. Extra arguments go to pytest.
set -euo pipefail
cd "$(dirname "$0")/.."

trap 'bash scripts/dev_postgres.sh stop' EXIT
bash scripts/dev_postgres.sh start
bash scripts/dev_postgres.sh start-replica

export CHB_TEST_DATABASE_URL="$(bash scripts/dev_postgres.sh url)"
export CHB_TEST_REPLICA_URL="$(bash scripts/dev_postgres.sh replica-url)"
python3 -m pytest "$@"
