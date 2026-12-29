"""
Background scheduler – generic integration collection + ping checks + cleanup.
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta

from apscheduler.executors.asyncio import AsyncIOExecutor
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy import delete, select

import config
import extensions
from database import AsyncSessionLocal, PingHost
from models.integration import COLLECTOR_CORE, IntegrationConfig
from services import integration as int_svc
from services import integration_alerts, integration_ingest
from services import snapshot as snap_svc
from services.metrics import instrument_job
from services import tenant_jobs
from services.tenancy import current_tenant_id, per_tenant_job, system_job
from services.tenant_jobs import INTEGRATION_CADENCE, PING_CADENCE, fleet_job

logger = logging.getLogger(__name__)

# Sources that report the address a host actually holds. For these, discovery
# is the truth and forward DNS must not supply an address: an internal guest
# name resolved from outside returns the site's WAN address or a CDN edge, and
# the check would then measure a different machine entirely.
AUTHORITATIVE_ADDRESS_SOURCES = frozenset({"proxmox", "unifi"})
# APScheduler's defaults are hostile to a busy single event loop: a run that
# starts more than 1 s late (misfire_grace_time=1) is silently skipped, and
# without coalescing a backlog of missed runs fires back to back. One instance
# per job, missed runs collapsed into one, and a minute of grace. Daily/weekly
# cron jobs get an hour of grace where they are registered.
JOB_DEFAULTS = {"coalesce": True, "max_instances": 1, "misfire_grace_time": 60}
CRON_MISFIRE_GRACE_SECONDS = 3600
class ContextFreeExecutor(AsyncIOExecutor):
    """Runs every job in an **empty** ``contextvars`` context.

    APScheduler wakes its job loop through the event loop, which carries the
    context of whoever last added or rescheduled a job — typically a request,
    with that request's tenant context set. Jobs then ran inside that one
    tenant's scope: ``per_tenant_job`` saw "already in a tenant" and served
    only it, and nothing else ran. A job must decide its own scope
    (``per_tenant_job`` / ``system_job``), so it starts from nothing.
    """

    def _do_submit_job(self, job, run_times):
        import contextvars
        import sys

        from apscheduler.executors.base import run_coroutine_job, run_job
        from apscheduler.util import iscoroutinefunction_partial

        def callback(f):
            self._pending_futures.discard(f)
            try:
                events = f.result()
            except BaseException:
                self._run_job_error(job.id, *sys.exc_info()[1:])
            else:
                self._run_job_success(job.id, events)

        empty = contextvars.Context()
        if iscoroutinefunction_partial(job.func):
            coro = run_coroutine_job(job, job._jobstore_alias, run_times, self._logger.name)
            f = self._eventloop.create_task(coro, context=empty)
        else:
            f = self._eventloop.run_in_executor(
                None, empty.run, run_job, job, job._jobstore_alias, run_times, self._logger.name,
            )
        f.add_done_callback(callback)
        self._pending_futures.add(f)


scheduler = AsyncIOScheduler(job_defaults=JOB_DEFAULTS,
                             executors={"default": ContextFreeExecutor()})

# ── Scheduler leadership (multi-worker / HA safety) ──────────────────────────
# Without a coordinator this process is always the leader and runs every job.
# Leader election across several workers/replicas (a Redis lease, only the
# holder runs jobs) lives in ``features/ha``; it plugs in as the scheduler
# coordinator in ``extensions.registry``.


# ── Generic integration collection ───────────────────────────────────────────


# Kept here for the API and the tests that import it from the scheduler; the
# write path itself lives in services.integration_ingest.
_STANDBY_MARKER = integration_ingest.STANDBY_MARKER

# Collections used to run strictly one after another, with no timeout: one
# hanging API (or a 60 s speedtest) held up every other integration. They now
# run concurrently, bounded by a semaphore, and each collect() is cut off after
# a timeout. Speedtests legitimately take minutes.
INTEGRATION_CONCURRENCY = max(1, int(os.environ.get("NODEGLOW_INTEGRATION_CONCURRENCY", "8")))
INTEGRATION_COLLECT_TIMEOUT = float(os.environ.get("NODEGLOW_INTEGRATION_TIMEOUT", "60"))
_TYPE_COLLECT_TIMEOUTS = {
    "speedtest": float(os.environ.get("NODEGLOW_SPEEDTEST_TIMEOUT", "180")),
}

# Config ids whose collection is still running — possibly from an earlier
# cycle, when a slow collector outlived that cycle's wait budget. They are
# skipped until it finishes, so a slow target is never polled twice at once.
_inflight_cfgs: set[int] = set()
_background_units: set[asyncio.Task] = set()


def _collect_slot():
    """One of the NODEGLOW_INTEGRATION_CONCURRENCY collection slots, booked
    to the current tenant. Shared by every tenant's pass: free slots go
    round-robin to the waiting tenants (services.tenant_jobs.FairShareLimiter),
    so one tenant's hundred configs cannot hold every slot while another
    tenant's three wait. One tenant: a plain FIFO semaphore, as before."""
    return tenant_jobs.limiter("integration_collect", INTEGRATION_CONCURRENCY).slot()


def _snapshot_write_lock() -> asyncio.Lock:
    return integration_ingest.snapshot_write_lock()


def collect_timeout_for(integration_cls, integration_type: str) -> float:
    """Timeout for one collect(): class attribute, per-type default, global."""
    explicit = getattr(integration_cls, "collect_timeout_seconds", None)
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and explicit > 0:
        return float(explicit)
    return _TYPE_COLLECT_TIMEOUTS.get(integration_type, INTEGRATION_COLLECT_TIMEOUT)


class _DueConfig:
    __slots__ = ("cfg_id", "name", "cluster_group", "config", "stamp")

    def __init__(self, cfg_id: int, name: str, cluster_group: str | None, config: dict,
                 stamp: integration_ingest.CollectStamp):
        self.cfg_id = cfg_id
        self.name = name
        self.cluster_group = cluster_group
        self.config = config
        # (config_rev, collector, probe_id) when the collect was decided on;
        # ingest drops the result if the config changed meanwhile (rule 6).
        self.stamp = stamp


async def _collect_one(integration_type: str, integration_cls, due: _DueConfig):
    """Run one collect() under the semaphore and timeout.

    Returns (instance, result, exception); never raises.
    """
    from integrations._base import CollectorResult
    from services.tracing import tracer

    timeout = collect_timeout_for(integration_cls, integration_type)
    async with _collect_slot():
        with tracer.start_as_current_span("integration.collect") as span:
            span.set_attribute("integration.type", integration_type)
            span.set_attribute("integration.config_id", due.cfg_id)
            span.set_attribute("integration.config_name", due.name)
            instance = None
            try:
                instance = integration_cls(config=due.config)
                result = await asyncio.wait_for(instance.collect(), timeout=timeout)
                return instance, result, None
            except asyncio.TimeoutError:
                span.set_attribute("error", True)
                span.set_attribute("error.type", "TimeoutError")
                return instance, CollectorResult(
                    success=False, error=f"collect timed out after {timeout:.0f}s",
                ), None
            except Exception as exc:
                span.set_attribute("error", True)
                span.set_attribute("error.type", type(exc).__name__)
                return instance, None, exc


async def _apply_result(
    db, integration_type: str, due: _DueConfig, instance, result, exc,
    cluster_owners: set[tuple[str, str]],
) -> integration_ingest.Outcome:
    """Persist one core collection through the shared ingest path."""
    return await integration_ingest.ingest(
        db, integration_type=integration_type, cfg_id=due.cfg_id, stamp=due.stamp,
        result=result, exc=exc, instance=instance, config=due.config,
        cluster_owners=cluster_owners,
    )


async def _run_unit(
    integration_type: str, integration_cls, members: list[_DueConfig],
    cluster_owners: set[tuple[str, str]],
) -> None:
    """Collect a set of configs concurrently, then write them in id order.

    A unit is either one config or all due members of one cluster group, so
    "first successful member in id order is primary" still holds — including
    failover when the first member fails.
    """
    try:
        results = await asyncio.gather(*(
            _collect_one(integration_type, integration_cls, m) for m in members
        ))
        async with _snapshot_write_lock():
            async with AsyncSessionLocal() as db:
                for m, (instance, result, exc) in zip(members, results):
                    await _apply_result(
                        db, integration_type, m, instance, result, exc, cluster_owners,
                    )
                await db.commit()
                notes = integration_alerts.take_notifications(db)
        # Outside the write lock: a slow notification channel must not hold
        # up every other integration's snapshot.
        await integration_alerts.send_notifications(notes)
    except Exception:
        logger.error(
            "Integration unit [%s: %s] failed", integration_type,
            ", ".join(m.name for m in members), exc_info=True,
        )
    finally:
        for m in members:
            _inflight_cfgs.discard(m.cfg_id)


