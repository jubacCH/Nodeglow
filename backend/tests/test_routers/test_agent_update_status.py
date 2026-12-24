"""A failing agent self-update reaches the server (issue #204).

The agent used to log update failures locally only: an agent could stay on an
old version for months while the UI looked healthy.
"""
from models.agent import Agent
from tests.test_routers.conftest import make_client

RAW_TOKEN = "agent-token-for-update-status-tests"
FAILING = {"error": "Hash verification failed", "failed_since": "2026-12-20T08:00:00Z", "attempts": 12}


async def _seed_agent(sf):
    from routers.agents import _hash_agent_token
    async with sf() as db:
        agent = Agent(name="web01", hostname="web01", token=_hash_agent_token(RAW_TOKEN),
                      platform="linux", agent_version="0.9.0")
        db.add(agent)
        await db.commit()
        return agent.id


async def _report(client, **extra):
    body = {"hostname": "web01", "platform": "linux", "arch": "x86_64", "cpu_pct": 1.0}
    body.update(extra)
    resp = await client.post("/api/agent/report", json=body,
                             headers={"Authorization": f"Bearer {RAW_TOKEN}"})
    assert resp.status_code == 200, resp.text
    return resp


async def test_a_reported_update_failure_is_shown_and_cleared_by_a_working_check():
    async with make_client() as (client, sf):
        agent_id = await _seed_agent(sf)
        await _report(client)
        assert (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"] is None

        await _report(client, update=FAILING)
        detail = (await client.get(f"/api/v1/agents/{agent_id}")).json()
        assert detail["update_error"] == {"error": "Hash verification failed",
                                          "failed_since": "2026-12-20T08:00:00Z", "attempts": 12}
        (listed,) = (await client.get("/api/v1/agents")).json()
        assert listed["update_error"]["error"] == "Hash verification failed"
        # Not a metric: kept out of the stored snapshot.
        for snap in detail["snapshots"]:
            assert "update" not in (snap["data_json"] or {})

        await _report(client)
        assert (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"] is None


async def test_an_agent_restart_keeps_the_start_of_the_failures():
    """The agent counts from its own start; the server keeps the earlier time."""
    async with make_client() as (client, sf):
        agent_id = await _seed_agent(sf)
        await _report(client, update=FAILING)
        await _report(client, update={"error": "download failed: connection refused",
                                      "failed_since": "2026-12-23T09:00:00Z", "attempts": 1})
        got = (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"]
        assert got == {"error": "download failed: connection refused",
                       "failed_since": "2026-12-20T08:00:00Z", "attempts": 1}


async def test_a_malformed_update_report_never_breaks_the_heartbeat():
    async with make_client() as (client, sf):
        agent_id = await _seed_agent(sf)
        for bad in ("broken", 7, None, [], {"error": ""}, {"error": 5}):
            await _report(client, update=bad)
            assert (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"] is None
        await _report(client, update={"error": "x" * 5000, "failed_since": "yesterday",
                                      "attempts": "many"})
        got = (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"]
        assert len(got["error"]) == 300 and got["attempts"] == 1 and got["failed_since"]
