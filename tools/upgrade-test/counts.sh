#!/bin/sh
# counts.sh [DIR] -- the numbers an upgrade or restore must keep, one
# "name value" per line, from the installation in DIR (default /opt/nodeglow).
# Compare two runs with diff. Rows that change by themselves while the stack
# runs (ping results, syslog, agent metrics) are counted up to a fixed
# timestamp: CUTOFF (UTC, 'YYYY-MM-DD HH:MM:SS'), default now.
#
# Every query must succeed: a failed or empty count stops the script with a
# non-zero exit, so two broken runs can never diff as equal. Lists that can
# legitimately be empty print "-".
set -eu
DIR=${1:-/opt/nodeglow}
CUTOFF=${CUTOFF:-$(date -u '+%Y-%m-%d %H:%M:%S')}
cd "$DIR"
envval() { sed -n "s/^$1=//p" .env 2>/dev/null | head -n1; }
PGUSER=$(envval POSTGRES_USER); PGUSER=${PGUSER:-nodeglow}
PGDB=$(envval POSTGRES_DB); PGDB=${PGDB:-nodeglow}

pg() { docker compose exec -T db psql -v ON_ERROR_STOP=1 -U "$PGUSER" -d "$PGDB" -Atc "$1"; }
ch() { docker exec nodeglow-ch clickhouse-client -d nodeglow -q "$1"; }

# line NAME KIND QUERY: KIND is pg or ch. Exits on error or empty result.
line() {
    v=$("$2" "$3") || { echo "counts.sh: query failed for $1: $3" >&2; exit 1; }
    [ -n "$v" ] || { echo "counts.sh: empty result for $1: $3" >&2; exit 1; }
    printf '%s %s\n' "$1" "$v"
}
# list NAME QUERY: a Postgres list; empty is valid and prints "-".
list() { line "$1" pg "SELECT coalesce(($2), '-')"; }

echo "cutoff $CUTOFF"
for t in ping_hosts users tenant_memberships alert_rules integration_configs agents \
         agent_install_tokens api_keys sites tenants; do
    line "pg.$t" pg "SELECT count(*) FROM $t"
done
line pg.incidents.created_before_cutoff pg "SELECT count(*) FROM incidents WHERE created_at <= '$CUTOFF'"
line pg.incidents.resolved_before_cutoff pg "SELECT count(*) FROM incidents WHERE status = 'resolved' AND created_at <= '$CUTOFF'"
line pg.incident_events.before_cutoff pg "SELECT count(*) FROM incident_events WHERE timestamp <= '$CUTOFF'"
line pg.hosts.enabled pg "SELECT count(*) FROM ping_hosts WHERE enabled"
list pg.users.names "SELECT string_agg(username, ',' ORDER BY username) FROM users"
line pg.settings.webhook_url_set pg "SELECT count(*) FROM tenant_settings WHERE key = 'webhook_url' AND value <> ''"
list pg.settings.notify_enabled "SELECT string_agg(value, ',' ORDER BY value) FROM tenant_settings WHERE key = 'notify_enabled'"
list pg.integrations "SELECT string_agg(type || ':' || name, ',' ORDER BY id) FROM integration_configs"
list pg.agents.names "SELECT string_agg(hostname, ',' ORDER BY hostname) FROM agents"
for t in syslog_messages ping_checks agent_metrics; do
    line "ch.$t.before_cutoff" ch "SELECT count() FROM $t WHERE timestamp <= toDateTime('$CUTOFF', 'UTC')"
done