@instrument_job("integration_checks")
@fleet_job(cadence_spec=INTEGRATION_CADENCE)
async def run_integration_checks():
    """
    Generic collector loop: for each registered integration, fetch all configs
    and run collect(). Stores results as Snapshots.

    Collection runs concurrently (NODEGLOW_INTEGRATION_CONCURRENCY, default 8)
    with a per-collect timeout (NODEGLOW_INTEGRATION_TIMEOUT, default 60 s;
    speedtest NODEGLOW_SPEEDTEST_TIMEOUT, default 180 s, or a class attribute
    ``collect_timeout_seconds``). The job waits for this cycle's collections up
    to a budget below its own interval; anything slower keeps running in the
    background and its configs are skipped until it is done.

    Cluster grouping (Phase 8): when multiple integrations share the same
    `cluster_group`, only the FIRST one to successfully poll this cycle writes
    its data (snapshot, bandwidth, alerts, on_snapshot hook). The others still
    poll for failover but their writes are suppressed and they record a
    "standby" marker. If the active primary fails, the next member naturally
    takes over the next cycle. For Proxmox integrations the cluster_group is
    auto-populated from the cluster_name on first successful poll.
    """
    from integrations import get_registry
    from database import get_setting
    from services.integration_schedule import effective_interval, is_due

    registry = get_registry()
    if not registry:
        return

    async with AsyncSessionLocal() as db:
        # Fallback cadence for integrations that specify none of their own:
        # this tenant's, never below the installation floor.
        integration_interval = tenant_jobs.clamp_interval(
            await get_setting(db, "proxmox_interval", "60"),
            await tenant_jobs.interval_floor(db, INTEGRATION_CADENCE), INTEGRATION_CADENCE,
        )

    # The job's own tick (the fastest tenant's interval), for is_due.
    tick = tenant_jobs.cadence.ticks.get("integration_checks", integration_interval)

    async with AsyncSessionLocal() as db:
        # Pull only the IDs in id-order, then re-fetch each cfg fresh. This
        # avoids the stale-ORM-object trap where cfg.cluster_group mutations
        # would not be tracked by a different session and silently fail to
        # persist.
        id_rows = (await db.execute(
            select(IntegrationConfig.id, IntegrationConfig.type)
            .where(IntegrationConfig.enabled == True,
                   # Rule 1: the core collects only its own configs — never a
                   # probe's, also not one whose probe was deleted.
                   IntegrationConfig.collector == COLLECTOR_CORE)
            .order_by(IntegrationConfig.id)
        )).all()

    if not id_rows:
        return

    by_type: dict[str, list[int]] = {}
    for cfg_id, cfg_type in id_rows:
        by_type.setdefault(cfg_type, []).append(cfg_id)

    # Phase 1 — serial and cheap: decide which configs are due.
    units: list[tuple[str, type, list[_DueConfig]]] = []
    async with AsyncSessionLocal() as db:
        for integration_type, cfg_ids in by_type.items():
            integration_cls = registry.get(integration_type)
            if not integration_cls:
                continue
            groups: dict[str, list[_DueConfig]] = {}
            for cfg_id in cfg_ids:
                if cfg_id in _inflight_cfgs:
                    continue
                cfg = await db.get(IntegrationConfig, cfg_id)
                if cfg is None or not cfg.enabled or cfg.collector != COLLECTOR_CORE:
                    continue
                stamp = integration_ingest.CollectStamp.of(cfg)
                try:
                    config_dict = await int_svc.decrypt_config(db, cfg)
                except Exception as dec_exc:
                    logger.error(
                        "Failed to decrypt config [%s/%s]: %s",
                        integration_type, cfg.name, dec_exc,
                    )
                    await snap_svc.save(
                        db, integration_type, cfg.id,
                        ok=False, error=f"Decryption failed: {dec_exc}",
                    )
                    continue
                # Respect this integration's own cadence. Sharing one interval
                # across all of them meant a speedtest — which saturates the
                # uplink for 30-60 s — was polled as often as a cheap API call,
                # so runs overlapped permanently.
                interval = effective_interval(integration_cls, config_dict, integration_interval)
                last_run = await snap_svc.last_timestamp(db, integration_type, cfg.id)
                if not is_due(last_run, datetime.utcnow(), interval, tick_seconds=tick):
                    continue
                due = _DueConfig(cfg.id, cfg.name, cfg.cluster_group, config_dict, stamp)
                if cfg.cluster_group:
                    groups.setdefault(cfg.cluster_group, []).append(due)
                else:
                    units.append((integration_type, integration_cls, [due]))
            for members in groups.values():
                units.append((integration_type, integration_cls, members))
        await db.commit()

    if not units:
        return

    # Phase 2 — collect concurrently, write serially per unit.
    cluster_owners: set[tuple[str, str]] = set()
    tasks = []
    for integration_type, integration_cls, members in units:
        for m in members:
            _inflight_cfgs.add(m.cfg_id)
        task = asyncio.create_task(
            _run_unit(integration_type, integration_cls, members, cluster_owners)
        )
        _background_units.add(task)
        task.add_done_callback(_background_units.discard)
        tasks.append(task)

    budget = max(10.0, integration_interval * 0.8)
    _done, pending = await asyncio.wait(tasks, timeout=budget)
    if pending:
        logger.info(
            "Integration check: %d collection(s) still running after %.0fs; "
            "they continue in the background", len(pending), budget,
        )

    logger.debug(
        "Integration check done for %d type(s), %d config(s), %d unit(s), %d active cluster groups",
        len(by_type), len(id_rows), len(units), len(cluster_owners),
    )


# ── Ping checks ──────────────────────────────────────────────────────────────


# Concurrent ping checks (all tenants together).
PING_CONCURRENCY = 50

# Hysteresis for the host.port_error flag. The raw single-cycle result from
# check_host() flaps for borderline hosts (e.g. external HTTPS endpoints with
# transient TLS / rate-limit issues), which causes the correlation engine to
# fire and auto-resolve incidents in the same 60s cycle. Latch the flag:
# only set it True after N consecutive failed service checks, and only clear
# it after M consecutive passes.
PORT_ERROR_SET_THRESHOLD = 3
PORT_ERROR_CLEAR_THRESHOLD = 2
_port_fail_streak: dict[int, int] = {}
_port_pass_streak: dict[int, int] = {}


def reset_port_error_state(host_id: int) -> None:
    """Forget the hysteresis streaks for one host.

    Call this whenever the set of configured service checks changes. The
    streaks describe a check configuration that no longer exists — leaving
    them in place lets the next cycle latch port_error straight back on, which
    is exactly what made unmonitoring a port appear to do nothing.
    """
    _port_fail_streak.pop(host_id, None)
    _port_pass_streak.pop(host_id, None)


async def _broadcast_ping_updates(updates: list[tuple], tenant_id: int) -> None:
    """Send (host_id, name, online, latency_ms) updates to the WebSocket
    clients of ``tenant_id`` (the tenant whose hosts were checked)."""
    from services.websocket import broadcast_ping_update
    for host_id, name, online, latency in updates:
        try:
            await broadcast_ping_update(host_id, name, online, latency, tenant_id=tenant_id)
        except Exception:
            logger.debug("WebSocket ping broadcast failed", exc_info=True)


