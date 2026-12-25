"""Monitoring a discovered port must not take the port of a host's web check."""
import pytest

from tests.test_routers.conftest import make_client
from utils.ping import http_check_url, https_target


async def _seed(sf, check_type, port, dp_port, *more_ports):
    from models.discovered_port import DiscoveredPort
    from models.ping import PingHost

    async with sf() as db:
        host = PingHost(name="web", hostname="10.0.0.90", check_type=check_type, port=port)
        db.add(host)
        await db.flush()
        dps = [DiscoveredPort(host_id=host.id, port=p) for p in (dp_port, *more_ports)]
        db.add_all(dps)
        await db.commit()
        if more_ports:
            return host.id, [d.id for d in dps]
        return host.id, dps[0].id


async def _host(sf, host_id):
    from models.ping import PingHost

    async with sf() as db:
        return await db.get(PingHost, host_id)


@pytest.mark.parametrize("check_type,port,dp_port,monitored,unmonitored", [
    # A web check with its own port keeps it; the new TCP check names its port.
    ("http", 8080, 22, "http,tcp:22", "http"),
    ("https,icmp", 8443, 8443, "https,icmp,tcp:8443", "https,icmp"),
    # Without a web port the 2.0.0 behaviour stays: plain tcp, port filled in.
    ("icmp", None, 22, "icmp,tcp", "icmp"),
    ("https", None, 22, "https,tcp", "https"),
])
async def test_monitor_discovered_port(check_type, port, dp_port, monitored, unmonitored):
    async with make_client() as (client, sf):
        host_id, dp_id = await _seed(sf, check_type, port, dp_port)
        url = f"/hosts/api/{host_id}/discovered-ports/{dp_id}"

        resp = await client.patch(url, json={"action": "monitor_port"})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert host.check_type == monitored
        assert host.port == (port or dp_port)

        resp = await client.patch(url, json={"action": "unmonitor_port"})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert host.check_type == unmonitored
        # Unmonitoring gives the web check back the port it had before.
        assert host.port == port
        if "https" in check_type:
            assert http_check_url(host, "https") == (
                f"https://10.0.0.90:{port}" if port else "https://10.0.0.90")
            assert https_target(host) == ("10.0.0.90", port or 443)


async def test_port_left_on_a_host_without_web_check_goes_to_a_plain_tcp():
    # A port in the field of an icmp-only host (e.g. a 2.0.0 leftover) is no
    # web port: monitoring that port adds a plain tcp that owns the field, so
    # an https check added later ("monitor SSL") stays on 443.
    async with make_client() as (client, sf):
        host_id, dp_id = await _seed(sf, "icmp", 22, 22)
        resp = await client.patch(f"/hosts/api/{host_id}/discovered-ports/{dp_id}",
                                  json={"action": "monitor_port"})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert (host.check_type, host.port) == ("icmp,tcp", 22)
        host.check_type = "https,icmp,tcp"
        assert http_check_url(host, "https") == "https://10.0.0.90"
        assert https_target(host) == ("10.0.0.90", 443)


async def test_second_port_next_to_plain_tcp_gets_its_own_check():
    """A plain tcp check on 22 keeps its port; port 80 is checked as tcp:80,
    and unmonitoring either one leaves the other in place."""
    async with make_client() as (client, sf):
        host_id, (dp22, dp80) = await _seed(sf, "https", None, 22, 80)
        base = f"/hosts/api/{host_id}/discovered-ports"

        for dp in (dp22, dp80):
            resp = await client.patch(f"{base}/{dp}", json={"action": "monitor_port"})
            assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert (host.check_type, host.port) == ("https,tcp,tcp:80", 22)

        resp = await client.patch(f"{base}/{dp80}", json={"action": "unmonitor_port"})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert (host.check_type, host.port) == ("https,tcp", 22)
        assert http_check_url(host, "https") == "https://10.0.0.90"

        resp = await client.patch(f"{base}/{dp22}", json={"action": "unmonitor_port"})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert (host.check_type, host.port) == ("https", None)
        assert http_check_url(host, "https") == "https://10.0.0.90"


