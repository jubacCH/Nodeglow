"""OPNsense integration against the answers of a real OPNsense.

The answers were recorded from OPNsense 26.7 (nano image, amd64), trimmed to
the fields the collector reads; see the integration test matrix (#157). The
old collector read hostname, CPU, memory and uptime from
/api/core/system/status, which carries none of them, so all four were 0 and
the CPU and memory thresholds could never fire.
"""
from __future__ import annotations

import base64
import copy

import httpx
import pytest

from integrations import firewall
from integrations.firewall import FirewallIntegration
from services.integration_alerts import explain_failure

KEY, SECRET = "k" * 80, "s" * 80

INFO = {"name": "OPNsense.internal",
        "versions": ["OPNsense 26.7-amd64", "FreeBSD 15.1-RELEASE-p1", "OpenSSL 3.5.7"],
        "updates": "Click to check for updates."}
RESOURCES = {"memory": {"total": "2102894592", "total_frmt": "2005", "used": 489931377, "used_frmt": "467"}}
TIME = {"uptime": "00:13:43", "datetime": "Tue Dec 29 14:09:37 UTC 2026",
        "boottime": "Tue Dec 29 13:55:54 UTC 2026", "loadavg": "0.73, 0.63, 0.42"}
ACTIVITY = {"headers": [
    "last pid: 38772;  load averages:    0.75,    0.63,    0.42  up 0+00:13:46    14:09:40",
    "143 threads:   3 running, 123 sleeping, 17 waiting",
    "CPU:  0.6% user,  0.0% nice,  0.8% system,  0.0% interrupt, 98.6% idle",
    "Mem: 166M Active, 24M Inact, 288M Wired, 164M Buf, 1480M Free"], "details": []}
INTERFACES = {"total": 5, "rowCount": 5, "current": 1, "rows": [
    {"device": "em0", "media": "1000baseT <full-duplex>", "status": "up", "identifier": "lan",
     "description": "LAN", "enabled": True, "link_type": "static", "addr4": "192.168.1.1/24", "addr6": "",
     "config": {"enable": "1", "if": "em0", "ipaddr": "192.168.1.1", "identifier": "lan"}},
    {"device": "em1", "media": "1000baseT <full-duplex>", "status": "up", "identifier": "wan",
     "description": "WAN", "enabled": True, "link_type": "dhcp", "addr4": "10.0.2.15/24",
     "addr6": "fec0::5054:ff:fe12:3457/64", "config": {"enable": "1", "if": "em1", "identifier": "wan"}},
    {"device": "lo0", "status": "up", "identifier": "lo0", "description": "Loopback", "enabled": True,
     "addr4": "127.0.0.1/8", "config": {"internal_dynamic": "1", "descr": "Loopback", "if": "lo0"}},
    {"device": "enc0", "status": "down", "identifier": "", "description": "Unassigned Interface"},
    {"device": "pflog0", "status": "down", "identifier": "", "description": "Unassigned Interface"},
]}
GATEWAYS = {"items": [
    {"name": "WAN_DHCP6", "address": "fe80::2", "status": "none", "loss": "~", "delay": "~", "stddev": "~",
     "monitor": "~", "status_translated": "Online"},
    {"name": "WAN_DHCP", "address": "10.0.2.2", "status": "none", "loss": "~", "delay": "~", "stddev": "~",
     "monitor": "~", "status_translated": "Online"}], "status": "ok"}
AUTH_FAILED = {"status": 401, "message": "Authentication Failed"}

ANSWERS = {
    "/api/diagnostics/system/system_information": INFO,
    "/api/diagnostics/system/system_resources": RESOURCES,
    "/api/diagnostics/system/system_time": TIME,
    "/api/diagnostics/activity/get_activity": ACTIVITY,
    "/api/interfaces/overview/interfaces_info": INTERFACES,
    "/api/routes/gateway/status": GATEWAYS,
}