@instrument_job("ping_checks")
@fleet_job(cadence_spec=PING_CADENCE)
async def run_ping_checks():
    """Ping all enabled hosts concurrently and store results."""
    import asyncio as _asyncio

    # Bind unconditionally: both the agent branch and the ICMP path below call
    # this, and a conditional import would leave the name unbound on any fleet
    # without agent-sourced hosts.
    from services.clickhouse_client import insert_ping_checks
    from utils.ping import HostCheck, check_host

    async with AsyncSessionLocal() as db:
        result = await db.execute(select(PingHost).where(PingHost.enabled == True))
        hosts = result.scalars().all()

        # Auto-clear expired maintenance windows
        now = datetime.utcnow()
        for h in hosts:
            if h.maintenance and h.maintenance_until and h.maintenance_until <= now:
                h.maintenance = False
                h.maintenance_until = None
        await db.commit()

        # Manual flag or an active maintenance window — one rule everywhere.
        from services.maintenance import maintenance_ids
        in_maintenance = await maintenance_ids(db, hosts, now) if hosts else set()

    if not hosts:
        return

    active_hosts = [h for h in hosts if h.id not in in_maintenance]
    if not active_hosts:
        return

    # Hosts assigned to a probe are checked from that probe's network, not from
    # here. The core deliberately does not check them as well, and does not fill
    # in when a probe goes quiet: a result invented here would describe a
    # machine nobody measured. Their absence surfaces through the self-check
    # instead, which judges each probe's freshness separately.
    from services.probes import core_checked
    active_hosts = core_checked(active_hosts)
    if not active_hosts:
        return

    # Separate agent-sourced hosts — they use agent heartbeat, not ICMP
    agent_hosts = [h for h in active_hosts if h.source == "agent"]
    ping_hosts = [h for h in active_hosts if h.source != "agent"]

    # Handle agent-sourced hosts via agent last_seen
    if agent_hosts:
        from models.agent import Agent
        from sqlalchemy import func as sa_func
        agent_ping_rows: list[dict] = []
        # One query for every agent-sourced host instead of one per host.
        # Matching is by name (PingHost.name == Agent.hostname, case-insensitive);
        # if several agents share a hostname the most recently seen one counts.
        names = {h.name.lower() for h in agent_hosts}
        last_seen_by_name: dict[str, datetime] = {}
        async with AsyncSessionLocal() as db:
            for hostname, last_seen in (await db.execute(
                select(Agent.hostname, Agent.last_seen)
                .where(sa_func.lower(Agent.hostname).in_(names))
            )).all():
                key = (hostname or "").lower()
                if last_seen and (key not in last_seen_by_name or last_seen > last_seen_by_name[key]):
                    last_seen_by_name[key] = last_seen
        ts_now = datetime.utcnow()
        agent_updates = []
        for host in agent_hosts:
            last_seen = last_seen_by_name.get(host.name.lower())
            success = bool(last_seen) and (ts_now - last_seen).total_seconds() < 120
            agent_ping_rows.append({
                "tenant_id": host.tenant_id,
                "timestamp": ts_now,
                "host_id": host.id,
                "host_name": host.name,
                "success": success,
                "latency_ms": 0 if success else None,
            })
            agent_updates.append((host.id, host.name, success, 0 if success else None))

        try:
            await insert_ping_checks(agent_ping_rows)
        except Exception as ch_exc:
            logger.error("ClickHouse insert (agent ping_checks) failed: %s", ch_exc)
        # After the insert: a page that refetches on the event must find it.
        _asyncio.create_task(_broadcast_ping_updates(agent_updates, current_tenant_id()))

    active_hosts = ping_hosts

    # Run all checks concurrently, at most PING_CONCURRENCY at once across
    # every tenant's pass, the free slots shared round-robin between tenants.
    sem = tenant_jobs.limiter("ping_checks", PING_CONCURRENCY)

    async def _check_one(host):
        async with sem.slot():
            try:
                res = await check_host(host)
            except Exception as exc:  # noqa: BLE001
                # One host whose check cannot even run (a hostname that is
                # not a valid name, a malformed check type) must not take the
                # whole cycle with it: every other host would go unchecked.
                # It counts as failed, with the reason on the host.
                logger.warning("Check for host %s (id=%s) could not run: %s",
                               host.name, host.id, exc)
                reason = f"check could not run: {type(exc).__name__}: {exc}"[:200]
                res = HostCheck(False, False, None, {"check": False}, errors={"check": reason})
            online, port_error, latency, detail = res
            errors_by_host[host.id] = getattr(res, "errors", None) or {}
            return host, online, port_error, latency, detail

    errors_by_host: dict[int, dict] = {}

    results = await _asyncio.gather(*[_check_one(h) for h in active_hosts])

    # Update host port_error / detail state in Postgres (config table) and
    # collect the time-series rows for the ClickHouse insert.
    import json as _json
    from services.metrics import PING_CHECKS_TOTAL
    now = datetime.utcnow()
    icmp_rows: list[dict] = []
    ws_updates: list[tuple] = []
    async with AsyncSessionLocal() as db:
        # All host rows in one query; the ORM then flushes only the rows whose
        # port_error / check_detail actually changed, batched. This used to be
        # one db.get() round trip per host per cycle.
        host_rows = {
            h.id: h for h in (await db.execute(
                select(PingHost).where(PingHost.id.in_([r[0].id for r in results]))
            )).scalars().all()
        } if results else {}
        for host, online, port_error, latency, detail in results:
            icmp_rows.append({
                "tenant_id": host.tenant_id,
                "timestamp": now,
                "host_id": host.id,
                "host_name": host.name,
                "success": online,
                "latency_ms": latency,
            })
            PING_CHECKS_TOTAL.labels(result="success" if online else "failure").inc()

            # Update port_error flag and check detail on the host. Apply
            # hysteresis on top of the raw single-cycle result so a flapping
            # endpoint doesn't trigger fire-then-resolve in the correlation
            # engine. Only count cycles where ICMP succeeded and a non-ICMP
            # check actually ran — otherwise we can't tell anything about
            # service health and must not adjust the streaks.
            host_obj = host_rows.get(host.id)
            if host_obj:
                has_service_check = any(k != "icmp" for k in (detail or {}).keys())
                if not has_service_check:
                    # Nothing but ICMP is configured, so there is no port that
                    # could be in error. The streaks describe a check that no
                    # longer runs — drop them with the flag. Keeping them was
                    # what made unmonitoring a port look like it did nothing:
                    # the stale fail streak re-latched port_error on the very
                    # next cycle, seconds after the user cleared it.
                    _port_fail_streak.pop(host.id, None)
                    _port_pass_streak.pop(host.id, None)
                    latched = False
                else:
                    if online:
                        if port_error:
                            _port_pass_streak.pop(host.id, None)
                            _port_fail_streak[host.id] = _port_fail_streak.get(host.id, 0) + 1
                        else:
                            _port_fail_streak.pop(host.id, None)
                            _port_pass_streak[host.id] = _port_pass_streak.get(host.id, 0) + 1

                    latched = host_obj.port_error
                    if not latched and _port_fail_streak.get(host.id, 0) >= PORT_ERROR_SET_THRESHOLD:
                        latched = True
                    elif latched and _port_pass_streak.get(host.id, 0) >= PORT_ERROR_CLEAR_THRESHOLD:
                        latched = False
                host_obj.port_error = latched
                host_obj.check_detail = _json.dumps(detail) if detail else None
                errs = errors_by_host.get(host.id)
                host_obj.check_errors = _json.dumps(errs, sort_keys=True) if errs else None

            ws_updates.append((host.id, host.name, online, latency))

        await db.commit()

    # ClickHouse is the authoritative store for ping check time-series.
    if icmp_rows:
        try:
            await insert_ping_checks(icmp_rows)
        except Exception as ch_exc:
            logger.error("ClickHouse insert (ping_checks) failed: %s", ch_exc)

    # Broadcast live updates via WebSocket — one task for the whole cycle
    # rather than one per host. Only after the insert: an open host page
    # refetches its state on the event (the first result of a new host), and
    # the server derives that state from the rows written above.
    if ws_updates:
        _asyncio.create_task(_broadcast_ping_updates(ws_updates, current_tenant_id()))

    # No offline / back-online notification from here: the correlation
    # engine opens a host_down incident (services.correlation), for hosts
    # behind a probe and agent hosts as well, and that incident notifies
    # when it opens and when it resolves. The offline grace period
    # (notify_grace_minutes) is applied there.

    logger.debug("Ping check done for %d hosts (concurrent)", len(active_hosts))


# ── SSL expiry check ─────────────────────────────────────────────────────────