@pytest.mark.parametrize("check_type,port,expected", [
    ("https", None, ("10.0.0.90", 443)),
    ("https", 8443, ("10.0.0.90", 8443)),
    # The port belongs to the plain tcp check; the certificate is on 443.
    ("https,icmp,tcp", 22, ("10.0.0.90", 443)),
    # The port belongs to the http check; the certificate is on 443.
    ("http,https", 8080, ("10.0.0.90", 443)),
])
@pytest.mark.parametrize("method,path", [
    ("get", "/api/ssl/detail/{id}"),
    ("post", "/api/ssl/refresh/{id}"),
])
async def test_ssl_views_read_the_https_checks_port(monkeypatch, check_type, port, expected, method, path):
    """The certificate detail and refresh read the same host and port as the
    https check and the expiry job."""
    import routers.ssl_monitor as ssl_monitor

    seen = []

    async def fake_info(hostname, port=443):
        seen.append((hostname, port))
        return {"ok": False, "error": "test"}

    monkeypatch.setattr(ssl_monitor, "_get_ssl_info", fake_info)
    async with make_client() as (client, sf):
        host_id, _ = await _seed(sf, check_type, port, 22)
        resp = await getattr(client, method)(path.format(id=host_id))
        assert resp.status_code == 200, resp.text
    assert seen == [expected]


async def test_monitor_ssl_after_removing_the_tcp_check_uses_443():
    """Checks card removes TCP 22 from a host without a web check, then
    "Monitor SSL" adds https: the certificate and the check stay on 443."""
    async with make_client() as (client, sf):
        host_id, dp_id = await _seed(sf, "icmp,tcp", 22, 443)
        resp = await client.patch(f"/api/v1/hosts/{host_id}", json={"check_type": "icmp"})
        assert resp.status_code == 200, resp.text
        resp = await client.patch(f"/hosts/api/{host_id}/discovered-ports/{dp_id}",
                                  json={"action": "monitor_ssl"})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert (host.check_type, host.port) == ("https,icmp", None)
        assert http_check_url(host, "https") == "https://10.0.0.90"
        assert https_target(host) == ("10.0.0.90", 443)


async def test_monitor_ssl_next_to_an_http_port_uses_443():
    """An http check on 8080 gets an https check from "Monitor SSL" on 443:
    the http check stays on 8080, the https check and certificate use 443."""
    async with make_client() as (client, sf):
        host_id, dp_id = await _seed(sf, "http", 8080, 443)
        resp = await client.patch(f"/hosts/api/{host_id}/discovered-ports/{dp_id}",
                                  json={"action": "monitor_ssl"})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert (host.check_type, host.port) == ("http,https", 8080)
        assert http_check_url(host, "http") == "http://10.0.0.90:8080"
        assert http_check_url(host, "https") == "https://10.0.0.90"
        assert https_target(host) == ("10.0.0.90", 443)


async def test_monitor_ssl_next_to_an_http_check_on_8443_is_refused():
    """The https check would take 8443 and move the http check to 80."""
    async with make_client() as (client, sf):
        host_id, dp_id = await _seed(sf, "http", 8443, 8443)
        resp = await client.patch(f"/hosts/api/{host_id}/discovered-ports/{dp_id}",
                                  json={"action": "monitor_ssl"})
        assert resp.status_code == 409, resp.text
        assert "HTTP check from port 8443" in resp.json()["error"]
        host = await _host(sf, host_id)
        assert (host.check_type, host.port) == ("http", 8443)


async def test_unmonitor_ssl_that_had_the_port_leaves_http_on_its_default():
    async with make_client() as (client, sf):
        host_id, dp_id = await _seed(sf, "http,https", 8443, 8443)
        resp = await client.patch(f"/hosts/api/{host_id}/discovered-ports/{dp_id}",
                                  json={"action": "unmonitor_ssl"})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert (host.check_type, host.port) == ("http", None)
        assert http_check_url(host, "http") == "http://10.0.0.90"
