"""A nearly full agent volume reaches the overview (issue #246).

Before, a volume at 94.7 % that did not grow showed up nowhere: only the
14-day trend forecast looked at agent disks.
"""
import json

from models.agent import Agent
from tests.test_routers.conftest import make_client
from tests.test_routers.test_dashboard_v2 import fake_clickhouse

RAW_TOKEN = "agent-token-for-disk-tests"


async def _seed_agent(sf):
    from routers.agents import _hash_agent_token
    async with sf() as db:
        agent = Agent(name="backup-srv", hostname="backup-srv", token=_hash_agent_token(RAW_TOKEN),
                      platform="linux", agent_version="0.9.0")
        db.add(agent)
        await db.commit()
        return agent.id


async def _report(client, disks):
    body = {"hostname": "backup-srv", "platform": "linux", "arch": "x86_64", "cpu_pct": 1.0,
            "agent_version": "0.9.0", "disks": disks}
    resp = await client.post("/api/agent/report", json=body,
                             headers={"Authorization": f"Bearer {RAW_TOKEN}"})
    assert resp.status_code == 200, resp.text


def _disk(mount, pct):
    return {"mount": mount, "device": "/dev/sda1", "fs_type": "ext4", "total_gb": 50.0,
            "used_gb": 50.0 * pct / 100, "pct": pct}


async def _full_disks(client):
    with fake_clickhouse():
        data = (await client.get("/api/v2/dashboard")).json()
    assert data["errors"] == [], data["errors"]
    return data["health"]["full_disks"]


async def test_a_nearly_full_volume_is_listed_on_the_overview_after_three_reports():
    async with make_client() as (client, sf):
        agent_id = await _seed_agent(sf)
        disks = [_disk("/", 94.7), _disk("/boot", 21.0)]
        for _ in range(2):
            await _report(client, disks)
        assert await _full_disks(client) == [], "damped like the other agent rules"

        await _report(client, disks)
        assert await _full_disks(client) == [{
            "agent_id": agent_id, "agent_name": "backup-srv", "mount": "/", "pct": 94.7,
            "level": "warning",
        }]

        # A heartbeat without disks (an old agent, a failed read) changes nothing.
        await _report(client, [])
        assert len(await _full_disks(client)) == 1

        await _report(client, [_disk("/", 60.0)])
        assert await _full_disks(client) == []


async def test_the_disk_limits_are_saved_with_the_monitoring_settings():
    from database import get_setting
    from services import shared_state

    shared_state.reset()  # the settings save is rate limited
    form = {"site_name": "N", "ping_interval": "60", "proxmox_interval": "60",
            "ping_retention": "30", "proxmox_retention": "7", "anomaly_threshold": "2",
            "timezone": "UTC", "integration_retention": "7"}
    async with make_client() as (client, sf):
        got = (await client.get("/settings/json")).json()
        assert (got["agent_disk_warning_pct"], got["agent_disk_critical_pct"]) == ("85", "95")

        resp = await client.post("/settings/save", headers={"accept": "application/json"},
                                 data={**form, "agent_disk_warning": "80", "agent_disk_critical": "0"})
        assert resp.status_code == 200, resp.text
        async with sf() as db:
            assert await get_setting(db, "agent_disk_warning_pct", "") == "80"
            assert await get_setting(db, "agent_disk_critical_pct", "") == "0"

        # A client that does not know the fields leaves them as they are.
        shared_state.reset()
        resp = await client.post("/settings/save", headers={"accept": "application/json"}, data=form)
        assert resp.status_code == 200, resp.text
        async with sf() as db:
            assert await get_setting(db, "agent_disk_warning_pct", "") == "80"
            assert json.loads(await get_setting(db, "agent_disk_critical_pct", "")) == 0


async def test_a_full_volume_behind_many_bind_mounts_still_reaches_the_overview():
    # A Docker or Kubernetes node reports far more than 64 mounts; the full
    # one coming last must not be cut off unjudged.
    async with make_client() as (client, sf):
        agent_id = await _seed_agent(sf)
        disks = [_disk(f"/var/lib/kubelet/pods/p{i}", 12.0) for i in range(80)] + [_disk("/", 91.0)]
        for _ in range(3):
            await _report(client, disks)
        assert await _full_disks(client) == [{
            "agent_id": agent_id, "agent_name": "backup-srv", "mount": "/", "pct": 91.0,
            "level": "warning",
        }]
