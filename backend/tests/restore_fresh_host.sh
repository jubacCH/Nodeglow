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
#   2. a second, fresh cluster: the restore block of INSTALL.md must print
#      only the two renames of the swap and restore-ok;
#   3. migrate.py on it (what the backend entrypoint does on start): the
#      privileges must equal the source's, RLS must be forced, and the app
#      login must see the host in its tenant and nothing without one;
#   4. the same restore over the now running database ("an installation
#      that already ran") must also exit 0 and leave the privileges as they
#      were after the next start;
#   4b. a missing file, a truncated gzip file, dumps cut short and a damaged
#      gzip trailer must stop the block before the swap, leaving that database
#      as it was (the block writes into nodeglow_restore and renames it only
#      after every earlier step succeeded), and the documented cleanup must
#      remove the partial nodeglow_restore;
#   5. a dump one migration older than the running database (going back to a
#      pre-update backup) restored over it: only the swap and restore-ok
#      printed, and after the next start the schema is at head again and
#      holds only the backup's rows. A restore over the existing tables (pg_restore --clean) fails
#      here, because the newer revision's tables and foreign keys stay.
#
# Stages 3 to 5 run the restore block of OPERATIONS.md.
#
# Needs docker, bash, python with backend/requirements*.txt, run from backend/.
# Container names and host ports can be overridden (RESTORE_TEST_PREFIX,
# RESTORE_TEST_PORT_A, RESTORE_TEST_PORT_B). The default ports lie below the
# Linux ephemeral range (32768-60999): a port inside it can still be held by
# an outgoing connection of an earlier test step, and docker then cannot bind it.

set -eu

PREFIX="${RESTORE_TEST_PREFIX:-ng-restore-test}"
PORT_A="${RESTORE_TEST_PORT_A:-25432}"
PORT_B="${RESTORE_TEST_PORT_B:-25433}"
IMAGE="${RESTORE_TEST_IMAGE:-postgres:16-alpine}"
PYTHON="${PYTHON:-python}"
# Operators paste the blocks into an interactive shell, usually bash.
SHELL_UNDER_TEST="${RESTORE_TEST_SHELL:-bash}"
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

backend_env() {
    port="$1"
    shift
    SECRET_KEY=restore-test-key DATA_DIR="$WORK/data" NODEGLOW_RLS=on \
    DATABASE_URL="postgresql+asyncpg://nodeglow_app:apppw@127.0.0.1:$port/nodeglow" \
    DATABASE_OWNER_URL="postgresql+asyncpg://nodeglow:ownerpw@127.0.0.1:$port/nodeglow" \
        "$@" >"$WORK/backend.log" 2>&1 || { cat "$WORK/backend.log" >&2; fail "$* on port $port"; }
}

migrate() {
    backend_env "$1" "$PYTHON" migrate.py
}

psql_owner() {
    docker exec "$1" psql -v ON_ERROR_STOP=1 -U nodeglow -d nodeglow -Atc "$2"
}

psql_app() {
    docker exec -e PGPASSWORD=apppw "$1" psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U nodeglow_app -d nodeglow -Atc "$2"
}

# ACL entries sorted, so that the same grants in another order compare equal
# (GRANT ... ON ALL TABLES appends, an extension's own grants come first).
ACL_QUERY="CREATE FUNCTION pg_temp.acl(a aclitem[]) RETURNS text LANGUAGE sql
  AS 'SELECT string_agg(i::text, '','' ORDER BY i::text) FROM unnest(a) i';
  SELECT c.relname, pg_temp.acl(c.relacl) FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'S', 'v', 'm')
  UNION ALL SELECT 'schema public', pg_temp.acl(nspacl) FROM pg_namespace WHERE nspname = 'public'
  UNION ALL SELECT 'default acl ' || defaclobjtype::text, pg_temp.acl(defaclacl) FROM pg_default_acl
  ORDER BY 1"

# The documented commands, with the container in place of `docker compose exec -T db`.
documented_dump() {
    docker exec "$1" pg_dump -U nodeglow -Fc nodeglow | gzip >"$WORK/backup.dump.gz"
}

