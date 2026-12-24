"""The extension points in ``extensions.py`` the core calls into, and the
default start of the scheduler with the features registered."""
import asyncio
import logging

import pytest

import extensions
from extensions import DEFAULT_FEATURES, LEGACY_EDITION, Registry


async def test_fire_incident_resolved_without_hooks_is_a_noop(monkeypatch):
    monkeypatch.setattr(extensions, "registry", Registry())
    extensions.fire_incident_resolved([1, 2, 3])  # must not raise


async def test_fire_incident_resolved_runs_each_hook(monkeypatch):
    reg = Registry()
    seen = []

    async def hook(incident_id):
        seen.append(incident_id)

    reg.on_incident_resolved(hook)
    monkeypatch.setattr(extensions, "registry", reg)
    extensions.fire_incident_resolved([7, 8])
    await asyncio.sleep(0)
    assert seen == [7, 8]


async def test_fire_incident_resolved_survives_a_failing_hook(monkeypatch):
    reg = Registry()
    seen = []

    def broken(_incident_id):
        raise RuntimeError("boom")

    async def hook(incident_id):
        seen.append(incident_id)

    reg.on_incident_resolved(broken)
    reg.on_incident_resolved(hook)
    monkeypatch.setattr(extensions, "registry", reg)
    extensions.fire_incident_resolved([5])
    await asyncio.sleep(0)
    assert seen == [5]


async def test_features_endpoint_matches_the_registry():
    from tests.test_routers.conftest import make_client

    async with make_client() as (client, _sf):
        resp = await client.get("/api/v2/features")
    assert resp.status_code == 200
    data = resp.json()
    assert data == extensions.registry.feature_payload()
    assert data["installed"] == data["features"]
    assert "license" not in data
    assert data["edition"] == LEGACY_EDITION == "enterprise"
    assert set(DEFAULT_FEATURES) <= set(data["features"])


def test_register_is_idempotent_per_registry_and_again_after_reset():
    import features

    reg = Registry()
    features.register(reg)
    routers = list(reg.routers)
    features.register(reg)  # no second set of routers, no "already registered"
    assert reg.routers == routers
    reg.reset()
    features.register(reg)
    assert len(reg.routers) == len(routers)
    assert reg.scheduler_coordinator is not None


@pytest.fixture
def registered_scheduler(monkeypatch):
    """``start_scheduler`` against a registry with every feature registered,
    as ``main.py`` sets it up, with ``scheduler.start`` recorded."""
    import features
    import scheduler as sched

    async def fake_get_setting(_db, key, default=None, **_kw):
        return default

    monkeypatch.setattr("database.get_setting", fake_get_setting, raising=False)
    reg = Registry()
    features.register(reg)
    monkeypatch.setattr(extensions, "registry", reg)
    monkeypatch.setattr(sched, "_coordinated", False)
    started = []
    monkeypatch.setattr(sched.scheduler, "start", lambda *a, **kw: started.append(kw))
    yield sched, started, reg
    sched.scheduler.remove_all_jobs()


async def test_without_redis_the_scheduler_starts_at_once(registered_scheduler, monkeypatch):
    """The default install: leader election is registered, but without
    ``REDIS_URL`` it steps aside and the scheduler runs immediately, not paused."""
    from services import shared_state

    sched, started, reg = registered_scheduler
    monkeypatch.setattr(sched.config, "REDIS_URL", "", raising=False)
    monkeypatch.setattr(shared_state, "_redis_url", lambda: "")
    assert reg.scheduler_coordinator is not None
    assert reg.scheduler_coordinator.wants_control() is False
    try:
        await sched.start_scheduler()
    except Exception:
        pass  # SNMP seeding may fail against the test DB, after start()
    assert started == [{}]  # started immediately, not paused
    ids = {job.id for job in sched.scheduler.get_jobs()}
    assert "ping_checks" in ids
    assert sched._coordinated is False
