"""Agent volumes that are nearly full (issue #246)."""
import json
from datetime import datetime, timedelta

from sqlalchemy import select

from models.agent import Agent
from models.incident import Incident
from services import agent_disks as ad
from services import condition_incidents as cond

NOW = datetime(2026, 12, 29, 12, 0, 0)
WARN, CRIT, N = 85, 95, 3


def _disk(mount, pct, fs="ext4", total=100.0):
    return {"mount": mount, "device": "/dev/sda1", "fs_type": fs, "total_gb": total,
            "used_gb": total * pct / 100, "pct": pct}


def _reports(stored, disks, times, warning=WARN, critical=CRIT, reports=N):
    for i in range(times):
        stored = ad.merge_report(stored, disks, NOW + timedelta(minutes=i), warning, critical, reports)
    return stored


def _mounts(stored) -> dict:
    return {m["mount"]: m for m in json.loads(stored)["mounts"]}


def _agent(name, disk_states=None, **fields) -> Agent:
    return Agent(**{"name": name, "hostname": name, "token": f"tok-{name}", "enabled": True,
                    "is_probe": False, "last_seen": NOW, "agent_version": "0.9.0",
                    "disk_states": disk_states, **fields})


async def _sync(db, now=NOW):
    notes = await cond.sync_rule(db, ad.RULE, await ad.disk_conditions(db, now),
                                 event_type="agent_disk", resolved_summary="below the limit again")
    await db.commit()
    return notes


async def _open(db):
    return (await db.execute(
        select(Incident).where(Incident.rule == ad.RULE, Incident.status.in_(["open", "acknowledged"]))
    )).scalars().all()


# ── Merge ────────────────────────────────────────────────────────────────────

def test_levels_follow_the_limits_and_zero_turns_a_level_off():
    assert ad.level_of(84.9, WARN, CRIT) == "ok"
    assert ad.level_of(85, WARN, CRIT) == "warning"
    assert ad.level_of(95, WARN, CRIT) == "critical"
    assert ad.level_of(99, WARN, 0) == "warning"
    assert ad.level_of(99, 0, 0) == "ok"


def test_a_full_volume_alerts_only_after_n_reports_in_a_row():
    stored = _reports(None, [_disk("/", 96.0), _disk("/data", 88.2), _disk("/boot", 20.0)], N - 1)
    m = _mounts(stored)
    assert m["/"]["level"] == "critical" and m["/"]["crit"] == N - 1 and not m["/"]["alerting"]
    assert m["/data"]["level"] == "warning" and m["/data"]["over"] == N - 1
    assert m["/boot"]["level"] == "ok" and m["/boot"]["over"] == 0

    m = _mounts(_reports(stored, [_disk("/", 96.0), _disk("/data", 88.2), _disk("/boot", 20.0)], 1))
    assert m["/"]["alerting"] is True
    assert m["/data"]["alerting"] is False, "a warning never opens an incident"


def test_one_report_below_the_limit_breaks_the_streak():
    stored = _reports(None, [_disk("/", 96.0)], N - 1)
    stored = _reports(stored, [_disk("/", 50.0)], 1)
    stored = _reports(stored, [_disk("/", 96.0)], N - 1)
    assert _mounts(stored)["/"]["alerting"] is False


def test_recovery_needs_n_reports_below_the_critical_limit():
    stored = _reports(None, [_disk("/", 96.0)], N)
    stored = _reports(stored, [_disk("/", 94.0)], N - 1)
    m = _mounts(stored)["/"]
    assert m["alerting"] is True and m["level"] == "warning"
    # Flapping around the limit does not resolve and reopen the incident.
    stored = _reports(stored, [_disk("/", 95.5)], 1)
    stored = _reports(stored, [_disk("/", 94.0)], N - 1)
    assert _mounts(stored)["/"]["alerting"] is True
    stored = _reports(stored, [_disk("/", 94.0)], 1)
    assert _mounts(stored)["/"]["alerting"] is False


def test_media_that_are_full_by_design_are_left_out():
    stored = _reports(None, [_disk("/", 40.0), _disk("D:\\", 100.0, fs="CDFS"),
                             _disk("/snap/core/1", 100.0, fs="squashfs"),
                             _disk("/mnt/iso", 100.0, fs="iso9660"),
                             _disk("/empty", 100.0, total=0)], 1)
    assert list(_mounts(stored)) == ["/"]


