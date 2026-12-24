"""Editing an integration keeps, changes or clears its poll interval.

The edit endpoint copied only the integration's declared config fields, so the
"Poll interval (seconds)" field of the edit dialog was dropped without a word:
the instance kept polling at the old rate, and an interval set when the
instance was created was lost by the next edit of any other field.
"""
import pytest

from tests.test_routers.conftest import make_client
from tests.test_routers.test_integration_secrets import AdminUser, _stored


async def _seed(session_factory, **extra):
    from services import integration as int_svc
    async with session_factory() as db:
        cfg = await int_svc.create_config(db, "gitea", "git", {
            "host": "https://10.0.0.7:3000", "token": "tok", "verify_ssl": True, **extra,
        })
        return cfg.id


@pytest.fixture
async def admin():
    # The edit endpoint allows 10 requests a minute per client; start and leave
    # with an empty window so neither these tests nor later ones are throttled.
    from services import shared_state
    shared_state.reset()
    async with make_client(fake_user=AdminUser()) as pair:
        yield pair
    shared_state.reset()


@pytest.mark.parametrize("value", ["60", " 60 ", 60])
async def test_edit_sets_the_poll_interval(admin, value):
    client, sf = admin
    cfg_id = await _seed(sf)
    resp = await client.patch(f"/api/integration/gitea/{cfg_id}", json={"poll_interval_seconds": value})
    assert resp.status_code == 200, resp.text
    assert (await _stored(sf, cfg_id))["poll_interval_seconds"] == 60


async def test_edit_of_another_field_keeps_the_poll_interval(admin):
    client, sf = admin
    cfg_id = await _seed(sf, poll_interval_seconds=900)
    resp = await client.patch(f"/api/integration/gitea/{cfg_id}", json={"name": "renamed"})
    assert resp.status_code == 200, resp.text
    assert (await _stored(sf, cfg_id))["poll_interval_seconds"] == 900


async def test_empty_poll_interval_returns_to_the_default(admin):
    client, sf = admin
    cfg_id = await _seed(sf, poll_interval_seconds=900)
    resp = await client.patch(f"/api/integration/gitea/{cfg_id}", json={"poll_interval_seconds": ""})
    assert resp.status_code == 200, resp.text
    assert "poll_interval_seconds" not in await _stored(sf, cfg_id)


@pytest.mark.parametrize("bad", ["abc", "0", "-5", "1.5", "²", 0, -5, 1.5, False, True])
async def test_invalid_poll_interval_is_refused(admin, bad):
    client, sf = admin
    cfg_id = await _seed(sf, poll_interval_seconds=900)
    resp = await client.patch(f"/api/integration/gitea/{cfg_id}", json={"poll_interval_seconds": bad})
    assert resp.status_code == 400
    assert "Poll interval" in resp.json()["error"]
    assert (await _stored(sf, cfg_id))["poll_interval_seconds"] == 900


@pytest.mark.parametrize("value", ["300", 300])
async def test_create_stores_the_poll_interval(admin, value):
    """The create endpoint copied only the declared fields: an interval given
    when creating an instance was dropped without a word."""
    client, sf = admin
    resp = await client.post("/api/integration/gitea/create", json={
        "name": "git", "host": "https://10.0.0.7:3000", "token": "tok",
        "poll_interval_seconds": value,
    })
    assert resp.status_code == 200, resp.text
    assert (await _stored(sf, resp.json()["id"]))["poll_interval_seconds"] == 300


async def test_create_without_interval_uses_the_default(admin):
    client, sf = admin
    resp = await client.post("/api/integration/gitea/create", json={
        "name": "git", "host": "https://10.0.0.7:3000", "token": "tok", "poll_interval_seconds": "",
    })
    assert resp.status_code == 200, resp.text
    assert "poll_interval_seconds" not in await _stored(sf, resp.json()["id"])


@pytest.mark.parametrize("bad", ["abc", "0", "-5", 1.5, True])
async def test_create_refuses_an_invalid_poll_interval(admin, bad):
    client, _sf = admin
    resp = await client.post("/api/integration/gitea/create", json={
        "name": "git", "host": "https://10.0.0.7:3000", "token": "tok", "poll_interval_seconds": bad,
    })
    assert resp.status_code == 400
    assert "Poll interval" in resp.json()["error"]