@instrument_job("ssl_expiry")
@fleet_job
async def update_ssl_expiry():
    """Update ssl_expiry_days for all HTTPS hosts."""
    from utils.ping import get_ssl_expiry_days, https_target
    from sqlalchemy import update as sa_update

    async with AsyncSessionLocal() as db:
        # check_type is a comma list ("https,icmp"); matching the bare
        # value skipped every host that has more than the one check.
        result = await db.execute(
            select(PingHost).where(PingHost.enabled == True, PingHost.check_type.like("%https%"))
        )
        hosts = [h for h in result.scalars().all()
                 if "https" in [t.strip() for t in (h.check_type or "").split(",")]]

    if not hosts:
        return

    from services import condition_incidents as cond

    expiring: dict[str, cond.Condition] = {}
    async with AsyncSessionLocal() as db:
        for host in hosts:
            target = https_target(host)
            hostname = target[0] if target else host.hostname
            days = await get_ssl_expiry_days(*target) if target else None
            if days is not None:
                await db.execute(
                    sa_update(PingHost).where(PingHost.id == host.id).values(ssl_expiry_days=days)
                )
            else:
                # Unreadable this time: judge by the last known value rather
                # than drop an incident that is already open.
                days = host.ssl_expiry_days
            condition = certificate_condition(host.name, hostname, days)
            if condition is not None:
                condition.host_ids = [host.id]
                expiring[f"ssl:{host.id}"] = condition
        notes = await cond.sync_rule(
            db, "ssl_expiry", expiring, event_type="certificate_expiring",
            resolved_summary="Auto-resolved: the certificate is valid for longer again",
        )
        await db.commit()
    await cond.send(notes)


# A certificate with this many days left opens a warning; this many, a
# critical incident. Fourteen days is two renewal attempts of an ACME client.
CERT_WARNING_DAYS = 14
CERT_CRITICAL_DAYS = 3


def certificate_condition(name: str, hostname: str, days: int | None):
    """The incident a certificate with ``days`` left calls for, or None."""
    from services.condition_incidents import Condition

    if days is None or days > CERT_WARNING_DAYS:
        return None
    if days < 0:
        return Condition(f"Certificate expired: {name}", "critical",
                         f"The TLS certificate of {name} ({hostname}) expired {-days} day(s) ago. "
                         f"Browsers and clients refuse the connection.")
    left = "today" if days == 0 else f"in {days} day(s)"
    severity = "critical" if days <= CERT_CRITICAL_DAYS else "warning"
    return Condition(f"Certificate expires {left}: {name}", severity,
                     f"The TLS certificate of {name} ({hostname}) expires {left}. "
                     f"Renew it, or check why the automatic renewal did not run.")


# ── Cleanup ───────────────────────────────────────────────────────────────────


@instrument_job("cleanup_old_results")
@per_tenant_job
async def cleanup_old_results():
    """Delete old integration snapshots and SNMP results from Postgres, and
    apply the tenant's retention to ClickHouse.

    Time-series data (ping_checks, agent_metrics, bandwidth_metrics, syslog)
    lives in ClickHouse; its table TTLs are the installation's ceiling. A
    tenant that keeps less (``ping_retention_days`` below the 30-day TTL) has
    its older rows deleted here (``clickhouse_client.RETENTION_RULES``).
    """
    from services import clickhouse_client as ch

    async with AsyncSessionLocal() as db:
        # The tenant's retention, capped by the installation (<key>_max);
        # ClickHouse additionally by the table's TTL (the ceiling).
        ch_retention = {
            "ping_checks": min(
                await tenant_jobs.retention_days(db, "ping_retention_days", 30),
                ch.RETENTION_RULES["ping_checks"][1],
            ),
        }
        int_ret = await tenant_jobs.retention_days(db, "integration_retention_days", 7)
        ev_ret = await tenant_jobs.retention_days(db, "incident_event_retention_days", 30)
        tpl_ret = await tenant_jobs.retention_days(db, "template_retention_days", 90)
        tpl_single_ret = await tenant_jobs.retention_days(db, "template_singleton_retention_days", 7)

    async with AsyncSessionLocal() as db:
        await snap_svc.cleanup_all(db, int_ret)
        # SNMP results: keep 7 days (still in Postgres)
        from models.snmp import SnmpResult
        snmp_cutoff = datetime.utcnow() - timedelta(days=7)
        await db.execute(delete(SnmpResult).where(SnmpResult.timestamp < snmp_cutoff))
        # Incident events accumulate one row per correlation cycle per open
        # incident — prune old ones (keeps newest meaningful event per incident).
        from services.correlation import cleanup_incident_events
        ev_deleted = await cleanup_incident_events(db, ev_ret)
        # Log templates are never overwritten, only added to — without a
        # retention pass the table grows for the lifetime of the installation.
        from services.log_intelligence import cleanup_log_templates, load_template_cache
        tpl_deleted = await cleanup_log_templates(db, tpl_ret, tpl_single_ret)
        await db.commit()
        if tpl_deleted:
            # The in-memory hash -> id cache still lists the deleted rows. A
            # template seen again would count as known, its counts would go
            # to an UPDATE matching nothing, and it would never be re-created.
            await load_template_cache(db)

    for table, days in ch_retention.items():
        try:
            await ch.enforce_retention(table, days)
        except Exception:
            logger.warning("ClickHouse retention for %s failed", table, exc_info=True)

    logger.info(
        "Cleanup done (integrations: %dd, incident events: %dd/%d pruned, "
        "templates: %dd/%d pruned)",
        int_ret, ev_ret, ev_deleted, tpl_ret, tpl_deleted,
    )


# ── Disk space health check ──────────────────────────────────────────────────

DISK_WARNING_PCT = 80
DISK_CRITICAL_PCT = 90
DISK_HISTORY_MAX_SAMPLES = 336  # ~7 days at 30min intervals


async def _record_disk_sample(used_gb: float, total_gb: float):
    """Store a disk usage sample in the settings table for trend analysis."""
    import json
    from database import get_setting, set_setting

    async with AsyncSessionLocal() as db:
        raw = await get_setting(db, "disk_usage_history", "[]")
        try:
            history = json.loads(raw)
        except Exception:
            history = []

        history.append({
            "ts": datetime.utcnow().isoformat(),
            "used_gb": used_gb,
            "total_gb": total_gb,
        })

        # Keep only last N samples
        if len(history) > DISK_HISTORY_MAX_SAMPLES:
            history = history[-DISK_HISTORY_MAX_SAMPLES:]

        await set_setting(db, "disk_usage_history", json.dumps(history))
        await db.commit()


def compute_disk_forecast(history: list[dict], total_gb: float) -> dict | None:
    """Linear regression on disk usage history to predict days until full."""
    if len(history) < 6:  # Need at least 3 hours of data
        return None

    from datetime import datetime as dt

    # Parse timestamps and usage values
    points = []
    for sample in history:
        try:
            ts = dt.fromisoformat(sample["ts"])
            points.append((ts.timestamp(), sample["used_gb"]))
        except Exception:
            continue

    if len(points) < 6:
        return None

    # Simple linear regression
    n = len(points)
    t0 = points[0][0]
    xs = [(p[0] - t0) / 86400 for p in points]  # days since first sample
    ys = [p[1] for p in points]

    sum_x = sum(xs)
    sum_y = sum(ys)
    sum_xy = sum(x * y for x, y in zip(xs, ys))
    sum_xx = sum(x * x for x in xs)

    denom = n * sum_xx - sum_x * sum_x
    if abs(denom) < 1e-10:
        return {"growth_gb_per_day": 0, "days_until_full": None, "trend": "stable"}

    slope = (n * sum_xy - sum_x * sum_y) / denom  # GB per day

    if slope <= 0.001:
        return {"growth_gb_per_day": round(slope, 3), "days_until_full": None, "trend": "stable"}

    current_used = ys[-1]
    remaining = total_gb - current_used
    days_until_full = round(remaining / slope, 1)

    trend = "critical" if days_until_full <= 7 else "warning" if days_until_full <= 30 else "normal"

    return {
        "growth_gb_per_day": round(slope, 3),
        "days_until_full": days_until_full,
        "trend": trend,
    }


@instrument_job("disk_predictions")
@per_tenant_job
async def refresh_disk_predictions():
    """Recompute disk-full predictions (integrations + agent disks) into the
    in-process cache that the dashboards read. Reads days of history, which is
    why it runs here and not on a request."""
    from services import predictions as pred_svc

    async with AsyncSessionLocal() as db:
        await pred_svc.refresh_cache(db)


