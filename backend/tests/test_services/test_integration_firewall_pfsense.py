"""pfSense integration against the answers of a real pfSense.

Recorded from pfSense CE 2.7.2 with the REST API package v2.4.3 (/api/v2) and
v1.9.1 (/api/v1), trimmed to the fields the collector reads; see the
integration test matrix (#157). The old collector called /api/v1/system/info,
which no version of the package has, so every pfSense collection failed.
"""
from __future__ import annotations

import copy

import httpx
import pytest

from integrations import firewall
from integrations.firewall import FirewallIntegration
from services.integration_alerts import explain_failure

V2 = {
    "/api/v2/status/system": {"code": 200, "status": "ok", "data": {
        "platform": "QEMU Guest", "uptime": "00 Hour 09 Minutes 02 Seconds", "cpu_count": 2,
        "cpu_usage": 42.5, "cpu_load_avg": [0.85, 1.09, 0.65], "mem_usage": 16, "swap_usage": 0,
        "disk_usage": 24}},
    "/api/v2/system/version": {"code": 200, "status": "ok", "data": {
        "version": "2.7.2-RELEASE", "base": "2.7.2", "patch": "0", "buildtime": "20231206-2010"}},
    "/api/v2/system/hostname": {"code": 200, "status": "ok", "data": {
        "hostname": "pfSense", "domain": "home.arpa"}},
    "/api/v2/status/interfaces": {"code": 200, "status": "ok", "data": [
        {"id": 0, "name": "wan", "descr": "WAN", "hwif": "em0", "enable": False, "status": "up",
         "ipaddr": "10.0.2.15", "ipaddrv6": "fec0::5054:ff:fe00:1", "media": "1000baseT <full-duplex>"},
        {"id": 1, "name": "lan", "descr": "LAN", "hwif": "em1", "enable": False, "status": "up",
         "ipaddr": "192.168.1.1", "ipaddrv6": None, "media": "1000baseT <full-duplex>"}]},
    "/api/v2/status/gateways": {"code": 200, "status": "ok", "data": [
        {"id": 0, "name": "WAN_DHCP6", "srcip": "fe80::5054:ff:fe00:1%em0", "monitorip": "fe80::2%em0",
         "delay": 3.059, "stddev": 10.037, "loss": 0, "status": "online", "substatus": "none"},
        {"id": 1, "name": "WAN_DHCP", "srcip": "10.0.2.15", "monitorip": "10.0.2.2", "delay": 2.364,
         "stddev": 6.73, "loss": 0, "status": "online", "substatus": "none"}]},
    "/api/v2/interfaces": {"code": 200, "status": "ok", "data": [
        {"id": "wan", "if": "em0", "enable": True, "descr": "WAN", "typev4": "dhcp"},
        {"id": "lan", "if": "em1", "enable": True, "descr": "LAN", "typev4": "static"}]},
}

V1 = {
    "/api/v1/status/system/": {"status": "ok", "code": 200, "return": 0, "data": {
        "system_platform": "QEMU Guest", "load_avg": [1.89, 1.18, 0.56], "cpu_count": 2,
        "mbuf_usage": 0, "mem_usage": 0.15, "swap_usage": 0, "disk_usage": 0.24}},
    "/api/v1/system/version/": {"status": "ok", "code": 200, "return": 0, "data": {
        "version": "2.7.2-RELEASE", "base": "2.7", "patch": "0", "buildtime": "20231206-2010"}},
    "/api/v1/system/hostname/": {"status": "ok", "code": 200, "return": 0, "data": {
        "hostname": "pfSense", "domain": "home.arpa"}},
    "/api/v1/status/interface/": {"status": "ok", "code": 200, "return": 0, "data": [
        {"name": "wan", "descr": "WAN", "hwif": "em0", "enable": True, "if": "em0", "status": "up",
         "ipaddr": "10.0.2.15", "media": "1000baseT <full-duplex>"}]},
    "/api/v1/status/gateway/": {"status": "ok", "code": 200, "return": 0, "data": [
        {"monitorip": "10.0.2.2", "srcip": "10.0.2.15", "name": "WAN_DHCP", "delay": 4.206,
         "stddev": 7.981, "loss": 0, "status": "online", "substatus": "none"}]},
}

UNAUTHORIZED = {"code": 401, "status": "unauthorized", "response_id": "AUTH_AUTHENTICATION_FAILED",
                "message": "Authentication failed.", "data": []}


