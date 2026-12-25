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


@pytest.mark.parametrize("before,port,after", [
    # Checks card turns on HTTP next to an HTTPS check on 8006: 8006 would go
    # to http and the https check and its certificate would move to 443.
    ("https", 8006, "http,https"),
    ("https,icmp", 9443, "http,https,icmp"),
    # The other way: an http check on 8443 would hand its port to https.
    ("http", 8443, "http,https"),
    # A plain tcp would take the web check's port.
    ("http", 8080, "http,tcp"),
])
async def test_patch_that_would_move_a_web_check_is_refused(before, port, after):
    async with make_client() as (client, sf):
        host_id = await _seed(sf, before, port)
        resp = await client.patch(f"/api/v1/hosts/{host_id}", json={"check_type": after})
        assert resp.status_code == 409, resp.text
        assert f"from port {port}" in resp.json()["detail"]
        host = await _host(sf, host_id)
        assert (host.check_type, host.port) == (before, port)
        if "https" in before:
            assert http_check_url(host, "https") == f"https://10.0.0.91:{port}"
            assert https_target(host) == ("10.0.0.91", port)
        else:
            assert http_check_url(host, "http") == f"http://10.0.0.91:{port}"


async def test_patch_refused_with_the_same_port_in_the_body():
    async with make_client() as (client, sf):
        host_id = await _seed(sf, "https", 8006)
        resp = await client.patch(f"/api/v1/hosts/{host_id}",
                                  json={"check_type": "http,https", "port": 8006})
        assert resp.status_code == 409, resp.text
        assert ((await _host(sf, host_id)).check_type) == "https"


@pytest.mark.parametrize("before,port", [
    # The added check does not take the port: nothing moves.
    ("https", 8443),
    ("http", 8080),
    ("https", None),
])
async def test_second_web_check_that_moves_nothing_is_allowed(before, port):
    async with make_client() as (client, sf):
        host_id = await _seed(sf, before, port)
        resp = await client.patch(f"/api/v1/hosts/{host_id}", json={"check_type": "http,https"})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        scheme = before
        default = 443 if scheme == "https" else 80
        assert (http_check_url(host, scheme) ==
                f"{scheme}://10.0.0.91" + (f":{port}" if port and port != default else ""))


@pytest.mark.parametrize("port,removed,kept", [
    # The removed check had the port: it goes with it, the other stays put.
    (8006, "http", "https"),
    (8443, "https", "http"),
])
async def test_removing_the_web_check_that_had_the_port_keeps_the_other(port, removed, kept):
    async with make_client() as (client, sf):
        host_id = await _seed(sf, "http,https", port)
        resp = await client.patch(f"/api/v1/hosts/{host_id}", json={"check_type": kept})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert host.port is None
        assert http_check_url(host, kept) == f"{kept}://10.0.0.91"


async def test_removing_the_web_check_without_the_port_keeps_it():
    async with make_client() as (client, sf):
        host_id = await _seed(sf, "http,https", 8006)
        resp = await client.patch(f"/api/v1/hosts/{host_id}", json={"check_type": "http"})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert host.port == 8006
        assert http_check_url(host, "http") == "http://10.0.0.91:8006"


async def test_patch_with_a_new_port_is_the_operators_choice():
    async with make_client() as (client, sf):
        host_id = await _seed(sf, "https", 8006)
        resp = await client.patch(f"/api/v1/hosts/{host_id}",
                                  json={"check_type": "http,https", "port": 8080})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert (host.check_type, host.port) == ("http,https", 8080)


async def test_bulk_to_one_web_check_keeps_it_on_its_port():
    async with make_client() as (client, sf):
        http_had_it = await _seed(sf, "http,https", 8006)
        https_had_it = await _seed(sf, "http,https", 8443)
        resp = await client.patch("/api/v1/hosts/bulk", json={
            "ids": [http_had_it, https_had_it], "updates": {"check_type": "https"}})
        assert resp.status_code == 200, resp.text
        assert https_target(await _host(sf, http_had_it)) == ("10.0.0.91", 443)
        assert https_target(await _host(sf, https_had_it)) == ("10.0.0.91", 8443)