@instrument_job("disk_space_check")
async def check_disk_space():
    """Monitor disk usage and create incidents when thresholds are exceeded."""
    import shutil

    try:
        usage = shutil.disk_usage("/")
    except Exception:
        logger.debug("disk_usage check failed", exc_info=True)
        return

    used_pct = round(usage.used / usage.total * 100, 1)
    free_gb = round(usage.free / (1024 ** 3), 1)
    used_gb = round(usage.used / (1024 ** 3), 2)
    total_gb = round(usage.total / (1024 ** 3), 2)

    # Record sample for trend analysis (installation-level, in settings)
    await _record_disk_sample(used_gb, total_gb)
    await _disk_space_incident(used_pct, free_gb)


async def _notify_disk(title: str, message: str, severity: str, incident_id: int) -> None:
    try:
        from notifications import notify
        await notify(title, message, severity=severity, link_path=f"/incidents/{incident_id}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to send disk-space notification: %s", exc)


@per_tenant_job
async def _disk_space_incident(used_pct: float, free_gb: float) -> None:
    """Raise, update or resolve the disk-space incident (per tenant)."""
    from hashlib import sha256

    from models.incident import Incident, IncidentEvent

    if used_pct < DISK_WARNING_PCT:
        # All clear — auto-resolve any existing disk incident
        async with AsyncSessionLocal() as db:
            existing = (await db.execute(
                select(Incident).where(
                    Incident.rule == "disk_space",
                    Incident.status.in_(["open", "acknowledged"]),
                )
            )).scalars().first()
            if existing:
                existing.status = "resolved"
                existing.resolved_at = datetime.utcnow()
                db.add(IncidentEvent(
                    incident_id=existing.id,
                    event_type="resolved",
                    summary=f"Disk usage back to {used_pct}% ({free_gb} GB free)",
                ))
                incident_id, incident_title = existing.id, existing.title
                await db.commit()
                logger.info("Disk space incident resolved: %.1f%% used", used_pct)
                await _notify_disk(f"✅ Resolved: {incident_title}",
                                   f"Disk usage back to {used_pct}% ({free_gb} GB free)",
                                   "info", incident_id)
        return

    severity = "critical" if used_pct >= DISK_CRITICAL_PCT else "warning"
    title = f"Disk usage at {used_pct}% ({free_gb} GB free)"
    opened_id: int | None = None

    async with AsyncSessionLocal() as db:
        # Dedup: only one open disk incident at a time
        existing = (await db.execute(
            select(Incident).where(
                Incident.rule == "disk_space",
                Incident.status.in_(["open", "acknowledged"]),
            )
        )).scalars().first()

        if existing:
            # Update severity if it escalated
            if severity == "critical" and existing.severity != "critical":
                existing.severity = "critical"
            existing.title = title
            existing.updated_at = datetime.utcnow()
            db.add(IncidentEvent(
                incident_id=existing.id,
                event_type="disk_warning",
                summary=title,
            ))
        else:
            inc = Incident(
                rule="disk_space",
                title=title,
                severity=severity,
                status="open",
                host_ids_hash=sha256(b"self-disk").hexdigest()[:16],
                host_ids="[]",  # about Nodeglow's own disk, no monitored host
            )
            db.add(inc)
            await db.flush()
            db.add(IncidentEvent(
                incident_id=inc.id,
                event_type="created",
                summary=title,
            ))
            opened_id = inc.id

        await db.commit()

    if opened_id is not None:
        # After the commit, so a notification never names an incident that
        # was rolled back. The incident used to be raised without a word.
        await _notify_disk(f"🔴 Incident: {title}",
                           "The disk Nodeglow stores its data on is filling up.",
                           severity, opened_id)

    logger.warning("Disk space %s: %.1f%% used (%.1f GB free)", severity, used_pct, free_gb)


# ── ClickHouse maintenance ───────────────────────────────────────────────────


@instrument_job("clickhouse_log_cleanup")
@system_job("ClickHouse system-table maintenance (installation)")
async def cleanup_clickhouse_logs():
    """Truncate ClickHouse system log tables if they exceed size thresholds."""
    try:
        from services.clickhouse_client import query as ch_query

        SAFE_TABLES = {"query_log", "processors_profile_log", "trace_log",
                       "metric_log", "asynchronous_metric_log", "part_log"}

        rows = await ch_query(
            "SELECT table, sum(bytes_on_disk) AS bytes "
            "FROM system.parts WHERE active AND database = 'system' "
            "GROUP BY table ORDER BY bytes DESC"
        )
        for row in rows:
            size_mb = row["bytes"] / (1024 * 1024)
            if size_mb > 500 and row["table"] in SAFE_TABLES:
                await ch_query(f"TRUNCATE TABLE system.{row['table']}")
                logger.info("Truncated system.%s (was %.0f MB)", row["table"], size_mb)
    except Exception:
        logger.debug("ClickHouse log cleanup skipped", exc_info=True)


@instrument_job("clickhouse_tenant_rebuild")
@system_job("ClickHouse tenancy step B: sort-key rebuild (installation)")
async def run_clickhouse_tenant_rebuild():
    """Rebuild the ClickHouse tables with tenant_id leading the sort key.

    Resumable and bounded per run (services/clickhouse_rebuild.py); a no-op
    once every table is rebuilt, and with NODEGLOW_CH_TENANT_REBUILD=off.
    """
    from services import clickhouse_rebuild

    states = await clickhouse_rebuild.run()
    if states:
        logger.debug("ClickHouse tenant rebuild: %s", states)


@instrument_job("rollup_maintenance")
@system_job("Metric rollups: create views, backfill (installation)")
async def run_rollup_maintenance():
    """Create the rollup tables/views once the tenant rebuild is done and
    backfill the history once (services/rollups.py). A DDL or backfill failure
    raises, so a failing run shows up through the job check. An unreachable
    ClickHouse is not a rollup failure: it is reported by its own checks.
    """
    from services import clickhouse_client as ch
    from services import rollups

    try:
        await ch.get_client()
    except (ch.ClickHouseUnreachable, OSError) as exc:
        # No connection at all: not a rollup failure, ClickHouse has its own
        # checks. Anything else (e.g. an incomplete schema) propagates.
        logger.warning("Rollup maintenance skipped, no ClickHouse connection: %s", exc)
        return
    states = await rollups.maintain()
    if any(v in ("created", "backfilled") for v in states.values()):
        logger.info("Rollup maintenance: %s", states)
    else:
        logger.debug("Rollup maintenance: %s", states)


# ── Scheduler lifecycle ──────────────────────────────────────────────────────


@instrument_job("correlation")
@per_tenant_job
async def run_correlation():
    """Run the correlation engine."""
    from services.correlation import run_correlation as _run
    await _run()


@instrument_job("log_intelligence")
@per_tenant_job
async def run_log_intelligence():
    """Run the fast log intelligence pass (template flush, host baselines)."""
    from services.log_intelligence import run_intelligence
    await run_intelligence()


@instrument_job("log_analytics")
@per_tenant_job
async def run_log_analytics():
    """Run the fleet-wide log analysis (precursors, noise scores, trends)."""
    from services.log_intelligence import run_analytics
    await run_analytics()