class FakePfsense:
    def __init__(self, answers: dict, status: dict | None = None):
        self.answers = copy.deepcopy(answers)
        self.status = status or {}
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if path in self.status:
            return httpx.Response(self.status[path], json=UNAUTHORIZED)
        if path in self.answers:
            return httpx.Response(200, json=self.answers[path])
        return httpx.Response(404, text="<html>404 Not Found</html>")


@pytest.fixture
def serve(monkeypatch):
    def install(fake):
        def factory(**kwargs):
            kwargs.pop("verify", None)
            return httpx.AsyncClient(transport=httpx.MockTransport(fake), **kwargs)
        monkeypatch.setattr(firewall, "safe_async_client", factory)
        return fake
    return install


def _integration() -> FirewallIntegration:
    return FirewallIntegration(config={"host": "https://pfsense.example", "fw_type": "pfsense",
                                       "api_key": "admin", "api_secret": "pfsense", "verify_ssl": False})


async def test_v2_collects_system_interfaces_and_gateways(serve):
    serve(FakePfsense(V2))
    result = await _integration().collect()
    assert result.success, result.error
    d = result.data
    assert d["api"] == "v2"
    assert d["version"] == "2.7.2-RELEASE"
    assert d["hostname"] == "pfSense.home.arpa"
    assert d["cpu_pct"] == 42.5
    assert d["mem_pct"] == 16
    assert d["uptime_s"] == 9 * 60 + 2
    # v2.4.3 status reports enable=false for enabled interfaces; the
    # configuration says they are enabled, so they must still alert.
    assert [(i["name"], i["status"], i["enabled"]) for i in d["interfaces"]] == [
        ("WAN (em0)", "up", True), ("LAN (em1)", "up", True)]
    assert [(g["name"], g["status"], g["address"]) for g in d["gateways"]] == [
        ("WAN_DHCP6", "none", "fe80::2%em0"), ("WAN_DHCP", "none", "10.0.2.2")]
    assert d["unreadable"] == []
    assert _integration().parse_alerts(d) == []


async def test_v1_is_read_when_v2_is_missing(serve):
    fake = serve(FakePfsense(V1))
    result = await _integration().collect()
    assert result.success, result.error
    d = result.data
    assert d["api"] == "v1"
    assert d["mem_pct"] == 15.0          # v1 sends a fraction
    assert d["cpu_pct"] is None           # v1 has no CPU usage: unknown, not 0
    assert d["uptime_s"] is None
    assert d["interfaces"][0]["name"] == "WAN (em0)"
    assert d["gateways"][0]["status"] == "none"
    # v1 endpoints are directories; without the slash nginx redirects to port 443.
    assert all(p.endswith("/") for p in fake.paths if p.startswith("/api/v1"))


async def test_no_rest_api_package_is_named(serve):
    serve(FakePfsense({}))
    result = await _integration().collect()
    assert not result.success
    assert "REST API package" in result.error


async def test_wrong_password_is_named(serve):
    serve(FakePfsense(V2, status={"/api/v2/status/system": 401}))
    result = await _integration().collect()
    assert not result.success
    assert "user name or password" in result.error and "401" in result.error
    # The text the operator sees: no "No connection" hint for a wrong password.
    assert "No connection" not in explain_failure(result.error)


async def test_unreadable_section_is_listed_and_alerts(serve):
    serve(FakePfsense(V2, status={"/api/v2/status/gateways": 403}))
    integ = _integration()
    result = await integ.collect()
    assert result.success, result.error
    assert result.data["unreadable"] == ["gateways"]
    alerts = integ.parse_alerts(result.data)
    assert [a.title for a in alerts] == ["Firewall data not readable"]
    assert alerts[0].detail.startswith("pfSense refused")
    # The REST API package names its privileges after the endpoint.
    assert result.data["missing_privileges"] == ["api-v2-status-gateways-get"]
    assert "api-v2-status-gateways-get" in alerts[0].detail


async def test_forbidden_probe_names_the_privilege(serve):
    serve(FakePfsense(V2, status={"/api/v2/status/system": 403}))
    result = await _integration().collect()
    assert not result.success
    assert "api-v2-status-system-get" in result.error


