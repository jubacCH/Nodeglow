"""Tests for self-monitoring — Nodeglow noticing that it stopped collecting.

A monitoring product that silently stops monitoring is the worst failure mode
there is: the UI still renders, so nobody looks. Two real cases motivated this:
the ClickHouse ping insert failed on every run for four months while the job
reported success, and disk_space_check failed 2729 times unnoticed.
"""
from services.self_check import (
    DataSource,
    evaluate_freshness,
    evaluate_job,
)

NOW = 1_000_000.0


# ── Data freshness ───────────────────────────────────────────────────────────

PING = DataSource(key="ping_checks", label="Ping checks", max_age_seconds=300)


def test_fresh_data_is_no_problem():
    assert evaluate_freshness(PING, last_seen=NOW - 60, now=NOW) is None


def test_stale_data_is_reported():
    problem = evaluate_freshness(PING, last_seen=NOW - 3600, now=NOW)

    assert problem is not None
    assert problem.key == "ping_checks"
    assert "Ping checks" in problem.title
    assert "1h" in problem.summary or "3600" in problem.summary


def test_data_that_never_arrived_is_reported():
    """The exact production case: the table was empty for four months."""
    problem = evaluate_freshness(PING, last_seen=None, now=NOW)

    assert problem is not None
    assert "no data" in problem.summary.lower()


def test_inactive_source_is_skipped():
    """A customer without syslog configured must not get syslog alarms."""
    assert evaluate_freshness(PING, last_seen=None, now=NOW, active=False) is None


def test_exactly_at_threshold_is_still_ok():
    assert evaluate_freshness(PING, last_seen=NOW - 300, now=NOW) is None


# ── Job health ───────────────────────────────────────────────────────────────

def test_recently_successful_job_is_no_problem():
    problem = evaluate_job(
        "ping_checks", last_success=NOW - 30, now=NOW,
        interval_seconds=60, process_start=NOW - 10_000,
    )
    assert problem is None


def test_job_that_stopped_succeeding_is_reported():
    """disk_space_check: ran every 30 min, never once succeeded."""
    problem = evaluate_job(
        "disk_space_check", last_success=None, now=NOW,
        interval_seconds=1800, process_start=NOW - 10_000,
    )

    assert problem is not None
    assert problem.key == "job:disk_space_check"
    assert "disk_space_check" in problem.title


def test_job_gets_grace_period_after_process_start():
    """A freshly started process must not alarm before the job could even run."""
    problem = evaluate_job(
        "ssl_expiry", last_success=None, now=NOW,
        interval_seconds=21600, process_start=NOW - 60,
    )
    assert problem is None


def test_job_late_beyond_grace_factor_is_reported():
    problem = evaluate_job(
        "correlation", last_success=NOW - 500, now=NOW,
        interval_seconds=60, process_start=NOW - 10_000,
    )
    assert problem is not None


def test_job_slightly_late_is_tolerated():
    """One skipped cycle is normal under load and must not page anyone."""
    problem = evaluate_job(
        "correlation", last_success=NOW - 90, now=NOW,
        interval_seconds=60, process_start=NOW - 10_000,
    )
    assert problem is None


# ── Wiring ───────────────────────────────────────────────────────────────────

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest


class FakeTrigger:
    def __init__(self, seconds):
        self.interval = timedelta(seconds=seconds)


class FakeJob:
    def __init__(self, job_id, seconds):
        self.id = job_id
        self.trigger = FakeTrigger(seconds)


class FakeCronTrigger:
    """A cron job has no fixed interval to judge against."""


class FakeCronJob:
    def __init__(self, job_id):
        self.id = job_id
        self.trigger = FakeCronTrigger()


class FakeScheduler:
    def __init__(self, jobs):
        self._jobs = jobs

    def get_jobs(self):
        return self._jobs


def test_job_intervals_reads_interval_jobs_and_skips_cron():
    from services.self_check import _job_intervals

    scheduler = FakeScheduler([
        FakeJob("ping_checks", 60),
        FakeJob("correlation", 60),
        FakeCronJob("cleanup"),
    ])

    intervals = _job_intervals(scheduler)

    assert intervals == {"ping_checks": 60.0, "correlation": 60.0}
    assert "cleanup" not in intervals