@instrument_job("agent_silence")
@per_tenant_job
async def check_agent_silence():
    """Raise an incident for every agent that stopped reporting, and resolve
    it when the agent is back. Nothing else notices a silent agent: its host
    still answers a ping. Agents whose self-update has failed for a day get
    one too (``services.agent_update``), and so do agent volumes at the
    critical disk limit (``services.agent_disks``)."""
    import os
    import time as _time

    from services import agent_disks, agent_silence, agent_update
    from services import condition_incidents as cond

    # Nearly full agent volumes (services.agent_disks): judged from stored
    # reports, so a fresh start does not hold them back. Their own
    # transaction, like the update incidents below; a failure is logged as an
    # error and must not hold back the silence incidents.
    disk_notes = []
    try:
        async with AsyncSessionLocal() as db:
            disk_notes = await cond.sync_rule(
                db, agent_disks.RULE, await agent_disks.disk_conditions(db, datetime.utcnow()),
                event_type="agent_disk",
                resolved_summary="Auto-resolved: the volume is below the critical limit again, "
                                 "is no longer reported, or the agent was disabled or removed",
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Agent disk incidents could not be synced")
    await cond.send(agent_disks.bundle(disk_notes))

    process_start = float(os.environ.get("NODEGLOW_START_TIME", _time.time()))
    if agent_silence.started_recently(_time.time(), process_start):
        return
    async with AsyncSessionLocal() as db:
        wanted = await agent_silence.silent_conditions(db, datetime.utcnow())
        notes = await cond.sync_rule(
            db, agent_silence.RULE, wanted, event_type="agent_silent",
            resolved_summary="Auto-resolved: the agent reports again, or was disabled or removed",
        )
        await db.commit()
    await cond.send(agent_silence.bundle(notes))
    # Its own transaction: whatever an agent reported about its updates must
    # never cost the silence incidents above. Bundled on their own: the
    # silence notes read "N agents silent".
    async with AsyncSessionLocal() as db:
        update_notes = await cond.sync_rule(
            db, agent_update.RULE, await agent_update.failing_conditions(db, datetime.utcnow()),
            event_type="agent_update_failing",
            resolved_summary="Auto-resolved: the agent's update check works again, "
                             "or the agent was disabled or removed",
        )
        await db.commit()
    await cond.send(agent_update.bundle(update_notes))


@instrument_job("self_check")
@per_tenant_job
async def run_self_check_job():
    """Check that Nodeglow itself is still collecting data and running its jobs."""
    import os
    import time as _time

    from services.self_check import run_self_check

    process_start = float(os.environ.get("NODEGLOW_START_TIME", _time.time()))
    async with AsyncSessionLocal() as db:
        await run_self_check(db, scheduler, _time.time(), process_start)


@instrument_job("snmp_polls")
@fleet_job
async def run_snmp_polls():
    """Run due SNMP polls."""
    from routers.snmp import run_snmp_polls as _run
    await _run()


@instrument_job("port_discovery")
@fleet_job
async def run_port_discovery():
    """Discover open ports and SSL certs on monitored hosts."""
    from services.port_discovery import run_port_discovery as _run
    await _run()


@per_tenant_job
async def run_weekly_digest(*, force: bool = False):
    """Build and send the weekly digest email of the current tenant.

    Scheduled hourly; a tenant's digest goes out when its own slot
    (``digest_day`` / ``digest_hour`` in its ``timezone``) is less than an
    hour old and nothing was sent since — what the old weekly cron with an
    hour of misfire grace did, per tenant. ``force`` skips the slot check.
    """
    from database import get_setting, set_setting
    from services.digest import build_weekly_digest, format_digest_html, format_digest_text
    from notifications import _send_email, _log_notification

    async with AsyncSessionLocal() as db:
        enabled = await get_setting(db, "digest_enabled", "0")
        if enabled != "1":
            return
        if not force and not await _digest_slot_due(db):
            return

        smtp_host = await get_setting(db, "smtp_host", "")
        smtp_user = await get_setting(db, "smtp_user", "")
        smtp_pw_enc = await get_setting(db, "smtp_password", "")
        smtp_to = await get_setting(db, "smtp_to", "")
        if not (smtp_host and smtp_user and smtp_pw_enc and smtp_to):
            logger.warning("Weekly digest skipped: SMTP not configured")
            return

        smtp_port = int(await get_setting(db, "smtp_port", "587"))
        smtp_from = await get_setting(db, "smtp_from", "") or smtp_user

        from services.tenant_keys import tenant_cipher
        smtp_pw = (await tenant_cipher(db)).reveal(smtp_pw_enc)

        digest = await build_weekly_digest(db)

    html_body = format_digest_html(digest)
    text_body = format_digest_text(digest)

    try:
        await _send_email(
            smtp_host, smtp_port, smtp_user, smtp_pw,
            smtp_from, smtp_to,
            "[Nodeglow] Weekly Digest", text_body, html_body,
        )
        async with AsyncSessionLocal() as db:
            await set_setting(db, "digest_last_sent", datetime.utcnow().isoformat())
            await db.commit()
        await _log_notification("email", "Weekly Digest", "Automated weekly digest", "info", "sent")
        logger.info("Weekly digest email sent to %s", smtp_to)
    except Exception as exc:
        await _log_notification("email", "Weekly Digest", "Automated weekly digest", "info", "failed", str(exc))
        logger.error("Weekly digest email failed: %s", exc)


async def _digest_slot_due(db) -> bool:
    """Whether the current tenant's weekly digest slot fires now.

    ``digest_day`` / ``digest_hour`` are **UTC** — the settings UI says so,
    and the old weekly cron ran in the container's zone, UTC. The hourly
    tick fires at the same full hour the old cron did, so the deploy day
    neither skips nor repeats a digest.
    """
    from database import get_setting

    try:
        day = max(0, min(6, int(await get_setting(db, "digest_day", "0"))))
        hour = max(0, min(23, int(await get_setting(db, "digest_hour", "9"))))
    except (TypeError, ValueError):
        day, hour = 0, 9
    zone = tenant_jobs.tenant_zone("UTC")
    raw = await get_setting(db, "digest_last_sent", "")
    try:
        last_sent = datetime.fromisoformat(raw) if raw else None
    except ValueError:
        last_sent = None
    return tenant_jobs.slot_due(datetime.utcnow(), zone, hour, weekday=day,
                                grace_seconds=CRON_MISFIRE_GRACE_SECONDS, last_sent=last_sent)


@system_job("GeoIP database update (installation)")
async def update_geoip():
    """Weekly GeoIP database update (if enabled and license key is set)."""
    from database import get_setting, decrypt_value
    from services.geoip_updater import download_geolite2

    async with AsyncSessionLocal() as db:
        enabled = await get_setting(db, "geoip_enabled", "0")
        if enabled != "1":
            return

        key_enc = await get_setting(db, "geoip_license_key", "")
        if not key_enc:
            return

        try:
            license_key = decrypt_value(key_enc)
        except Exception:
            license_key = key_enc

    result = await download_geolite2(license_key)

    if result["success"]:
        from database import set_setting
        async with AsyncSessionLocal() as db:
            await set_setting(db, "geoip_last_updated", datetime.utcnow().isoformat())
            await db.commit()
        logger.info("GeoIP database updated (%.1f MB)", result.get("size_mb", 0))
    else:
        logger.error("GeoIP update failed: %s", result.get("message", "unknown error"))


@instrument_job("dns_resolution")
@fleet_job
async def resolve_host_dns():
    """Resolve DNS for hosts: rDNS for IP-only hosts, forward DNS for hostname-only hosts.
    Also merges duplicate scanner hosts into existing Proxmox/UniFi/agent hosts."""
    import asyncio
    import ipaddress
    import socket

    async with AsyncSessionLocal() as db:
        result = await db.execute(select(PingHost))
        hosts = result.scalars().all()

        # Build IP → host index (prefer non-scanner sources)
        ip_to_host: dict[str, PingHost] = {}
        for h in hosts:
            if h.ip_address and h.source != "scanner":
                ip_to_host[h.ip_address] = h

        loop = asyncio.get_running_loop()
        changed = False
        to_delete: list[int] = []

        for h in hosts:
            hostname = (h.hostname or "").strip()
            if not hostname:
                continue

            # Check if hostname is an IP address
            is_ip = False
            try:
                ipaddress.ip_address(hostname)
                is_ip = True
            except ValueError:
                pass

            if is_ip:
                # Scanner/manual hosts with IP as hostname: try rDNS
                if h.source in ("scanner", "manual"):
                    # Check if this IP already belongs to a non-scanner host → merge
                    # Only what the scanner found by itself is a duplicate to
                    # clean up. A host somebody added by hand on an address
                    # another host has (a second check on the same machine, a
                    # VM an integration also lists) is deliberate: deleting it
                    # here took its checks, and the monitoring, with it.
                    check_ip = h.ip_address or hostname
                    if (h.source == "scanner" and check_ip in ip_to_host
                            and ip_to_host[check_ip].id != h.id):
                        logger.info("DNS merge: removing duplicate scanner host %s (covered by %s)",
                                    h.name, ip_to_host[check_ip].name)
                        to_delete.append(h.id)
                        changed = True
                        continue

                    # Try reverse DNS to get a proper name (only if name is still the raw IP)
                    try:
                        rdns_result = await asyncio.wait_for(
                            loop.run_in_executor(None, socket.gethostbyaddr, hostname),
                            timeout=3.0
                        )
                        fqdn = rdns_result[0]
                        short = fqdn.split(".")[0] if "." in fqdn else fqdn
                        # A name the user gave is never overwritten.
                        if short and short != hostname and (h.name or "").strip() in ("", hostname):
                            h.name = short
                            changed = True
                            logger.info("DNS resolve: %s → %s", hostname, short)
                    except (socket.herror, socket.gaierror, asyncio.TimeoutError, OSError):
                        pass

                # Ensure ip_address is set for IP-based hosts
                if not h.ip_address:
                    h.ip_address = hostname
                    changed = True

            else:
                # Hostname-based hosts: resolve forward DNS to set ip_address.
                #
                # Only where nothing better exists. For a host owned by an
                # infrastructure integration the platform already knows the
                # address the guest actually holds, and public DNS does not:
                # an internal name that resolves outside the LAN returns the
                # site's WAN address or a CDN edge, and the check then measures
                # something other than the host. Letting DNS win that race put
                # the WAN address on two healthy containers and a Cloudflare
                # address on a third, which then reported up regardless of
                # whether it was running.
                if not h.ip_address and h.source not in AUTHORITATIVE_ADDRESS_SOURCES:
                    try:
                        ip = await asyncio.wait_for(
                            loop.run_in_executor(None, socket.gethostbyname, hostname),
                            timeout=3.0
                        )
                        h.ip_address = ip
                        changed = True
                        logger.info("DNS resolve: %s → %s", hostname, ip)
                    except (socket.herror, socket.gaierror, asyncio.TimeoutError, OSError):
                        pass

        # Delete merged duplicate hosts. ClickHouse ping_checks rows for the
        # dead host_id are intentionally NOT reassigned — they'll expire via
        # TTL within 30 days. Reassigning would require an ALTER UPDATE which
        # is async/eventually-consistent in CH and not worth the complexity.
        if to_delete:
            for dead_id in to_delete:
                await db.execute(delete(PingHost).where(PingHost.id == dead_id))

        if changed or to_delete:
            await db.commit()
            logger.info("DNS resolution job: updated hosts, deleted %d duplicates", len(to_delete))


@instrument_job("alert_rules")
@per_tenant_job
async def run_alert_rules():
    """Evaluate all user-defined alert rules."""
    from services.rules import evaluate_rules
    async with AsyncSessionLocal() as db:
        triggered = await evaluate_rules(db)
        if triggered:
            logger.info("Alert rules: %d rule(s) triggered", triggered)


# ── Heartbeat ────────────────────────────────────────────────────────────────

# Wall-clock time of the scheduler's last sign of life (time.time()), read by
# /readyz. None until the first tick.
last_tick: float | None = None


async def _postgres_answers() -> bool:
    from sqlalchemy import text

    try:
        async with AsyncSessionLocal() as db:
            await asyncio.wait_for(db.execute(text("SELECT 1")), timeout=5)
        return True
    except (asyncio.TimeoutError, OSError, SQLAlchemyError) as exc:
        # Only what "the database does not answer" looks like. A blanket
        # except hid a NameError in here, and the heartbeat was never sent.
        logger.warning("Heartbeat: Postgres check failed: %s", exc)
        return False


@instrument_job("heartbeat")
@system_job("heartbeat to an external monitor (installation)")
async def send_heartbeat():
    """Tell somebody outside that this installation is alive.

    Everything else Nodeglow knows about its own health it reports through
    itself: an incident, a notification. A stopped scheduler or a database
    that is gone silences those too. With a monitor configured (Settings,
    System, or ``NODEGLOW_HEARTBEAT_URL``: a check URL of a dead-man service
    such as healthchecks.io) this job requests it once a minute, and only
    while Postgres answers, so the absence of the request is the alarm.
    """
    import time

    global last_tick
    last_tick = time.time()

    from services import heartbeat

    # The setting saved in the UI lives in the database: an environment
    # variable alone must still work without asking it.
    if heartbeat.setting()[0] != "set" and not await _postgres_answers():
        return
    async with AsyncSessionLocal() as db:
        mode, url, _ = await heartbeat.resolve(db)
    if mode != "set":
        return
    if not await _postgres_answers():
        logger.warning("Heartbeat withheld: Postgres does not answer")
        return
    # Not the exception text: it carries the check URL, which is the
    # credential of the monitor.
    error = await heartbeat.request(url)
    if error is None:
        heartbeat.record_ok(time.time())
    else:
        heartbeat.record_failure(error)
        logger.warning("Heartbeat to the external monitor failed: %s", error)


@instrument_job("legacy_api_key_cleanup")
@system_job("disable stale legacy API keys of every tenant")
async def cleanup_legacy_api_keys():
    """Disable API keys that still use legacy (plain SHA256) hashing and have
    not been touched in 30 days. The `hash_algo` column is set to 'hmac' both
    when a new key is minted and when an old key is migrated on successful
    auth; any row that is still NULL after 30d is either abandoned or unused
    legacy material and should not be a valid credential in production."""
    from models.api_key import ApiKey
    from sqlalchemy import update as sa_update
    from models.audit import AuditLog

    cutoff = datetime.utcnow() - timedelta(days=30)
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(ApiKey).where(
                ApiKey.hash_algo.is_(None),
                ApiKey.enabled == True,
                ApiKey.created_at < cutoff,
            )
        )
        stale = result.scalars().all()
        if not stale:
            return
        names = [k.name for k in stale]
        await db.execute(
            sa_update(ApiKey)
            .where(ApiKey.id.in_([k.id for k in stale]))
            .values(enabled=False)
        )
        # Runs across tenants; each tenant's audit log records its own keys.
        by_tenant: dict[int, list[str]] = {}
        for k in stale:
            by_tenant.setdefault(k.tenant_id, []).append(k.name)
        for tenant_id, tenant_names in by_tenant.items():
            db.add(AuditLog(
                tenant_id=tenant_id,
                username="system",
                action="api_key.legacy_auto_disabled",
                target_type="api_key",
                target_name=", ".join(tenant_names)[:256],
                details=f"Auto-disabled {len(tenant_names)} legacy-hash key(s) unused for 30+ days",
            ))
        await db.commit()
    logger.warning(
        "Disabled %d legacy-algo API key(s) untouched for 30+ days: %s",
        len(stale), ", ".join(names),
    )


