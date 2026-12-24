"""Incidents for agents whose self-update keeps failing (issue #204)."""
import json
from datetime import datetime, timedelta

from sqlalchemy import select

from models.agent import Agent
from models.incident import Incident
from services import agent_update as upd
from services import condition_incidents as cond

NOW = datetime(2026, 12, 24, 12, 0, 0)


def _status(hours_ago, error="Hash verification failed"):
    return json.dumps({"error": error, "attempts": 3, "reported_at": NOW.isoformat(),
                       "failed_since": (NOW - timedelta(hours=hours_ago)).isoformat()})


def _agent(name, status=None, **fields) -> Agent:
    return Agent(**{"name": name, "hostname": name, "token": f"tok-{name}", "enabled": True,
                    "is_probe": False, "last_seen": NOW, "agent_version": "0.9.0",
                    "update_status": status, **fields})


async def _sync(db, now=NOW):
    notes = await cond.sync_rule(db, upd.RULE, await upd.failing_conditions(db, now),
                                 event_type="agent_update_failing", resolved_summary="works again")
    await db.commit()
    return notes


async def _open(db):
    return (await db.execute(
        select(Incident).where(Incident.rule == upd.RULE, Incident.status == "open")
    )).scalars().all()


async def test_a_day_of_failed_updates_is_an_incident_and_a_working_check_resolves_it(db):
    web = _agent("web", _status(25))
    db.add_all([web, _agent("db", _status(2)), _agent("ok"),
                _agent("off", _status(100), enabled=False)])
    await db.flush()

    notes = await _sync(db)
    assert [n.title for n in notes] == ["🔴 Incident: Self-update failing: web"]
    assert "for 25 hours (since 2026-12-23 11:00 UTC) and stays on version 0.9.0" in notes[0].summary
    assert "Last error: Hash verification failed." in notes[0].summary
    (incident,) = await _open(db)
    assert incident.severity == "warning" and incident.host_ids_hash == f"au:{web.id}"

    assert await _sync(db) == [], "one notification, not one per run"

    # A restarted agent says nothing before its first check: the incident stays.
    web.update_status = upd.merge_status(web.update_status, None, NOW)
    assert await _sync(db) == []
    assert len(await _open(db)) == 1

    web.update_status = upd.merge_status(web.update_status, {"ok": True}, NOW)
    notes = await _sync(db)
    assert [n.title for n in notes] == ["✅ Resolved: Self-update failing: web"]
    assert await _open(db) == []


async def test_the_incident_names_the_agents_host(db):
    from models.ping import PingHost

    host = PingHost(name="web", hostname="web.example.com", enabled=True)
    db.add_all([_agent("web", _status(30)), host])
    await db.flush()
    await _sync(db)
    (incident,) = await _open(db)
    assert str(host.id) in (incident.host_ids or "")


def test_the_start_never_lies_in_the_future():
    got = json.loads(upd.merge_status(None, {"error": "e", "failed_since": "2099-01-01T00:00:00Z",
                                             "attempts": 2}, NOW))
    assert got["failed_since"] == NOW.isoformat()


def test_a_host_clock_that_is_behind_never_makes_one_failed_check_due():
    """A board without a battery backed clock boots after a weekend off; its
    first check fails before NTP synced. The agent's start of the failures
    says days ago: the server counts from its own first failing report."""
    for skewed in ("2026-12-21T12:00:00Z", "2026-12-24T10:00:00+02:00", "2026-12-24T11:59:00Z"):
        stored = upd.merge_status(None, {"error": "download failed: connection refused",
                                         "failed_since": skewed, "attempts": 1}, NOW)
        assert json.loads(stored)["failed_since"] == NOW.isoformat(), skewed
        pi = _agent("pi01", stored)
        assert upd.failing_condition(pi, NOW + timedelta(minutes=1)) is None, skewed
        # Still failing a day later (by the server's clock): now it is due.
        later = NOW + upd.FAILING_AFTER
        pi.update_status = upd.merge_status(pi.update_status, {
            "error": "download failed: connection refused", "failed_since": skewed,
            "attempts": 289}, later)
        assert json.loads(pi.update_status)["failed_since"] == NOW.isoformat(), skewed
        assert upd.failing_condition(pi, later) is not None, skewed


