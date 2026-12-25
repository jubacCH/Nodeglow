"""A check type change that drops the plain tcp check takes its port along.

The host page's checks card PATCHes only ``check_type``. While a plain ``tcp``
check is there the port field is that check's; left behind, it would become
the port of the host's http/https check.
"""
import pytest

from tests.test_routers.conftest import make_client
from utils.ping import http_check_url, https_target


async def _seed(sf, check_type, port):
    from models.ping import PingHost

    async with sf() as db:
        host = PingHost(name="web", hostname="10.0.0.91", check_type=check_type, port=port)
        db.add(host)
        await db.commit()
        return host.id


async def _host(sf, host_id):
    from models.ping import PingHost

    async with sf() as db:
        return await db.get(PingHost, host_id)


@pytest.mark.parametrize("before,port,after,port_after", [
    # Checks card: remove the TCP 22 check.
    ("https,tcp", 22, "https", None),
    # Checks card: add TCP 3306, the plain tcp becomes tcp:22.
    ("https,tcp", 22, "https,tcp:22,tcp:3306", None),
    ("http,icmp,tcp", 22, "http,icmp", None),
    # The port is the web check's: nothing to take along.
    ("https", 8443, "https,tcp:22", 8443),
    ("https,tcp:22", 8443, "https", 8443),
    # A plain tcp stays: it keeps its port.
    ("https,tcp", 22, "https,icmp,tcp", 22),
    # No web check: the port still goes, or a web check added later takes it.
    ("icmp,tcp", 22, "icmp", None),
    ("icmp,tcp", 22, "icmp,tcp:22,tcp:3306", None),
    # No plain tcp before: the field is not a tcp check's, leave it.
    ("icmp", 8443, "icmp,https", 8443),
])
async def test_patch_check_type(before, port, after, port_after):
    async with make_client() as (client, sf):
        host_id = await _seed(sf, before, port)
        resp = await client.patch(f"/api/v1/hosts/{host_id}", json={"check_type": after})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert host.check_type == after
        assert host.port == port_after
        # The port the web checks use: none while a plain tcp check owns the field.
        web = None if "tcp" in after.split(",") else port_after
        if "https" in after:
            assert https_target(host) == ("10.0.0.91", web or 443)
        if "http" in after.split(","):
            assert http_check_url(host, "http") == (f"http://10.0.0.91:{web}" if web else "http://10.0.0.91")


async def test_patch_with_an_explicit_port_keeps_it():
    async with make_client() as (client, sf):
        host_id = await _seed(sf, "https,tcp", 22)
        resp = await client.patch(f"/api/v1/hosts/{host_id}", json={"check_type": "https", "port": 8443})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert (host.check_type, host.port) == ("https", 8443)


async def test_patch_logs_the_cleared_port():
    from sqlalchemy import select
    from models.audit import AuditLog

    async with make_client() as (client, sf):
        host_id = await _seed(sf, "https,tcp", 22)
        await client.patch(f"/api/v1/hosts/{host_id}", json={"check_type": "https"})
        async with sf() as db:
            log = (await db.execute(select(AuditLog).where(AuditLog.action == "host.update"))).scalars().one()
        assert '"port": {"from": 22, "to": null}' in log.details


async def test_bulk_check_type_takes_the_tcp_port_along():
    async with make_client() as (client, sf):
        dropped = await _seed(sf, "https,tcp", 22)
        own = await _seed(sf, "http", 8080)
        resp = await client.patch("/api/v1/hosts/bulk", json={
            "ids": [dropped, own], "updates": {"check_type": "https"}})
        assert resp.status_code == 200, resp.text
        assert (await _host(sf, dropped)).port is None
        assert (await _host(sf, own)).port == 8080


async def test_web_check_added_after_removing_the_tcp_check_keeps_its_default_port():
    # Checks card on a host without a web check: remove TCP 22, later enable HTTPS.
    async with make_client() as (client, sf):
        host_id = await _seed(sf, "icmp,tcp", 22)
        resp = await client.patch(f"/api/v1/hosts/{host_id}", json={"check_type": "icmp"})
        assert resp.status_code == 200, resp.text
        resp = await client.patch(f"/api/v1/hosts/{host_id}", json={"check_type": "icmp,https"})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert host.port is None
        assert http_check_url(host, "https") == "https://10.0.0.91"
        assert https_target(host) == ("10.0.0.91", 443)


async def test_bulk_check_type_without_a_web_check_takes_the_tcp_port_along():
    async with make_client() as (client, sf):
        dropped = await _seed(sf, "icmp,tcp", 22)
        own = await _seed(sf, "icmp", 8443)
        resp = await client.patch("/api/v1/hosts/bulk", json={
            "ids": [dropped, own], "updates": {"check_type": "icmp"}})
        assert resp.status_code == 200, resp.text
        assert (await _host(sf, dropped)).port is None
        assert (await _host(sf, own)).port == 8443


async def test_bulk_check_type_tcp_keeps_the_port():
    async with make_client() as (client, sf):
        host_id = await _seed(sf, "icmp,tcp", 22)
        resp = await client.patch("/api/v1/hosts/bulk", json={
            "ids": [host_id], "updates": {"check_type": "tcp"}})
        assert resp.status_code == 200, resp.text
        assert (await _host(sf, host_id)).port == 22