@instrument_job("backup_compliance")
@per_tenant_job
async def run_backup_compliance():
    """Check all backup jobs for compliance (overdue/failed) and raise
    incidents. This job used to write its findings to the log and nowhere
    else: a backup that stopped running was never an alert."""
    from services import condition_incidents as cond
    from services.backup_monitor import (
        RESOLVED, backup_conditions, check_backup_compliance, get_compliance_groups,
        resolved_summary,
    )
    async with AsyncSessionLocal() as db:
        wanted = backup_conditions(await get_compliance_groups(db))
        notes = await cond.sync_rule(
            db, "backup", wanted, event_type="backup_issue",
            resolved_summary=RESOLVED, resolved_summary_for=resolved_summary,
        )
        await db.commit()
    await cond.send(notes)

    async with AsyncSessionLocal() as db:
        issues = await check_backup_compliance(db)
        if issues:
            logger.warning("Backup compliance: %d issue(s) found", len(issues))
            for issue in issues:
                logger.warning(
                    "  Backup %s [%s]: %s (target=%s)",
                    issue.get("job_name", "?"),
                    issue.get("source_type", "?"),
                    issue.get("issue", "?"),
                    issue.get("target_name", "?"),
                )


async def start_scheduler():
    """Read intervals from DB, then register and start all jobs."""
    global _coordinated
    # Ping and integration jobs tick at the fastest tenant's interval; each
    # tenant runs at its own (services.tenant_jobs.fleet_job). With one
    # tenant the tick is exactly that tenant's setting.
    ping_interval = await tenant_jobs.job_tick(PING_CADENCE)
    integration_interval = await tenant_jobs.job_tick(INTEGRATION_CADENCE)
    tenant_jobs.cadence.ticks["ping_checks"] = ping_interval
    tenant_jobs.cadence.ticks["integration_checks"] = integration_interval

    scheduler.add_job(run_ping_checks, "interval", seconds=ping_interval,
                      id="ping_checks", replace_existing=True)
    scheduler.add_job(run_integration_checks, "interval", seconds=integration_interval,
                      id="integration_checks", replace_existing=True)
    scheduler.add_job(run_correlation, "interval", seconds=60,
                      id="correlation", replace_existing=True)
    scheduler.add_job(update_ssl_expiry, "interval", hours=6,
                      id="ssl_expiry", replace_existing=True)
    scheduler.add_job(cleanup_old_results, "cron", hour=3, minute=0,
                      id="cleanup", replace_existing=True,
                      misfire_grace_time=CRON_MISFIRE_GRACE_SECONDS)
    scheduler.add_job(run_log_intelligence, "interval", seconds=30,
                      id="log_intelligence", replace_existing=True)
    # Fleet-wide passes scan every template; keep them off the 30s tick.
    scheduler.add_job(run_log_analytics, "interval", minutes=15,
                      id="log_analytics", replace_existing=True,
                      max_instances=1, coalesce=True)
    # Watches the collectors themselves: a monitoring product that stops
    # collecting must say so rather than render an empty, healthy-looking UI.
    scheduler.add_job(run_self_check_job, "interval", minutes=5,
                      id="self_check", replace_existing=True,
                      max_instances=1, coalesce=True)
    scheduler.add_job(run_snmp_polls, "interval", seconds=30,
                      id="snmp_polls", replace_existing=True)

    # Auto-discover & schedule MonitoringSource subclasses (replaces manual
    # scheduler.add_job entries for newer poll-style jobs).
    from services import sources as _sources_pkg
    from services.monitoring_source import get_registry, run_source
    _sources_pkg.discover_all()
    for src_name, src_cls in get_registry().items():
        if src_cls.interval_seconds is None:
            continue
        async def _runner(_cls=src_cls):
            await run_source(_cls)
        scheduler.add_job(
            _runner, "interval", seconds=src_cls.interval_seconds,
            id=f"src:{src_name}", replace_existing=True,
        )
        logger.info("MonitoringSource registered: %s (every %ds)",
                    src_name, src_cls.interval_seconds)
    scheduler.add_job(run_alert_rules, "interval", seconds=60,
                      id="alert_rules", replace_existing=True)
    scheduler.add_job(run_port_discovery, "interval", hours=6,
                      id="port_discovery", replace_existing=True)
    scheduler.add_job(check_disk_space, "interval", minutes=30,
                      id="disk_space", replace_existing=True)
    scheduler.add_job(refresh_disk_predictions, "interval", minutes=15,
                      id="disk_predictions", replace_existing=True,
                      max_instances=1, coalesce=True,
                      next_run_time=datetime.now() + timedelta(seconds=60))
    scheduler.add_job(run_backup_compliance, "interval", hours=1,
                      id="backup_compliance", replace_existing=True)
    scheduler.add_job(check_agent_silence, "interval", minutes=2,
                      id="agent_silence", replace_existing=True,
                      max_instances=1, coalesce=True)
    scheduler.add_job(send_heartbeat, "interval", seconds=60,
                      id="heartbeat", replace_existing=True,
                      next_run_time=datetime.now() + timedelta(seconds=15))
    scheduler.add_job(cleanup_legacy_api_keys, "cron", hour=3, minute=30,
                      id="legacy_api_key_cleanup", replace_existing=True,
                      misfire_grace_time=CRON_MISFIRE_GRACE_SECONDS)
    scheduler.add_job(cleanup_clickhouse_logs, "cron", hour=4, minute=0,
                      id="ch_cleanup", replace_existing=True,
                      misfire_grace_time=CRON_MISFIRE_GRACE_SECONDS)
    # Multi-tenancy step B; first run a few minutes after start, then hourly
    # (each run is bounded and resumes where the last one stopped).
    scheduler.add_job(run_clickhouse_tenant_rebuild, "interval", hours=1,
                      id="ch_tenant_rebuild", replace_existing=True,
                      max_instances=1, coalesce=True,
                      next_run_time=datetime.now() + timedelta(minutes=5))

    # Metric rollups: views and one-time backfill (no-op until the tenant
    # rebuild is done and again once everything is backfilled).
    scheduler.add_job(run_rollup_maintenance, "interval", minutes=10,
                      id="rollup_maintenance", replace_existing=True,
                      next_run_time=datetime.now() + timedelta(minutes=6),
                      **JOB_DEFAULTS)

    # DNS resolution + host dedup (every 30 minutes)
    scheduler.add_job(resolve_host_dns, "interval", minutes=30,
                      id="dns_resolve", replace_existing=True)

    # GeoIP database update (Tuesdays at 03:00 — MaxMind updates weekly on Tuesdays)
    scheduler.add_job(update_geoip, "cron",
                      day_of_week="tue", hour=3, minute=0,
                      id="geoip_update", replace_existing=True,
                      misfire_grace_time=CRON_MISFIRE_GRACE_SECONDS)

    # Weekly digest email: hourly tick, each tenant at its own day and hour
    # in its own time zone (default: Monday 9:00).
    scheduler.add_job(run_weekly_digest, "cron", minute=0,
                      id="weekly_digest", replace_existing=True,
                      misfire_grace_time=CRON_MISFIRE_GRACE_SECONDS)

    # Jobs contributed by plugins (e.g. the AI daily summary).
    for hook in extensions.registry.scheduler_hooks:
        try:
            await hook(scheduler)
        except Exception:
            logger.exception("Plugin scheduler hook %r failed — its jobs are not scheduled", hook)

    coordinator = extensions.registry.scheduler_coordinator
    if coordinator is not None and coordinator.wants_control():
        # HA mode: the coordinator starts the scheduler, typically paused, and
        # resumes it only while this instance holds the lease.
        await coordinator.start(scheduler)
        _coordinated = True
    else:
        if getattr(config, "REDIS_URL", ""):
            logger.warning(
                "REDIS_URL is set, but no scheduler leader election is registered "
                "in this process. Running single-instance: "
                "run exactly one backend process, or jobs run more than once."
            )
        # Single-process deployment: always leader, run jobs immediately.
        scheduler.start()

    # Seed default SNMP OIDs
    try:
        from services.snmp import seed_default_oids
        async with AsyncSessionLocal() as db:
            await seed_default_oids(db)
    except Exception:
        pass
    logger.info("Scheduler started (ping=%ds, integrations=%ds)",
                ping_interval, integration_interval)