def test_only_a_working_check_or_a_new_version_clears_a_failure():
    stored = _status(30)
    for nothing in (None, "broken", 7, [], {}, {"ok": False}, {"ok": "yes"}, {"error": ""}):
        kept = json.loads(upd.merge_status(stored, nothing, NOW))
        assert kept.pop("unreported_since") == NOW.isoformat(), nothing
        assert kept == json.loads(stored), nothing
        assert upd.merge_status(None, nothing, NOW) is None, nothing
    assert upd.merge_status(stored, {"ok": True}, NOW) is None
    # The update went through (or the agent was reinstalled): a new start.
    assert upd.merge_status(stored, None, NOW, version_changed=True) is None
    got = json.loads(upd.merge_status(stored, {"error": "e", "failed_since": NOW.isoformat(),
                                               "attempts": 1}, NOW, version_changed=True))
    assert got["failed_since"] == NOW.isoformat()


def test_a_failure_lapses_after_an_hour_of_heartbeats_without_a_report():
    """An agent replaced by a build that cannot report says nothing forever:
    its last failure must not stay (and keep an incident open) for good."""
    stored = _status(30)
    first = upd.merge_status(stored, None, NOW + timedelta(minutes=1))
    assert json.loads(first)["unreported_since"] == (NOW + timedelta(minutes=1)).isoformat()
    # Counted from the first heartbeat without a report, not from the last one.
    later = NOW + timedelta(minutes=1) + upd.KEEP_UNREPORTED
    assert upd.merge_status(first, None, later) == first
    assert upd.merge_status(first, None, later + timedelta(seconds=1)) is None
    # Reported again in time: the count starts over, the start of the failures stays.
    again = json.loads(upd.merge_status(first, {"error": "e", "failed_since": later.isoformat(),
                                                "attempts": 1}, later))
    assert "unreported_since" not in again
    assert again["reported_at"] == later.isoformat()
    assert again["failed_since"] == (NOW - timedelta(hours=30)).isoformat()
    # A failing report after the lapse starts a new run.
    fresh = json.loads(upd.merge_status(None, {"error": "e", "failed_since": later.isoformat(),
                                               "attempts": 1}, later + timedelta(seconds=2)))
    assert fresh["failed_since"] == (later + timedelta(seconds=2)).isoformat()


async def test_a_host_that_was_off_keeps_its_failure_and_its_incident(db):
    """Off for hours (a nightly shutdown, a laptop): the agent restarts, sends
    one heartbeat before its first check, then fails again counting from its
    own start. Neither the earlier start nor the open incident may go."""
    web = _agent("web", _status(25))
    db.add(web)
    await db.flush()
    await _sync(db)
    assert len(await _open(db)) == 1

    back = NOW + timedelta(hours=2)
    web.update_status = upd.merge_status(web.update_status, None, back)
    assert await _sync(db, back) == []
    web.update_status = upd.merge_status(
        web.update_status, {"error": "e", "failed_since": back.isoformat(), "attempts": 1},
        back + timedelta(minutes=1))
    assert json.loads(web.update_status)["failed_since"] == (NOW - timedelta(hours=25)).isoformat()
    assert await _sync(db, back + timedelta(minutes=2)) == []
    assert len(await _open(db)) == 1

    # Days off work the same way.
    away = back + timedelta(days=3)
    web.update_status = upd.merge_status(web.update_status, None, away)
    web.update_status = upd.merge_status(
        web.update_status, {"error": "e", "failed_since": away.isoformat(), "attempts": 1},
        away + timedelta(minutes=1))
    assert json.loads(web.update_status)["failed_since"] == (NOW - timedelta(hours=25)).isoformat()
    assert await _sync(db, away + timedelta(minutes=2)) == []
    assert len(await _open(db)) == 1


