#!/bin/sh
# The documented database restore (docs/INSTALL.md "Restore onto a fresh
# host", docs/OPERATIONS.md "Restoring") against real PostgreSQL clusters.
#
# A dump of an installation that runs as nodeglow_app holds GRANTs to that
# role. On a fresh host the role does not exist before the first backend
# start, so a plain pg_restore reports one error per grant and exits 1. The
# documented command restores with --no-privileges and relies on migrate.py
# re-applying every grant on start. This script checks exactly that order:
#
#   1. source cluster: migrate.py with the app login and NODEGLOW_RLS=on,
#      one host, dump with the documented pg_dump command;
#   2. a second, fresh cluster: the documented pg_restore command must exit 0
#      and print nothing;
#   3. migrate.py on it (what the backend entrypoint does on start): the
#      privileges must equal the source's, RLS must be forced, and the app
#      login must see the host in its tenant and nothing without one;
#   4. the same restore over the now running database ("an installation
#      that already ran") must also exit 0 and leave the privileges as they
#      were after the next start.
#
# Needs docker, python with backend/requirements*.txt, run from backend/.
# Container names and host ports can be overridden (RESTORE_TEST_PREFIX,
# RESTORE_TEST_PORT_A, RESTORE_TEST_PORT_B).

set -eu

PREFIX="${RESTORE_TEST_PREFIX:-ng-restore-test}"
PORT_A="${RESTORE_TEST_PORT_A:-55432}"
PORT_B="${RESTORE_TEST_PORT_B:-55433}"
IMAGE="${RESTORE_TEST_IMAGE:-postgres:16-alpine}"
PYTHON="${PYTHON:-python}"
WORK="$(mktemp -d)"

A="$PREFIX-a"
B="$PREFIX-b"

cleanup() {
    docker rm -f "$A" "$B" >/dev/null 2>&1 || true
    rm -rf "$WORK"
}
trap cleanup EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

start_cluster() {
    docker run -d --name "$1" --memory 512m --cpus 1 \
        -e POSTGRES_USER=nodeglow -e POSTGRES_PASSWORD=ownerpw -e POSTGRES_DB=nodeglow \
        -p "127.0.0.1:$2:5432" "$IMAGE" >/dev/null
    i=0
    # pg_isready alone answers during the init script's temporary server.
    until docker exec "$1" psql -U nodeglow -d nodeglow -h 127.0.0.1 -Atc 'select 1' >/dev/null 2>&1; do
        i=$((i + 1))
        [ "$i" -lt 60 ] || fail "$1 did not become ready"
        sleep 1
    done
}

migrate() {
    SECRET_KEY=restore-test-key DATA_DIR="$WORK/data" NODEGLOW_RLS=on \
    DATABASE_URL="postgresql+asyncpg://nodeglow_app:apppw@127.0.0.1:$1/nodeglow" \
    DATABASE_OWNER_URL="postgresql+asyncpg://nodeglow:ownerpw@127.0.0.1:$1/nodeglow" \
        "$PYTHON" migrate.py >"$WORK/migrate.log" 2>&1 || { cat "$WORK/migrate.log" >&2; fail "migrate.py on port $1"; }
}

psql_owner() {
    docker exec "$1" psql -v ON_ERROR_STOP=1 -U nodeglow -d nodeglow -Atc "$2"
}

psql_app() {
    docker exec -e PGPASSWORD=apppw "$1" psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U nodeglow_app -d nodeglow -Atc "$2"
}

ACL_QUERY="SELECT c.relname, c.relacl::text FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'S')
  UNION ALL SELECT 'schema public', nspacl::text FROM pg_namespace WHERE nspname = 'public'
  UNION ALL SELECT 'default acl ' || defaclobjtype::text, defaclacl::text FROM pg_default_acl
  ORDER BY 1"

# The documented commands, with the container in place of `docker compose exec -T db`.
documented_dump() {
    docker exec "$1" pg_dump -U nodeglow -Fc nodeglow | gzip >"$WORK/backup.dump.gz"
}

documented_restore() {
    gunzip -c "$WORK/backup.dump.gz" | docker exec -i "$1" \
        pg_restore -U nodeglow -d nodeglow --clean --if-exists --no-privileges
}

check_restored() {
    psql_owner "$1" "$ACL_QUERY" >"$WORK/acl-$1.txt"
    diff -u "$WORK/acl-source.txt" "$WORK/acl-$1.txt" >&2 || fail "privileges after restore + start differ from the source"
    forced="$(psql_owner "$1" "SELECT count(*) FROM pg_class WHERE relrowsecurity AND relforcerowsecurity")"
    [ "$forced" = "$tables" ] || fail "RLS forced on $forced tables, source $tables"
    [ "$(psql_app "$1" "SELECT count(*) FROM ping_hosts")" = "0" ] \
        || fail "app login sees rows without a tenant"
    seen="$(psql_app "$1" "SET nodeglow.tenant_id = '1'; SELECT name FROM ping_hosts" | tail -n 1)"
    [ "$seen" = "restore-probe" ] || fail "app login does not see the restored host (got '$seen')"
}

echo "== source installation"
start_cluster "$A" "$PORT_A"
migrate "$PORT_A"
psql_owner "$A" "SET nodeglow.system = 'on'; INSERT INTO ping_hosts (name, hostname, tenant_id) VALUES ('restore-probe', '192.0.2.10', 1)" >/dev/null
psql_owner "$A" "$ACL_QUERY" >"$WORK/acl-source.txt"
grep -q nodeglow_app "$WORK/acl-source.txt" || fail "source has no grants to nodeglow_app — the test would prove nothing"
tables="$(psql_owner "$A" "SELECT count(*) FROM pg_class WHERE relrowsecurity AND relforcerowsecurity")"
[ "$tables" -gt 0 ] || fail "source has no table with RLS forced"
documented_dump "$A"

echo "== restore onto a fresh cluster (nodeglow_app does not exist yet)"
start_cluster "$B" "$PORT_B"
[ "$(psql_owner "$B" "SELECT count(*) FROM pg_roles WHERE rolname = 'nodeglow_app'")" = "0" ] \
    || fail "fresh cluster already has nodeglow_app"
if ! documented_restore "$B" >"$WORK/restore.log" 2>&1; then
    cat "$WORK/restore.log" >&2
    fail "documented pg_restore exited non-zero on a fresh cluster"
fi
[ ! -s "$WORK/restore.log" ] || { cat "$WORK/restore.log" >&2; fail "documented pg_restore printed messages"; }
migrate "$PORT_B"
check_restored "$B"

echo "== restore over an installation that already ran"
if ! documented_restore "$B" >"$WORK/restore.log" 2>&1; then
    cat "$WORK/restore.log" >&2
    fail "documented pg_restore exited non-zero over an existing database"
fi
[ ! -s "$WORK/restore.log" ] || { cat "$WORK/restore.log" >&2; fail "documented pg_restore printed messages"; }
migrate "$PORT_B"
check_restored "$B"

echo "OK: documented restore is clean on a fresh and on an existing cluster"
