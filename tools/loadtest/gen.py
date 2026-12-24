"""Load generator for the Nodeglow load test (tools/loadtest/README.md).

agents N RUN SECONDS   -- N simulated agents, one report every 30 s each
syslog RATE RUN SECONDS -- RATE UDP syslog messages/s, tagged "lt-RUN-<seq>"
Prints a JSON summary at the end.
"""
import asyncio, hashlib, json, random, socket, sys, time
import urllib.request

BE = "http://s1-be:8000"


def agent_token(i):
    return f"lt-agent-token-{i:04d}-0123456789abcdef"


async def agent_loop(i, stop, stats):
    await asyncio.sleep(random.uniform(0, 30))
    loop = asyncio.get_running_loop()
    while time.time() < stop:
        body = json.dumps({
            "hostname": f"lt-agent-{i:04d}", "platform": "linux", "arch": "x86_64",
            "agent_version": "2.0.0", "cpu_pct": random.uniform(1, 60),
            "mem_pct": random.uniform(20, 80), "mem_used_mb": 2000, "mem_total_mb": 4000,
            "load_1": 0.5, "load_5": 0.4, "load_15": 0.3, "uptime_s": 100000,
            "rx_bytes": int(time.time() * 1000), "tx_bytes": int(time.time() * 500),
            "disks": [{"mount": "/", "pct": 41.0, "total_gb": 50, "used_gb": 20.5}],
        }).encode()
        req = urllib.request.Request(f"{BE}/api/agent/report", data=body, method="POST",
                                     headers={"content-type": "application/json",
                                              "authorization": f"Bearer {agent_token(i)}"})
        t0 = time.time()
        try:
            r = await loop.run_in_executor(None, lambda: urllib.request.urlopen(req, timeout=20))
            stats["ok"] += 1 if r.status == 200 else 0
            if r.status != 200:
                stats["err"] += 1
        except Exception as e:
            stats["err"] += 1
            stats.setdefault("errors", {}).setdefault(type(e).__name__ + str(getattr(e, "code", "")), 0)
            stats["errors"][type(e).__name__ + str(getattr(e, "code", ""))] += 1
        stats["lat"].append(time.time() - t0)
        await asyncio.sleep(30)


async def agents(n, secs):
    stats = {"ok": 0, "err": 0, "lat": []}
    stop = time.time() + secs
    from concurrent.futures import ThreadPoolExecutor
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(64))
    await asyncio.gather(*(agent_loop(i, stop, stats) for i in range(n)))
    lat = sorted(stats.pop("lat")) or [0]
    stats["p50_ms"] = round(lat[len(lat) // 2] * 1000)
    stats["p95_ms"] = round(lat[int(len(lat) * 0.95)] * 1000)
    stats["max_ms"] = round(lat[-1] * 1000)
    print(json.dumps(stats))


def syslog(rate, run, secs):
    host = socket.gethostbyname("s1-be")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    seq, t0 = 0, time.time()
    apps = ["sshd", "kernel", "nginx", "cron", "systemd"]
    while time.time() - t0 < secs:
        target = int((time.time() - t0) * rate)
        while seq < target:
            app = apps[seq % 5]
            msg = (f"<14>Dec 24 12:00:00 lt-src-{seq % 50:02d} {app}[123]: "
                   f"lt-{run}-{seq} user session opened for user{seq % 7} from 10.9.{seq % 200}.1")
            s.sendto(msg.encode(), (host, 1514))
            seq += 1
        time.sleep(0.005)
    print(json.dumps({"sent": seq, "secs": round(time.time() - t0, 1)}))


if __name__ == "__main__":
    if sys.argv[1] == "agents":
        asyncio.run(agents(int(sys.argv[2]), int(sys.argv[4])))
    else:
        syslog(int(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
