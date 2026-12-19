#!/usr/bin/env bash
# Throwaway local Redis for the V3 cache (no Docker needed).
#
#   bash scripts/dev_redis.sh start   # start redis-server on 127.0.0.1:${CHB_REDIS_PORT:-56379}
#   bash scripts/dev_redis.sh stop    # stop it (by the process id in its pid file)
#   bash scripts/dev_redis.sh url     # connection URL for CHB_REDIS_URL
#
# A cache, not a database: no snapshots and no append-only file, so a restart
# empties it. Bound to 127.0.0.1 with no password: for learning only.
set -euo pipefail

REDIS_BASE="${CHB_REDIS_BASE:-/tmp/chb-redis}"
REDIS_PORT="${CHB_REDIS_PORT:-56379}"
PID_FILE="$REDIS_BASE/redis.pid"

case "${1:-}" in
  start)
    mkdir -p "$REDIS_BASE"
    redis-server --port "$REDIS_PORT" --bind 127.0.0.1 --dir "$REDIS_BASE" \
      --save "" --appendonly no --maxmemory 64mb --maxmemory-policy allkeys-lru \
      --daemonize yes --pidfile "$PID_FILE" --logfile "$REDIS_BASE/redis.log"
    echo "redis running: redis://127.0.0.1:$REDIS_PORT/0" ;;
  stop)
    if [ -s "$PID_FILE" ]; then kill "$(cat "$PID_FILE")" && rm -f "$PID_FILE" && echo "stopped redis"; fi ;;
  url) echo "redis://127.0.0.1:$REDIS_PORT/0" ;;
  *) echo "usage: $0 start|stop|url" >&2; exit 2 ;;
esac