def test_the_python_agents_fs_key_is_filtered_too():
    # The Linux and Windows Python agents send the type as "fs", not "fs_type".
    disc = {"mount": "D:", "fs": "CDFS", "total_gb": 4.3, "used_gb": 4.3, "pct": 100.0}
    iso = {"mount": "/mnt/iso", "fs": "iso9660", "total_gb": 4.0, "used_gb": 4.0, "pct": 100.0}
    root = {"mount": "/", "fs": "ext4", "total_gb": 50.0, "used_gb": 48.0, "pct": 96.0}
    stored = _reports(None, [disc, iso, root], N)
    assert list(_mounts(stored)) == ["/"]
    assert _mounts(stored)["/"]["level"] == "critical"


def test_a_report_without_a_disk_list_keeps_what_is_stored():
    stored = _reports(None, [_disk("/", 96.0)], 2)
    for nothing in (None, [], "x", {"mount": "/"}):
        assert ad.merge_report(stored, nothing, NOW, WARN, CRIT, N) == stored, nothing
    assert ad.merge_report(None, None, NOW, WARN, CRIT, N) is None


def test_a_disk_list_without_a_usable_volume_clears_the_stored_mounts():
    stored = _reports(None, [_disk("/", 96.0)], 2)
    for nothing in ([{"mount": "/", "pct": "full"}], [{"pct": 99}],
                    [{"mount": "/", "pct": float("nan")}], [{"mount": "/", "pct": True}],
                    [_disk("/", 99.0, total=0)], [_disk("/", 99.0, fs="iso9660")]):
        assert _mounts(ad.merge_report(stored, nothing, NOW, WARN, CRIT, N)) == {}, nothing


def test_an_alerting_volume_that_turns_unusable_stops_alerting():
    # An unmounted USB disk reported with size 0 must not keep its incident.
    stored = _reports(None, [_disk("/mnt/usb", 99.0)], N)
    assert _mounts(stored)["/mnt/usb"]["alerting"]
    stored = _reports(stored, [_disk("/mnt/usb", 99.0, total=0)], N)
    assert "/mnt/usb" not in _mounts(stored)


def test_an_alerting_volume_missing_from_one_report_keeps_alerting():
    # A busy NFS share whose statvfs fails once is left out of one report.
    both = [_disk("/", 40.0), _disk("/mnt/nas", 99.0)]
    stored = _reports(None, both, N)
    assert _mounts(stored)["/mnt/nas"]["alerting"]
    stored = _reports(stored, [_disk("/", 40.0)], 1)
    m = _mounts(stored)["/mnt/nas"]
    assert m["alerting"] is True and m["missing"] == 1 and m["pct"] == 99.0
    stored = _reports(stored, both, 1)
    m = _mounts(stored)["/mnt/nas"]
    assert m["alerting"] is True and "missing" not in m
    # The missing streak starts over once the volume is back.
    stored = _reports(stored, [_disk("/", 40.0)], N - 1)
    assert _mounts(stored)["/mnt/nas"]["alerting"] is True
    stored = _reports(stored, [_disk("/", 40.0)], 1)
    assert "/mnt/nas" not in _mounts(stored)


def test_a_volume_that_is_not_alerting_goes_at_once_when_missing():
    stored = _reports(None, [_disk("/", 40.0), _disk("/mnt/nas", 99.0)], N - 1)
    stored = _reports(stored, [_disk("/", 40.0)], 1)
    assert list(_mounts(stored)) == ["/"]


def test_missing_alerting_volumes_keep_their_place_over_the_mount_cap():
    stored = _reports(None, [_disk("/mnt/nas", 99.0)], N)
    many = [_disk(f"/srv/v{i}", 10.0) for i in range(ad.MAX_MOUNTS + 5)]
    stored = _reports(stored, many, 1)
    m = _mounts(stored)
    assert len(m) == ad.MAX_MOUNTS and m["/mnt/nas"]["alerting"] is True
    assert json.loads(stored)["skipped"] == 6


def test_a_full_volume_after_the_64th_is_still_judged(caplog):
    many = [_disk(f"/srv/v{i}", 10.0) for i in range(ad.MAX_MOUNTS)] + [_disk("/", 99.0)]
    with caplog.at_level("WARNING", logger="nodeglow.agent_disks"):
        stored = _reports(None, many, N)
    mounts = _mounts(stored)
    assert len(mounts) == ad.MAX_MOUNTS
    assert mounts["/"]["alerting"], "the full volume came last and must be judged"
    assert json.loads(stored)["skipped"] == 1
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1, "logged once, not on every report"
    assert "65 usable volumes" in warnings[0].getMessage()


