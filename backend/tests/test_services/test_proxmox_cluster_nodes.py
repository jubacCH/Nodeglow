"""Proxmox VE cluster nodes: offline, without status, and their incidents.

The answers are those of a real two-node Proxmox VE 9.3.1 cluster (#157):
one node powered off, and one node whose pvestatd was not running.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from integrations._base import CollectorResult
from integrations.proxmox import ProxmoxIntegration, import_proxmox_hosts, parse_cluster_data
from models.incident import Incident
from models.ping import PingHost
from services import integration as int_svc
from services import integration_alerts as ia
from services.integration_ingest import CollectStamp, ingest

PVE2 = {"type": "node", "node": "pve2", "id": "node/pve2", "status": "online", "cpu": 0.17,
        "maxcpu": 2, "mem": 1204908032, "maxmem": 1531850752, "disk": 5964009472,
        "maxdisk": 25149710336, "uptime": 4423, "level": "", "cgroup-mode": 2}


def _status(pve1_online: int, quorate: int) -> list[dict]:
    return [
        {"type": "cluster", "id": "cluster", "name": "ngtest", "nodes": 2, "quorate": quorate,
         "version": 2, "cluster-id": "fdb6nf45iji6gq3ie3xj"},
        {"type": "node", "id": "node/pve1", "name": "pve1", "nodeid": 1, "online": pve1_online,
         "local": 0, "ip": "192.0.2.1", "level": ""},
        {"type": "node", "id": "node/pve2", "name": "pve2", "nodeid": 2, "online": 1,
         "local": 1, "ip": "192.0.2.2", "level": ""},
    ]


# pve1 powered off: /cluster/resources keeps only its name.
POWERED_OFF = ([PVE2, {"type": "node", "node": "pve1", "id": "node/pve1", "status": "offline"}],
               _status(0, 0))
# pve1 up and a cluster member, but its pvestatd is not running.
NO_STATUS = ([PVE2, {"type": "node", "node": "pve1", "id": "node/pve1", "status": "unknown"}],
             _status(1, 1))


def _titles(data):
    return sorted((a.severity, a.title, a.host) for a in ProxmoxIntegration(config={}).parse_alerts(data))


def test_a_powered_off_node_is_offline_and_quorum_lost():
    data = parse_cluster_data(*POWERED_OFF)
    assert {n["name"]: n["status"] for n in data["nodes"]} == {"pve1": "offline", "pve2": "online"}
    assert _titles(data) == [("critical", "Cluster quorum lost", ""),
                             ("critical", "Node offline", "pve1")]


def test_a_member_without_status_is_not_called_offline():
    data = parse_cluster_data(*NO_STATUS)
    assert {n["name"]: n["status"] for n in data["nodes"]} == {"pve1": "unknown", "pve2": "online"}
    assert _titles(data) == [("warning", "Node sends no status", "pve1")]


def test_unknown_status_of_a_node_corosync_lost_is_offline():
    resources = [PVE2, {"type": "node", "node": "pve1", "id": "node/pve1", "status": "unknown"}]
    data = parse_cluster_data(resources, _status(0, 0))
    assert data["nodes"][0]["status"] == "offline"
    assert ("critical", "Node offline", "pve1") in _titles(data)


async def test_a_node_offline_at_import_is_still_watched(db):
    """Imported while offline it used to be created disabled, for good."""
    await import_proxmox_hosts("ngtest", parse_cluster_data(*POWERED_OFF), db)
    hosts = {h.name: h.enabled for h in (await db.execute(select(PingHost))).scalars()}
    assert hosts == {"pve1": True, "pve2": True}


@pytest.fixture
def _quiet():
    ia._streaks.clear()
    with patch("notifications.notify", new=AsyncMock()):
        yield
    ia._streaks.clear()


async def test_node_offline_opens_an_incident_from_the_first_collection(db, _quiet):
    """The cluster's first collection imports the nodes; the second one must page."""
    config = {"host": "https://192.0.2.2:8006", "token_id": "root@pam!ng", "token_secret": "x"}
    cfg = await int_svc.create_config(db, "proxmox", "pve2", config)
    data = parse_cluster_data(*POWERED_OFF)
    for _ in range(2):
        await ingest(db, integration_type="proxmox", cfg_id=cfg.id, stamp=CollectStamp.of(cfg),
                     result=CollectorResult(success=True, data=data),
                     instance=ProxmoxIntegration(config=config), config=config)
        await db.commit()
    titles = sorted(i.title for i in (await db.execute(select(Incident))).scalars()
                    if i.status == "open")
    assert titles == ["pve2: Cluster quorum lost", "pve2: Node offline – node: pve1"]
