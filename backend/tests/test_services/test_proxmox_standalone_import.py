"""Guests of unrelated standalone nodes are never taken for one another.

Every standalone node reports the same default cluster name. Keyed by it,
VM 100 on one node and VM 100 on another were the same host: each
collection renamed it to the other node's guest and moved its address.
"""
from sqlalchemy import select

from integrations.proxmox import DEFAULT_CLUSTER_NAME, ProxmoxIntegration
from models.integration import IntegrationConfig
from models.ping import PingHost


def _standalone(node, guest, ip):
    return {
        "cluster_name": DEFAULT_CLUSTER_NAME, "clustered": False,
        "nodes": [{"name": node, "online": True}],
        "vms": [],
        "containers": [{"id": 100, "name": guest, "ip": ip, "running": True, "status": "running"}],
    }


_IDS = {"https://pve-a.example.com:8006": 1, "https://pve-b.example.com:8006": 2,
        "https://pve1.example.com:8006": 3, "https://pve9.example.com:8006": 4}


def _node(url, config_id=None):
    """An instance as ingest runs it: config_id is set before on_snapshot."""
    p = ProxmoxIntegration({"host": url})
    p.config_id = _IDS[url] if config_id is None else config_id
    return p


async def _hosts(db):
    rows = (await db.execute(select(PingHost).order_by(PingHost.name))).scalars().all()
    return [(h.name, h.ip_address) for h in rows if h.source == "proxmox"]


async def test_the_same_vmid_on_two_standalone_nodes_stays_two_hosts(db):
    a = _node("https://pve-a.example.com:8006")
    b = _node("https://pve-b.example.com:8006")
    for _ in range(2):
        await a.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), a.config, db)
        await b.on_snapshot(_standalone("pve-b", "db", "10.0.0.20"), b.config, db)

    assert await _hosts(db) == [("db", "10.0.0.20"), ("pve-a", None), ("pve-b", None), ("web", "10.0.0.10")]


async def test_a_host_keyed_by_the_default_name_is_taken_over(db):
    """Hosts an earlier version keyed by the default name are matched by name."""
    db.add(PingHost(name="web", hostname="web", check_type="icmp", enabled=True,
                    source="proxmox", source_detail=f"{DEFAULT_CLUSTER_NAME}:100"))
    await db.commit()
    a = _node("https://pve-a.example.com:8006")
    await a.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), a.config, db)

    rows = (await db.execute(select(PingHost).where(PingHost.name == "web"))).scalars().all()
    assert len(rows) == 1
    assert rows[0].source_detail == "proxmox-config:1:100"


async def test_a_real_cluster_keeps_its_name_as_key(db):
    p = _node("https://pve1.example.com:8006")
    data = {**_standalone("pve1", "web", "10.0.0.10"), "cluster_name": "prod", "clustered": True}
    await p.on_snapshot(data, p.config, db)
    row = (await db.execute(select(PingHost).where(PingHost.name == "web"))).scalar_one()
    assert row.source_detail == "prod:100"


async def _keyed(db):
    rows = (await db.execute(select(PingHost).order_by(PingHost.id))).scalars().all()
    return [(h.name, h.ip_address, h.source_detail) for h in rows if h.name == "web"]


async def test_the_same_guest_name_and_vmid_on_two_standalone_nodes_stays_two_hosts(db):
    a = _node("https://pve-a.example.com:8006")
    b = _node("https://pve-b.example.com:8006")
    expected = [("web", "10.0.0.10", "proxmox-config:1:100"),
                ("web", "10.0.0.20", "proxmox-config:2:100")]
    for _ in range(3):
        await a.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), a.config, db)
        await b.on_snapshot(_standalone("pve-b", "web", "10.0.0.20"), b.config, db)
        assert await _keyed(db) == expected


async def test_a_legacy_host_is_taken_over_by_one_node_only(db):
    db.add(PingHost(name="web", hostname="web", ip_address="10.0.0.10", check_type="icmp",
                    enabled=True, source="proxmox", source_detail=f"{DEFAULT_CLUSTER_NAME}:100"))
    await db.commit()
    a = _node("https://pve-a.example.com:8006")
    b = _node("https://pve-b.example.com:8006")
    for _ in range(2):
        await a.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), a.config, db)
        await b.on_snapshot(_standalone("pve-b", "web", "10.0.0.20"), b.config, db)

    assert await _keyed(db) == [("web", "10.0.0.10", "proxmox-config:1:100"),
                                ("web", "10.0.0.20", "proxmox-config:2:100")]