def test_an_alerting_volume_keeps_its_place_among_fuller_ones():
    stored = _reports(None, [_disk("/", 96.0)], N)
    assert _mounts(stored)["/"]["alerting"]
    fuller = [_disk(f"/srv/v{i}", 99.0) for i in range(ad.MAX_MOUNTS)]
    stored = _reports(stored, fuller + [_disk("/", 96.0)], 1)
    assert _mounts(stored)["/"]["alerting"]


def test_fewer_volumes_again_clear_the_skipped_count(caplog):
    many = [_disk(f"/srv/v{i}", 10.0) for i in range(ad.MAX_MOUNTS + 3)]
    stored = _reports(None, many, 1)
    assert json.loads(stored)["skipped"] == 3
    stored = _reports(stored, many[:5], 1)
    assert "skipped" not in json.loads(stored)


def test_a_broken_stored_value_starts_over():
    for broken in ("{", "[]", '{"mounts": 3}', '{"mounts": [1, {"pct": 2}]}'):
        stored = ad.merge_report(broken, [_disk("/", 96.0)], NOW, WARN, CRIT, N)
        assert _mounts(stored)["/"]["crit"] == 1, broken


# ── Incidents ────────────────────────────────────────────────────────────────

async def test_a_critical_volume_opens_one_incident_and_recovery_resolves_it(db):
    full = _agent("backup-srv", _reports(None, [_disk("/", 96.4), _disk("/var", 88.0)], N))
    db.add_all([full, _agent("calm", _reports(None, [_disk("/", 40.0)], N))])
    await db.flush()

    notes = await _sync(db)
    assert [n.title for n in notes] == ["🔴 Incident: Disk almost full: backup-srv /"]
    assert notes[0].severity == "critical"
    assert "/ on agent backup-srv is 96.4 % full" in notes[0].summary
    assert "critical limit of 95 %" in notes[0].summary
    (incident,) = await _open(db)
    assert incident.severity == "critical"
    assert incident.host_ids_hash == ad.incident_key(full.id, "/")

    assert await _sync(db) == [], "one notification, not one per run"

    full.disk_states = _reports(full.disk_states, [_disk("/", 80.0), _disk("/var", 88.0)], N)
    notes = await _sync(db)
    assert [n.title for n in notes] == ["✅ Resolved: Disk almost full: backup-srv /"]
    assert await _open(db) == []


async def test_a_filling_volume_adds_no_timeline_entry_per_run(db):
    from models.incident import IncidentEvent
    full = _agent("backup-srv", _reports(None, [_disk("/", 96.4)], N))
    db.add(full)
    await db.flush()
    await _sync(db)
    for pct in (96.5, 96.7, 97.1):
        full.disk_states = _reports(full.disk_states, [_disk("/", pct)], 1)
        assert await _sync(db) == []
    (incident,) = await _open(db)
    events = (await db.execute(
        select(IncidentEvent).where(IncidentEvent.incident_id == incident.id)
    )).scalars().all()
    assert len(events) == 1, [e.summary for e in events]
    assert "96.4 % full" in events[0].summary


async def test_a_volume_no_longer_reported_or_a_disabled_agent_resolves_it(db):
    gone = _agent("gone", _reports(None, [_disk("/", 40.0), _disk("/mnt/usb", 99.0)], N))
    off = _agent("off", _reports(None, [_disk("/", 99.0)], N))
    db.add_all([gone, off])
    await db.flush()
    assert len(await _sync(db)) == 2

    gone.disk_states = _reports(gone.disk_states, [_disk("/", 40.0)], N)
    off.enabled = False
    notes = await _sync(db)
    assert sorted(n.title for n in notes) == ["✅ Resolved: Disk almost full: gone /mnt/usb",
                                              "✅ Resolved: Disk almost full: off /"]