async def test_collect_problems_flags_empty_ping_table(db):
    """End-to-end over the wiring: the exact production failure."""
    from services.self_check import collect_problems

    scheduler = FakeScheduler([FakeJob("ping_checks", 60)])

    with patch("services.self_check._active_sources", new=AsyncMock(
                return_value={"ping_checks": True})), \
         patch("services.self_check._last_seen", new=AsyncMock(return_value=None)), \
         patch("prometheus_client.REGISTRY.get_sample_value", return_value=NOW - 30):
        problems = await collect_problems(
            db, scheduler, now=NOW, process_start=NOW - 10_000
        )

    keys = {p.key for p in problems}
    assert "ping_checks" in keys


async def test_collect_problems_quiet_when_healthy(db):
    """No incidents on a healthy install — this must not cry wolf."""
    from services.self_check import collect_problems

    scheduler = FakeScheduler([FakeJob("ping_checks", 60)])

    with patch("services.self_check._active_sources", new=AsyncMock(
                return_value={"ping_checks": True})), \
         patch("services.self_check._last_seen", new=AsyncMock(return_value=NOW - 30)), \
         patch("prometheus_client.REGISTRY.get_sample_value", return_value=NOW - 30):
        problems = await collect_problems(
            db, scheduler, now=NOW, process_start=NOW - 10_000
        )

    assert problems == []


async def test_unused_features_never_alarm(db):
    """An install without ping hosts or agents must stay silent."""
    from services.self_check import collect_problems

    with patch("services.self_check._active_sources", new=AsyncMock(return_value={})), \
         patch("services.self_check._last_seen", new=AsyncMock(return_value=None)):
        problems = await collect_problems(
            db, FakeScheduler([]), now=NOW, process_start=NOW - 10_000
        )

    assert problems == []


async def test_run_self_check_opens_and_later_resolves_incident(db):
    """A detected problem raises an incident; once it clears, it resolves.

    Without the resolve half, a one-off blip would leave an incident open
    forever and operators would learn to ignore the list.
    """
    from sqlalchemy import select

    from models.incident import Incident
    from services.self_check import SELF_CHECK_RULE, Problem, run_self_check

    scheduler = FakeScheduler([])
    broken = [Problem(key="ping_checks", title="Ping checks: no data recorded",
                      severity="critical", summary="nothing arriving")]

    with patch("services.self_check.collect_problems", new=AsyncMock(return_value=broken)), \
         patch("notifications.notify", new=AsyncMock()):
        await run_self_check(db, scheduler, NOW, NOW - 10_000)

    opened = (await db.execute(
        select(Incident).where(Incident.rule == SELF_CHECK_RULE)
    )).scalars().all()
    assert len(opened) == 1
    assert opened[0].status == "open"

    # Next pass: the problem is gone.
    with patch("services.self_check.collect_problems", new=AsyncMock(return_value=[])), \
         patch("notifications.notify", new=AsyncMock()):
        await run_self_check(db, scheduler, NOW + 600, NOW - 10_000)

    after = (await db.execute(
        select(Incident).where(Incident.rule == SELF_CHECK_RULE)
    )).scalars().all()
    assert len(after) == 1, "must not create a second incident"
    assert after[0].status == "resolved"
    assert after[0].resolved_at is not None


# ── Regressions from the first production day ────────────────────────────────

async def test_stale_agent_registrations_do_not_count_as_active(db):
    """Agents that stopped reporting months ago are decommissioned, not broken.

    Production had 14 registered agents last seen in April. Counting rows alone
    made the check alarm on missing agent metrics forever — a false positive
    that trains operators to ignore the incident list.
    """
    from datetime import datetime, timedelta

    from models.agent import Agent
    from services.self_check import _active_sources

    db.add(Agent(name="old", hostname="old.example", token="t1",
                 last_seen=datetime.utcnow() - timedelta(days=120)))
    await db.commit()

    active = await _active_sources(db)

    assert active["agent_metrics"] is False