# The restore blocks are taken from the docs (the fenced block after a
# "<!-- restore-block:" comment) and run as an operator pastes them, without
# set -e: the block itself must stop before the swap when a step fails.
# `docker compose exec -T db` becomes `docker exec -i "$CONTAINER"`, the
# stop/start lines become no-ops (there is no app to stop here).
# shellcheck disable=SC2016 # $CONTAINER is expanded by the block, not here
# $3: the marker (default restore-block).
extract_block() {
    awk -v marker="<!-- ${3:-restore-block}:" \
        'state == 0 && index($0, marker) == 1 { state = 1; next }
         state == 1 && /^```/ { state = 2; next }
         state == 2 && /^```/ { exit }
         state == 2 { print }' "$1" |
        sed -E -e 's/docker compose exec -T db/docker exec -i "$CONTAINER"/g' \
            -e 's/^docker compose (stop|start) .*$/:/' >"$2"
    ! grep -q 'docker compose' "$2" || fail "${3:-restore-block} in $1 has a command this test does not map"
    if [ -n "${3:-}" ]; then
        grep -q 'dropdb.* nodeglow_restore$' "$2" || fail "no $3 dropping nodeglow_restore found in $1"
        return
    fi
    grep -q 'pg_restore' "$2" || fail "no restore block found in $1"
    grep -q 'echo restore-ok' "$2" || fail "restore block in $1 does not print restore-ok"
    ! grep -q 'dropdb.* nodeglow_before_restore' "$2" \
        || fail "restore block in $1 drops nodeglow_before_restore; that must be a separate step after restore-ok"
}

REPO="$(cd .. && pwd)"
extract_block "$REPO/docs/OPERATIONS.md" "$WORK/operations-block.sh"
extract_block "$REPO/docs/INSTALL.md" "$WORK/install-block.sh"
extract_block "$REPO/docs/OPERATIONS.md" "$WORK/operations-cleanup.sh" restore-cleanup
extract_block "$REPO/docs/INSTALL.md" "$WORK/install-cleanup.sh" restore-cleanup

# $1: container, $2: the dump (default the last documented_dump; a path that
# does not exist leaves backup.dump.gz missing), $3: the block (default
# OPERATIONS.md). Runs in a directory that holds only backup.dump.gz.
documented_restore() {
    dump="${2:-$WORK/backup.dump.gz}"
    block="${3:-$WORK/operations-block.sh}"
    rm -rf "$WORK/run" && mkdir "$WORK/run"
    if [ -f "$dump" ]; then cp "$dump" "$WORK/run/backup.dump.gz"; fi
    (cd "$WORK/run" && CONTAINER="$1" "$SHELL_UNDER_TEST" "$block")
}

printf 'ALTER DATABASE\nALTER DATABASE\nrestore-ok\n' >"$WORK/restore.expected"

# $3: the block to run. After a clean restore, the separate documented step
# drops the previous database.
restore_cleanly() {
    if ! documented_restore "$1" "" "${3:-}" >"$WORK/restore.log" 2>&1; then
        cat "$WORK/restore.log" >&2
        fail "documented restore exited non-zero ($2)"
    fi
    # dropdb --if-exists says so when there is no leftover nodeglow_restore.
    grep -v '^NOTICE:  database "nodeglow_restore" does not exist, skipping$' \
        "$WORK/restore.log" >"$WORK/restore.out" || true
    diff -u "$WORK/restore.expected" "$WORK/restore.out" >&2 \
        || fail "documented restore printed more than the swap and restore-ok ($2)"
    docker exec "$1" dropdb -U nodeglow nodeglow_before_restore
}

# A bad dump must stop the block before the swap and leave the current
# database alone. The documented cleanup then removes whatever pg_restore
# left in nodeglow_restore. $4: "partial" if pg_restore must have left one.
restore_fails_keeping_data() {
    documented_restore "$1" "$2" >"$WORK/restore.log" 2>&1 || true
    ! grep -q restore-ok "$WORK/restore.log" || { cat "$WORK/restore.log" >&2; fail "restore-ok printed for $3"; }
    [ "$(psql_owner "$1" "SELECT count(*) FROM pg_database WHERE datname = 'nodeglow_before_restore'")" = "0" ] \
        || fail "databases swapped although the restore from $3 failed"
    hosts="$(psql_owner "$1" "SET nodeglow.system = 'on'; SELECT string_agg(name, ',' ORDER BY name) FROM ping_hosts" | tail -n 1)"
    [ "$hosts" = "restore-probe" ] || fail "hosts after a failed restore from $3: '$hosts'"
    [ "$(psql_owner "$1" "SELECT version_num FROM alembic_version")" = "$head" ] \
        || fail "schema changed by a failed restore from $3"
    if [ "${4:-}" = partial ]; then
        [ "$(psql_owner "$1" "SELECT count(*) FROM pg_database WHERE datname = 'nodeglow_restore'")" = "1" ] \
            || fail "no partial nodeglow_restore after $3; the cleanup check would prove nothing"
    fi
    for cleanup in "$WORK/operations-cleanup.sh" "$WORK/install-cleanup.sh"; do
        (cd "$WORK/run" && CONTAINER="$1" "$SHELL_UNDER_TEST" "$cleanup") >"$WORK/cleanup.log" 2>&1 \
            || { cat "$WORK/cleanup.log" >&2; fail "documented cleanup ($cleanup) failed after $3"; }
        [ "$(psql_owner "$1" "SELECT count(*) FROM pg_database WHERE datname = 'nodeglow_restore'")" = "0" ] \
            || fail "nodeglow_restore still there after the documented cleanup ($3)"
    done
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
    hosts="$(psql_owner "$1" "SET nodeglow.system = 'on'; SELECT string_agg(name, ',' ORDER BY name) FROM ping_hosts" | tail -n 1)"
    [ "$hosts" = "restore-probe" ] || fail "hosts after restore: '$hosts', the backup has only restore-probe"
    version="$(psql_owner "$1" "SELECT version_num FROM alembic_version")"
    [ "$version" = "$head" ] || fail "schema at $version after restore + start, head is $head"
}

