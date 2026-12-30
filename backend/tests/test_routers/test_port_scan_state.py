"""The discovered ports card tells "not scanned yet" from "no open ports" (#260)."""
from datetime import datetime
from unittest.mock import patch

from tests.test_routers.conftest import make_client


async def _seed_host(sf, **kw):
    from models.ping import PingHost

    async with sf() as db:
        host = PingHost(name="web", hostname="10.0.0.90", **kw)
        db.add(host)
        await db.commit()
        return host.id


async def test_never_scanned_host_reports_no_scan():
    async with make_client() as (client, sf):
        host_id = await _seed_host(sf)
        resp = await client.get(f"/hosts/api/{host_id}/discovered-ports")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["scanned_at"] is None
    assert body["ports"] == []


async def test_scan_without_open_ports_records_the_scan():
    async with make_client() as (client, sf):
        host_id = await _seed_host(sf)
        before = datetime.utcnow()
        with patch("services.port_discovery.scan_host_ports", return_value=[]):
            resp = await client.post(f"/hosts/api/{host_id}/scan-ports")
        assert resp.status_code == 200, resp.text
        assert resp.json()["scanned_at"] is not None
        assert resp.json()["ports"] == []

        resp = await client.get(f"/hosts/api/{host_id}/discovered-ports")
    body = resp.json()
    scanned = datetime.fromisoformat(body["scanned_at"].removesuffix("Z"))
    assert scanned >= before.replace(microsecond=0)
    assert body["ports"] == []


async def test_scheduled_scan_records_the_scan_per_host():
    from models.ping import PingHost
    from services.port_discovery import upsert_discovered_ports

    async with make_client() as (client, sf):
        host_id = await _seed_host(sf)
        async with sf() as db:
            await upsert_discovered_ports(db, host_id, [{"port": 22, "service": "ssh"}])
        async with sf() as db:
            host = await db.get(PingHost, host_id)
            assert host.ports_scanned_at is not None

        resp = await client.get(f"/hosts/api/{host_id}/discovered-ports")
    body = resp.json()
    assert body["scanned_at"] is not None
    assert [p["port"] for p in body["ports"]] == [22]


async def test_disabled_host_has_no_next_scan():
    async with make_client() as (client, sf):
        host_id = await _seed_host(sf, enabled=False)
        resp = await client.get(f"/hosts/api/{host_id}/discovered-ports")
    assert resp.json()["next_scan_at"] is None
