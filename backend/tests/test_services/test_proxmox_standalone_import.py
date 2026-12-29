"""Guests of unrelated standalone nodes are never taken for one another.

Every standalone node reports the same default cluster name. Keyed by it,
VM 100 on one node and VM 100 on another were the same host: each
collection renamed it to the other node's guest and moved its address.
"""
from sqlalchemy import select

from integrations.proxmox import DEFAULT_CLUSTER_NAME, ProxmoxIntegration
from models.ping import PingHost


def _standalone(node, guest, ip):
    return {
        "cluster_name": DEFAULT_CLUSTER_NAME, "clustered": False,
        "nodes": [{"name": node, "online": True}],
        "vms": [],
        "containers": [{"id": 100, "name": guest, "ip": ip, "running": True, "status": "running"}],
    }


async def _hosts(db):
    rows = (await db.execute(select(PingHost).order_by(PingHost.name))).scalars().all()
    return [(h.name, h.ip_address) for h in rows if h.source == "proxmox"]


async def test_the_same_vmid_on_two_standalone_nodes_stays_two_hosts(db):
    a = ProxmoxIntegration({"host": "https://pve-a.example.com:8006"})
    b = ProxmoxIntegration({"host": "https://pve-b.example.com:8006"})
    for _ in range(2):
        await a.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), a.config, db)
        await b.on_snapshot(_standalone("pve-b", "db", "10.0.0.20"), b.config, db)

    assert await _hosts(db) == [("db", "10.0.0.20"), ("pve-a", None), ("pve-b", None), ("web", "10.0.0.10")]


async def test_a_host_keyed_by_the_default_name_is_taken_over(db):
    """Hosts an earlier version keyed by the default name are matched by name."""
    db.add(PingHost(name="web", hostname="web", check_type="icmp", enabled=True,
                    source="proxmox", source_detail=f"{DEFAULT_CLUSTER_NAME}:100"))
    await db.commit()
    a = ProxmoxIntegration({"host": "https://pve-a.example.com:8006"})
    await a.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), a.config, db)

    rows = (await db.execute(select(PingHost).where(PingHost.name == "web"))).scalars().all()
    assert len(rows) == 1
    assert rows[0].source_detail == "https://pve-a.example.com:8006:100"


async def test_a_real_cluster_keeps_its_name_as_key(db):
    p = ProxmoxIntegration({"host": "https://pve1.example.com:8006"})
    data = {**_standalone("pve1", "web", "10.0.0.10"), "cluster_name": "prod", "clustered": True}
    await p.on_snapshot(data, p.config, db)
    row = (await db.execute(select(PingHost).where(PingHost.name == "web"))).scalar_one()
    assert row.source_detail == "prod:100"