async def test_recently_seen_agent_counts_as_active(db):
    """An agent reporting normally must still be watched."""
    from datetime import datetime, timedelta

    from models.agent import Agent
    from services.self_check import _active_sources

    db.add(Agent(name="live", hostname="live.example", token="t2",
                 last_seen=datetime.utcnow() - timedelta(hours=1)))
    await db.commit()

    active = await _active_sources(db)

    assert active["agent_metrics"] is True


async def test_correlation_leaves_self_check_incidents_alone(db):
    """Only run_self_check may resolve its own incidents.

    Self-check incidents carry no hosts, so the correlation engine's
    "are the hosts back online?" logic resolved them immediately. The result was
    an incident recreated every 5 minutes and resolved 60 seconds later, which
    is what operators actually saw: a permanent stream of down/up notifications.
    """
    from sqlalchemy import select

    from models.incident import Incident
    from services.correlation import _auto_resolve
    from services.self_check import SELF_CHECK_RULE

    incident = Incident(
        rule=SELF_CHECK_RULE,
        title="Ping checks: no data recorded",
        severity="critical",
        status="open",
        host_ids_hash="e3b0c44298fc1c14",  # sha256 of the empty host list
    )
    db.add(incident)
    await db.commit()

    await _auto_resolve(db)
    await db.commit()

    still_open = (await db.execute(
        select(Incident).where(Incident.rule == SELF_CHECK_RULE)
    )).scalar_one()
    assert still_open.status == "open", "correlation must not resolve self-check incidents"


def test_metric_name_strips_the_source_job_prefix():
    """Auto-discovered jobs are registered as src:<name> but metered bare.

    Looking up metrics by the scheduler id found nothing and reported a
    perfectly healthy job as broken — src:scheduled_scans had 12 successful runs
    at the time it was alarmed on.
    """
    from services.self_check import metric_name_for

    assert metric_name_for("src:scheduled_scans") == "scheduled_scans"
    assert metric_name_for("ping_checks") == "ping_checks"


async def test_uninstrumented_job_is_not_judged(db):
    """Silence from a job that never reports proves nothing.

    A job with no runs_total under either status was never instrumented, so its
    missing last-success timestamp is not evidence of failure. A job that
    reports failures is a different matter and must still be caught.
    """
    from services.self_check import collect_problems

    scheduler = FakeScheduler([FakeJob("src:mystery", 60)])

    with patch("services.self_check._active_sources", new=AsyncMock(return_value={})), \
         patch("prometheus_client.REGISTRY.get_sample_value", return_value=None):
        problems = await collect_problems(
            db, scheduler, now=NOW, process_start=NOW - 10_000
        )

    assert problems == []


async def test_instrumented_job_that_only_ever_failed_is_reported(db):
    """disk_space_check: 2729 failures, zero successes — must still be caught."""
    from services.self_check import collect_problems

    scheduler = FakeScheduler([FakeJob("disk_space_check", 1800)])

    def sample(metric, labels):
        if metric == "nodeglow_scheduler_job_runs_total":
            return 2729.0 if labels.get("status") == "failure" else None
        return None  # never succeeded

    with patch("services.self_check._active_sources", new=AsyncMock(return_value={})), \
         patch("prometheus_client.REGISTRY.get_sample_value", side_effect=sample):
        problems = await collect_problems(
            db, scheduler, now=NOW, process_start=NOW - 100_000
        )

    assert [p.key for p in problems] == ["job:disk_space_check"]


async def test_job_that_only_ever_degrades_is_still_judged(db):
    """A job completing but always logging errors must not look uninstrumented.

    instrument_job records such a run as 'degraded' and deliberately does not
    advance last_success. If the instrumentation probe ignored that status, the
    job would be skipped as unmonitored — hiding precisely the failure mode the
    degraded status was introduced to expose.
    """
    from services.self_check import collect_problems

    scheduler = FakeScheduler([FakeJob("ping_checks", 60)])

    def sample(metric, labels):
        if metric == "nodeglow_scheduler_job_runs_total":
            return 42.0 if labels.get("status") == "degraded" else None
        return None  # last_success never set

    with patch("services.self_check._active_sources", new=AsyncMock(return_value={})), \
         patch("prometheus_client.REGISTRY.get_sample_value", side_effect=sample):
        problems = await collect_problems(
            db, scheduler, now=NOW, process_start=NOW - 100_000
        )

    assert [p.key for p in problems] == ["job:ping_checks"]


