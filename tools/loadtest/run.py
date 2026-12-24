#!/usr/bin/env python3
"""Stepped load test driver (see README.md). Appends one JSON line per step to $LT_DIR/results.jsonl."""
import os, json, re, subprocess, sys, threading, time, urllib.request, http.cookiejar, statistics

D = os.environ.get("LT_DIR", "/tmp/nodeglow-loadtest")
HERE = os.path.dirname(os.path.abspath(__file__))
B = os.environ.get("LT_URL", "http://127.0.0.1:21080")
OUT = open(f"{D}/results.jsonl", "a")
STEP = int(sys.argv[1]) if len(sys.argv) > 1 else 240

cj = http.cookiejar.MozillaCookieJar(f"{D}/cj"); cj.load(ignore_discard=True, ignore_expires=True)
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

PAGES = {
    "overview": "/api/v2/dashboard",
    "hosts": "/api/v1/hosts",
    "agents": "/api/v1/agents",
    "logs": "/api/v1/syslog?limit=100",
    "logs_stats": "/api/v1/syslog/stats",
    "incidents": "/api/v1/incidents?status=open",
}


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout.strip()


def ch(q):
    pw = open(f"{D}/pw").read().strip()
    return sh(f"docker exec s1-ch clickhouse-client -u nodeglow --password {pw} -d nodeglow -q \"{q}\"")


def metrics():
    m = {}
    for line in urllib.request.urlopen(B + "/metrics", timeout=30).read().decode().splitlines():
        if line.startswith("#"):
            continue
        k, _, v = line.rpartition(" ")
        try:
            m[k] = float(v)
        except ValueError:
            pass
    return m


LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def series(m, name, **want):
    """Samples of metric `name` whose labels include `want`, as (labels, key) pairs.

    Labels are parsed, so this does not depend on the order prometheus_client writes them in."""
    out = []
    for k in m:
        n, _, rest = k.partition("{")
        if n != name:
            continue
        labels = dict(LABEL.findall(rest))
        if all(labels.get(a) == b for a, b in want.items()):
            out.append((labels, k))
    return out


def stats_sampler(stop, samples):
    while not stop.is_set():
        out = sh("docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' s1-be s1-ch s1-db")
        for line in out.splitlines():
            name, cpu, mem = line.split(" ", 2)
            used = mem.split("/")[0].strip()
            mib = float(re.sub(r"[^0-9.]", "", used)) * (1024 if "GiB" in used else 1 if "MiB" in used else 1 / 1024)
            samples.setdefault(name, []).append((float(cpu.rstrip("%")), mib))
        stop.wait(10)


def time_pages():
    res = {}
    for name, path in PAGES.items():
        ts, codes = [], set()
        for _ in range(3):
            t0 = time.time()
            try:
                r = opener.open(B + path, timeout=60); r.read(); codes.add(r.status)
            except Exception as e:
                codes.add(getattr(e, "code", type(e).__name__))
            ts.append((time.time() - t0) * 1000)
        res[name] = {"median_ms": round(statistics.median(ts)), "max_ms": round(max(ts)), "codes": sorted(map(str, codes))}
    return res