async def test_a_volume_missing_from_one_report_keeps_its_incident(db):
    both = [_disk("/", 40.0), _disk("/mnt/nas", 99.0)]
    agent = _agent("backup-srv", _reports(None, both, N))
    db.add(agent)
    await db.flush()
    assert len(await _sync(db)) == 1
    (before,) = await _open(db)

    agent.disk_states = _reports(agent.disk_states, [_disk("/", 40.0)], 1)
    assert await _sync(db) == [], "one gap neither resolves nor notifies"
    agent.disk_states = _reports(agent.disk_states, both, 1)
    assert await _sync(db) == [], "back again: no new incident"
    (after,) = await _open(db)
    assert after.id == before.id


async def test_many_full_volumes_in_one_run_are_one_notification(db):
    many = [_disk(f"/mnt/pv{i:02d}", 99.0) for i in range(ad.MAX_MOUNTS)]
    agents = [_agent(f"k8s-{i}", _reports(None, many, N)) for i in range(3)]
    db.add_all(agents)
    await db.flush()

    notes = ad.bundle(await _sync(db))
    assert len(notes) == 1, [n.title for n in notes]
    total = 3 * ad.MAX_INCIDENTS_PER_AGENT
    assert notes[0].title == f"🔴 Incident: {total} volumes nearly full"
    assert notes[0].severity == "critical"
    assert len(await _open(db)) == total

    for a in agents:
        a.disk_states = _reports(a.disk_states, [_disk(f"/mnt/pv{i:02d}", 50.0)
                                                 for i in range(ad.MAX_MOUNTS)], N)
    notes = ad.bundle(await _sync(db))
    assert [n.title for n in notes] == [f"✅ Resolved: {total} volumes below the critical limit again"]
    assert await _open(db) == []


async def test_a_few_full_volumes_keep_their_own_notification(db):
    db.add(_agent("backup-srv", _reports(None, [_disk("/", 99.0), _disk("/data", 97.0)], N)))
    await db.flush()
    notes = ad.bundle(await _sync(db))
    assert sorted(n.title for n in notes) == ["🔴 Incident: Disk almost full: backup-srv /",
                                              "🔴 Incident: Disk almost full: backup-srv /data"]


async def test_one_agent_opens_at_most_a_few_incidents_and_names_the_rest(db):
    disks = [_disk(f"/vol{i}", 96.0 + i * 0.1) for i in range(12)]
    agent = _agent("nas", _reports(None, disks, N))
    db.add(agent)
    await db.flush()
    await _sync(db)
    opened = await _open(db)
    assert len(opened) == ad.MAX_INCIDENTS_PER_AGENT
    assert sorted(i.title for i in opened) == sorted(
        f"Disk almost full: nas /vol{i}" for i in range(11, 11 - ad.MAX_INCIDENTS_PER_AGENT, -1)
    ), "the fullest first"
    from models.incident import IncidentEvent
    first = (await db.execute(
        select(IncidentEvent).where(IncidentEvent.incident_id == opened[0].id)
    )).scalars().first()
    assert "7 more volumes of this agent are at the critical limit too" in first.summary


async def test_renamed_mounts_cannot_push_out_open_incidents(db):
    agent = _agent("nas", _reports(None, [_disk(f"/old{i}", 96.0) for i in range(ad.MAX_INCIDENTS_PER_AGENT)], N))
    db.add(agent)
    await db.flush()
    await _sync(db)
    before = {i.id for i in await _open(db)}

    # The old mounts stay full and many fuller new ones appear.
    agent.disk_states = _reports(
        agent.disk_states,
        [_disk(f"/old{i}", 96.0) for i in range(ad.MAX_INCIDENTS_PER_AGENT)]
        + [_disk(f"/new{i}", 100.0) for i in range(20)], N)
    assert await _sync(db) == []
    assert {i.id for i in await _open(db)} == before


async def test_maintenance_opens_nothing_new_but_keeps_an_open_incident(db):
    from models.ping import PingHost

    early = _agent("early", _reports(None, [_disk("/", 99.0)], N))
    late = _agent("late", _reports(None, [_disk("/", 40.0)], N))
    hosts = [PingHost(name="early", hostname="early", enabled=True, source="agent"),
             PingHost(name="late", hostname="late", enabled=True, source="agent")]
    db.add_all([early, late, *hosts])
    await db.flush()
    assert len(await _sync(db)) == 1

    for h in hosts:
        h.maintenance = True
    late.disk_states = _reports(late.disk_states, [_disk("/", 99.0)], N)
    assert await _sync(db) == []
    (incident,) = await _open(db)
    assert incident.title == "Disk almost full: early /"
    assert str(hosts[0].id) in (incident.host_ids or "")


