"""Every feature under ee/ is usable without a key and stays off until it is
configured. An installation that stored a key under 2.0 keeps working: the
stored value is ignored, never read, never a reason to fail.
"""
from unittest.mock import patch

import pytest

from tests.test_routers.conftest import make_client

FEATURES = ("ha_scheduler", "ai_assistant", "ai_postmortem", "ai_daily_summary",
            "multi_tenancy", "sso")


async def _store(sf, **values):
    from tests.conftest import put_settings

    async with sf() as db:
        await put_settings(db, **values)


@pytest.mark.parametrize("stored", [None, "not a key", "eyJmb3JtYXQiOiJub2RlZ2xvdy1saWNlbnNlLzEifQ=="])
async def test_every_feature_is_on_without_a_key_also_with_a_stored_one(stored, monkeypatch):
    monkeypatch.setenv("NODEGLOW_LICENSE", "left over from 2.0")
    async with make_client() as (client, sf):
        if stored is not None:
            await _store(sf, ee_license=stored, ee_install_id="ngi_0123456789abcdef01234567")
        data = (await client.get("/api/v2/features")).json()
        assert "license" not in data
        for flag in FEATURES:
            assert data["features"][flag] is True, flag
        # The key settings are gone.
        assert (await client.get("/settings/license")).status_code in (404, 405)
        assert (await client.post("/settings/license", json={"license": "x"})).status_code in (404, 405)


async def test_ai_stays_off_until_it_is_switched_on():
    async with make_client() as (client, _sf):
        r = await client.post("/api/v1/glow/chat", json={"message": "hi"})
        assert r.status_code == 409 and r.json()["code"] == "ai_disabled"
        r = await client.post("/settings/ai/test-summary")
        assert r.status_code == 409 and r.json()["code"] == "ai_disabled"


def test_ha_needs_only_redis(monkeypatch):
    from nodeglow_ee.ha.coordinator import LeaderElectionCoordinator
    from services import shared_state

    with patch.object(shared_state, "redis_url", return_value=""):
        assert LeaderElectionCoordinator().wants_control() is False
    with patch.object(shared_state, "redis_url", return_value="redis://redis:6379/0"):
        assert LeaderElectionCoordinator().wants_control() is True


def test_a_second_tenant_needs_no_key():
    from nodeglow_ee.tenancy.backend import MultiTenancy

    assert MultiTenancy().can_create_tenant() is True


def test_no_licence_module_is_left():
    import importlib.util

    for name in ("nodeglow_ee.licensing", "nodeglow_ee.license_runtime"):
        assert importlib.util.find_spec(name) is None, name
