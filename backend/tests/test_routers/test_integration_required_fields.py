"""Required integration fields are refused when empty.

The add dialog marks fields such as "Host URL" as required, but its Create
button bypassed the browser check and the create endpoint never looked: an
instance without an address was saved and then failed every collection with
httpx's bare "UnsupportedProtocol while requesting".
"""
import pytest

from tests.test_routers.conftest import make_client


class AdminUser:
    id = 1
    username = "admin"
    role = "admin"


@pytest.fixture
async def admin():
    # Create and edit allow 10 requests a minute per client: start and leave
    # with an empty window so neither these tests nor later ones are throttled.
    from services import shared_state
    shared_state.reset()
    async with make_client(fake_user=AdminUser()) as pair:
        yield pair
    shared_state.reset()


async def _count(session_factory) -> int:
    from sqlalchemy import func, select

    from models.integration import IntegrationConfig
    async with session_factory() as db:
        return (await db.execute(select(func.count()).select_from(IntegrationConfig))).scalar_one()


@pytest.mark.parametrize("host", [None, "", "   "])
async def test_create_without_a_required_field_is_refused(admin, host):
    client, sf = admin
    body = {"name": "pihole", "api_key": "pw"}
    if host is not None:
        body["host"] = host
    resp = await client.post("/api/integration/pihole/create", json=body)
    assert resp.status_code == 400
    data = resp.json()
    assert data["code"] == "fields_required"
    assert data["missing_fields"] == ["host"]
    assert "Host URL" in data["error"]
    assert await _count(sf) == 0


async def test_create_names_every_missing_field(admin):
    client, _sf = admin
    resp = await client.post("/api/integration/proxmox/create", json={"name": "pve"})
    assert resp.status_code == 400
    assert resp.json()["missing_fields"] == ["host", "token_id", "token_secret"]


async def test_optional_fields_may_stay_empty(admin):
    client, sf = admin
    resp = await client.post("/api/integration/pihole/create", json={
        "name": "pihole", "host": "http://10.0.0.9", "api_key": "",
    })
    assert resp.status_code == 200, resp.text
    assert await _count(sf) == 1


async def test_edit_cannot_empty_a_required_field(admin):
    client, _sf = admin
    resp = await client.post("/api/integration/pihole/create", json={
        "name": "pihole", "host": "http://10.0.0.9",
    })
    cfg_id = resp.json()["id"]
    resp = await client.patch(f"/api/integration/pihole/{cfg_id}", json={"host": ""})
    assert resp.status_code == 400
    assert resp.json()["missing_fields"] == ["host"]


async def test_edit_with_a_stored_secret_left_empty_is_accepted(admin):
    """An empty secret field in the edit form means "keep the stored one",
    so a required secret that is stored does not count as missing."""
    client, _sf = admin
    resp = await client.post("/api/integration/proxmox/create", json={
        "name": "pve", "host": "https://10.0.0.5:8006", "token_id": "root@pam!ng", "token_secret": "s3cret",
    })
    assert resp.status_code == 200, resp.text
    cfg_id = resp.json()["id"]
    resp = await client.patch(f"/api/integration/proxmox/{cfg_id}", json={"name": "pve2", "token_secret": ""})
    assert resp.status_code == 200, resp.text