class FakeOPNsense:
    def __init__(self, answers: dict | None = None, denied: tuple[str, ...] = ()):
        self.answers = answers or ANSWERS
        self.denied = denied
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        good = "Basic " + base64.b64encode(f"{KEY}:{SECRET}".encode()).decode()
        if request.headers.get("authorization") != good:
            return httpx.Response(401, json=AUTH_FAILED)
        if request.url.path in self.denied:
            return httpx.Response(403, json={"status": 403, "message": "Forbidden"})
        if request.url.path not in self.answers:
            return httpx.Response(404, json={"errorMessage": "Endpoint not found"})
        return httpx.Response(200, json=self.answers[request.url.path])


@pytest.fixture
def serve(monkeypatch):
    def install(fake):
        def factory(**kwargs):
            kwargs.pop("verify", None)
            return httpx.AsyncClient(transport=httpx.MockTransport(fake), **kwargs)
        monkeypatch.setattr(firewall, "safe_async_client", factory)
        return fake
    return install


def _integration(secret: str = SECRET) -> FirewallIntegration:
    return FirewallIntegration(config={"host": "https://fw.lab.test", "fw_type": "opnsense",
                                       "api_key": KEY, "api_secret": secret, "verify_ssl": False})


async def test_collects_system_values(serve):
    serve(FakeOPNsense())
    result = await _integration().collect()
    assert result.success, result.error
    d = result.data
    assert d["version"] == "26.7"
    assert d["hostname"] == "OPNsense.internal"
    assert d["mem_pct"] == 23.3  # 489931377 / 2102894592
    assert d["cpu_pct"] == 1.4   # 100 - 98.6 % idle
    assert d["uptime_s"] == 13 * 60 + 43
    assert d["unreadable"] == []


async def test_lists_assigned_interfaces_and_gateways(serve):
    serve(FakeOPNsense())
    d = (await _integration().collect()).data
    assert [i["name"] for i in d["interfaces"]] == ["LAN (em0)", "WAN (em1)"]
    assert d["interfaces"][1]["ipaddr"] == "10.0.2.15/24"
    assert d["interfaces"][1]["media"] == "1000baseT <full-duplex>"
    assert [(g["name"], g["status"], g["loss"]) for g in d["gateways"]] == [
        ("WAN_DHCP6", "none", None), ("WAN_DHCP", "none", None)]
    assert _integration().parse_alerts(d) == []


async def test_does_not_download_the_package_list(serve):
    # /api/core/firmware/info lists every package in the repository (~1 MB).
    fake = serve(FakeOPNsense())
    await _integration().collect()
    assert "/api/core/firmware/info" not in fake.paths


async def test_cpu_threshold_can_fire(serve):
    answers = copy.deepcopy(ANSWERS)
    answers["/api/diagnostics/activity/get_activity"]["headers"][2] = (
        "CPU: 80.1% user,  0.0% nice, 15.2% system,  0.3% interrupt,  4.4% idle")
    serve(FakeOPNsense(answers))
    d = (await _integration().collect()).data
    assert d["cpu_pct"] == 95.6
    assert [a.title for a in _integration().parse_alerts(d)] == ["Firewall CPU high"]


async def test_interface_down_and_gateway_down_alert(serve):
    answers = copy.deepcopy(ANSWERS)
    answers["/api/interfaces/overview/interfaces_info"]["rows"][1]["status"] = "down"
    answers["/api/routes/gateway/status"]["items"][1].update(
        status="down", loss="100.0 %", delay="0.0 ms", status_translated="Offline")
    answers["/api/routes/gateway/status"]["items"][0].update(
        status="loss", loss="25.0 %", delay="3.1 ms", status_translated="Packetloss")
    serve(FakeOPNsense(answers))
    d = (await _integration().collect()).data
    got = {(a.severity, a.title, a.entity) for a in _integration().parse_alerts(d)}
    assert got == {
        ("warning", "Firewall interface down", "interface: WAN (em1)"),
        ("critical", "Firewall gateway down", "gateway: WAN_DHCP"),
        ("warning", "Firewall gateway degraded", "gateway: WAN_DHCP6"),
    }


