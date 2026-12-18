#!/bin/bash
# Start a hot-standby replica. On first start, copy the primary with
# pg_basebackup; -R writes standby.signal and the connection to the primary.
set -euo pipefail

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  until pg_isready -h db-primary -U replicator; do sleep 1; done
  pg_basebackup -h db-primary -U replicator -D "$PGDATA" -R -X stream --checkpoint=fast
  chmod 700 "$PGDATA"
fi

exec postgres -c hot_standby=on
