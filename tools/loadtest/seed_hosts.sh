#!/bin/sh
# seed_hosts.sh FROM TO -- hosts lt-host-FROM..TO against the target container;
# every 20th host points at an unused address of the test network (down).
T=$(cat "${LT_DIR:-/tmp/nodeglow-loadtest}/tip")
DOWN="${T%.*}.250"
docker exec -i s1-db psql -q -U nodeglow -d nodeglow <<SQL
INSERT INTO ping_hosts (tenant_id, site_id, name, hostname, enabled, check_type, port, maintenance, port_error, source, created_at)
SELECT 1, 1, 'lt-host-' || lpad(i::text, 4, '0'),
       CASE WHEN i % 20 = 0 THEN '$DOWN' ELSE '$T' END, true,
       CASE i % 10 WHEN 0 THEN 'icmp' WHEN 1 THEN 'icmp' WHEN 2 THEN 'icmp' WHEN 3 THEN 'icmp'
                   WHEN 4 THEN 'icmp,http' WHEN 5 THEN 'icmp,http' WHEN 6 THEN 'http'
                   ELSE 'icmp,tcp' END,
       8080, false, false, 'manual', now() at time zone 'utc'
FROM generate_series($1, $2) i;
SQL
