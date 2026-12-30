"""The discovered ports card tells "not scanned yet" from "no open ports" (#260)."""
import json
from datetime import datetime, timedelta
from unittest.mock import patch

from tests.test_routers.conftest import make_client


async def _seed_host(sf, **kw):
    from models.ping import PingHost

    async with sf() as db:
        host = PingHost(name="web", hostname="10.0.0.90", **kw)
        db.add(host)
        await db.commit()
        return host.id


async def test_never_scanned_host_reports_no_scan():
    async with make_client() as (client, sf):
        host_id = await _seed_host(sf)
        resp = await client.get(f"/hosts/api/{host_id}/discovered-ports")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["scanned_at"] is None
    assert body["ports"] == []


async def test_scan_without_open_ports_records_the_scan():
    async with make_client() as (client, sf):
        host_id = await _seed_host(sf)
        before = datetime.utcnow()
        with patch("services.port_discovery.scan_host_ports", return_value=[]):
            resp = await client.post(f"/hosts/api/{host_id}/scan-ports")
        assert resp.status_code == 200, resp.text
        assert resp.json()["scanned_at"] is not None
        assert resp.json()["ports"] == []

        resp = await client.get(f"/hosts/api/{host_id}/discovered-ports")
    body = resp.json()
    scanned = datetime.fromisoformat(body["scanned_at"].removesuffix("Z"))
    assert scanned >= before.replace(microsecond=0)
    assert body["ports"] == []


async def test_scheduled_scan_records_the_scan_per_host():
    from models.ping import PingHost
    from services.port_discovery import upsert_discovered_ports

    async with make_client() as (client, sf):
        host_id = await _seed_host(sf)
        async with sf() as db:
            await upsert_discovered_ports(db, host_id, [{"port": 22, "service": "ssh"}])
        async with sf() as db:
            host = await db.get(PingHost, host_id)
            assert host.ports_scanned_at is not None

        resp = await client.get(f"/hosts/api/{host_id}/discovered-ports")
    body = resp.json()
    assert body["scanned_at"] is not None
    assert [p["port"] for p in body["ports"]] == [22]


# The scheduler does not run in tests; pretend the job is scheduled so the
# per-host checks decide, not the missing job.
_NEXT_RUN = datetime(2030, 1, 1, 12, 0, 0)


async def _next_scan_at(**host_kw):
    async with make_client() as (client, sf):
        host_id = await _seed_host(sf, **host_kw)
        with patch("routers.ping._next_port_scan", return_value=_NEXT_RUN):
            resp = await client.get(f"/hosts/api/{host_id}/discovered-ports")
    assert resp.status_code == 200, resp.text
    return resp.json()["next_scan_at"]


async def test_enabled_host_reports_next_scan():
    assert await _next_scan_at() == "2030-01-01T12:00:00Z"


async def test_disabled_host_has_no_next_scan():
    assert await _next_scan_at(enabled=False) is None


async def test_host_in_manual_maintenance_has_no_next_scan():
    assert await _next_scan_at(maintenance=True) is None


async def test_expired_manual_maintenance_reports_next_scan():
    past = datetime.utcnow() - timedelta(hours=1)
    assert await _next_scan_at(maintenance=True, maintenance_until=past) == "2030-01-01T12:00:00Z"


async def test_host_in_maintenance_window_has_no_next_scan():
    from models.maintenance import MaintenanceWindow

    async with make_client() as (client, sf):
        host_id = await _seed_host(sf)
        now = datetime.utcnow()
        async with sf() as db:
            db.add(MaintenanceWindow(name="Firmware update", kind="once",
                                     starts_at=now - timedelta(minutes=30),
                                     ends_at=now + timedelta(minutes=30),
                                     host_ids=json.dumps([host_id])))
            await db.commit()
        with patch("routers.ping._next_port_scan", return_value=_NEXT_RUN):
            resp = await client.get(f"/hosts/api/{host_id}/discovered-ports")
    assert resp.status_code == 200, resp.text
    assert resp.json()["next_scan_at"] is None


def _scheduler_with_port_job(next_run_time=None):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    sched = AsyncIOScheduler()
    kw = {"next_run_time": next_run_time} if next_run_time else {}
    sched.add_job(lambda: None, "interval", hours=6, id="port_discovery", **kw)
    return sched


async def test_next_scan_reported_when_scheduler_runs():
    from routers.ping import _next_port_scan

    sched = _scheduler_with_port_job()
    sched.start()
    try:
        assert _next_port_scan(sched) is not None
    finally:
        sched.shutdown(wait=False)


async def test_paused_scheduler_reports_no_next_scan():
    """An HA standby starts its scheduler paused: no job runs on that node."""
    from routers.ping import _next_port_scan

    sched = _scheduler_with_port_job()
    sched.start(paused=True)
    try:
        assert sched.running  # APScheduler counts a paused scheduler as running
        assert _next_port_scan(sched) is None
    finally:
        sched.shutdown(wait=False)


async def test_overdue_next_run_is_not_reported():
    """A next run time in the past is no promise of a scan."""
    from datetime import timezone
    from types import SimpleNamespace

    from apscheduler.schedulers.base import STATE_RUNNING

    from routers.ping import _next_port_scan

    past = datetime.now(timezone.utc) - timedelta(hours=1)
    sched = SimpleNamespace(
        state=STATE_RUNNING,
        get_job=lambda _id: SimpleNamespace(next_run_time=past),
    )
    assert _next_port_scan(sched) is None
