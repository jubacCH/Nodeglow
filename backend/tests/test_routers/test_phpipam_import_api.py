"""The "Import into Hosts" button of a phpIPAM integration (#194)."""
from unittest.mock import AsyncMock, patch

import pytest

from tests.test_routers.conftest import make_client
from tests.test_routers.test_integration_secrets import AdminUser, EditorUser

_ADDRESSES = [
    {"ip": "192.0.2.1", "hostname": "gw.example.com", "subnetId": "1"},
    {"ip": "192.0.2.2", "hostname": "", "description": "printer", "subnetId": "1"},
]


async def _seed(sf, type_="phpipam", **extra):
    from services import integration as int_svc
    async with sf() as db:
        cfg = await int_svc.create_config(db, type_, "ipam", {
            "host": "https://ipam.example.com", "app_id": "ng", "app_secret": "tok", **extra})
        return cfg.id


def _phpipam(addresses=_ADDRESSES, fail=None):
    from integrations.phpipam import PhpIpamClient
    get = AsyncMock(side_effect=fail) if fail else AsyncMock(return_value=addresses)
    return patch.multiple(PhpIpamClient, authenticate=AsyncMock(), get_addresses=get,
                          get_subnets=AsyncMock(return_value=[]))


@pytest.fixture(autouse=True)
def _rate_window():
    from services import shared_state
    shared_state.reset()
    yield
    shared_state.reset()


async def test_admin_imports_one_config_and_sees_the_result():
    async with make_client(fake_user=AdminUser()) as (client, sf):
        cfg_id = await _seed(sf, import_hours=0)
        assert (await client.get(f"/api/v1/integrations/phpipam/{cfg_id}/import")).json() == {
            "import_hours": 0, "last": None}
        with _phpipam():
            resp = await client.post(f"/api/v1/integrations/phpipam/{cfg_id}/import")
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert (out["added"], out["merged"], out["errors"], out["trigger"]) == (2, 0, [], "manual")

        from models.ping import PingHost
        from sqlalchemy import select
        async with sf() as db:
            hosts = {h.hostname: h.name for h in (await db.execute(select(PingHost))).scalars()}
        assert hosts == {"192.0.2.1": "gw.example.com", "192.0.2.2": "printer"}

        last = (await client.get(f"/api/v1/integrations/phpipam/{cfg_id}/import")).json()["last"]
        assert last == out

        # A second import merges instead of adding.
        with _phpipam():
            again = (await client.post(f"/api/v1/integrations/phpipam/{cfg_id}/import")).json()
        assert (again["added"], again["merged"]) == (0, 2)


async def test_a_failed_import_answers_with_its_error_and_is_kept():
    async with make_client(fake_user=AdminUser()) as (client, sf):
        cfg_id = await _seed(sf)
        with _phpipam(fail=OSError("connection refused")):
            resp = await client.post(f"/api/v1/integrations/phpipam/{cfg_id}/import")
        assert resp.status_code == 200
        assert resp.json()["errors"] == ["connection refused"]
        last = (await client.get(f"/api/v1/integrations/phpipam/{cfg_id}/import")).json()["last"]
        assert last["errors"] == ["connection refused"]


async def test_overlapping_imports_add_each_address_once():
    """Two imports of one config at the same time (two admins, a script, the
    button during a collection): each address becomes one host, both answer
    200, and the record holds the later result."""
    import asyncio

    from models.ping import PingHost
    from sqlalchemy import select

    async def slow_addresses(*_a, **_kw):
        await asyncio.sleep(0.3)
        return _ADDRESSES[:1]

    async with make_client(fake_user=AdminUser()) as (client, sf):
        cfg_id = await _seed(sf)
        from integrations.phpipam import PhpIpamClient
        with patch.multiple(PhpIpamClient, authenticate=AsyncMock(),
                            get_addresses=AsyncMock(side_effect=slow_addresses),
                            get_subnets=AsyncMock(return_value=[])):
            first, second = await asyncio.gather(
                client.post(f"/api/v1/integrations/phpipam/{cfg_id}/import"),
                client.post(f"/api/v1/integrations/phpipam/{cfg_id}/import"))
        assert (first.status_code, second.status_code) == (200, 200), (first.text, second.text)
        assert sorted((first.json()["added"], second.json()["added"])) == [0, 1]
        async with sf() as db:
            hosts = [h.hostname for h in (await db.execute(select(PingHost))).scalars()]
        assert hosts == ["192.0.2.1"]
        last = (await client.get(f"/api/v1/integrations/phpipam/{cfg_id}/import")).json()["last"]
        assert last["errors"] == [] and last["added"] + last["merged"] == 1


async def test_the_interval_is_reported():
    async with make_client(fake_user=AdminUser()) as (client, sf):
        cfg_id = await _seed(sf, import_hours=12)
        resp = await client.get(f"/api/v1/integrations/phpipam/{cfg_id}/import")
        assert resp.json()["import_hours"] == 12


async def test_an_editor_cannot_import():
    async with make_client(fake_user=EditorUser()) as (client, sf):
        cfg_id = await _seed(sf)
        with _phpipam():
            resp = await client.post(f"/api/v1/integrations/phpipam/{cfg_id}/import")
        assert resp.status_code == 403
        # Reading the last result is fine.
        assert (await client.get(f"/api/v1/integrations/phpipam/{cfg_id}/import")).status_code == 200


async def test_another_integration_type_is_not_found():
    async with make_client(fake_user=AdminUser()) as (client, sf):
        cfg_id = await _seed(sf, type_="gitea", token="tok")
        assert (await client.post(f"/api/v1/integrations/phpipam/{cfg_id}/import")).status_code == 404
        assert (await client.get(f"/api/v1/integrations/phpipam/{cfg_id}/import")).status_code == 404
        assert (await client.post("/api/v1/integrations/phpipam/9999/import")).status_code == 404
