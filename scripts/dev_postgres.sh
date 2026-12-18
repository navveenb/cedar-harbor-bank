#!/usr/bin/env bash
# Throwaway local PostgreSQL for development and tests (no Docker needed).
#
#   bash scripts/dev_postgres.sh start          # primary: init (first time) and start
#   bash scripts/dev_postgres.sh start-replica  # streaming replica of the primary (pg_basebackup)
#   bash scripts/dev_postgres.sh stop           # stop both
#   bash scripts/dev_postgres.sh destroy        # stop both and delete their data
#   bash scripts/dev_postgres.sh url            # primary connection URL
#   bash scripts/dev_postgres.sh replica-url    # replica connection URL
#
# Data lives under /tmp with "trust" authentication: never put real data in it.
set -euo pipefail

PG_BASE="${CHB_PG_BASE:-/tmp/chb-pg}"
SOCKET_DIR="$PG_BASE/sockets"
PRIMARY_DIR="$PG_BASE/primary"
REPLICA_DIR="$PG_BASE/replica"
PRIMARY_PORT="${CHB_PG_PORT:-54329}"
REPLICA_PORT="${CHB_PG_REPLICA_PORT:-54330}"
PG_DB="${CHB_PG_DB:-cedar_harbor}"
PG_BIN="${PG_BIN:-$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1)}"
PG_BIN="${PG_BIN:-$(dirname "$(command -v initdb || echo /usr/bin/initdb)")}"

# PostgreSQL refuses to run as root; use the postgres user when we are root.
as_pg() {
  if [ "$(id -u)" = 0 ]; then runuser -u postgres -- "$@"; else "$@"; fi
}

url_for() { echo "postgresql://postgres@127.0.0.1:$1/${PG_DB}"; }

make_dir() {
  mkdir -p "$1"
  if [ "$(id -u)" = 0 ]; then chown postgres "$1"; fi
  chmod 700 "$1"
}

run_server() {  # run_server DIR PORT
  make_dir "$SOCKET_DIR"
  as_pg "$PG_BIN/pg_ctl" -D "$1" -l "$1/server.log" -w \
    -o "-p $2 -k $SOCKET_DIR -c listen_addresses=127.0.0.1" start >/dev/null
}

stop_server() {  # stop_server DIR
  if [ -s "$1/postmaster.pid" ]; then
    as_pg "$PG_BIN/pg_ctl" -D "$1" -m fast -w stop >/dev/null && echo "stopped $1"
  fi
}

start_primary() {
  if [ ! -s "$PRIMARY_DIR/PG_VERSION" ]; then
    make_dir "$PRIMARY_DIR"
    # initdb's defaults allow local replication connections (wal_level=replica).
    as_pg "$PG_BIN/initdb" -D "$PRIMARY_DIR" -U postgres --auth=trust --encoding=UTF8 >/dev/null
  fi
  run_server "$PRIMARY_DIR" "$PRIMARY_PORT"
  as_pg "$PG_BIN/psql" -h 127.0.0.1 -p "$PRIMARY_PORT" -U postgres -tAc \
    "SELECT 1 FROM pg_database WHERE datname = '$PG_DB'" | grep -q 1 \
    || as_pg "$PG_BIN/createdb" -h 127.0.0.1 -p "$PRIMARY_PORT" -U postgres "$PG_DB"
  echo "primary running: $(url_for "$PRIMARY_PORT")"
}

start_replica() {
  if [ ! -s "$REPLICA_DIR/PG_VERSION" ]; then
    make_dir "$REPLICA_DIR"
    # Copy the primary and write standby.signal + primary_conninfo (-R).
    as_pg "$PG_BIN/pg_basebackup" -h 127.0.0.1 -p "$PRIMARY_PORT" -U postgres \
      -D "$REPLICA_DIR" -R -X stream --checkpoint=fast
  fi
  run_server "$REPLICA_DIR" "$REPLICA_PORT"
  echo "replica running: $(url_for "$REPLICA_PORT")"
}

case "${1:-}" in
  start) start_primary ;;
  start-replica) start_replica ;;
  stop) stop_server "$REPLICA_DIR"; stop_server "$PRIMARY_DIR" ;;
  destroy) stop_server "$REPLICA_DIR"; stop_server "$PRIMARY_DIR"; rm -rf "$PG_BASE"; echo "deleted $PG_BASE" ;;
  url) url_for "$PRIMARY_PORT" ;;
  replica-url) url_for "$REPLICA_PORT" ;;
  *) echo "usage: $0 start|start-replica|stop|destroy|url|replica-url" >&2; exit 2 ;;
esac