def step(label, hosts, agents, rate, secs=STEP):
    run = re.sub(r"[^a-z0-9]", "", label.lower())
    print(f"== {label}: hosts={hosts} agents={agents} syslog={rate}/s for {secs}s", flush=True)
    m0, t0 = metrics(), time.time()
    ch_t0 = ch("SELECT now64(3)")
    procs = []
    if agents:
        procs.append(subprocess.Popen(f"docker exec s1-gen python /gen/gen.py agents {agents} x {secs}", shell=True,
                                      stdout=subprocess.PIPE, text=True))
    if rate:
        procs.append(subprocess.Popen(f"docker exec s1-gen python /gen/gen.py syslog {rate} {run} {secs}", shell=True,
                                      stdout=subprocess.PIPE, text=True))
    stop, samples = threading.Event(), {}
    th = threading.Thread(target=stats_sampler, args=(stop, samples)); th.start()
    time.sleep(secs * 0.6)
    pages = time_pages()
    gen = [json.loads(p.communicate()[0].strip().splitlines()[-1]) for p in procs]
    while time.time() - t0 < secs:
        time.sleep(1)
    time.sleep(10)  # let the syslog buffer flush
    stop.set(); th.join()
    m1, dur = metrics(), time.time() - t0

    def d(k):
        return m1.get(k, 0) - m0.get(k, 0)

    runs = d('nodeglow_scheduler_job_duration_seconds_count{job="ping_checks"}')
    r = {
        "label": label, "hosts": hosts, "agents": agents, "syslog_rate": rate, "secs": round(dur),
        "ping_rounds": runs, "ping_rounds_expected": round(dur / 60, 1),
        "ping_round_mean_s": round(d('nodeglow_scheduler_job_duration_seconds_sum{job="ping_checks"}') / runs, 2) if runs else None,
        "ping_job_status": {l.get("status"): d(k) for l, k in series(m1, "nodeglow_scheduler_job_runs_total", job="ping_checks")},
        "checks_ok": d('nodeglow_ping_checks_total{result="success"}'),
        "checks_fail": d('nodeglow_ping_checks_total{result="failure"}'),
        "ping_rows_ch": int(ch(f"SELECT count() FROM ping_checks WHERE timestamp >= '{ch_t0}'") or 0),
        "agent_rows_ch": int(ch(f"SELECT count() FROM agent_metrics WHERE timestamp >= '{ch_t0}'") or 0),
        "syslog_dropped": {k: d(k) for k in m1 if k.startswith("nodeglow_syslog_messages_dropped_total")},
        "syslog_stored": int(ch(f"SELECT count() FROM syslog_messages WHERE message LIKE 'lt-{run}-%'") or 0) if rate else 0,
        "gen": gen, "pages": pages,
        "res": {n: {"cpu_avg": round(statistics.mean(c for c, _ in s), 1), "cpu_max": round(max(c for c, _ in s), 1),
                    "mem_max_mib": round(max(mm for _, mm in s))} for n, s in samples.items()},
    }
    # every other job: any non-success status in this window
    r["job_failures"] = {f'{l.get("job")}/{l.get("status")}': d(k) for l, k in series(m1, "nodeglow_scheduler_job_runs_total")
                         if l.get("status") != "success" and d(k)}
    print(json.dumps(r), flush=True)
    OUT.write(json.dumps(r) + "\n"); OUT.flush()


def seed_hosts(a, b):
    sh(f"{HERE}/seed_hosts.sh {a} {b}")


def seed_agents(a, b):
    sh(f"{HERE}/seed_agents.sh {a} {b}")


if __name__ == "__main__":
    plan = sys.argv[2] if len(sys.argv) > 2 else "all"
    if plan in ("all", "hosts"):
        step("100 hosts", 100, 20, 0)
        seed_hosts(101, 250); seed_agents(20, 49)
        step("250 hosts", 250, 50, 0)
        seed_hosts(251, 500); seed_agents(50, 99)
        step("500 hosts", 500, 100, 0)
    if plan == "rest":
        step("500 hosts", 500, 100, 0)
    if plan in ("all", "syslog", "rest"):
        for rate in (50, 200, 1000, 2000):
            step(f"500 hosts + syslog {rate}", 500, 100, rate)
        step("recovery (no syslog)", 500, 100, 0, 180)
    if plan in ("all", "down", "rest"):
        tip = open(f"{D}/tip").read().strip()
        down = tip.rsplit(".", 1)[0] + ".250"
        # Select by the number in the name (lt-host-NNNN), not by id: every 4th host, which includes the
        # every-20th hosts seed_hosts.sh already points at the down address, so exactly 25 % are down.
        num = "substring(name from 9)::int"
        sh("docker exec s1-db psql -q -U nodeglow -d nodeglow -c "
           f"\"UPDATE ping_hosts SET hostname='{down}' WHERE name LIKE 'lt-host-%' AND {num} % 4 = 0\"")
        step("500 hosts, 25% down", 500, 100, 0, 180)
        # Back to the seeded state: only the every-20th hosts stay down.
        sh(f"docker exec s1-db psql -q -U nodeglow -d nodeglow -c "
           f"\"UPDATE ping_hosts SET hostname='{tip}' WHERE name LIKE 'lt-host-%' AND {num} % 4 = 0 AND {num} % 20 <> 0\"")