async def reschedule_cadence_jobs() -> None:
    """Re-derive the ticks of the cadence jobs after a tenant changed its
    ``ping_interval`` / ``proxmox_interval``: the fastest tenant's interval,
    never below the installation floor."""
    for job_id, spec in (("ping_checks", PING_CADENCE), ("integration_checks", INTEGRATION_CADENCE)):
        tick = await tenant_jobs.job_tick(spec)
        tenant_jobs.cadence.ticks[job_id] = tick
        job = scheduler.get_job(job_id)
        if job is not None:
            job.reschedule(trigger="interval", seconds=tick)


# True once a coordinator (leader election) has taken over the scheduler.
_coordinated = False


def scheduler_state() -> dict:
    """What the scheduler of this process is doing, for /readyz and System status.

    Single instance: ``state`` is ``running``, ``paused`` or ``stopped``. With
    leader election the coordinator reports (``leader``, ``standby``,
    ``waiting`` or ``stalled``; see its ``status()``).
    """
    coordinator = extensions.registry.scheduler_coordinator
    if _coordinated and coordinator is not None:
        status = getattr(coordinator, "status", None)
        if status is not None:
            try:
                return status()
            except Exception as exc:  # noqa: BLE001
                return {"mode": "leader-election", "state": "unknown",
                        "jobs_running": None, "error": f"{type(exc).__name__}: {exc}"}
    from apscheduler.schedulers.base import STATE_PAUSED, STATE_RUNNING

    state = {STATE_RUNNING: "running", STATE_PAUSED: "paused"}.get(scheduler.state, "stopped")
    return {"mode": "single", "state": state, "jobs_running": state == "running"}


def stop_scheduler():
    coordinator = extensions.registry.scheduler_coordinator
    if coordinator is not None:
        try:
            coordinator.stop()
        except Exception:
            logger.exception("Scheduler coordinator failed to stop")
    scheduler.shutdown(wait=False)
