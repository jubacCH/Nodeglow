"""Agents holding a token stored as a legacy plain SHA-256 hash (issued before
the HMAC change) keep working: report and logs succeed, the hash is migrated."""
import pytest

import services.shared_state as ss
from models.agent import Agent
from routers.agents import _hash_agent_token, _hash_agent_token_legacy
from services.tenancy import system_scope
from tests.test_routers.test_probe_commands import _probe


@pytest.fixture(autouse=True)
def _reset_limits():
    ss.reset()
    yield
    ss.reset()


async def _make_legacy(sf, agent_id, token):
    async with sf() as db:
        (await db.get(Agent, agent_id)).token = _hash_agent_token_legacy(token)
        await db.commit()


async def _stored_hash(sf, agent_id):
    async with sf() as db:
        with system_scope("test: read the stored token hash"):
            return (await db.get(Agent, agent_id)).token


async def test_report_with_legacy_token_succeeds_and_migrates(auth_client):
    client, sf = auth_client
    agent_id, token = await _probe(client, sf, hostname="legacy1", is_probe=False)
    await _make_legacy(sf, agent_id, token)

    resp = await client.post("/api/agent/report", json={"hostname": "legacy1", "cpu_pct": 1.0},
                             headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    assert await _stored_hash(sf, agent_id) == _hash_agent_token(token)

    # The migrated token keeps working.
    resp = await client.post("/api/agent/report", json={"hostname": "legacy1", "cpu_pct": 2.0},
                             headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text


async def test_logs_with_legacy_token_succeed_and_migrate(auth_client):
    client, sf = auth_client
    agent_id, token = await _probe(client, sf, hostname="legacy2", is_probe=False)
    await _make_legacy(sf, agent_id, token)

    resp = await client.post("/api/agent/logs", json={"hostname": "legacy2", "logs": []},
                             headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    assert await _stored_hash(sf, agent_id) == _hash_agent_token(token)


async def test_legacy_token_of_suspended_tenant_is_refused_and_not_migrated(auth_client):
    from models.tenant import Tenant
    client, sf = auth_client
    agent_id, token = await _probe(client, sf, hostname="legacy3", is_probe=False)
    await _make_legacy(sf, agent_id, token)
    async with sf() as db:
        with system_scope("test: suspend the tenant"):
            (await db.get(Tenant, 1)).status = "suspended"
            await db.commit()

    resp = await client.post("/api/agent/report", json={"hostname": "legacy3"},
                             headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403, resp.text
    assert await _stored_hash(sf, agent_id) == _hash_agent_token_legacy(token)