def test_control_characters_in_the_error_come_out_clean():
    """The text goes into incident summaries: a NUL makes Postgres refuse the row."""
    got = json.loads(upd.merge_status(None, {"error": "boom\x00x\r\n\tnext\x1b[31m\u202eend",
                                             "attempts": 1}, NOW))
    assert got["error"] == "boom x next [31m end"
    for nothing in ("\x00", "\x00\x01 \n"):
        assert upd.merge_status(None, {"error": nothing}, NOW) is None
    # A text stored before the cleaning comes out clean as well.
    dirty = _agent("web", _status(30, error="bad\x00byte"))
    assert upd.update_view(dirty)["error"] == "bad byte"
    assert "Last error: bad byte." in upd.failing_condition(dirty, NOW).summary


def test_timestamps_at_the_edge_of_the_date_range_are_ignored():
    for edge in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:00:00-05:00"):
        got = json.loads(upd.merge_status(None, {"error": "e", "failed_since": edge,
                                                 "attempts": 1}, NOW))
        assert got["failed_since"] == NOW.isoformat(), edge


async def test_a_broken_update_rule_never_costs_the_silence_incidents(db, monkeypatch):
    import sys
    from contextlib import ExitStack, asynccontextmanager
    from unittest.mock import AsyncMock, patch

    from sqlalchemy.ext.asyncio import async_sessionmaker

    import scheduler
    from services import agent_silence

    db.add(_agent("quiet", _status(30), last_seen=datetime.utcnow() - timedelta(hours=2)))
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
        stack.enter_context(patch.object(upd, "failing_conditions",
                                         AsyncMock(side_effect=RuntimeError("bad report"))))
        try:
            await scheduler.check_agent_silence()
        except RuntimeError:
            pass  # the job may report its failure; the silence incident must stand

    from services.tenancy import system_scope

    async with maker() as check:
        with system_scope("test: read incidents", audit=False):
            rules = (await check.execute(
                select(Incident.rule).where(Incident.status == "open")
            )).scalars().all()
    assert rules == [agent_silence.RULE]


async def test_one_cause_on_the_server_is_one_notification_not_one_per_agent(db):
    """A broken agent binary after a server upgrade fails every agent's
    update within one check interval, so all of them cross the day together.
    Each keeps its incident; the channels get one message to open and one to
    resolve, not 60 of each."""
    from services import agent_silence

    agents = [_agent(f"web{i:02d}", _status(25)) for i in range(60)]
    db.add_all(agents)
    await db.flush()

    notes = upd.bundle(await _sync(db))
    assert len(await _open(db)) == 60
    assert [n.title for n in notes] == ["🔴 Incident: 60 agents cannot update themselves"]
    assert notes[0].summary.startswith("web00, web01, ") and notes[0].summary.endswith(" and 52 more.")
    assert notes[0].severity == "warning" and notes[0].link_path == "/incidents"

    for agent in agents:
        agent.update_status = upd.merge_status(agent.update_status, {"ok": True}, NOW)
    notes = upd.bundle(await _sync(db))
    assert await _open(db) == []
    assert [n.title for n in notes] == ["✅ Resolved: 60 agents update themselves again"]

    # A few stay one message each, and the silence wording is untouched.
    few = [cond.Note(f"🔴 Incident: Self-update failing: a{i}", "s", "warning", i)
           for i in range(agent_silence.BUNDLE_FROM - 1)]
    assert upd.bundle(few) == few


async def test_the_job_bundles_the_update_notifications(db, monkeypatch):
    """The job sends the update notes through the bundler."""
    import sys
    from contextlib import ExitStack, asynccontextmanager
    from unittest.mock import AsyncMock, patch

    from sqlalchemy.ext.asyncio import async_sessionmaker

    import scheduler

    now = datetime.utcnow()
    status = json.dumps({"error": "e", "attempts": 3, "reported_at": now.isoformat(),
                         "failed_since": (now - timedelta(hours=25)).isoformat()})
    db.add_all([_agent(f"web{i:02d}", status, last_seen=now) for i in range(5)])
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
        notify = stack.enter_context(patch("notifications.notify", new=AsyncMock()))
        await scheduler.check_agent_silence()
    titles = [c.args[0] for c in notify.call_args_list]
    assert titles == ["🔴 Incident: 5 agents cannot update themselves"]
