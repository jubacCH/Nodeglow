"""UniFi Network collector against the answers of a UniFi Network
Application 10.6 (self-hosted, no UniFi OS).

A site without a UniFi gateway reports its WAN as "unknown"; that raised a
critical "WAN down". A wrong password, a wrong site name and the UniFi OS
switch on a plain Network Application were shown as raw HTTP errors (the
wrong site as a 401, which reads like a wrong password).
"""
import httpx
import pytest

from integrations import unifi
from integrations.unifi import UnifiIntegration, parse_unifi_data
from services.integration_alerts import explain_failure

BASE = "https://unifi.lab.test:8443"
PASSWORD = "right-password"

SITES = [{"name": "default", "desc": "Default", "_id": "6b2d0000000000000000000a", "role": "admin"},
         {"name": "x7k2pq1m", "desc": "Branch office", "_id": "6b2d0000000000000000000b", "role": "admin"}]

# stat/health of a site with an access point and a switch but no gateway
HEALTH_NO_GATEWAY = [
    {"subsystem": "wlan", "status": "ok", "num_ap": 1, "num_adopted": 1, "num_disconnected": 0, "num_user": 0},
    {"subsystem": "wan", "num_gw": 0, "num_adopted": 0, "num_disconnected": 0, "num_pending": 0,
     "status": "unknown"},
    {"subsystem": "www", "status": "unknown"},
    {"subsystem": "lan", "status": "ok", "num_sw": 1, "num_adopted": 1, "num_disconnected": 0, "num_user": 0},
    {"subsystem": "vpn", "status": "unknown"},
]

DEVICES = [
    {"mac": "02:00:00:00:00:01", "type": "uap", "model": "U7PG2", "name": "AC Pro", "state": 1,
     "ip": "192.0.2.11", "version": "6.6.77.15402", "system-stats": {"cpu": "7.5", "mem": "41.2"}},
    {"mac": "02:00:00:00:00:02", "type": "usw", "model": "US8P60", "name": "US 8 60W", "state": 0,
     "ip": "192.0.2.12", "version": "7.1.26.15869", "system-stats": {"cpu": "12.0", "mem": "55.5"}},
]


def _ok(data):
    return httpx.Response(200, json={"meta": {"rc": "ok"}, "data": data})


def _err(status, code):
    return httpx.Response(status, json={"meta": {"rc": "error", "msg": code}, "data": []})


class Controller:
    """A Network Application: legacy login, sites by short name."""

    def __init__(self):
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if path == "/api/login":
            body = request.read()
            return _ok([]) if PASSWORD.encode() in body else _err(400, "api.err.Invalid")
        if path == "/api/auth/login":
            return _err(401, "api.err.LoginRequired")
        if path == "/api/self/sites":
            return _ok(SITES)
        site = path.split("/")[3] if path.startswith("/api/s/") else None
        if site is not None and site not in {s["name"] for s in SITES}:
            return _err(401, "api.err.NoSiteContext")
        if path.endswith("/stat/device"):
            return _ok(DEVICES)
        if path.endswith("/stat/sta"):
            return _ok([])
        if path.endswith("/stat/health"):
            return _ok(HEALTH_NO_GATEWAY)
        if path.endswith("/stat/event"):
            return _err(404, "api.err.NotFound")  # gone in Network 10
        if path.endswith("/stat/report/archive.speedtest"):
            return _ok([])
        if path.endswith("/speedtest"):
            return httpx.Response(200, json={"data": []})
        return _err(404, "api.err.NotFound")


@pytest.fixture
def controller(monkeypatch):
    fake = Controller()

    def factory(**kwargs):
        kwargs.pop("verify", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(fake), **kwargs)

    monkeypatch.setattr(unifi, "safe_async_client", factory)

    async def noop(ip):
        return None

    monkeypatch.setattr(unifi, "reverse_lookup", noop)
    return fake


def _integration(**config) -> UnifiIntegration:
    return UnifiIntegration(config={"host": BASE, "username": "admin", "password": PASSWORD,
                                    "verify_ssl": False, **config})


async def test_site_without_gateway_has_no_wan_and_no_wan_alert(controller):
    inst = _integration()
    res = await inst.collect()

    assert res.success, res.error
    assert res.data["wan"] == {}
    assert res.data["unavailable"] == []
    assert res.data["totals"]["devices"] == 2
    assert [(a.severity, a.title, a.entity) for a in inst.parse_alerts(res.data)] == [
        ("critical", "Device disconnected", "device: 02:00:00:00:00:02"),
    ]


async def test_the_removed_event_list_is_not_requested(controller):
    await _integration().collect()
    assert not any(p.endswith("/stat/event") for p in controller.paths)


def test_unknown_wan_with_a_gateway_is_not_an_outage():
    inst = _integration()
    assert inst.parse_alerts({"wan": {"status": "unknown"}, "devices": []}) == []
    assert [a.title for a in inst.parse_alerts({"wan": {"status": "error"}, "devices": []})] == ["WAN down"]


def test_wan_with_a_gateway_is_kept():
    health = [{"subsystem": "wan", "num_gw": 1, "status": "ok", "wan_ip": "203.0.113.45",
               "latency_average": 9}]
    assert parse_unifi_data([], [], health)["wan"]["status"] == "ok"


async def test_wrong_password_is_named(controller):
    res = await _integration(password="wrong").collect()

    assert not res.success
    assert res.error == "The controller refused the login (HTTP 400 api.err.Invalid)."
    assert "rejected the login" in explain_failure(res.error)


async def test_unifi_os_switch_on_a_network_application_is_named(controller):
    res = await _integration(is_udm=True).collect()

    assert not res.success
    assert "not a UniFi OS console" in res.error
    assert 'turn off "UniFi OS (UDM/UDR)"' in res.error
    # Not the generic "check the password" hint: the password is right.
    assert explain_failure(res.error) == res.error


async def test_unknown_site_names_the_sites_this_user_can_open(controller):
    res = await _integration(site="Branch office").collect()

    assert not res.success
    assert res.error.startswith("Site 'Branch office' not found on this controller.")
    assert "default (Default), x7k2pq1m (Branch office)" in res.error
    # No status code in the text: explain_failure would add "rejected the login".
    assert explain_failure(res.error) == res.error


async def test_site_by_short_name_works(controller):
    res = await _integration(site="x7k2pq1m").collect()
    assert res.success, res.error
