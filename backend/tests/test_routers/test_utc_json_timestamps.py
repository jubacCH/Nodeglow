"""JSON timestamps carry their UTC zone (#256).

The schema stores naive UTC. ``str(dt)`` gives "2026-12-28 16:32:29.986949",
which ``new Date()`` in the browser reads as local time: east of UTC a port
found a minute ago showed as "1h ago". Every endpoint here must send the time
with a Z, as ``services.host_state.iso()`` does.
"""
from datetime import datetime

from tests.test_routers.conftest import make_client

SEEN = datetime(2026, 12, 28, 16, 32, 29, 986949)
SEEN_ISO = "2026-12-28T16:32:29.986949Z"


async def _seed_port(sf):
    from models.discovered_port import DiscoveredPort
    from models.ping import PingHost

    async with sf() as db:
        host = PingHost(name="web", hostname="10.0.0.90")
        db.add(host)
        await db.flush()
        db.add(DiscoveredPort(host_id=host.id, port=80, protocol="tcp", status="new",
                              last_open=True, first_seen=SEEN, last_seen=SEEN))
        await db.commit()
        return host.id


async def test_discovered_ports_carry_utc_zone():
    async with make_client() as (client, sf):
        host_id = await _seed_port(sf)
        resp = await client.get(f"/hosts/api/{host_id}/discovered-ports")
    assert resp.status_code == 200
    port = resp.json()["ports"][0]
    assert port["first_seen"] == SEEN_ISO
    assert port["last_seen"] == SEEN_ISO


async def test_task_ports_carry_utc_zone():
    async with make_client() as (client, sf):
        await _seed_port(sf)
        resp = await client.get("/api/tasks")
    assert resp.status_code == 200
    ports = [p for group in resp.json().values() if isinstance(group, list)
             for p in group if isinstance(p, dict) and p.get("port") == 80]
    assert ports, resp.json()
    for p in ports:
        assert p["first_seen"] == SEEN_ISO
        assert p["last_seen"] == SEEN_ISO


async def test_rule_last_triggered_carries_utc_zone():
    from models.alert_rule import AlertRule

    async with make_client() as (client, sf):
        async with sf() as db:
            db.add(AlertRule(name="r", source_type="ping", field_path="latency_ms",
                             operator="gt", threshold="100", last_triggered_at=SEEN))
            db.add(AlertRule(name="never", source_type="ping", field_path="latency_ms",
                             operator="gt", threshold="100"))
            await db.commit()
        resp = await client.get("/api/v1/rules")
    assert resp.status_code == 200
    by_name = {r["name"]: r for r in resp.json()}
    assert by_name["r"]["last_triggered_at"] == SEEN_ISO
    assert by_name["never"]["last_triggered_at"] is None


async def test_log_templates_carry_utc_zone():
    from models.log_template import LogTemplate

    async with make_client() as (client, sf):
        async with sf() as db:
            db.add(LogTemplate(template_hash="abc", template="Failed password for <*>",
                               first_seen=SEEN, last_seen=SEEN))
            await db.commit()
        resp = await client.get("/syslog/api/templates")
    assert resp.status_code == 200
    tpl = resp.json()["templates"][0]
    assert tpl["first_seen"] == SEEN_ISO
    assert tpl["last_seen"] == SEEN_ISO


async def test_dashboard_recent_incidents_carry_utc_zone():
    from models.incident import Incident

    async with make_client() as (client, sf):
        async with sf() as db:
            db.add(Incident(rule="r", title="Down", severity="warning", status="open",
                            created_at=SEEN))
            await db.commit()
        resp = await client.get("/api/dashboard")
    assert resp.status_code == 200
    incidents = resp.json()["recent_incidents"]
    assert incidents and incidents[0]["created_at"] == SEEN_ISO
