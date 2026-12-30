"""Editing a host's "Hostname or IP" changes the address its checks use.

Network checks ping ``ip_address`` first and ``hostname`` only without one.
The host form edits ``hostname`` alone, so an address stored earlier (by an
integration's host import or the DNS pass) kept being pinged after the
operator entered another target: seen on a Proxmox VE node imported with an
address Nodeglow could not reach, which stayed down whatever was entered.
"""
import pytest

from tests.test_routers.conftest import make_client
from utils.ping import address_after_hostname_edit


async def _seed(sf, hostname="pve1", ip_address="10.0.2.15"):
    from models.ping import PingHost

    async with sf() as db:
        host = PingHost(name="pve1", hostname=hostname, ip_address=ip_address,
                        check_type="icmp", source="proxmox")
        db.add(host)
        await db.commit()
        return host.id


async def _host(sf, host_id):
    from models.ping import PingHost

    async with sf() as db:
        return await db.get(PingHost, host_id)


@pytest.mark.parametrize("entered,address", [
    ("192.0.2.50", "192.0.2.50"),
    ("2001:db8::50", "2001:db8::50"),
    # A name: no stale address; the DNS pass resolves the new name.
    ("pve1.lan.invalid", None),
])
async def test_patch_hostname_replaces_the_stored_address(entered, address):
    async with make_client() as (client, sf):
        host_id = await _seed(sf)
        resp = await client.patch(f"/api/v1/hosts/{host_id}", json={"hostname": entered})
        assert resp.status_code == 200, resp.text
        host = await _host(sf, host_id)
        assert (host.hostname, host.ip_address) == (entered, address)


async def test_patch_without_a_hostname_change_keeps_the_address():
    async with make_client() as (client, sf):
        host_id = await _seed(sf)
        resp = await client.patch(f"/api/v1/hosts/{host_id}",
                                  json={"hostname": "pve1", "name": "node one"})
        assert resp.status_code == 200, resp.text
        assert (await _host(sf, host_id)).ip_address == "10.0.2.15"


async def test_form_edit_replaces_the_stored_address():
    async with make_client() as (client, sf):
        host_id = await _seed(sf)
        resp = await client.post(f"/hosts/{host_id}/edit",
                                 data={"name": "pve1", "hostname": "192.0.2.50"})
        assert resp.status_code == 303, resp.text
        host = await _host(sf, host_id)
        assert (host.hostname, host.ip_address) == ("192.0.2.50", "192.0.2.50")

        # Saved again unchanged: the address stays.
        resp = await client.post(f"/hosts/{host_id}/edit",
                                 data={"name": "pve one", "hostname": "192.0.2.50"})
        assert resp.status_code == 303, resp.text
        assert (await _host(sf, host_id)).ip_address == "192.0.2.50"


def test_address_after_hostname_edit():
    assert address_after_hostname_edit(" 192.0.2.5 ") == "192.0.2.5"
    assert address_after_hostname_edit("[2001:db8::5]") == "2001:db8::5"
    assert address_after_hostname_edit("pve1.lan") is None
    assert address_after_hostname_edit("") is None


async def test_patch_records_the_address_change_in_the_timeline():
    import json

    from sqlalchemy import select

    from models.audit import AuditLog

    async with make_client() as (client, sf):
        host_id = await _seed(sf)
        resp = await client.patch(f"/api/v1/hosts/{host_id}", json={"hostname": "192.0.2.50"})
        assert resp.status_code == 200, resp.text
        async with sf() as db:
            log = (await db.execute(
                select(AuditLog).where(AuditLog.action == "host.update"))).scalars().one()
        changes = json.loads(log.details)["changes"]
        assert changes["ip_address"] == {"from": "10.0.2.15", "to": "192.0.2.50"}
