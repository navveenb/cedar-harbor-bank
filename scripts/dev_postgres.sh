#!/usr/bin/env bash
# Throwaway local PostgreSQL for development and tests (no Docker needed).
#
#   scripts/dev_postgres.sh start     # init (first time) and start
#   scripts/dev_postgres.sh stop      # stop the server
#   scripts/dev_postgres.sh destroy   # stop and delete the data directory
#   scripts/dev_postgres.sh url       # print the connection URL
#
# Data lives under /tmp with "trust" authentication: never put real data in it.
set -euo pipefail

PG_DIR="${CHB_PG_DIR:-/tmp/chb-pg/primary}"
PG_PORT="${CHB_PG_PORT:-54329}"
PG_DB="${CHB_PG_DB:-cedar_harbor}"
PG_BIN="${PG_BIN:-$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1)}"
PG_BIN="${PG_BIN:-$(dirname "$(command -v initdb || echo /usr/bin/initdb)")}"

# PostgreSQL refuses to run as root; use the postgres user when we are root.
as_pg() {
  if [ "$(id -u)" = 0 ]; then runuser -u postgres -- "$@"; else "$@"; fi
}

url() { echo "postgresql://postgres@127.0.0.1:${PG_PORT}/${PG_DB}"; }

init_cluster() {
  mkdir -p "$PG_DIR"
  [ "$(id -u)" = 0 ] && chown postgres "$PG_DIR"
  as_pg "$PG_BIN/initdb" -D "$PG_DIR" -U postgres --auth=trust --encoding=UTF8 >/dev/null
}

start() {
  [ -s "$PG_DIR/PG_VERSION" ] || init_cluster
  as_pg "$PG_BIN/pg_ctl" -D "$PG_DIR" -l "$PG_DIR/server.log" -w \
    -o "-p $PG_PORT -k $PG_DIR -c listen_addresses=127.0.0.1" start >/dev/null
  as_pg "$PG_BIN/psql" -h 127.0.0.1 -p "$PG_PORT" -U postgres -tAc \
    "SELECT 1 FROM pg_database WHERE datname = '$PG_DB'" | grep -q 1 \
    || as_pg "$PG_BIN/createdb" -h 127.0.0.1 -p "$PG_PORT" -U postgres "$PG_DB"
  echo "PostgreSQL running: $(url)"
}

stop() {
  if [ -s "$PG_DIR/postmaster.pid" ]; then
    as_pg "$PG_BIN/pg_ctl" -D "$PG_DIR" -m fast -w stop >/dev/null && echo "stopped $PG_DIR"
  fi
}

case "${1:-}" in
  start) start ;;
  stop) stop ;;
  destroy) stop; rm -rf "$PG_DIR"; echo "deleted $PG_DIR" ;;
  url) url ;;
  *) echo "usage: $0 start|stop|destroy|url" >&2; exit 2 ;;
esac
