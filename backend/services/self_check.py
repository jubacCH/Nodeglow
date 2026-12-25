"""Self-monitoring: detect when Nodeglow itself stops collecting data.

A monitoring product failing loudly is recoverable. One that keeps rendering a
healthy-looking UI while quietly collecting nothing is not — nobody goes
looking. Two production incidents motivated this module:

- The ClickHouse ping insert raised on every single run for four months. The
  error was caught, logged, and the job still reported success; the table held
  zero rows and latency/status/uptime rendered empty.
- ``disk_space_check`` failed 2729 consecutive times. Disk monitoring was blind
  the whole time and nothing said so.

Both were visible in metrics that existed already. What was missing was
something that looks at them. This module is that watcher: it turns "a data
source went quiet" and "a job stopped succeeding" into ordinary incidents, in
the same list operators already watch.

The evaluation logic here is pure so it can be tested without a database; the
scheduler job wires it to real data.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

log = logging.getLogger("nodeglow.self_check")

# How many missed cycles before a job counts as broken. One skipped cycle is
# normal under load; three in a row is not.
JOB_GRACE_FACTOR = 3.0

SELF_CHECK_RULE = "self_check"

# An agent that has not reported within this window counts as decommissioned
# rather than broken, so its absence is not alarmed on.
AGENT_ACTIVE_DAYS = 7


@dataclass(frozen=True)
class DataSource:
    """A stream that must keep receiving data while the feature is in use."""

    key: str
    label: str
    max_age_seconds: int


@dataclass(frozen=True)
class Problem:
    """Something Nodeglow found wrong with itself."""

    key: str
    title: str
    severity: str
    summary: str
    # Ping hosts the problem leaves unobserved (a silent probe's hosts).
    host_ids: tuple[int, ...] = ()


# Auto-discovered MonitoringSource jobs are registered as "src:<name>" but
# instrumented under the bare name, so the id cannot be used to look up metrics.
JOB_ID_PREFIXES = ("src:",)


def metric_name_for(job_id: str) -> str:
    """Translate a scheduler job id into the label used by its metrics.

    A last resort. Prefer :func:`metric_name_of_job`, which reads the label off
    the instrumented function rather than inferring it.
    """
    for prefix in JOB_ID_PREFIXES:
        if job_id.startswith(prefix):
            return job_id[len(prefix):]
    return job_id


def metric_name_of_job(job) -> str:
    """The metric label for a scheduler job.

    Ask the instrumented function directly; it knows the label it records
    under. Guessing from the job id is only a fallback, and it was wrong for
    four jobs — ``disk_space`` records as ``disk_space_check``, ``dns_resolve``
    as ``dns_resolution``. The lookup returned nothing for those, the watcher
    read that as "never instrumented", and skipped them permanently. The disk
    check, whose silent failures this module was written for, was one of them.
    """
    from services.metrics import metric_name_of

    return metric_name_of(getattr(job, "func", None)) or metric_name_for(job.id)


def _humanise(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def evaluate_freshness(
    source: DataSource,
    last_seen: float | None,
    now: float,
    active: bool = True,
) -> Problem | None:
    """Report a source that should be receiving data but is not.

    ``active`` guards against false alarms on features a customer does not use —
    an installation without syslog configured must never be told syslog is
    stale.
    """
    if not active:
        return None

    if last_seen is None:
        return Problem(
            key=source.key,
            title=f"{source.label}: no data recorded",
            severity="critical",
            summary=(
                f"{source.label} has no data at all, but the feature is in use. "
                f"Collection is not reaching storage."
            ),
        )

    age = now - last_seen
    if age > source.max_age_seconds:
        return Problem(
            key=source.key,
            title=f"{source.label}: data is stale",
            severity="critical",
            summary=(
                f"Last {source.label.lower()} datapoint is {_humanise(age)} old "
                f"(expected within {_humanise(source.max_age_seconds)})."
            ),
        )
    return None


def evaluate_job(
    name: str,
    last_success: float | None,
    now: float,
    interval_seconds: float,
    process_start: float,
    grace_factor: float = JOB_GRACE_FACTOR,
) -> Problem | None:
    """Report a scheduled job that has stopped completing successfully.

    A job that raises is already counted as a failure, but one that fails
    *internally* — swallowing an exception and returning normally — still looks
    successful. What cannot be faked is the timestamp of the last success, so
    that is what this checks.
    """
    deadline = interval_seconds * grace_factor

    # Right after a restart there has not been time for a verdict.
    if now - process_start < deadline:
        return None

    reference = last_success if last_success else process_start
    age = now - reference

    if age <= deadline:
        return None

    if not last_success:
        summary = (
            f"Job '{name}' has not completed successfully since startup "
            f"({_humanise(age)} ago), although it runs every "
            f"{_humanise(interval_seconds)}."
        )
    else:
        summary = (
            f"Job '{name}' last succeeded {_humanise(age)} ago, "
            f"but runs every {_humanise(interval_seconds)}."
        )

    return Problem(
        key=f"job:{name}",
        title=f"Scheduled job not completing: {name}",
        severity="critical",
        summary=summary,
    )


# ── Wiring to live data ──────────────────────────────────────────────────────

# Streams that must keep flowing while the corresponding feature is in use.
# max_age is generous: this catches "collection is broken", not "one cycle was
# slow". Each entry names the query used to decide whether the feature is in
# use at all, so unused features never alarm.
DATA_SOURCES = [
    DataSource(key="ping_checks", label="Ping checks", max_age_seconds=600),
    DataSource(key="agent_metrics", label="Agent metrics", max_age_seconds=1800),
    DataSource(key="syslog_messages", label="Syslog messages", max_age_seconds=3600),
]

# Jobs whose failure is not worth an incident on its own — they are either
# opportunistic or depend on external services the operator may not have set up.
JOB_CHECK_EXCLUDE = {
    "weekly_digest", "daily_ai_summary", "geoip_update", "legacy_api_key_cleanup",
}


def _job_intervals(scheduler) -> dict[str, float]:
    """Read interval jobs straight off the running scheduler.

    Taking the intervals from the scheduler rather than a hardcoded table means
    this cannot drift when someone retunes a job.
    """
    intervals: dict[str, float] = {}
    for job in scheduler.get_jobs():
        trigger = job.trigger
        seconds = getattr(getattr(trigger, "interval", None), "total_seconds", None)
        if seconds is None:
            continue  # cron jobs: no fixed cadence to judge against
        try:
            intervals[job.id] = seconds()
        except Exception:  # noqa: BLE001
            continue
    return intervals


async def _last_seen(key: str) -> float | None:
    """Newest datapoint for a ClickHouse-backed source, as a unix timestamp."""
    from services.clickhouse_client import TENANT_FILTER, query_scalar

    # The current tenant's newest row: one tenant's stream going quiet must
    # not hide behind another tenant's that keeps writing.
    value = await query_scalar(
        f"SELECT toUnixTimestamp(max(timestamp)) FROM {key} WHERE {TENANT_FILTER}"
    )
    # ClickHouse returns 0 for an empty table, which must read as "never".
    return float(value) if value else None


async def _active_sources(db) -> dict[str, bool]:
    """Decide which streams are actually in use on this installation."""
    from sqlalchemy import func, select

    from database import PingHost
    from models.agent import Agent

    active: dict[str, bool] = {}

    ping_hosts = await db.scalar(
        select(func.count()).select_from(PingHost).where(PingHost.enabled == True)  # noqa: E712
    )
    active["ping_checks"] = bool(ping_hosts)

    # A registration that stopped reporting months ago is not a feature in use.
    # Counting rows alone made an installation whose agents were decommissioned
    # alarm forever — the exact false positive this guard exists to prevent.
    agent_cutoff = datetime.utcnow() - timedelta(days=AGENT_ACTIVE_DAYS)
    agents = await db.scalar(
        select(func.count()).select_from(Agent).where(Agent.last_seen >= agent_cutoff)
    )
    active["agent_metrics"] = bool(agents)

    # Syslog has no config row — infer from whether anything ever arrived.
    # A customer not forwarding syslog then never gets syslog alarms, while one
    # who was forwarding and stopped does.
    try:
        from services.clickhouse_client import query_scalar
        recent = await query_scalar(
            "SELECT count() FROM syslog_messages "
            "WHERE tenant_id = {nodeglow_tenant:UInt32} AND timestamp >= now() - INTERVAL 7 DAY"
        )
        active["syslog_messages"] = bool(recent)
    except Exception:  # noqa: BLE001
        active["syslog_messages"] = False

    return active


async def _probe_problems(db, now: float) -> list[Problem]:
    """Probes that have gone quiet while hosts depend on them."""
    from sqlalchemy import select

    from database import PingHost
    from models.agent import Agent
    from services.probes import ProbeState, problems_for

    rows = (await db.execute(
        select(Agent).where(Agent.is_probe == True)  # noqa: E712
    )).scalars().all()
    if not rows:
        return []

    hosts_by_probe: dict[int, list[int]] = {}
    for probe_id, host_id in (await db.execute(
        select(PingHost.probe_id, PingHost.id)
        .where(PingHost.probe_id.isnot(None), PingHost.enabled == True)  # noqa: E712
    )).all():
        hosts_by_probe.setdefault(probe_id, []).append(host_id)
    counts = {pid: len(ids) for pid, ids in hosts_by_probe.items()}

    states = [
        ProbeState(
            probe_id=a.id,
            name=a.name or a.hostname or f"agent-{a.id}",
            interval_seconds=a.probe_interval_seconds,
            last_report=a.last_seen.timestamp() if a.last_seen else None,
        )
        for a in rows
    ]

    return [
        Problem(key=p["key"], title=p["title"], severity=p["severity"], summary=p["summary"],
                host_ids=tuple(sorted(hosts_by_probe.get(int(p["key"].split(":", 1)[1]), []))))
        for p in problems_for(states, counts, now)
    ]


# What the settings page logs for "Send test". A failed test is answered on
# the spot to whoever pressed the button, so it opens nothing on its own; a
# successful one resolves the incident.
TEST_NOTIFICATION_TITLE = "Test Notification"

# Scheduled reports go out once, without the retries of an alert, so a
# failed one may be a single blip. Like a failed test it opens nothing; when
# one is delivered, the channel works.
REPORT_TITLES = ("Weekly Digest", "Daily AI Summary", "Daily AI Summary (Test)")


async def _notification_problems(db) -> list[Problem]:
    """A channel is failing when its newest alert was lost.

    An alert that can be repeated is logged as failed only after its retries
    (5, 30 and 120 s) failed as well, so a short blip never gets here. One
    lost alert is enough; on a quiet installation the third one could be
    weeks away. Failed tests and reports are passed over. The newest entry
    counts however old it is: only the next successful delivery or test
    resolves the problem, or removing the channel from the settings.
    """
    from sqlalchemy import or_, select

    from models.notification import NotificationLog
    from notifications import failure_text, set_up_channels

    passed_over = (TEST_NOTIFICATION_TITLE, *REPORT_TITLES)
    lost: dict[str, tuple[str, str | None]] = {}
    for channel in await set_up_channels(db):
        row = (await db.execute(
            select(NotificationLog.title, NotificationLog.status, NotificationLog.error)
            .where(NotificationLog.channel == channel,
                   or_(NotificationLog.status != "failed",
                       NotificationLog.title.not_in(passed_over)))
            .order_by(NotificationLog.id.desc()).limit(1)
        )).first()
        if row is not None and row.status == "failed":
            lost[channel] = (row.title, row.error)

    problems: list[Problem] = []
    for channel, (title, error) in sorted(lost.items()):
        # Rows written before failure_text() ran on every write still hold the
        # raw error, e.g. a webhook URL with its token; this summary goes out
        # on every other channel, so redact again (it is idempotent).
        reason = failure_text(error or "no error text")[:300]
        problems.append(Problem(
            key=f"notify:{channel}",
            title=f"Notifications via {channel} are failing",
            severity="critical",
            summary=(f"The notification \"{(title or '')[:120]}\" via {channel} could not be "
                     f"delivered: {reason}. Alerts do not reach this channel until it works "
                     f"again; check it under Settings, Notifications and send a test."),
        ))
    return problems


async def _heartbeat_problems(db) -> list[Problem]:
    from models.tenant import DEFAULT_TENANT_ID
    from services import heartbeat, tenancy

    ctx = tenancy.current()
    if ctx is not None and ctx.tenant_id not in (None, DEFAULT_TENANT_ID):
        return []
    mode, _, _ = await heartbeat.resolve(db)
    return [Problem(key=p["key"], title=p["title"], severity=p["severity"], summary=p["summary"])
            for p in heartbeat.problems(mode)]


async def collect_problems(db, scheduler, now: float, process_start: float) -> list[Problem]:
    """Gather everything currently wrong with Nodeglow itself."""
    problems: list[Problem] = []

    # 1. Data streams that went quiet.
    try:
        active = await _active_sources(db)
    except Exception as exc:  # noqa: BLE001
        log.warning("Self-check could not determine active sources: %s", exc)
        active = {}

    for source in DATA_SOURCES:
        if not active.get(source.key):
            continue
        try:
            last = await _last_seen(source.key)
        except Exception as exc:  # noqa: BLE001
            log.warning("Self-check freshness query failed for %s: %s", source.key, exc)
            continue
        problem = evaluate_freshness(source, last, now, active=True)
        if problem:
            problems.append(problem)

    # 2. Probes that went quiet.
    #
    # Deliberately not covered by the ping_checks freshness source above. With
    # several writers that stream stays fresh while one probe is dead, so a
    # global check would see nothing wrong while a whole site went unobserved.
    try:
        problems.extend(await _probe_problems(db, now))
    except Exception as exc:  # noqa: BLE001
        log.warning("Self-check probe pass failed: %s", exc)

    # 3. Notification channels that stopped delivering. Whoever relies on a
    # channel whose token was revoked would otherwise never hear of anything
    # again, this problem included; the incident shows in the UI and goes
    # out on every other channel.
    try:
        problems.extend(await _notification_problems(db))
    except Exception as exc:  # noqa: BLE001
        log.warning("Self-check notification pass failed: %s", exc)

    # 4. The heartbeat to an external monitor: none set up, or one that
    # rejects the requests. A matter of the installation, so it is reported
    # to its operator only, not to every tenant.
    try:
        problems.extend(await _heartbeat_problems(db))
    except Exception as exc:  # noqa: BLE001
        log.warning("Self-check heartbeat pass failed: %s", exc)

    # 5. Jobs that stopped completing.
    try:
        from prometheus_client import REGISTRY

        jobs_by_id = {job.id: job for job in scheduler.get_jobs()}
        for job_id, interval in _job_intervals(scheduler).items():
            name = metric_name_of_job(jobs_by_id[job_id])
            if name in JOB_CHECK_EXCLUDE:
                continue

            # Only judge jobs that report at all. A job with no runs_total under
            # either status was never instrumented, so silence proves nothing —
            # unlike a job that reports failures, which is a real finding.
            instrumented = any(
                REGISTRY.get_sample_value(
                    "nodeglow_scheduler_job_runs_total", {"job": name, "status": status}
                )
                # "degraded" belongs here: a job that only ever completes while
                # logging errors reports nothing else, and skipping it would
                # hide exactly the failure this check exists for.
                for status in ("success", "failure", "degraded")
            )
            if not instrumented:
                continue

            last_success = REGISTRY.get_sample_value(
                "nodeglow_scheduler_job_last_success_timestamp", {"job": name}
            )
            problem = evaluate_job(
                name, last_success or None, now, interval, process_start
            )
            if problem:
                problems.append(problem)
    except Exception as exc:  # noqa: BLE001
        log.warning("Self-check job health pass failed: %s", exc)

    return problems


_KEY_PREFIX = "sc:"


def _dedup_key(problem: Problem) -> str:
    """Dedup key of a self-check incident, within ``Incident.host_ids_hash``."""
    import hashlib

    key = f"{_KEY_PREFIX}{problem.key}"
    if len(key) <= 64:
        return key
    return _KEY_PREFIX + hashlib.sha256(problem.key.encode()).hexdigest()[:48]


# Closing text of a self-check incident. Deliberately not "works again": a
# problem also ends when its feature goes out of use (the last ping host
# disabled, say), and the check cannot tell the two apart.
RESOLVED_SUMMARY = "The self-check no longer finds this problem."


async def run_self_check(db, scheduler, now: float, process_start: float) -> list[Problem]:
    """Raise incidents for self-detected problems, resolve those that cleared.

    Opening, escalating and resolving go through ``condition_incidents``, as
    for certificates and backups: every change is on the incident's timeline,
    and whoever was paged for a problem also hears that it is over.
    """
    from datetime import datetime

    from sqlalchemy import select

    from models.incident import Incident, IncidentEvent
    from services import condition_incidents as cond

    problems = await collect_problems(db, scheduler, now, process_start)

    # Incidents from before the per-problem key carry the shared hash of an
    # empty host list. Their problem, if it persists, is reported under its
    # own key from this pass on, so they close without a "Resolved" page.
    legacy = (await db.execute(
        select(Incident).where(
            Incident.rule == SELF_CHECK_RULE,
            Incident.status.in_(["open", "acknowledged"]),
        )
    )).scalars().all()
    for incident in legacy:
        if (incident.host_ids_hash or "").startswith(_KEY_PREFIX):
            continue
        incident.status = "resolved"
        incident.resolved_at = datetime.utcnow()
        db.add(IncidentEvent(incident_id=incident.id, event_type="resolved",
                             summary="Continued as one incident per self-check problem."))
    await db.flush()

    # One incident per problem, keyed by the problem rather than its title:
    # "no data recorded" turning into "data is stale" is the same problem.
    wanted: dict[str, cond.Condition] = {}
    for problem in problems:
        wanted.setdefault(_dedup_key(problem), cond.Condition(
            title=problem.title, severity=problem.severity, summary=problem.summary,
            host_ids=list(problem.host_ids),
        ))
    notes = await cond.sync_rule(db, SELF_CHECK_RULE, wanted, event_type="self_check",
                                 resolved_summary=RESOLVED_SUMMARY)
    await db.commit()
    await cond.send(notes)

    if problems:
        log.warning("Self-check found %d problem(s)", len(problems))
    return problems