async def test_an_agent_whose_hosts_are_all_disabled_opens_no_disk_incident(db):
    from models.ping import PingHost

    on = _agent("on", _reports(None, [_disk("/", 99.0)], N))
    off = _agent("off", _reports(None, [_disk("/", 99.0)], N))
    hosts = [PingHost(name="on", hostname="on", enabled=True, source="agent"),
             PingHost(name="off", hostname="off", enabled=True, source="agent")]
    db.add_all([on, off, *hosts])
    await db.flush()
    assert len(await _sync(db)) == 2

    hosts[1].enabled = False
    notes = await _sync(db)
    assert len(notes) == 1, "the disabled host's incident resolves"
    (incident,) = await _open(db)
    assert incident.title == "Disk almost full: on /"


async def test_one_more_volume_is_named_in_the_singular(db):
    disks = [_disk(f"/vol{i}", 96.0) for i in range(ad.MAX_INCIDENTS_PER_AGENT + 1)]
    db.add(_agent("nas", _reports(None, disks, N)))
    await db.flush()
    await _sync(db)
    from models.incident import IncidentEvent
    summaries = (await db.execute(select(IncidentEvent.summary))).scalars().all()
    assert any("1 more volume of this agent is at the critical limit too" in x for x in summaries)


async def test_a_broken_disk_rule_never_costs_the_silence_incidents(db, monkeypatch):
    import sys
    from contextlib import ExitStack, asynccontextmanager
    from unittest.mock import AsyncMock, patch

    from sqlalchemy.ext.asyncio import async_sessionmaker

    import scheduler
    from services import agent_silence

    db.add(_agent("quiet", last_seen=datetime.utcnow() - timedelta(hours=2)))
    await db.commit()

    maker = async_sessionmaker(db.bind, expire_on_commit=False)

    @asynccontextmanager
    async def factory():
        async with maker() as session:
            yield session

    monkeypatch.setenv("NODEGLOW_START_TIME", "0")
    holders = [m for m in list(sys.modules.values())
               if m is not None and getattr(m, "__name__", "").startswith(
                   ("services.", "routers.", "models", "database", "scheduler"))
               and hasattr(m, "AsyncSessionLocal")]
    with ExitStack() as stack:
        for mod in holders:
            stack.enter_context(patch.object(mod, "AsyncSessionLocal", factory))
        stack.enter_context(patch("notifications.notify", new=AsyncMock()))
        stack.enter_context(patch.object(ad, "disk_conditions",
                                         AsyncMock(side_effect=RuntimeError("bad state"))))
        await scheduler.check_agent_silence()

    from services.tenancy import system_scope

    async with maker() as check:
        with system_scope("test: read incidents", audit=False):
            rules = (await check.execute(
                select(Incident.rule).where(Incident.status == "open")
            )).scalars().all()
    assert rules == [agent_silence.RULE]


# ── Overview ─────────────────────────────────────────────────────────────────

async def test_needs_a_look_lists_volumes_over_a_limit_without_an_incident(db):
    db.add_all([
        _agent("backup-srv", _reports(None, [_disk("/", 94.7), _disk("/boot", 30.0)], N)),
        _agent("web", _reports(None, [_disk("/", 88.2)], N)),
        _agent("new", _reports(None, [_disk("/", 90.0)], N - 1)),        # not damped yet
        _agent("db", _reports(None, [_disk("/", 97.0)], N)),             # alerting: its incident covers it
        _agent("off", _reports(None, [_disk("/", 99.0)], N), enabled=False),
    ])
    await db.flush()
    got = await ad.full_disks(db)
    assert [(d["agent_name"], d["mount"], d["pct"], d["level"]) for d in got] == [
        ("backup-srv", "/", 94.7, "warning"),
        ("web", "/", 88.2, "warning"),
    ]


async def test_the_limits_come_from_the_tenant_settings(db):
    from models.settings import set_setting

    assert await ad.limits(db) == (85, 95, 3)
    await set_setting(db, ad.WARNING_SETTING, "70")
    await set_setting(db, ad.CRITICAL_SETTING, "0")
    await set_setting(db, "agent_service_fail_reports", "1")
    assert await ad.limits(db) == (70, 0, 1)
    await set_setting(db, ad.CRITICAL_SETTING, "junk")
    assert (await ad.limits(db))[1] == 95
