#!/usr/bin/env bash
# Restore a backup into a throwaway Postgres and prove it is usable. Touches nothing else.
#   scripts/restore_test.sh backups/workforce-YYYYMMDD-HHMM.dump [tenant]
set -euo pipefail
dump=${1:?usage: restore_test.sh <dump> [tenant]}
tenant=${2:-homemonde_live}
engine=$(command -v docker || command -v podman)
name=wf-restore-test-$$
port=$((55500 + RANDOM % 400))
"$engine" run -d --rm --name "$name" -e POSTGRES_PASSWORD=restore -e POSTGRES_DB=workforce -p 127.0.0.1:$port:5432 postgres:16 >/dev/null
trap '"$engine" stop "$name" >/dev/null' EXIT
for _ in $(seq 1 60); do "$engine" exec "$name" pg_isready -U postgres -h 127.0.0.1 >/dev/null 2>&1 && break; sleep 1; done
"$engine" exec -i "$name" pg_restore -U postgres -d workforce --no-owner --no-privileges < "$dump"
export WORKFORCE_DATABASE_URL=postgresql+psycopg://postgres:restore@127.0.0.1:$port/workforce
workforce migrate
workforce verify-audit --tenant "$tenant"
"$engine" exec "$name" psql -U postgres -d workforce -tc "select 'records', count(*) from records union all select 'raw_records', count(*) from raw_records union all select 'work_items', count(*) from work_items"
echo "restore test passed"
