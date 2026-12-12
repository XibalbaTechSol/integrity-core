#!/usr/bin/env bash
set -euo pipefail
SCHEMA=${1:-public}
HERE=$(cd "$(dirname "$0")" && pwd)
REPO_ROOT=$(cd "$HERE/../.." && pwd)
MIG=$REPO_ROOT/integrity-oracle/backend/migrations
: "${ORACLE_ADMIN_URL:?set ORACLE_ADMIN_URL}"
P() { psql "$ORACLE_ADMIN_URL" -v ON_ERROR_STOP=1 -q "$@"; }

P -c "CREATE SCHEMA IF NOT EXISTS $SCHEMA"
export PGOPTIONS="-c search_path=$SCHEMA,public"

# Shims without pg_cron dependency
P -c "
CREATE OR REPLACE FUNCTION create_hypertable(rel regclass, time_col name)
RETURNS void LANGUAGE sql AS \$\$ SELECT \$\$;

CREATE OR REPLACE FUNCTION time_bucket(bucket interval, ts timestamptz)
RETURNS timestamptz LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
\$\$ SELECT date_bin(bucket, ts, TIMESTAMPTZ '2000-01-03 00:00:00+00') \$\$;

CREATE OR REPLACE FUNCTION add_retention_policy(rel regclass, drop_after interval, if_not_exists boolean DEFAULT false)
RETURNS integer LANGUAGE plpgsql AS \$\$
BEGIN
  RETURN 1;
END \$\$;
"

P -c "CREATE TABLE IF NOT EXISTS _sqlx_migrations (
  version BIGINT PRIMARY KEY, description TEXT NOT NULL, installed_on TIMESTAMPTZ NOT NULL DEFAULT now(),
  success BOOLEAN NOT NULL, checksum BYTEA NOT NULL, execution_time BIGINT NOT NULL)"

for f in "$MIG"/*.sql; do
  b=$(basename "$f" .sql); v=$((10#${b%%_*})); d=${b#*_}; d=${d//_/ }
  # Check if migration already succeeded
  applied=$(P -t -A -c "SELECT COUNT(*) FROM _sqlx_migrations WHERE version = $v AND success = true")
  if [ "$applied" -gt 0 ]; then
    echo "already applied $b (version $v), skipping"
    continue
  fi

  # Drop timescaledb extension creation
  grep -v '^CREATE EXTENSION IF NOT EXISTS timescaledb;' "$f" | P -1 -f -
  sum=$(openssl dgst -sha384 -binary "$f" | xxd -p -c 200)
  P -c "INSERT INTO _sqlx_migrations(version,description,success,checksum,execution_time)
        VALUES ($v,'${d//\'/}',true,decode('$sum','hex'),0) ON CONFLICT (version) DO UPDATE SET success=true"
  echo "applied $b"
done

echo "All migrations applied successfully to $SCHEMA."
