"""The backend sees real client IPs behind the frontend proxy.

Without --proxy-headers every request came from the frontend container, so
the per-IP login throttle was one global counter and the audit log had a
single address for everyone. These tests pin the Dockerfile configuration and
check what uvicorn makes of it.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

DOCKERFILE = Path(__file__).resolve().parents[2] / "Dockerfile"


def _dockerfile():
    return DOCKERFILE.read_text(encoding="utf-8")


def _default_allow_ips() -> str:
    m = re.search(r'^ENV FORWARDED_ALLOW_IPS="([^"]+)"', _dockerfile(), re.M)
    assert m, "Dockerfile must set a FORWARDED_ALLOW_IPS default"
    return m.group(1)


def test_uvicorn_runs_with_proxy_headers():
    cmd = next(line for line in _dockerfile().splitlines() if line.startswith("CMD "))
    assert '"--proxy-headers"' in cmd


async def _client_seen(peer: str, xff: str | None) -> str:
    seen = {}

    async def app(scope, receive, send):
        seen["client"] = scope["client"][0]

    mw = ProxyHeadersMiddleware(app, trusted_hosts=_default_allow_ips())
    headers = [(b"x-forwarded-for", xff.encode())] if xff else []
    await mw({"type": "http", "client": (peer, 1234), "headers": headers, "scheme": "http"},
             None, None)
    return seen["client"]


@pytest.mark.parametrize("peer,xff,expected", [
    # The frontend container (compose network) forwards the real client.
    ("172.18.0.5", "10.10.20.33", "10.10.20.33"),
    # A reverse proxy in front appended the real client after a spoofed value.
    ("172.18.0.5", "6.6.6.6, 10.10.20.33", "10.10.20.33"),
    # No header: the peer itself.
    ("172.18.0.5", None, "172.18.0.5"),
    # A LAN host talking to the backend directly cannot choose its address.
    ("10.10.20.40", "1.2.3.4", "10.10.20.40"),
    ("192.168.1.10", "1.2.3.4", "192.168.1.10"),
])
async def test_trusted_peers(peer, xff, expected):
    assert await _client_seen(peer, xff) == expected


# ── Frontend preload and backend together ────────────────────────────────────
# The frontend (frontend/server/client-address.cjs) works out the client and
# sends it as the only X-Forwarded-For entry; uvicorn, with the shipped
# FORWARDED_ALLOW_IPS, has to arrive at the same client. The peer of the
# backend is the frontend container.

PRELOAD = Path(__file__).resolve().parents[3] / "frontend" / "server" / "client-address.cjs"
FRONTEND_PEER = "172.18.0.3"


def _frontend_forwards(cases: list[tuple[str, str | None]]) -> list[str]:
    """X-Forwarded-For the preload sends on for (peer, client header) pairs."""
    script = (
        "const m = require(process.argv[1]);"
        "const t = m.parseTrusted(m.DEFAULT_TRUSTED_PROXIES);"
        "const out = JSON.parse(process.argv[2]).map(([peer, xff]) => {"
        "  const req = {socket: {remoteAddress: peer},"
        "               headers: xff === null ? {} : {'x-forwarded-for': xff}};"
        "  m.setClientAddress(req, t); return req.headers['x-forwarded-for'];});"
        "process.stdout.write(JSON.stringify(out));"
    )
    done = subprocess.run(
        ["node", "-e", script, str(PRELOAD), json.dumps(cases)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    return json.loads(done.stdout)


LAN_PROXY_CASES = [
    # Reverse proxy on another LAN host forwarding to the published port.
    (("192.168.1.10", "203.0.113.50"), "203.0.113.50"),
    (("192.168.1.10", "198.51.100.7"), "198.51.100.7"),
    (("10.0.5.2", "6.6.6.6, 203.0.113.50"), "203.0.113.50"),
    # Reverse proxy reaching Nodeglow over Tailscale/Headscale (100.64.0.0/10).
    (("100.101.102.103", "203.0.113.50"), "203.0.113.50"),
    # A client straight from the internet cannot choose its address.
    (("203.0.113.50", "1.2.3.4"), "203.0.113.50"),
    (("203.0.113.50", None), "203.0.113.50"),
    # A client on the LAN without a proxy, no header.
    (("192.168.1.77", None), "192.168.1.77"),
]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node for the frontend preload")
async def test_frontend_and_backend_agree_on_the_client():
    forwarded = _frontend_forwards([peer_xff for peer_xff, _ in LAN_PROXY_CASES])
    for (peer_xff, expected), xff in zip(LAN_PROXY_CASES, forwarded):
        assert await _client_seen(FRONTEND_PEER, xff) == expected, (peer_xff, xff)
