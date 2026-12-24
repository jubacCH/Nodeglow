#!/bin/sh
# Start the load test stack: Postgres, ClickHouse and the backend built from
# this checkout, an HTTP/ICMP target and a load generator, on a private Docker
# network. Every container gets --memory/--cpus (together 3 CPUs, ~4.4 GB).
# Usage: tools/loadtest/setup.sh   (image s1-nodeglow-backend:lt must exist,
# see README.md). State goes to $LT_DIR.
set -e
D="${LT_DIR:-/tmp/nodeglow-loadtest}"; HERE=$(cd "$(dirname "$0")" && pwd); REPO="$HERE/../.."
mkdir -p "$D/data" && chmod 777 "$D/data"
[ -f "$D/pw" ] || openssl rand -hex 12 > "$D/pw"; PW=$(cat "$D/pw")
docker network create s1-lt >/dev/null
docker run -d --name s1-db --network s1-lt --memory 1g --cpus 0.6 -e POSTGRES_DB=nodeglow \
  -e POSTGRES_USER=nodeglow -e POSTGRES_PASSWORD="$PW" postgres:16-alpine postgres \
  -c shared_buffers=256MB -c effective_cache_size=768MB -c shared_preload_libraries=pg_stat_statements >/dev/null
docker run -d --name s1-ch --network s1-lt --memory 1500m --cpus 0.9 \
  -v "$REPO/clickhouse/config.xml:/etc/clickhouse-server/config.d/nodeglow.xml:ro" \
  -v "$REPO/clickhouse/init.sql:/docker-entrypoint-initdb.d/init.sql:ro" \
  -e CLICKHOUSE_DB=nodeglow -e CLICKHOUSE_USER=nodeglow -e CLICKHOUSE_PASSWORD="$PW" \
  -e CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1 clickhouse/clickhouse-server:26.8-alpine >/dev/null
docker run -d --name s1-target --network s1-lt --memory 128m --cpus 0.2 python:3.12-alpine \
  sh -c 'python -m http.server 80 & exec python -m http.server 8080' >/dev/null
docker run -d --name s1-gen --network s1-lt --memory 256m --cpus 0.3 -v "$HERE:/gen:ro" \
  python:3.12-alpine sleep infinity >/dev/null
sleep 20
docker run -d --name s1-be --network s1-lt --memory 1500m --cpus 1 -p 127.0.0.1:21080:8000 -v "$D/data:/data" \
  -e DATABASE_URL="postgresql+asyncpg://nodeglow:$PW@s1-db:5432/nodeglow" \
  -e CLICKHOUSE_URL="http://nodeglow:$PW@s1-ch:8123/nodeglow" -e DATA_DIR=/data -e SYSLOG_PORT=1514 \
  -e NODEGLOW_SETUP_TOKEN=lt-setup-token -e SECRET_KEY=lt-secret-key-181-abcdefghijklmnop \
  -e UPDATE_SIDECAR_TOKEN=x s1-nodeglow-backend:lt >/dev/null
ip() { docker inspect -f '{{(index .NetworkSettings.Networks "s1-lt").IPAddress}}' "$1"; }
ip s1-target > "$D/tip"
until curl -sf http://127.0.0.1:21080/readyz >/dev/null; do sleep 3; done
# First-run setup through the wizard's form (double-submit CSRF cookie).
B=http://127.0.0.1:21080; rm -f "$D/cj"
CS=$(curl -s -c "$D/cj" -b "$D/cj" $B/setup | grep -o 'name="csrf_token" value="[^"]*"' | head -1 | sed 's/.*value="//;s/"//')
curl -s -o /dev/null -c "$D/cj" -b "$D/cj" -X POST $B/setup/complete --data-urlencode "csrf_token=$CS" \
  -d site_name=LT -d username=admin --data-urlencode 'password=Lt-Admin-Pass-181!x' -d setup_token=lt-setup-token
CS=$(grep ng_csrf "$D/cj" | awk '{print $7}')
curl -sf -o /dev/null -c "$D/cj" -b "$D/cj" -H "x-csrf-token: $CS" -H 'content-type: application/json' \
  -X POST $B/api/auth/login -d '{"username":"admin","password":"Lt-Admin-Pass-181!x"}'
# New installs only accept syslog from known hosts: the generator is one.
docker exec s1-db psql -q -U nodeglow -d nodeglow -c "INSERT INTO ping_hosts (tenant_id, site_id, name, hostname, enabled, check_type, maintenance, port_error, source, created_at) VALUES (1,1,'lt-syslog-source','$(ip s1-gen)',true,'icmp',false,false,'manual',now() at time zone 'utc')"
"$HERE/seed_hosts.sh" 1 100
"$HERE/seed_agents.sh" 0 19
echo "stack ready"