async def test_each_problem_gets_its_own_incident_even_after_an_acknowledge(db):
    """An acknowledged self-check incident must not swallow the next problem.

    All self-check problems used to share one dedup key (the hash of an empty
    host list). With "syslog stale" open or acknowledged, "ping_checks stopped"
    became a mere event on that incident: no incident of its own, no
    notification.
    """
    from sqlalchemy import select

    from models.incident import Incident
    from services.self_check import SELF_CHECK_RULE, Problem, run_self_check

    scheduler = FakeScheduler([])
    syslog = Problem(key="syslog_messages", title="Syslog messages: stale",
                     severity="warning", summary="nothing for 2 h")
    ping = Problem(key="job:ping_checks", title="Scheduled job not completing: ping_checks",
                   severity="critical", summary="no successful run")
    notify = AsyncMock()

    with patch("services.self_check.collect_problems", new=AsyncMock(return_value=[syslog])), \
         patch("notifications.notify", new=notify):
        await run_self_check(db, scheduler, NOW, NOW - 10_000)

    first = (await db.execute(
        select(Incident).where(Incident.rule == SELF_CHECK_RULE)
    )).scalars().one()
    first.status = "acknowledged"
    await db.commit()

    with patch("services.self_check.collect_problems",
               new=AsyncMock(return_value=[syslog, ping])), \
         patch("notifications.notify", new=notify):
        await run_self_check(db, scheduler, NOW + 300, NOW - 10_000)

    incidents = (await db.execute(
        select(Incident).where(Incident.rule == SELF_CHECK_RULE)
    )).scalars().all()
    by_title = {i.title: i for i in incidents}
    assert set(by_title) == {syslog.title, ping.title}
    assert by_title[syslog.title].status == "acknowledged"
    assert by_title[ping.title].status == "open"
    assert by_title[syslog.title].host_ids_hash != by_title[ping.title].host_ids_hash


async def test_incident_under_the_old_shared_key_is_replaced(db):
    """An incident opened before the per-problem key closes; its successor opens."""
    from sqlalchemy import select

    from models.incident import Incident
    from services.correlation import _find_or_create_incident
    from services.self_check import SELF_CHECK_RULE, Problem, run_self_check

    problem = Problem(key="ping_checks", title="Ping checks: no data recorded",
                      severity="critical", summary="nothing arriving")
    with patch("notifications.notify", new=AsyncMock()):
        await _find_or_create_incident(
            db, rule=SELF_CHECK_RULE, title=problem.title, severity="critical",
            host_ids=[], event_type="self_check", summary="old",
        )
        await db.commit()
        with patch("services.self_check.collect_problems",
                   new=AsyncMock(return_value=[problem])):
            await run_self_check(db, FakeScheduler([]), NOW, NOW - 10_000)

    incidents = (await db.execute(
        select(Incident).where(Incident.rule == SELF_CHECK_RULE)
    )).scalars().all()
    assert sorted(i.status for i in incidents) == ["open", "resolved"]
    assert next(i for i in incidents if i.status == "open").host_ids_hash.startswith("sc:")


async def _set_up(db, *channels):
    """Store the settings that make each channel count as set up."""
    from database import set_setting

    keys = {
        "telegram": {"telegram_bot_token": "123:abc", "telegram_chat_id": "42"},
        "email": {"smtp_host": "smtp.example.com", "smtp_user": "u",
                  "smtp_password": "p", "smtp_to": "ops@example.com"},
        "slack": {"slack_enabled": "1", "slack_webhook_url": "https://hooks.slack.com/x"},
        "ntfy": {"ntfy_enabled": "1", "ntfy_topic": "alerts"},
        "discord": {"discord_webhook_url": "https://discord.com/api/webhooks/1/x"},
    }
    for channel in channels:
        for key, value in keys[channel].items():
            await set_setting(db, key, value, tenant_id=1)


