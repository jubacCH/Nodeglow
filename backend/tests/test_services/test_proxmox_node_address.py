"""Imported Proxmox nodes carry an address Nodeglow knows to be right (#313).

Host import added every node with its name as the only address. A homelab
node's name rarely resolves anywhere but on the node itself, so the node read
as down minutes after the first collection, while the integration was
collecting from that very node. Seen against a standalone Proxmox VE 9.3.1
node: "Host down: pve1".
"""
from sqlalchemy import select

from integrations.proxmox import (
    DEFAULT_CLUSTER_NAME, ProxmoxIntegration, import_proxmox_hosts, node_address,
    parse_cluster_data, url_address,
)
from models.ping import PingHost

NODE = {"type": "node", "node": "pve1", "id": "node/pve1", "status": "online", "cpu": 0.05,
        "maxcpu": 2, "mem": 1_000_000_000, "maxmem": 3_000_000_000, "disk": 5_000_000_000,
        "maxdisk": 25_000_000_000, "uptime": 600, "level": ""}


def _standalone_status(ip="192.0.2.30"):
    """/cluster/status of a standalone node: no "cluster" entry."""
    return [{"type": "node", "id": "node/pve1", "name": "pve1", "nodeid": 0, "online": 1,
             "local": 1, "ip": ip, "level": ""}]


def _cluster_status():
    return [
        {"type": "cluster", "id": "cluster", "name": "ngtest", "nodes": 2, "quorate": 1,
         "version": 2},
        {"type": "node", "id": "node/pve1", "name": "pve1", "nodeid": 1, "online": 1,
         "local": 1, "ip": "192.0.2.1", "level": ""},
        {"type": "node", "id": "node/pve2", "name": "pve2", "nodeid": 2, "online": 1,
         "local": 0, "ip": "192.0.2.2", "level": ""},
    ]


def _integration(url):
    p = ProxmoxIntegration({"host": url})
    p.config_id = 7
    return p


async def _nodes(db):
    rows = (await db.execute(select(PingHost).order_by(PingHost.name))).scalars().all()
    return [(h.name, h.hostname, h.ip_address) for h in rows]


async def test_a_standalone_node_is_pinged_where_the_integration_reaches_it(db):
    p = _integration("https://198.51.100.7:8006")
    data = parse_cluster_data([NODE], _standalone_status())
    await p.on_snapshot(data, p.config, db)

    # Name kept, address from the URL: not the name that resolves nowhere.
    assert await _nodes(db) == [("pve1", "pve1", "198.51.100.7")]
    # The snapshot itself is left as collected.
    assert data["nodes"][0]["ip"] == "192.0.2.30"


async def test_a_standalone_node_behind_a_name_uses_the_address_it_reports(db):
    p = _integration("https://pve.example.com:8006")
    await p.on_snapshot(parse_cluster_data([NODE], _standalone_status()), p.config, db)
    assert await _nodes(db) == [("pve1", "pve1", "192.0.2.30")]


async def test_cluster_nodes_get_the_address_each_reports(db):
    pve2 = {**NODE, "node": "pve2", "id": "node/pve2"}
    p = _integration("https://192.0.2.1:8006")
    await p.on_snapshot(parse_cluster_data([NODE, pve2], _cluster_status()), p.config, db)
    # The URL names one member; it is not the address of the other.
    assert await _nodes(db) == [("pve1", "pve1", "192.0.2.1"), ("pve2", "pve2", "192.0.2.2")]


async def test_a_node_imported_without_address_gets_one(db):
    """Installations upgraded from 2.0.0 have their nodes stored by name only."""
    db.add(PingHost(name="pve1", hostname="pve1", check_type="icmp", enabled=True,
                    source="proxmox", source_detail="proxmox-config:7:node:pve1"))
    await db.commit()
    p = _integration("https://198.51.100.7:8006")
    await p.on_snapshot(parse_cluster_data([NODE], _standalone_status()), p.config, db)
    assert await _nodes(db) == [("pve1", "pve1", "198.51.100.7")]


