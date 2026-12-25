"""A failing agent self-update reaches the server (issue #204).

The agent used to log update failures locally only: an agent could stay on an
old version for months while the UI looked healthy.
"""
from datetime import datetime

from models.agent import Agent
from tests.test_routers.conftest import make_client

RAW_TOKEN = "agent-token-for-update-status-tests"
FAILING = {"error": "Hash verification failed", "failed_since": "2026-12-20T08:00:00Z", "attempts": 12}


async def _seed_agent(sf, update_status=None):
    from routers.agents import _hash_agent_token
    async with sf() as db:
        agent = Agent(name="web01", hostname="web01", token=_hash_agent_token(RAW_TOKEN),
                      platform="linux", agent_version="0.9.0", update_status=update_status)
        db.add(agent)
        await db.commit()
        return agent.id


async def _report(client, **extra):
    body = {"hostname": "web01", "platform": "linux", "arch": "x86_64", "cpu_pct": 1.0,
            "agent_version": "0.9.0"}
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

        before = datetime.utcnow().replace(microsecond=0)
        await _report(client, update=FAILING)
        detail = (await client.get(f"/api/v1/agents/{agent_id}")).json()
        got = detail["update_error"]
        # Counted from the server's first failing report, not the agent's clock.
        since = datetime.fromisoformat(got.pop("failed_since").removesuffix("Z"))
        assert before <= since <= datetime.utcnow()
        assert got == {"error": "Hash verification failed", "attempts": 12}
        (listed,) = (await client.get("/api/v1/agents")).json()
        assert listed["update_error"]["error"] == "Hash verification failed"
        # Not a metric: kept out of the stored snapshot.
        for snap in detail["snapshots"]:
            assert "update" not in (snap["data_json"] or {})

        # No check since the agent's start says nothing: the failure stays.
        await _report(client)
        assert (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"] is not None

        await _report(client, update={"ok": True})
        assert (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"] is None


async def _sync_update_incidents(sf):
    from services import agent_update as upd
    from services import condition_incidents as cond

    async with sf() as db:
        await cond.sync_rule(db, upd.RULE, await upd.failing_conditions(db, datetime.utcnow()),
                             event_type="agent_update_failing", resolved_summary="works again")
        await db.commit()


async def _open_update_incidents(sf):
    from sqlalchemy import select

    from models.incident import Incident
    from services import agent_update as upd

    async with sf() as db:
        return (await db.execute(
            select(Incident).where(Incident.rule == upd.RULE, Incident.status == "open")
        )).scalars().all()


async def test_an_agent_restart_keeps_the_start_of_the_failures():
    """The order a restarted agent really sends: failing, nothing (no check
    since the start yet), failing again counted from its own start. The
    server keeps the earlier time and the open incident stays open."""
    import json

    # Failing since days, as the server recorded it.
    stored = json.dumps({"error": "Hash verification failed", "failed_since": "2026-12-20T08:00:00",
                         "attempts": 12, "reported_at": "2026-12-20T08:00:00"})
    async with make_client() as (client, sf):
        agent_id = await _seed_agent(sf, stored)
        await _report(client, update=FAILING)
        await _sync_update_incidents(sf)
        assert len(await _open_update_incidents(sf)) == 1

        await _report(client)  # restarted, first heartbeat before the first check
        await _sync_update_incidents(sf)
        assert len(await _open_update_incidents(sf)) == 1

        await _report(client, update={"error": "download failed: connection refused",
                                      "failed_since": "2026-12-23T09:00:00Z", "attempts": 1})
        got = (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"]
        assert got == {"error": "download failed: connection refused",
                       "failed_since": "2026-12-20T08:00:00Z", "attempts": 1}
        await _sync_update_incidents(sf)
        assert len(await _open_update_incidents(sf)) == 1


async def test_a_new_agent_version_clears_the_failure():
    """The update went through: the new agent has not checked yet, but the
    old failure is over."""
    async with make_client() as (client, sf):
        agent_id = await _seed_agent(sf)
        await _report(client, update=FAILING)
        await _report(client, agent_version="1.0.0")
        assert (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"] is None


async def test_a_malformed_update_report_never_breaks_the_heartbeat():
    async with make_client() as (client, sf):
        agent_id = await _seed_agent(sf)
        for bad in ("broken", 7, None, [], {"error": ""}, {"error": 5}):
            await _report(client, update=bad)
            assert (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"] is None
        await _report(client, update=FAILING)
        for bad in ("broken", 7, None, [], {"error": ""}, {"error": 5}, {"ok": "yes"}):
            await _report(client, update=bad)
            got = (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"]
            assert got["error"] == "Hash verification failed", bad
        await _report(client, update={"ok": True})
        await _report(client, update={"error": "x" * 5000, "failed_since": "yesterday",
                                      "attempts": "many"})
        got = (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"]
        assert len(got["error"]) == 300 and got["attempts"] == 1 and got["failed_since"]
        # Valid ISO, but before year 1 once converted to UTC.
        for edge in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:00:00-05:00"):
            assert (await _report(client, update={"error": "e\x00", "failed_since": edge,
                                                 "attempts": 1})).status_code == 200, edge
        got = (await client.get(f"/api/v1/agents/{agent_id}")).json()["update_error"]
        assert got["error"] == "e" and got["failed_since"]
