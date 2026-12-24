#!/bin/sh
# agents FROM..TO with HMAC-SHA256 tokens (SECRET_KEY of the test backend)
python3 - "$1" "$2" <<'PY' | docker exec -i s1-db psql -q -U nodeglow -d nodeglow
import hashlib, hmac, sys
a, b = int(sys.argv[1]), int(sys.argv[2])
rows = []
for i in range(a, b + 1):
    tok = f"lt-agent-token-{i:04d}-0123456789abcdef"
    h = hmac.new(b"lt-secret-key-181-abcdefghijklmnop", tok.encode(), hashlib.sha256).hexdigest()
    n = f"lt-agent-{i:04d}"
    rows.append(f"(1,1,'{n}','{n}','{h}',true,false,false,'1,2,3','System,Application','errors',now() at time zone 'utc')")
print("INSERT INTO agents (tenant_id, site_id, name, hostname, token, enabled, is_probe, syslog_relay_enabled, log_levels, log_channels, agent_log_level, created_at) VALUES " + ",".join(rows) + ";")
PY