async def test_a_channel_that_keeps_failing_is_a_self_check_problem(db):
    """A revoked token must not silence every alert without anyone noticing."""
    from models.notification import NotificationLog
    from services.self_check import _notification_problems

    await _set_up(db, "telegram", "email")
    for n in range(3):
        db.add(NotificationLog(channel="telegram", title=f"t{n}", severity="critical",
                               status="failed", error="401 Unauthorized"))
    db.add(NotificationLog(channel="email", title="ok", severity="info", status="failed", error="x"))
    db.add(NotificationLog(channel="email", title="ok", severity="info", status="sent"))
    await db.commit()

    problems = await _notification_problems(db)
    assert [p.key for p in problems] == ["notify:telegram"]
    assert "401 Unauthorized" in problems[0].summary

    db.add(NotificationLog(channel="telegram", title="test", severity="info", status="sent"))
    await db.commit()
    assert await _notification_problems(db) == []


async def test_heartbeat_is_withheld_while_postgres_is_down(monkeypatch):
    """The missing request is the alarm: never ping while the database is gone."""
    import scheduler

    calls = []

    class FakeClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url):
            calls.append(url)
            from types import SimpleNamespace
            return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setenv("NODEGLOW_HEARTBEAT_URL", "https://hc.example.com/ping/abc")
    monkeypatch.setattr("httpx.AsyncClient", FakeClient)

    monkeypatch.setattr(scheduler, "_postgres_answers", AsyncMock(return_value=False))
    await scheduler.send_heartbeat()
    assert calls == []
    assert scheduler.last_tick is not None

    monkeypatch.setattr(scheduler, "_postgres_answers", AsyncMock(return_value=True))
    await scheduler.send_heartbeat()
    assert calls == ["https://hc.example.com/ping/abc"]


async def test_postgres_check_of_the_heartbeat_really_asks_the_database(db):
    """The check itself, unpatched: the heartbeat test above replaces it, and
    so missed that it raised a NameError and always answered "down"."""
    from contextlib import asynccontextmanager

    from sqlalchemy.exc import OperationalError

    import scheduler

    @asynccontextmanager
    async def working():
        yield db

    @asynccontextmanager
    async def broken():
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))
        yield  # pragma: no cover

    with patch.object(scheduler, "AsyncSessionLocal", working):
        assert await scheduler._postgres_answers() is True
    with patch.object(scheduler, "AsyncSessionLocal", broken):
        assert await scheduler._postgres_answers() is False


async def test_resolving_a_self_check_incident_is_on_the_timeline_and_notified(db):
    """Whoever got the page for a self-check problem learns that it is over.

    The incident used to be set to resolved directly: no "resolved" event on
    its timeline and no "Resolved" notification, unlike agent and
    integration incidents.
    """
    from sqlalchemy import select

    from models.incident import Incident, IncidentEvent
    from services.self_check import SELF_CHECK_RULE, Problem, run_self_check

    problem = Problem(key="job:ping_checks", title="Scheduled job not completing: ping_checks",
                      severity="critical", summary="no successful run")
    notify = AsyncMock()
    with patch("services.self_check.collect_problems", new=AsyncMock(return_value=[problem])), \
         patch("notifications.notify", new=notify):
        await run_self_check(db, FakeScheduler([]), NOW, NOW - 10_000)
    assert [c.args[0] for c in notify.await_args_list] == [f"🔴 Incident: {problem.title}"]

    notify.reset_mock()
    with patch("services.self_check.collect_problems", new=AsyncMock(return_value=[])), \
         patch("notifications.notify", new=notify):
        await run_self_check(db, FakeScheduler([]), NOW + 300, NOW - 10_000)

    incident = (await db.execute(
        select(Incident).where(Incident.rule == SELF_CHECK_RULE)
    )).scalars().one()
    assert incident.status == "resolved"
    events = (await db.execute(
        select(IncidentEvent.event_type).where(IncidentEvent.incident_id == incident.id)
    )).scalars().all()
    assert "resolved" in events
    assert [c.args[0] for c in notify.await_args_list] == [f"✅ Resolved: {problem.title}"]
    assert notify.await_args.kwargs["link_path"] == f"/incidents/{incident.id}"


