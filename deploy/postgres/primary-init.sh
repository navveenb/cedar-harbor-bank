#!/bin/sh
# Runs once, when the primary's data directory is first created.
# Creates the role the replica uses to stream changes, and allows it in pg_hba.conf.
set -eu

psql -v ON_ERROR_STOP=1 -v password="$CHB_REPLICATION_PASSWORD" \
     --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD :'password';
SQL

echo "host replication replicator all scram-sha-256" >> "$PGDATA/pg_hba.conf"
