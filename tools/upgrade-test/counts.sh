#!/bin/sh
# counts.sh [DIR] -- the numbers an upgrade or restore must keep, one
# "name value" per line, from the installation in DIR (default /opt/nodeglow).
# Compare two runs with diff. Rows that change by themselves while the stack
# runs (ping results, syslog, agent metrics) are counted up to a fixed
# timestamp: CUTOFF (UTC, 'YYYY-MM-DD HH:MM:SS'), default now.
set -eu
DIR=${1:-/opt/nodeglow}
CUTOFF=${CUTOFF:-$(date -u '+%Y-%m-%d %H:%M:%S')}
cd "$DIR"
pg() { docker compose exec -T db psql -U "$(sed -n 's/^POSTGRES_USER=//p' .env | head -n1 || true)" -d nodeglow -Atc "$1" 2>/dev/null \
    || docker compose exec -T db psql -U nodeglow -d nodeglow -Atc "$1"; }
ch() { docker exec nodeglow-ch clickhouse-client -d nodeglow -q "$1"; }

echo "cutoff $CUTOFF"
for t in ping_hosts users tenant_memberships alert_rules integration_configs agents \
         agent_install_tokens api_keys sites tenants; do
    echo "pg.$t $(pg "SELECT count(*) FROM $t")"
done
echo "pg.incidents.created_before_cutoff $(pg "SELECT count(*) FROM incidents WHERE created_at <= '$CUTOFF'")"
echo "pg.incidents.resolved_before_cutoff $(pg "SELECT count(*) FROM incidents WHERE status = 'resolved' AND created_at <= '$CUTOFF'")"
echo "pg.incident_events.before_cutoff $(pg "SELECT count(*) FROM incident_events WHERE timestamp <= '$CUTOFF'" 2>/dev/null || pg "SELECT count(*) FROM incident_events")"
echo "pg.hosts.enabled $(pg "SELECT count(*) FROM ping_hosts WHERE enabled")"
echo "pg.users.names $(pg "SELECT string_agg(username, ',' ORDER BY username) FROM users")"
echo "pg.settings.webhook_url_set $(pg "SELECT count(*) FROM tenant_settings WHERE key = 'webhook_url' AND value <> ''")"
echo "pg.settings.notify_enabled $(pg "SELECT value FROM tenant_settings WHERE key = 'notify_enabled'")"
echo "pg.integrations $(pg "SELECT string_agg(type || ':' || name, ',' ORDER BY id) FROM integration_configs")"
echo "pg.agents.names $(pg "SELECT string_agg(hostname, ',' ORDER BY hostname) FROM agents")"
echo "ch.syslog_messages.before_cutoff $(ch "SELECT count() FROM syslog_messages WHERE timestamp <= toDateTime('$CUTOFF')")"
echo "ch.ping_checks.before_cutoff $(ch "SELECT count() FROM ping_checks WHERE timestamp <= toDateTime('$CUTOFF')")"
echo "ch.agent_metrics.before_cutoff $(ch "SELECT count() FROM agent_metrics WHERE timestamp <= toDateTime('$CUTOFF')")"
