"""The edit dialog of an integration shows what is stored.

No endpoint returned the stored configuration, so the edit form showed an
empty URL, unchecked checkboxes and no poll interval although the instance had
them: the operator could not see what was configured. The config endpoint
returns the stored non-secret values, and only whether a secret is stored.
"""
import pytest

from tests.test_routers.conftest import make_client
from tests.test_routers.test_integration_secrets import AdminUser, EditorUser


async def _seed(session_factory, **extra):
    from services import integration as int_svc
    async with session_factory() as db:
        cfg = await int_svc.create_config(db, "proxmox", "pve", {
            "host": "https://10.0.0.5:8006",
            "token_id": "root@pam!ng",
            "token_secret": "s3cret-token",
            "verify_ssl": True,
            "ssh_private_key": "",
            **extra,
        }, cluster_group="cluster-a")
        return cfg.id


@pytest.fixture
async def admin():
    async with make_client(fake_user=AdminUser()) as pair:
        yield pair


async def test_returns_stored_values_without_secrets(admin):
    client, sf = admin
    cfg_id = await _seed(sf, poll_interval_seconds=300)
    resp = await client.get(f"/api/integration/proxmox/{cfg_id}/config")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["name"] == "pve"
    assert body["cluster_group"] == "cluster-a"
    cfg = body["config"]
    assert cfg["host"] == "https://10.0.0.5:8006"
    assert cfg["token_id"] == "root@pam!ng"
    assert cfg["verify_ssl"] is True
    assert cfg["poll_interval_seconds"] == "300"
    assert "token_secret" not in cfg and "ssh_private_key" not in cfg
    assert body["secrets_set"] == ["token_secret"]
    assert "s3cret-token" not in resp.text


async def test_unchecked_box_and_default_interval(admin):
    client, sf = admin
    cfg_id = await _seed(sf, verify_ssl=False)
    cfg = (await client.get(f"/api/integration/proxmox/{cfg_id}/config")).json()["config"]
    assert cfg["verify_ssl"] is False
    assert cfg["poll_interval_seconds"] == ""


async def test_wrong_type_or_id_is_not_found(admin):
    client, sf = admin
    cfg_id = await _seed(sf)
    assert (await client.get(f"/api/integration/gitea/{cfg_id}/config")).status_code == 404
    assert (await client.get("/api/integration/proxmox/9999/config")).status_code == 404


async def test_editor_cannot_read_config():
    async with make_client(fake_user=EditorUser()) as (client, sf):
        cfg_id = await _seed(sf)
        resp = await client.get(f"/api/integration/proxmox/{cfg_id}/config")
        assert resp.status_code == 403