async def test_lost_link_and_down_gateway_alert(serve):
    answers = copy.deepcopy(V2)
    answers["/api/v2/status/interfaces"]["data"][0]["status"] = "no carrier"
    answers["/api/v2/status/gateways"]["data"][1].update(status="down", loss=100)
    answers["/api/v2/status/gateways"]["data"][0].update(status="highdelay", delay=812.0)
    serve(FakePfsense(answers))
    integ = _integration()
    result = await integ.collect()
    alerts = {(a.severity, a.title, a.entity) for a in integ.parse_alerts(result.data)}
    assert alerts == {
        ("warning", "Firewall interface down", "interface: WAN (em0)"),
        ("critical", "Firewall gateway down", "gateway: WAN_DHCP"),
        ("warning", "Firewall gateway degraded", "gateway: WAN_DHCP6"),
    }


def _with_disabled_opt1(answers: dict, status: str) -> dict:
    """An assigned but disabled spare port: pfSense still lists it, without link."""
    answers = copy.deepcopy(answers)
    answers["/api/v2/status/interfaces"]["data"].append(
        {"id": 2, "name": "opt1", "descr": "OPT1", "hwif": "em2", "enable": False, "status": status,
         "ipaddr": None, "ipaddrv6": None, "media": ""})
    answers["/api/v2/interfaces"]["data"].append(
        {"id": "opt1", "if": "em2", "enable": False, "descr": "OPT1", "typev4": "none"})
    return answers


@pytest.mark.parametrize("status", ["down", "no carrier"])
async def test_disabled_interface_does_not_alert(serve, status):
    serve(FakePfsense(_with_disabled_opt1(V2, status)))
    integ = _integration()
    result = await integ.collect()
    assert result.success, result.error
    opt1 = result.data["interfaces"][2]
    assert (opt1["name"], opt1["status"], opt1["enabled"]) == ("OPT1 (em2)", status, False)
    assert integ.parse_alerts(result.data) == []


async def test_enabled_interface_without_link_alerts_next_to_a_disabled_one(serve):
    answers = _with_disabled_opt1(V2, "no carrier")
    answers["/api/v2/status/interfaces"]["data"][1]["status"] = "no carrier"
    serve(FakePfsense(answers))
    integ = _integration()
    result = await integ.collect()
    assert [a.entity for a in integ.parse_alerts(result.data)] == ["interface: LAN (em1)"]


async def test_unreadable_interface_config_names_the_privilege(serve):
    # Without the configuration an interface counts as enabled; the operator
    # is told which privilege is missing.
    serve(FakePfsense(V2, status={"/api/v2/interfaces": 403}))
    integ = _integration()
    result = await integ.collect()
    assert result.success, result.error
    assert result.data["unreadable"] == ["interface_config"]
    assert result.data["missing_privileges"] == ["api-v2-interfaces-get"]
    assert all(i["enabled"] for i in result.data["interfaces"])
    assert [a.title for a in integ.parse_alerts(result.data)] == ["Firewall data not readable"]


async def test_v1_disabled_interface_does_not_alert(serve):
    answers = copy.deepcopy(V1)
    answers["/api/v1/status/interface/"]["data"].append(
        {"name": "opt1", "descr": "OPT1", "hwif": "em2", "enable": False, "if": "em2", "status": "no carrier",
         "ipaddr": None, "media": ""})
    serve(FakePfsense(answers))
    integ = _integration()
    result = await integ.collect()
    assert [i["enabled"] for i in result.data["interfaces"]] == [True, False]
    assert integ.parse_alerts(result.data) == []


def test_privilege_names_follow_the_package():
    # Endpoint.inc: slashes and underscores become hyphens.
    assert firewall.pfsense_privilege("/api/v2/status/interfaces") == "api-v2-status-interfaces-get"
    assert firewall.pfsense_privilege("/api/v2/status/carp_status") == "api-v2-status-carp-status-get"
    assert firewall.pfsense_privilege("/api/v1/status/system/") is None


async def test_timeout_is_named(serve):
    def slow(request):
        raise httpx.ConnectTimeout("")
    serve(slow)
    result = await _integration().collect()
    assert not result.success
    assert "timed out" in result.error


@pytest.mark.parametrize("raw,seconds", [
    ("00 Hour 09 Minutes 02 Seconds", 542),
    ("1 Day 02 Hours 03 Minutes 04 Seconds", 93784),
    ("3 Days 00 Hours 00 Minutes 00 Seconds", 259200),
    ("", None), (None, None), ("soon", None),
])
def test_pfsense_uptime(raw, seconds):
    assert firewall._pfsense_uptime(raw) == seconds