echo "== source installation"
start_cluster "$A" "$PORT_A"
migrate "$PORT_A"
psql_owner "$A" "SET nodeglow.system = 'on'; INSERT INTO ping_hosts (name, hostname, tenant_id) VALUES ('restore-probe', '192.0.2.10', 1)" >/dev/null
psql_owner "$A" "$ACL_QUERY" >"$WORK/acl-source.txt"
grep -q nodeglow_app "$WORK/acl-source.txt" || fail "source has no grants to nodeglow_app — the test would prove nothing"
tables="$(psql_owner "$A" "SELECT count(*) FROM pg_class WHERE relrowsecurity AND relforcerowsecurity")"
[ "$tables" -gt 0 ] || fail "source has no table with RLS forced"
head="$(psql_owner "$A" "SELECT version_num FROM alembic_version")"
documented_dump "$A"

echo "== restore onto a fresh cluster (nodeglow_app does not exist yet)"
start_cluster "$B" "$PORT_B"
[ "$(psql_owner "$B" "SELECT count(*) FROM pg_roles WHERE rolname = 'nodeglow_app'")" = "0" ] \
    || fail "fresh cluster already has nodeglow_app"
restore_cleanly "$B" "fresh cluster, INSTALL.md" "$WORK/install-block.sh"
migrate "$PORT_B"
check_restored "$B"

echo "== restore over an installation that already ran"
restore_cleanly "$B" "existing database"
migrate "$PORT_B"
check_restored "$B"

echo "== missing, truncated and corrupt dumps leave the running database alone"
restore_fails_keeping_data "$B" "$WORK/no-such-backup.dump.gz" "a missing file"
size="$(wc -c <"$WORK/backup.dump.gz")"
head -c "$((size / 2))" "$WORK/backup.dump.gz" >"$WORK/cut.dump.gz"
restore_fails_keeping_data "$B" "$WORK/cut.dump.gz" "a truncated gzip file"
gunzip -c "$WORK/backup.dump.gz" | head -c 300 | gzip >"$WORK/short.dump.gz"
restore_fails_keeping_data "$B" "$WORK/short.dump.gz" "a dump cut after 300 bytes" partial
gunzip -c "$WORK/backup.dump.gz" >"$WORK/plain.dump"
plain_size="$(wc -c <"$WORK/plain.dump")"
head -c "$((plain_size - 2000))" "$WORK/plain.dump" | gzip >"$WORK/tail.dump.gz"
restore_fails_keeping_data "$B" "$WORK/tail.dump.gz" "a dump missing its last 2000 bytes" partial
# Intact data with a damaged gzip trailer (CRC and length): pg_restore alone
# would accept it, gunzip -t does not.
head -c "$((size - 8))" "$WORK/backup.dump.gz" >"$WORK/trailer.dump.gz"
printf '\000\000\000\000\000\000\000\000' >>"$WORK/trailer.dump.gz"
restore_fails_keeping_data "$B" "$WORK/trailer.dump.gz" "a gzip file with a damaged trailer"
check_restored "$B"

echo "== older dump (one migration back) over the newer database"
backend_env "$PORT_A" "$PYTHON" -m alembic downgrade -1
older="$(psql_owner "$A" "SELECT version_num FROM alembic_version")"
[ "$older" != "$head" ] || fail "downgrade left the source at $head"
documented_dump "$A"
# A row written after the backup: the restore must not keep it.
psql_owner "$B" "SET nodeglow.system = 'on'; INSERT INTO ping_hosts (name, hostname, tenant_id) VALUES ('after-backup', '192.0.2.11', 1)" >/dev/null
restore_cleanly "$B" "older dump over a newer database"
[ "$(psql_owner "$B" "SELECT version_num FROM alembic_version")" = "$older" ] \
    || fail "restored schema is not at the backup's revision $older"
migrate "$PORT_B"
check_restored "$B"

echo "OK: documented restore is clean on a fresh cluster, on an existing one and with an older dump; bad dumps leave the data alone"
