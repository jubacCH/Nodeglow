"""Monitoring a discovered port must not take the port of a host's web check."""
import pytest

from tests.test_routers.conftest import make_client


async def _seed(sf, check_type, port, dp_port):
    from models.discovered_port import DiscoveredPort
    from models.ping import PingHost

    async with sf() as db:
        host = PingHost(name="web", hostname="10.0.0.90", check_type=check_type, port=port)
        db.add(host)
        await db.flush()
        dp = DiscoveredPort(host_id=host.id, port=dp_port)
        db.add(dp)
        await db.commit()
        return host.id, dp.id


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
        assert (await _host(sf, host_id)).check_type == unmonitored
