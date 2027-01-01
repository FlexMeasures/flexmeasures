#!/usr/bin/env bash
# Check that a backup made with `flexmeasures db-ops dump` can be restored, with the real pg_dump and pg_restore:
# fill a new database, dump it, reset it and restore it, and then compare the contents of all tables, and where the ids continue.
# It looks up which tables there are, so it also covers tables that are added later.
#
# Usage: PGHOST=... PGPORT=... PGUSER=... PGPASSWORD=... ci/check_dump_and_restore.sh
# It makes a database of its own (flexmeasures_dump_check, replaced if it exists), for which the user needs to be a superuser.
# pg_dump needs to be at least as new as the database server.
set -euo pipefail

export PGDATABASE=flexmeasures_dump_check
export FLEXMEASURES_ENV=testing
export SQLALCHEMY_TEST_DATABASE_URI="postgresql://$PGUSER:$PGPASSWORD@$PGHOST:$PGPORT/$PGDATABASE"
FLEXMEASURES=${FLEXMEASURES:-uv run flexmeasures}
directory=$(mktemp -d)
trap 'rm -rf "$directory"' EXIT

# One line per table, with its number of rows and a hash of its contents, and one line per sequence, with its last value.
# As JSON, which goes by the names of columns: db-ops reset creates them in another order than the migrations did.
contents() {
  psql -qAt -v ON_ERROR_STOP=1 <<'SQL'
SELECT format(
    'SELECT %L, count(*), md5(string_agg(to_jsonb(t)::text, E''\n'' ORDER BY to_jsonb(t)::text COLLATE "C")) FROM %I AS t;', tablename, tablename
) FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename \gexec
SELECT sequencename, last_value FROM pg_sequences WHERE schemaname = 'public' ORDER BY sequencename;
SQL
}

dropdb --if-exists --maintenance-db=postgres "$PGDATABASE"
createdb --maintenance-db=postgres "$PGDATABASE"
psql -q -v ON_ERROR_STOP=1 -c "CREATE EXTENSION cube; CREATE EXTENSION earthdistance;"
$FLEXMEASURES db upgrade
$FLEXMEASURES add toy-account
# Two days of hourly beliefs by one source on each of the toy account's sensors
psql -q -v ON_ERROR_STOP=1 -c "
  INSERT INTO timed_belief (sensor_id, source_id, event_start, belief_horizon, cumulative_probability, event_value)
  SELECT sensor.id, (SELECT min(id) FROM data_source), t, interval '0', 0.5, random()
    FROM sensor, generate_series(timestamptz '2026-01-01', timestamptz '2026-01-02 23:00', interval '1 hour') AS t;"
contents > "$directory/before.txt"
grep -E '^timed_belief\|[1-9]' "$directory/before.txt" > /dev/null || { echo "The database holds no beliefs, so this would check nothing." >&2; exit 1; }

# db-ops dump writes to the current directory
root=$PWD
cd "$directory"
if [ "$FLEXMEASURES" = "uv run flexmeasures" ]; then FLEXMEASURES="uv run --project $root flexmeasures"; fi
$FLEXMEASURES db-ops dump
$FLEXMEASURES db-ops reset <<< y
$FLEXMEASURES db-ops restore pgbackup_*.dump

contents > after.txt
if ! diff before.txt after.txt; then
  echo "The restored database differs from the original: see above (<: original, >: restored)." >&2
  exit 1
fi
echo "The restored database has the same contents as the original, in all $(grep -cE '^[^|]+\|[0-9]+\|' after.txt) tables."