async def test_a_node_that_joins_a_cluster_keeps_its_hosts(db):
    p = _node("https://pve-a.example.com:8006")
    await p.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), p.config, db)
    data = {**_standalone("pve-a", "web", "10.0.0.10"), "cluster_name": "prod", "clustered": True}
    await p.on_snapshot(data, p.config, db)

    assert await _keyed(db) == [("web", "10.0.0.10", "prod:100")]


async def test_another_clusters_guest_of_the_same_name_is_not_taken(db):
    a = _node("https://pve1.example.com:8006")
    b = _node("https://pve9.example.com:8006")
    for _ in range(2):
        await a.on_snapshot({**_standalone("pve1", "web", "10.0.0.10"),
                             "cluster_name": "prod", "clustered": True}, a.config, db)
        await b.on_snapshot({**_standalone("pve9", "web", "10.0.0.20"),
                             "cluster_name": "lab", "clustered": True}, b.config, db)

    assert await _keyed(db) == [("web", "10.0.0.10", "prod:100"), ("web", "10.0.0.20", "lab:100")]


async def test_a_manual_host_is_still_taken_over_by_name(db):
    db.add(PingHost(name="web", hostname="web", check_type="icmp", enabled=True, source="manual"))
    await db.commit()
    a = _node("https://pve-a.example.com:8006")
    await a.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), a.config, db)

    assert await _keyed(db) == [("web", "10.0.0.10", "proxmox-config:1:100")]


async def test_changing_the_address_keeps_the_hosts(db):
    """The operator edits the URL (IP to FQDN, a new port): no host is duplicated."""
    p = _node("https://pve-a.example.com:8006")
    await p.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), p.config, db)
    before = (await db.execute(select(PingHost))).scalars().all()

    for url in ("https://10.0.0.5:8006", "https://pve-a.example.com"):
        p.config = {"host": url}
        await p.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), p.config, db)

    after = (await db.execute(select(PingHost))).scalars().all()
    assert len(after) == len(before) == 2
    assert await _keyed(db) == [("web", "10.0.0.10", "proxmox-config:1:100")]


async def test_a_host_keyed_by_the_address_is_taken_over(db):
    """Keys of the address form, written by a pre-release build, are this node's own."""
    db.add(PingHost(name="web", hostname="web", check_type="icmp", enabled=True,
                    source="proxmox", source_detail="https://pve-a.example.com:8006:100"))
    await db.commit()
    p = _node("https://pve-a.example.com:8006")
    await p.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), p.config, db)

    assert await _keyed(db) == [("web", "10.0.0.10", "proxmox-config:1:100")]


async def test_a_node_that_leaves_its_cluster_keeps_its_hosts(db):
    """Grouped under the cluster before, its hosts carry the cluster name."""
    db.add(IntegrationConfig(id=1, type="proxmox", name="pve-a", config_json="x",
                             cluster_group="prod"))
    await db.commit()
    p = _node("https://pve-a.example.com:8006")
    clustered = {**_standalone("pve-a", "web", "10.0.0.10"), "cluster_name": "prod", "clustered": True}
    await p.on_snapshot(clustered, p.config, db)
    for _ in range(2):
        await p.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), p.config, db)

    assert await _keyed(db) == [("web", "10.0.0.10", "proxmox-config:1:100")]
    nodes = (await db.execute(select(PingHost).where(PingHost.name == "pve-a"))).scalars().all()
    assert len(nodes) == 1


async def test_without_a_config_id_a_standalone_node_is_scoped_by_its_address(db):
    """A caller outside ingest (no config id) still keeps two nodes apart."""
    a = ProxmoxIntegration({"host": "https://pve-a.example.com:8006"})
    b = ProxmoxIntegration({"host": "https://pve-b.example.com:8006"})
    for _ in range(2):
        await a.on_snapshot(_standalone("pve-a", "web", "10.0.0.10"), a.config, db)
        await b.on_snapshot(_standalone("pve-b", "web", "10.0.0.20"), b.config, db)

    assert await _keyed(db) == [("web", "10.0.0.10", "https://pve-a.example.com:8006:100"),
                                ("web", "10.0.0.20", "https://pve-b.example.com:8006:100")]
