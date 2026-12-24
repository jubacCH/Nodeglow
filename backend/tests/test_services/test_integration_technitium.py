"""Technitium DNS integration against the answers of a real Technitium.

The answers (errors included) were recorded from Technitium DNS Server 15.6.2
(image technitium/dns-server:15.6.2), see the integration test matrix (#157).
Technitium reports a bad token or a missing permission with HTTP 200 and a
``status`` field, not with an HTTP status code.
"""
from __future__ import annotations

import httpx
import pytest

from integrations import technitium
from integrations.technitium import TechnitiumIntegration

TOKEN = "a" * 64

STATS = {
    "stats": {"totalQueries": 163, "totalNoError": 91, "totalServerFailure": 0, "totalNxDomain": 72,
              "totalRefused": 0, "totalBlocked": 54, "totalClients": 3, "zones": 1, "cachedEntries": 2,
              "allowedZones": 0, "blockedZones": 3, "allowListZones": 0, "blockListZones": 0},
    "topClients": [{"name": "172.18.0.4", "domain": "", "hits": 81, "rateLimited": False}],
    "topDomains": [{"name": "web1.lab.test", "hits": 37}],
    "topBlockedDomains": [{"name": "ads.example", "hits": 36}],
}
SETTINGS = {"version": "15.6.2", "clusterInitialized": False, "dnsServerDomain": "dns1.lab.test",
            "enableBlocking": True, "blockListUrls": None}
CLUSTER = {"version": "15.6.2", "dnsServerDomain": "dns1.lab.test", "clusterInitialized": False}
UPDATE = {"dnsServerEnableCheckForUpdate": True, "updateAvailable": False, "updateVersion": "15.6.2",
          "currentVersion": "15.6.2"}

INVALID_TOKEN = {"server": "dns1.lab.test", "status": "invalid-token",
                 "errorMessage": "Invalid token or session expired."}
ACCESS_DENIED = {"server": "dns1.lab.test", "status": "error", "errorMessage": "Access was denied."}


def _ok(response: dict) -> dict:
    return {"response": response, "server": "dns1.lab.test", "status": "ok"}


class FakeTechnitium:
    """``denied``: endpoints the token's user has no View permission for."""

    def __init__(self, denied: tuple[str, ...] = ()):
        self.denied = denied
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(200, json=INVALID_TOKEN)
        endpoint = request.url.path.removeprefix("/api/")
        if endpoint in self.denied:
            return httpx.Response(200, json=ACCESS_DENIED)
        answers = {"dashboard/stats/get": STATS, "settings/get": SETTINGS,
                   "admin/cluster/state": CLUSTER, "user/checkForUpdate": UPDATE}
        if endpoint not in answers:
            return httpx.Response(404)
        return httpx.Response(200, json=_ok(answers[endpoint]))


@pytest.fixture
def serve(monkeypatch):
    def install(fake):
        def factory(**kwargs):
            kwargs.pop("verify", None)
            return httpx.AsyncClient(transport=httpx.MockTransport(fake), **kwargs)
        monkeypatch.setattr(technitium, "safe_async_client", factory)
        return fake
    return install


async def _collect(token: str = TOKEN):
    return await TechnitiumIntegration(
        config={"host": "http://dns1.lab.test:5380", "api_token": token, "verify_ssl": True}).collect()


async def test_collects_and_counts_blocked_zones(serve):
    serve(FakeTechnitium())
    result = await _collect()
    assert result.success, result.error
    data = result.data
    assert (data["queries_today"], data["blocked_today"], data["blocked_pct"]) == (163, 54, 33.1)
    assert data["clients"] == 3
    assert data["version"] == "15.6.2"
    # Three zones blocked by hand, no block list: the server blocks three domains.
    assert data["domains_blocked"] == 3
    assert data["top_clients"] == [{"client": "172.18.0.4", "count": 81}]


async def test_wrong_token_says_so(serve):
    serve(FakeTechnitium())
    result = await _collect("b" * 64)
    assert not result.success
    assert "rejected the API token" in result.error
    assert "Create API Token" in result.error
    assert "b" * 64 not in result.error


@pytest.mark.parametrize("denied, sections", [
    (("settings/get", "admin/cluster/state"), "Administration, Settings"),
    (("dashboard/stats/get",), "Dashboard"),
])
async def test_missing_permission_names_the_sections(serve, denied, sections):
    serve(FakeTechnitium(denied=denied))
    result = await _collect()
    assert not result.success
    assert f"may not view: {sections}." in result.error
    assert "Administration → Permissions" in result.error


async def test_unreachable_server_names_the_connection_error(serve):
    def refuse(request):
        raise httpx.ConnectError("[Errno 111] Connection refused", request=request)
    serve(refuse)
    result = await _collect()
    assert not result.success
    assert "Connection refused" in result.error
