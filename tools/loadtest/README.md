# Load test

Scripts for the stepped load test whose results are kept in the issue
"Load test results" and turned into the sizing table in
[docs/OPERATIONS.md](../../docs/OPERATIONS.md#system-requirements-and-sizing).
They are a test tool, not part of the product.

What runs (all on one Docker host, private network `s1-lt`):

| Container | What | Limits |
|---|---|---|
| `s1-be` | backend built from this checkout (API, scheduler, syslog receiver) | 1 CPU, 1.5 GB |
| `s1-ch` | ClickHouse 26.8 with the shipped config | 0.9 CPU, 1.5 GB |
| `s1-db` | PostgreSQL 16 | 0.6 CPU, 1 GB |
| `s1-target` | HTTP on ports 80 and 8080, answers ping | 0.2 CPU, 128 MB |
| `s1-gen` | simulated agents and a UDP syslog sender | 0.3 CPU, 256 MB |

Hosts are seeded straight into PostgreSQL: 40 % ICMP, 20 % ICMP+HTTP, 10 %
HTTP, 30 % ICMP+TCP, every 20th host on an unused address of the test network
(down). Agents report every 30 s like the real agent. Syslog messages carry a
run tag and a sequence number, so stored rows can be counted against sent ones.

```sh
# 1. Backend image. If apt-get update fails in rootless Docker, build from a
#    copy whose apt RUN line starts with
#    echo 'APT::Sandbox::User "root";' > /etc/apt/apt.conf.d/00sandbox &&
docker build -t s1-nodeglow-backend:lt --build-arg APP_VERSION=$(head -n1 VERSION)-lt backend
# 2. Stack, first-run setup, login cookie, 100 hosts and 20 agents
tools/loadtest/setup.sh
# 3. Steps of 180 s: 100/250/500 hosts, then syslog 50/200/1000/2000 msg/s,
#    recovery, and 25 % of the hosts down (every 4th by
#    name number; the every-20th seeded down hosts are among them). One JSON line per step goes to
#    $LT_DIR/results.jsonl (default /tmp/nodeglow-loadtest).
python3 tools/loadtest/run.py 180 all
# 4. Remove everything
tools/loadtest/teardown.sh
```

Per step `run.py` records ping rounds (expected vs. run) and their mean
duration, check results counted by the backend and rows stored in ClickHouse,
agent reports sent/failed with latency and stored metric rows, syslog sent /
dropped (by reason) / stored (the backend's `nodeglow_syslog_messages_total`
counter is not incremented yet, so it is not used), response times of the API calls behind
the overview, hosts, agents, logs and incidents pages, and CPU and memory of
backend, ClickHouse and PostgreSQL from `docker stats`.

Container names and the host port 21080 are fixed in the scripts; change them
with `sed` if they clash with something else on the machine.