async def test_a_problem_whose_wording_changes_stays_one_incident(db):
    """"No data recorded" turning into "data is stale" is the same problem.

    Incidents were resolved by title, so the new wording closed the open
    incident and opened another one on the next pass.
    """
    from sqlalchemy import select

    from models.incident import Incident
    from services.self_check import SELF_CHECK_RULE, Problem, run_self_check

    never = Problem(key="ping_checks", title="Ping checks: no data recorded",
                    severity="critical", summary="nothing arriving")
    stale = Problem(key="ping_checks", title="Ping checks: data is stale",
                    severity="critical", summary="last datapoint 20m old")
    notify = AsyncMock()
    for at, problem in ((NOW, never), (NOW + 300, stale), (NOW + 600, stale)):
        with patch("services.self_check.collect_problems",
                   new=AsyncMock(return_value=[problem])), \
             patch("notifications.notify", new=notify):
            await run_self_check(db, FakeScheduler([]), at, NOW - 10_000)

    incident = (await db.execute(
        select(Incident).where(Incident.rule == SELF_CHECK_RULE)
    )).scalars().one()
    assert incident.status == "open"
    assert incident.title == stale.title
    assert notify.await_count == 1


async def test_an_incident_under_the_old_shared_key_closes_without_a_resolved_page(db):
    """The successor carries the problem on, so "Resolved" would be wrong."""
    from sqlalchemy import select

    from models.incident import Incident, IncidentEvent
    from services.correlation import _find_or_create_incident
    from services.self_check import SELF_CHECK_RULE, Problem, run_self_check

    problem = Problem(key="ping_checks", title="Ping checks: no data recorded",
                      severity="critical", summary="nothing arriving")
    with patch("notifications.notify", new=AsyncMock()):
        legacy = await _find_or_create_incident(
            db, rule=SELF_CHECK_RULE, title=problem.title, severity="critical",
            host_ids=[], event_type="self_check", summary="old",
        )
        await db.commit()
    legacy_id = legacy.id

    notify = AsyncMock()
    with patch("services.self_check.collect_problems", new=AsyncMock(return_value=[problem])), \
         patch("notifications.notify", new=notify):
        await run_self_check(db, FakeScheduler([]), NOW, NOW - 10_000)

    assert all("Resolved" not in c.args[0] for c in notify.await_args_list)
    closed = await db.get(Incident, legacy_id)
    assert closed.status == "resolved"
    events = (await db.execute(
        select(IncidentEvent.event_type).where(IncidentEvent.incident_id == legacy_id)
    )).scalars().all()
    assert "resolved" in events


async def test_one_alert_lost_after_all_retries_flags_the_channel(db):
    """Retries already rule out a blip: one lost alert is enough (#207)."""
    from models.notification import NotificationLog
    from services.self_check import _notification_problems

    await _set_up(db, "slack")
    db.add(NotificationLog(channel="slack", title="Host down", severity="critical",
                           status="sent"))
    db.add(NotificationLog(channel="slack", title="Host down", severity="critical",
                           status="failed",
                           error="HTTP 500 Internal Server Error from hooks.slack.com "
                                 "(after 4 attempts)"))
    await db.commit()

    problems = await _notification_problems(db)
    assert [p.key for p in problems] == ["notify:slack"]
    assert "HTTP 500" in problems[0].summary
    assert "The last 3" not in problems[0].summary