async def test_wan_without_carrier_alerts_and_its_dhcp_gateway_vanishes(serve):
    # Recorded with the WAN link cut (QEMU set_link off): OPNsense reports
    # "no carrier", drops the DHCP gateway and keeps the v6 one without address.
    answers = copy.deepcopy(ANSWERS)
    wan = answers["/api/interfaces/overview/interfaces_info"]["rows"][1]
    wan.update(status="no carrier", media="Ethernet autoselect", addr4="", addr6="")
    answers["/api/routes/gateway/status"]["items"] = [
        {"name": "WAN_DHCP6", "address": "~", "status": "none", "loss": "~", "delay": "~", "stddev": "~",
         "monitor": "~", "status_translated": "Online"}]
    serve(FakeOPNsense(answers))
    d = (await _integration().collect()).data
    assert d["gateways"][0]["address"] == ""
    assert [(a.title, a.detail) for a in _integration().parse_alerts(d)] == [
        ("Firewall interface down", "WAN (em1): no carrier")]


async def test_disabled_interface_and_forced_down_gateway_do_not_alert(serve):
    answers = copy.deepcopy(ANSWERS)
    answers["/api/interfaces/overview/interfaces_info"]["rows"][1].update(status="down", enabled=False)
    answers["/api/routes/gateway/status"]["items"][1]["status"] = "force_down"
    serve(FakeOPNsense(answers))
    d = (await _integration().collect()).data
    assert _integration().parse_alerts(d) == []


async def test_wrong_secret_is_named(serve):
    serve(FakeOPNsense())
    result = await _integration(secret="wrong").collect()
    assert not result.success
    assert "did not accept the API key and secret (401" in result.error
    assert "fw.lab.test" not in result.error
    # The text the operator sees: no "No connection" hint for a wrong secret.
    assert "No connection" not in explain_failure(result.error)


async def test_section_the_key_may_not_read_is_reported_not_zero(serve):
    serve(FakeOPNsense(denied=("/api/diagnostics/activity/get_activity", "/api/routes/gateway/status")))
    result = await _integration().collect()
    assert result.success
    d = result.data
    assert d["cpu_pct"] is None
    assert d["gateways"] == []
    assert d["unreadable"] == ["activity", "gateways"]
    alerts = _integration().parse_alerts(d)
    assert [a.title for a in alerts] == ["Firewall data not readable"]
    assert "activity, gateways" in alerts[0].detail
    assert "Diagnostics: System Activity, System: Gateways" in alerts[0].detail


async def test_key_without_dashboard_privilege_names_it(serve):
    serve(FakeOPNsense(denied=("/api/diagnostics/system/system_information",)))
    result = await _integration().collect()
    assert not result.success
    assert "(403)" in result.error and '"Lobby: Dashboard"' in result.error


async def test_uses_the_spellings_privileges_match(serve):
    # OPNsense matches privileges against snake_case paths: a non-admin key
    # with "Lobby: Dashboard" gets 403 for systemInformation but 200 for
    # system_information (checked against 26.7).
    fake = serve(FakeOPNsense())
    await _integration().collect()
    assert all(p == p.lower() for p in fake.paths), fake.paths


async def test_web_page_instead_of_api_is_named(serve):
    serve(lambda request: httpx.Response(200, text="<html>login</html>"))
    result = await _integration().collect()
    assert not result.success
    assert "no JSON" in result.error


def test_uptime_with_days():
    raw = {"info": INFO, "time": {"uptime": "3 days, 04:05:06"}}
    assert firewall.parse_opnsense_data(raw)["uptime_s"] == 3 * 86400 + 4 * 3600 + 5 * 60 + 6