async def test_an_address_set_on_a_node_is_kept(db):
    """The reported address only fills a blank; it does not overwrite one.

    Against Proxmox VE 9.3.1 behind a URL by name, the node reported an
    address Nodeglow cannot reach (its NAT side). The import overwrote the
    working address the operator had set, on every collection, and the node
    read as down. Unlike a guest's config address, the one a node reports is
    no proof that it answers from here.
    """
    db.add(PingHost(name="pve1", hostname="pve1", ip_address="198.51.100.7", check_type="icmp",
                    enabled=True, source="proxmox", source_detail="proxmox-config:7:node:pve1"))
    await db.commit()
    p = _integration("https://pve.example.com:8006")
    for _ in range(2):
        await p.on_snapshot(parse_cluster_data([NODE], _standalone_status()), p.config, db)
    assert await _nodes(db) == [("pve1", "pve1", "198.51.100.7")]


async def test_a_standalone_node_follows_a_changed_integration_url(db):
    """The node was re-addressed and the operator updated the integration URL.

    Collection reaches the node at the new URL, so the host follows it. Kept
    at the old address, it would read "Host down" for good while the
    integration collects from that very node.
    """
    old = _integration("https://198.51.100.7:8006")
    await old.on_snapshot(parse_cluster_data([NODE], _standalone_status()), old.config, db)
    new = _integration("https://198.51.100.8:8006")
    await new.on_snapshot(parse_cluster_data([NODE], _standalone_status()), new.config, db)
    assert await _nodes(db) == [("pve1", "pve1", "198.51.100.8")]


async def test_an_address_entered_for_a_standalone_node_beats_the_url(db):
    """What the operator entered as "Hostname or IP" stays, URL or not."""
    db.add(PingHost(name="pve1", hostname="192.0.2.77", ip_address="192.0.2.77",
                    check_type="icmp", enabled=True, source="proxmox",
                    source_detail="proxmox-config:7:node:pve1"))
    await db.commit()
    p = _integration("https://198.51.100.7:8006")
    await p.on_snapshot(parse_cluster_data([NODE], _standalone_status()), p.config, db)
    assert await _nodes(db) == [("pve1", "192.0.2.77", "192.0.2.77")]


async def test_a_node_given_another_name_is_not_refilled(db):
    """The operator entered a name for the node host: it is pinged by that name."""
    db.add(PingHost(name="pve1", hostname="pve1.lan.example", check_type="icmp",
                    enabled=True, source="proxmox", source_detail="proxmox-config:7:node:pve1"))
    await db.commit()
    p = _integration("https://pve.example.com:8006")
    await p.on_snapshot(parse_cluster_data([NODE], _standalone_status()), p.config, db)
    assert await _nodes(db) == [("pve1", "pve1.lan.example", None)]


async def test_a_guest_address_still_follows_its_config(db):
    """Guests keep the overwrite: their config address is the authoritative one."""
    db.add(PingHost(name="web", hostname="web", ip_address="198.51.100.9", check_type="icmp",
                    enabled=True, source="proxmox", source_detail="proxmox-config:7:100"))
    await db.commit()
    data = parse_cluster_data([NODE], _standalone_status())
    data["vms"] = [{"id": 100, "name": "web", "ip": "192.0.2.40", "running": True}]
    await import_proxmox_hosts("proxmox-config:7", data, db)
    rows = dict((n, ip) for n, _, ip in await _nodes(db))
    assert rows["web"] == "192.0.2.40"


async def test_a_node_without_a_usable_address_keeps_its_name(db):
    data = parse_cluster_data([NODE], _standalone_status(ip="127.0.1.1"))
    assert "ip" not in data["nodes"][0]
    await import_proxmox_hosts("proxmox-config:7", data, db)
    assert await _nodes(db) == [("pve1", "pve1", None)]


def test_only_literal_reachable_addresses_count():
    assert node_address("192.0.2.5") == "192.0.2.5"
    assert node_address("2001:db8::5") == "2001:db8::5"
    for bad in (None, "", "pve1", "127.0.0.1", "127.0.1.1", "0.0.0.0", "::1", "fe80::1", "224.0.0.1"):
        assert node_address(bad) is None, bad
    assert url_address("https://192.0.2.5:8006") == "192.0.2.5"
    assert url_address("https://[2001:db8::5]:8006/") == "2001:db8::5"
    assert url_address("https://pve.example.com:8006") is None
    assert url_address("https://[broken:8006") is None
    assert url_address(None) is None


def test_the_default_name_is_not_a_cluster():
    """Guard for the standalone rule: no "cluster" entry, not clustered."""
    data = parse_cluster_data([NODE], _standalone_status())
    assert data["cluster_name"] == DEFAULT_CLUSTER_NAME
    assert data["clustered"] is False