async def test_a_failed_test_alone_does_not_open_the_incident(db):
    """The operator who pressed Send test already sees the reason; a wrong URL
    being tried out is no alarm for every other channel. A real loss is."""
    from models.notification import NotificationLog
    from services.self_check import _notification_problems

    await _set_up(db, "ntfy")
    db.add(NotificationLog(channel="ntfy", title="Test Notification", severity="info",
                           status="failed", error="ntfy: HTTP 401"))
    await db.commit()
    assert await _notification_problems(db) == []

    db.add(NotificationLog(channel="ntfy", title="Host down", severity="critical",
                           status="failed", error="ntfy: HTTP 401 (after 4 attempts)"))
    db.add(NotificationLog(channel="ntfy", title="Test Notification", severity="info",
                           status="failed", error="ntfy: HTTP 401"))
    await db.commit()
    assert [p.key for p in await _notification_problems(db)] == ["notify:ntfy"]

    db.add(NotificationLog(channel="ntfy", title="Test Notification", severity="info",
                           status="sent"))
    await db.commit()
    assert await _notification_problems(db) == []


async def test_failed_reports_and_the_ai_pseudo_channel_open_nothing(db):
    """A daily summary or weekly digest goes out once, without retries: one
    timeout there is no lost alert. A delivered report shows the channel works."""
    from models.notification import NotificationLog
    from services.self_check import _notification_problems

    await _set_up(db, "email", "telegram")
    db.add(NotificationLog(channel="ai", title="Daily AI Summary", severity="info",
                           status="failed", error="ReadTimeout"))
    db.add(NotificationLog(channel="email", title="Weekly Digest", severity="info",
                           status="failed", error="SMTP 421"))
    db.add(NotificationLog(channel="telegram", title="Daily AI Summary", severity="info",
                           status="failed", error="HTTP 502"))
    await db.commit()
    assert await _notification_problems(db) == []

    # A lost alert is still found behind a later failed report ...
    db.add(NotificationLog(channel="email", title="Host down", severity="critical",
                           status="failed", error="SMTP 535 (after 4 attempts)"))
    db.add(NotificationLog(channel="email", title="Weekly Digest", severity="info",
                           status="failed", error="SMTP 535"))
    await db.commit()
    assert [p.key for p in await _notification_problems(db)] == ["notify:email"]

    # ... and a delivered report resolves it.
    db.add(NotificationLog(channel="email", title="Weekly Digest", severity="info",
                           status="sent"))
    await db.commit()
    assert await _notification_problems(db) == []


async def test_a_lost_alert_stays_a_problem_after_a_day(db):
    """On a quiet installation the next alert may be weeks away; the problem
    must not resolve itself when the lost one ages out."""
    from datetime import datetime, timedelta

    from models.notification import NotificationLog
    from services.self_check import _notification_problems

    await _set_up(db, "slack")
    db.add(NotificationLog(channel="slack", title="Host down", severity="critical",
                           status="failed", error="HTTP 404 (after 4 attempts)",
                           timestamp=datetime.utcnow() - timedelta(days=10)))
    await db.commit()
    assert [p.key for p in await _notification_problems(db)] == ["notify:slack"]


async def test_an_old_unredacted_error_is_redacted_in_the_summary(db):
    """Rows from before redaction on write hold the raw error text; the
    incident summary, sent on to every other channel, must not carry it."""
    from models.notification import NotificationLog
    from services.self_check import _notification_problems

    await _set_up(db, "discord")
    secret_path = "/api/webhooks/123456789/abcDEF-secret_token"
    db.add(NotificationLog(
        channel="discord", title="Host down", severity="critical", status="failed",
        error=("Client error '404 Not Found' for url "
               f"'https://discord.com{secret_path}' (after 4 attempts)"),
    ))
    await db.commit()
    [problem] = await _notification_problems(db)
    assert "discord.com" in problem.summary
    assert "abcDEF-secret_token" not in problem.summary
    assert "123456789" not in problem.summary


async def test_a_removed_channel_is_no_longer_a_problem(db):
    """An old failure of a channel taken out of the settings opens nothing."""
    from models.notification import NotificationLog
    from services.self_check import _notification_problems

    db.add(NotificationLog(channel="discord", title="Host down", severity="critical",
                           status="failed", error="HTTP 404 (after 4 attempts)"))
    await db.commit()
    assert await _notification_problems(db) == []
