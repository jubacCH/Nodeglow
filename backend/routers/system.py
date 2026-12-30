"""System status / self-monitoring page."""

import asyncio
import logging
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timedelta

import psutil
from fastapi import APIRouter, Depends, Request
from templating import localtime
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db

logger = logging.getLogger(__name__)

router = APIRouter()


def _get_dashboard_perf() -> dict:
    """Get last dashboard API performance data."""
    from routers.dashboard import _last_perf
    return _last_perf


def _read_version() -> str:
    """The installed version, from the VERSION file."""
    for vpath in ("/opt/repo/VERSION", "/app/VERSION"):
        try:
            with open(vpath) as f:
                return f.read().strip()
        except OSError:
            pass
    return ""


def _collect_system_info() -> dict:
    """Collect all psutil + OS data in one shot (runs in thread executor)."""
    start_ts = float(os.environ.get("NODEGLOW_START_TIME", "0"))
    now_ts = time.time()
    uptime_seconds = int(now_ts - start_ts) if start_ts > 0 else 0

    # Git version
    git_commit = "—"
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=2, cwd="/app"
        )
        if result.returncode == 0:
            git_commit = result.stdout.strip()
    except Exception:
        pass

    app_version = _read_version()

    app_info = {
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "hostname": platform.node(),
        "pid": os.getpid(),
        "uptime_seconds": uptime_seconds,
        "uptime_human": _format_duration(uptime_seconds),
        "start_time": localtime(datetime.utcfromtimestamp(start_ts), "%Y-%m-%d %H:%M:%S") if start_ts else "—",
        "git_commit": git_commit,
        "version": app_version,
    }

    # CPU + Memory + Disk
    cpu_pct = psutil.cpu_percent(interval=None)
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    load_avg = os.getloadavg() if hasattr(os, "getloadavg") else (0, 0, 0)

    # Disk I/O
    dio = psutil.disk_io_counters()
    disk_io = {}
    if dio:
        disk_io = {
            "read_gb": round(dio.read_bytes / (1024**3), 2),
            "write_gb": round(dio.write_bytes / (1024**3), 2),
            "read_count": dio.read_count,
            "write_count": dio.write_count,
        }

    # Network I/O
    nio = psutil.net_io_counters()
    net_io = {}
    if nio:
        net_io = {
            "sent_gb": round(nio.bytes_sent / (1024**3), 2),
            "recv_gb": round(nio.bytes_recv / (1024**3), 2),
            "packets_sent": nio.packets_sent,
            "packets_recv": nio.packets_recv,
            "errin": nio.errin,
            "errout": nio.errout,
            "dropin": nio.dropin,
            "dropout": nio.dropout,
        }

    # Network interfaces
    net_if = []
    try:
        addrs = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
        for iface, addr_list in addrs.items():
            if iface == "lo":
                continue
            ipv4 = next((a.address for a in addr_list if a.family.name == "AF_INET"), None)
            if not ipv4:
                continue
            is_up = stats.get(iface, None)
            net_if.append({
                "name": iface,
                "ip": ipv4,
                "up": is_up.isup if is_up else False,
                "speed": is_up.speed if is_up else 0,
            })
    except Exception:
        pass

    system_info = {
        "cpu_count": psutil.cpu_count(),
        "cpu_pct": cpu_pct,
        "load_1m": round(load_avg[0], 2),
        "load_5m": round(load_avg[1], 2),
        "load_15m": round(load_avg[2], 2),
        "mem_total_gb": round(mem.total / (1024**3), 1),
        "mem_used_gb": round(mem.used / (1024**3), 1),
        "mem_pct": mem.percent,
        "swap_total_gb": round(swap.total / (1024**3), 1),
        "swap_used_gb": round(swap.used / (1024**3), 1),
        "swap_pct": swap.percent,
        "disk_total_gb": round(disk.total / (1024**3), 1),
        "disk_used_gb": round(disk.used / (1024**3), 1),
        "disk_pct": round(disk.percent, 1),
        "disk_io": disk_io,
        "net_io": net_io,
        "net_if": net_if,
    }

    # Process info
    proc = psutil.Process(os.getpid())
    proc_mem = proc.memory_info()
    cpu_times = proc.cpu_times()
    process_info = {
        "rss_mb": round(proc_mem.rss / (1024**2), 1),
        "vms_mb": round(proc_mem.vms / (1024**2), 1),
        "threads": proc.num_threads(),
        "open_files": len(proc.open_files()),
        "connections": len(proc.net_connections()),
        "cpu_user": round(cpu_times.user, 1),
        "cpu_system": round(cpu_times.system, 1),
    }

    return {
        "app_info": app_info,
        "system_info": system_info,
        "process_info": process_info,
    }


def _collect_logs() -> list[str]:
    """Read log lines (runs in thread executor)."""
    try:
        result = subprocess.run(
            ["tail", "-n", "100", "/proc/1/fd/1"],
            capture_output=True, text=True, timeout=1
        )
        if result.stdout:
            return result.stdout.strip().split("\n")[-100:]
    except Exception:
        pass
    return []


def _tenant_job_stats(request: Request) -> dict:
    """Per-tenant job counters (multi-tenancy phase 5): the request's tenant
    for its admins; every tenant's counters (no error texts) for operators."""
    from services import tenant_jobs
    from services.tenancy import request_is_admin, request_is_operator

    out: dict = {}
    tenant_id = getattr(request.state, "tenant_id", None)
    if request_is_admin(request) and tenant_id is not None:
        out["tenant_jobs"] = tenant_jobs.stats.for_tenant(tenant_id)
    if request_is_operator(request):
        out["tenant_jobs_by_tenant"] = {
            str(t): jobs for t, jobs in tenant_jobs.stats.by_tenant().items()
        }
    return out


async def _heartbeat_status(db) -> dict:
    """The heartbeat to an external monitor, as this process knows it. Only
    the scheduler leader sends it; another instance reports no request."""
    import time

    from services import heartbeat
    mode, _, source = await heartbeat.resolve(db)
    return heartbeat.status(time.time(), mode, source)


def _scheduler_state(include_error: bool) -> dict:
    """Scheduler coordination state for System status.

    ``error`` is the text of the last Redis failure and can name internal
    host names and ports, so only operators get it. Everyone else sees
    whether jobs run, not why they do not.
    """
    try:
        from scheduler import scheduler_state
        state = dict(scheduler_state())
    except Exception as exc:  # noqa: BLE001
        state = {"mode": "unknown", "state": "unknown", "jobs_running": None,
                 "error": f"{type(exc).__name__}: {exc}"}
    if not include_error:
        state.pop("error", None)
    return state


@router.get("/api/system/status")
async def system_status(request: Request, db: AsyncSession = Depends(get_db)):
    now = datetime.utcnow()
    loop = asyncio.get_event_loop()

    # The installation operator (in the core: the admin of the one tenant)
    # sees the installation: the server, the process, the pool, the jobs,
    # table sizes and logs (journald tail, can contain secrets). Everyone
    # else, a tenant's own admin included, sees the tenant's own figures and
    # the state of each component (_tenant_view).
    from services.tenancy import request_is_operator
    _is_admin = request_is_operator(request)

    # ── Run psutil in thread pool (non-blocking) ─────────────────────────
    sysinfo_fut = loop.run_in_executor(None, _collect_system_info) if _is_admin else None
    logs_fut = loop.run_in_executor(None, _collect_logs) if _is_admin else None

    # ── Database stats + top tables (single query) ───────────────────────
    # Postgres now only holds config + state tables. Time-series ping data
    # lives in ClickHouse `ping_checks` since the Phase 3 cutover (Alembic 026).
    db_stats = {}
    top_tables = []
    # Set when a ClickHouse read of this request failed: the later sections
    # then report it at once instead of waiting for the same timeout again.
    ch_failed = False
    # Raw SQL is not seen by the tenant filter: every count of tenant-owned
    # rows below names the request's tenant itself (sizes and planner
    # statistics are installation-level numbers, not tenant data).
    from services.tenancy import current_tenant_id
    tid = {"t": current_tenant_id()}
    # Time-series stats come from ClickHouse now.
    result_count = 0
    oldest_ping = None
    newest_ping = None
    syslog_count = 0
    try:
        from services.clickhouse_client import query as ch_query, query_scalar as ch_scalar
        # The request's tenant's rows (installation totals are not a
        # tenant's business).
        result_count = int(await ch_scalar(
            "SELECT count() FROM ping_checks WHERE tenant_id = {nodeglow_tenant:UInt32}"
        ) or 0)
        ts_rows = await ch_query(
            "SELECT min(timestamp) AS oldest, max(timestamp) AS newest FROM ping_checks "
            "WHERE tenant_id = {nodeglow_tenant:UInt32}"
        )
        if ts_rows:
            oldest_ping = ts_rows[0].get("oldest")
            newest_ping = ts_rows[0].get("newest")
        syslog_count = int(await ch_scalar(
            "SELECT count() FROM syslog_messages WHERE tenant_id = {nodeglow_tenant:UInt32}"
        ) or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("System status: ClickHouse figures could not be read: %s", exc)
        ch_failed = True

    try:
        row = (await db.execute(text("""
            SELECT
                (SELECT count(*) FROM ping_hosts WHERE tenant_id = :t) AS host_count,
                (SELECT count(*) FROM integration_configs WHERE tenant_id = :t) AS config_count,
                (SELECT reltuples::bigint FROM pg_class WHERE relname = 'snapshots') AS snapshot_count,
                (SELECT pg_size_pretty(pg_database_size(current_database()))) AS db_size
        """), tid)).one()

        db_stats = {
            "db_size": row.db_size or "—",
            "host_count": row.host_count or 0,
            "result_count": result_count,
            "config_count": row.config_count or 0,
            "snapshot_count": max(row.snapshot_count or 0, 0),
            "syslog_count": syslog_count,
            "oldest_ping": localtime(oldest_ping, "%Y-%m-%d %H:%M") if oldest_ping else "—",
            "newest_ping": localtime(newest_ping, "%Y-%m-%d %H:%M") if newest_ping else "—",
        }
        # Top tables by size
        tt_rows = (await db.execute(text("""
            SELECT c.relname AS name,
                   pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size,
                   pg_total_relation_size(c.oid) AS raw_size,
                   c.reltuples::bigint AS rows,
                   s.n_live_tup AS live_rows
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
            WHERE n.nspname = 'public' AND c.relkind = 'r'
            ORDER BY pg_total_relation_size(c.oid) DESC
            LIMIT 10
        """))).all()
        for t in tt_rows:
            top_tables.append({
                "name": t.name,
                "size": t.total_size,
                "raw_size": t.raw_size,
                "rows": _table_rows(t.rows, t.live_rows),
            })
    except Exception as e:
        db_stats = {"error": str(e)}
        # Roll back the failed transaction so subsequent queries on this same
        # session aren't poisoned (asyncpg keeps the transaction in aborted
        # state until rollback, after which every other read returns nothing).
        try:
            await db.rollback()
        except Exception:
            pass

    # ── DB connection pool status ────────────────────────────────────────
    pool_info = {}
    try:
        from models.base import engine
        pool = engine.pool
        pool_info = {
            "size": pool.size(),
            "checked_in": pool.checkedin(),
            "checked_out": pool.checkedout(),
            "overflow": pool.overflow(),
            "max_overflow": engine.pool._max_overflow,
        }
    except Exception:
        pass

    # ── Scheduler status ─────────────────────────────────────────────────
    scheduler_jobs = []
    try:
        from scheduler import scheduler
        for job in scheduler.get_jobs():
            next_run = job.next_run_time
            scheduler_jobs.append({
                "id": job.id,
                "name": job.name or job.id,
                "trigger": str(job.trigger),
                "next_run": localtime(next_run, "%H:%M:%S") if next_run else "paused",
            })
    except Exception:
        pass

    # ── Integration health (LATERAL join) ────────────────────────────────
    from services.integration_alerts import explain_failure

    integration_summary = []
    try:
        # Raw SQL: the tenant predicate is explicit — it is also the leading
        # column of ix_snap_type_entity_ts since 041, so the LATERAL lookup
        # uses the index again.
        rows = (await db.execute(text("""
            SELECT c.type, c.name, s.ok, s.timestamp AS ts, s.error
            FROM integration_configs c
            LEFT JOIN LATERAL (
                SELECT ok, timestamp, error FROM snapshots
                WHERE tenant_id = c.tenant_id
                  AND entity_type = c.type AND entity_id = c.id
                ORDER BY timestamp DESC LIMIT 1
            ) s ON true
            WHERE c.enabled = true AND c.tenant_id = :tenant_id
            ORDER BY c.type, c.name
        """), {"tenant_id": current_tenant_id()})).all()
        for r in rows:
            integration_summary.append({
                "type": r.type,
                "name": r.name,
                "ok": r.ok,
                "last_check": localtime(r.ts, "%H:%M:%S") if r.ts else "—",
                "error": explain_failure(r.error)[:300] if r.ok is False else None,
            })
    except Exception:
        pass

    # ── Ping check stats (last hour) ─────────────────────────────────────
    # From ClickHouse ping_checks (PostgreSQL ping_results went in revision
    # 026). A failed read is reported as such, never as "no checks".
    ping_stats = {"error": "Ping results could not be read"}
    if not ch_failed:
        try:
            ping_stats = await _ping_stats_1h()
        except Exception as exc:  # noqa: BLE001
            logger.warning("System status: ping check stats could not be read: %s", exc)

    # ── Syslog receiver status ───────────────────────────────────────────
    syslog_status = {"running": False}
    try:
        from services.syslog import _udp_transport, _buffer
        syslog_status["running"] = _udp_transport is not None
        syslog_status["buffer_size"] = len(_buffer)
        from services.syslog import socket_buffer_status
        syslog_status.update(socket_buffer_status())
        from services.syslog import refused_sources
        refused = refused_sources(tid["t"], limit=1)
        syslog_status["refused_sources"] = refused["total"]
        # Messages per minute (last 10 min) — query ClickHouse, not PostgreSQL
        from services.clickhouse_client import query_scalar as ch_scalar, received_since_clause
        since_sql, since_params = received_since_clause(now - timedelta(minutes=10))
        syslog_rate = int(await ch_scalar(
            f"SELECT count() FROM syslog_messages WHERE tenant_id = {{nodeglow_tenant:UInt32}} AND {since_sql}",
            since_params,
        ) or 0)
        syslog_status["msg_per_min"] = round(syslog_rate / 10, 1)
    except Exception:
        pass

    # ── SSL certificate expiry (soonest) ─────────────────────────────────
    ssl_certs = []
    try:
        rows = (await db.execute(text("""
            SELECT name, hostname, ssl_expiry_days
            FROM ping_hosts
            WHERE ssl_expiry_days IS NOT NULL AND tenant_id = :t
            ORDER BY ssl_expiry_days ASC
            LIMIT 5
        """), tid)).all()
        for r in rows:
            ssl_certs.append({
                "name": r.name,
                "hostname": r.hostname,
                "days": r.ssl_expiry_days,
            })
    except Exception:
        pass

    # ── Notification channel config ──────────────────────────────────────
    notification_info = {}
    try:
        # The request's tenant's channels, through the registry (raw SQL on
        # `settings` saw none of them after the settings split).
        from models.settings import get_setting
        settings = {
            k: await get_setting(db, k, "")
            for k in ("telegram_bot_token", "telegram_chat_id", "discord_webhook_url",
                      "webhook_url", "smtp_host", "smtp_to", "teams_enabled", "teams_webhook_url",
                      "slack_enabled", "slack_webhook_url", "ntfy_enabled", "ntfy_topic",
                      "pagerduty_enabled", "pagerduty_routing_key", "opsgenie_enabled",
                      "opsgenie_api_key", "jsm_enabled", "jsm_api_key")
        }

        notification_info = {
            "telegram": bool(settings.get("telegram_bot_token") and settings.get("telegram_chat_id")),
            "discord": bool(settings.get("discord_webhook_url")),
            # Delivery sends to the generic webhook whenever a URL is set
            # (notifications.send_notification); there is no enabled flag.
            "webhook": bool(settings.get("webhook_url")),
            "email": bool(settings.get("smtp_host") and settings.get("smtp_to")),
            "teams": settings.get("teams_enabled") == "1" and bool(settings.get("teams_webhook_url")),
            "slack": settings.get("slack_enabled") == "1" and bool(settings.get("slack_webhook_url")),
            "ntfy": settings.get("ntfy_enabled") == "1" and bool(settings.get("ntfy_topic")),
            "pagerduty": settings.get("pagerduty_enabled") == "1" and bool(settings.get("pagerduty_routing_key")),
            "opsgenie": settings.get("opsgenie_enabled") == "1" and bool(settings.get("opsgenie_api_key")),
            "jsm": settings.get("jsm_enabled") == "1" and bool(settings.get("jsm_api_key")),
        }
    except Exception:
        pass

    # ── Data retention ───────────────────────────────────────────────────
    retention_info = {}
    try:
        oldest_snap = (await db.execute(text(
            "SELECT min(timestamp) FROM snapshots WHERE tenant_id = :t"
        ), tid)).scalar()
        # ping_age comes from ClickHouse ping_checks now (post-cutover). The
        # min/max timestamps were already fetched into db_stats.oldest_ping
        # and stored as a formatted string — parse it back for _format_age.
        oldest_ping_str = db_stats.get("oldest_ping", "—")
        ping_age_value = "—"
        if oldest_ping_str and oldest_ping_str != "—":
            try:
                from datetime import datetime as _dt
                ping_age_value = _format_age(_dt.strptime(oldest_ping_str, "%Y-%m-%d %H:%M"))
            except Exception:
                ping_age_value = "—"
        retention_info = {
            "ping_age": ping_age_value,
            "snap_age": _format_age(oldest_snap) if oldest_snap else "—",
            "syslog_age": "—",
        }
        # Syslog age from ClickHouse part metadata (min(received_at) scanned
        # the whole table). Parts are shared by every tenant, so this is
        # installation metadata: operators only.
        if _is_admin:
            try:
                from services.clickhouse_client import query_scalar as ch_scalar
                from services.tenancy import system_scope
                with system_scope("system status: syslog age from part metadata"):
                    oldest_syslog = await ch_scalar(
                        "SELECT min(min_time) FROM system.parts "
                        "WHERE database = currentDatabase() AND table = 'syslog_messages' "
                        "AND active AND min_time > toDateTime(0)"
                    )
                if oldest_syslog:
                    retention_info["syslog_age"] = _format_age(oldest_syslog)
            except Exception:
                pass
    except Exception:
        pass

    # ── Correlation / Incidents ─────────────────────────────────────────
    incident_stats = {}
    try:
        row = (await db.execute(text("""
            SELECT
                (SELECT count(*) FROM incidents WHERE tenant_id = :t AND status = 'open') AS open_count,
                (SELECT count(*) FROM incidents WHERE tenant_id = :t AND status = 'acknowledged')
                    AS ack_count,
                (SELECT count(*) FROM incidents WHERE tenant_id = :t AND status = 'resolved')
                    AS resolved_count,
                (SELECT count(*) FROM incidents WHERE tenant_id = :t) AS total_count
        """), tid)).one()
        incident_stats = {
            "open": row.open_count or 0,
            "acknowledged": row.ack_count or 0,
            "resolved": row.resolved_count or 0,
            "total": row.total_count or 0,
        }
    except Exception:
        pass

    # ── Alert Rules ──────────────────────────────────────────────────────
    alert_rule_stats = {}
    try:
        row = (await db.execute(text("""
            SELECT
                count(*) AS total,
                count(*) FILTER (WHERE enabled) AS enabled,
                count(*) FILTER (WHERE source_type = 'syslog') AS syslog_rules,
                max(last_triggered_at) AS last_triggered
            FROM alert_rules WHERE tenant_id = :t
        """), tid)).one()
        alert_rule_stats = {
            "total": row.total or 0,
            "enabled": row.enabled or 0,
            "syslog_rules": row.syslog_rules or 0,
            "last_triggered": localtime(row.last_triggered, "%d.%m. %H:%M") if row.last_triggered else "—",
        }
    except Exception:
        pass

    # ── Maintenance Windows ──────────────────────────────────────────────
    maintenance_stats = {}
    try:
        row = (await db.execute(text("""
            SELECT
                count(*) FILTER (WHERE maintenance) AS active,
                count(*) FILTER (WHERE maintenance AND maintenance_until IS NOT NULL) AS timed,
                count(*) FILTER (WHERE maintenance AND maintenance_until IS NULL) AS indefinite
            FROM ping_hosts WHERE tenant_id = :t
        """), tid)).one()
        maintenance_stats = {
            "active": row.active or 0,
            "timed": row.timed or 0,
            "indefinite": row.indefinite or 0,
        }
    except Exception:
        pass
    try:
        # "active" counts hosts in maintenance by any route — manual flag or
        # an active window — the same rule the monitoring itself applies.
        from sqlalchemy import select
        from database import PingHost
        from services.maintenance import is_window_active, load_windows, maintenance_ids
        windows = await load_windows(db)
        all_hosts = (await db.execute(select(PingHost))).scalars().all()
        maintenance_stats["active"] = len(await maintenance_ids(db, all_hosts))
        maintenance_stats["windows"] = len(windows)
        maintenance_stats["windows_active"] = sum(1 for w in windows if is_window_active(w))
    except Exception:
        pass

    # ── Log Intelligence ─────────────────────────────────────────────────
    log_intelligence = {}
    try:
        row = (await db.execute(text("""
            SELECT
                (SELECT count(*) FROM log_templates WHERE tenant_id = :t) AS templates,
                (SELECT count(*) FROM host_baselines WHERE tenant_id = :t) AS baselines,
                (SELECT count(*) FROM precursor_patterns WHERE tenant_id = :t AND confidence > 0.3)
                    AS precursors
        """), tid)).one()
        log_intelligence = {
            "templates": row.templates or 0,
            "baselines": row.baselines or 0,
            "precursors": row.precursors or 0,
        }
    except Exception:
        pass

    # ── Disk forecast ─────────────────────────────────────────────────────
    disk_forecast = None
    try:
        import json as _json
        from database import get_setting
        from scheduler import compute_disk_forecast
        raw = await get_setting(db, "disk_usage_history", "[]")
        history = _json.loads(raw)
        if history:
            total_gb = history[-1].get("total_gb", 0)
            disk_forecast = compute_disk_forecast(history, total_gb)
    except Exception:
        pass

    # ── ClickHouse tenancy rebuild (step B), installation-level ──────────
    ch_rebuild = None
    if _is_admin:
        try:
            from services import clickhouse_rebuild
            ch_rebuild = await asyncio.wait_for(clickhouse_rebuild.status(), timeout=5)
        except Exception:
            pass

    # ── Metric rollups (read only: no DDL from a GET) ───────────────────
    rollup_info = None
    if _is_admin:
        try:
            from services import rollups
            marks = await asyncio.wait_for(rollups.state(), timeout=5)
            deferred = rollups.deferred_reasons()
            rollup_info = {
                src: (
                    "ready" if src in marks and marks[src].backfilled
                    else deferred[src] if src in deferred
                    else "not created" if src not in marks
                    else "created, backfill pending"
                )
                for src in rollups.SOURCES
            }
        except Exception:
            pass

    # ── Await thread pool results ────────────────────────────────────────
    sysinfo = await sysinfo_fut if sysinfo_fut is not None else {
        "app_info": None, "system_info": None, "process_info": None}
    log_lines = await logs_fut if logs_fut is not None else []

    payload = {
        "installation_details": _is_admin,
        "application": sysinfo["app_info"],
        "system": sysinfo["system_info"],
        "process": sysinfo["process_info"],
        "database": db_stats,
        "top_tables": top_tables,
        "pool": pool_info,
        "scheduler_jobs": scheduler_jobs,
        "scheduler": _scheduler_state(include_error=_is_admin),
        "integrations": integration_summary,
        "operational": {
            "ping_stats": ping_stats,
            "syslog_status": syslog_status,
            "ssl_expiring": ssl_certs,
            "notification_channels": notification_info,
            "data_retention": retention_info,
            "incidents": incident_stats,
            "alert_rules": alert_rule_stats,
            "maintenance": maintenance_stats,
            "log_intelligence": log_intelligence,
            "clickhouse_tenant_rebuild": ch_rebuild,
            "rollups": rollup_info,
            "heartbeat": await _heartbeat_status(db),
        },
        "disk_forecast": disk_forecast,
        "dashboard_perf": _get_dashboard_perf(),
        "logs": log_lines,
    }
    payload.update(_tenant_job_stats(request))
    if not _is_admin:
        _tenant_view(payload, await loop.run_in_executor(None, _read_version))

    from fastapi.responses import JSONResponse
    return JSONResponse(payload)


async def _ping_stats_1h() -> dict:
    """The request's tenant's ping checks of the last hour, from ClickHouse.

    Raises when ClickHouse cannot be read; the caller reports that.
    """
    from services.clickhouse_client import query as ch_query
    rows = await ch_query(
        "SELECT count() AS total, countIf(success = 1) AS ok, "
        "avg(latency_ms) AS avg_lat, max(latency_ms) AS max_lat "
        "FROM ping_checks WHERE tenant_id = {nodeglow_tenant:UInt32} "
        "AND timestamp >= now64(3) - INTERVAL 1 HOUR"
    )
    row = rows[0] if rows else {}
    total = int(row.get("total") or 0)
    if not total:
        return {"checks_1h": 0}
    avg_lat, max_lat = row.get("avg_lat"), row.get("max_lat")
    return {
        "checks_1h": total,
        "success_rate": round(int(row.get("ok") or 0) / total * 100, 1),
        # No latency at all (every check failed): unknown, not 0 ms.
        "avg_latency": round(float(avg_lat), 2) if avg_lat is not None else None,
        "max_latency": round(float(max_lat), 2) if max_lat is not None else None,
    }


def _table_rows(reltuples, live_rows) -> int | None:
    """Row estimate of a table, None while PostgreSQL has none.

    ``reltuples`` is -1 until the first VACUUM or ANALYZE; the activity
    statistics count inserted rows from the start.
    """
    if reltuples is not None and reltuples >= 0:
        return int(reltuples)
    if live_rows is not None:
        return int(live_rows)
    return None


def _tenant_view(payload: dict, version: str) -> None:
    """Drop what describes the installation rather than the request's tenant.

    Host name, platform, resources and process of the server, the connection
    pool, the scheduler's job list, the sizes
    of the whole database and of its largest tables, the shared syslog
    buffer, the disk forecast and the timing of whichever dashboard load ran
    last are the operator's.
    """
    payload["application"] = {"version": version}
    for key in ("system", "process", "pool", "disk_forecast", "dashboard_perf"):
        payload[key] = None
    payload["top_tables"] = []
    payload["scheduler_jobs"] = []
    for key in ("db_size", "snapshot_count"):
        payload["database"].pop(key, None)
    if "error" in payload["database"]:
        # The driver's text names SQL, host names and ports.
        payload["database"] = {"error": "Database figures could not be read"}
    payload["operational"]["syslog_status"].pop("buffer_size", None)


def _format_duration(seconds: int) -> str:
    if seconds <= 0:
        return "—"
    d = seconds // 86400
    h = (seconds % 86400) // 3600
    m = (seconds % 3600) // 60
    if d > 0:
        return f"{d}d {h}h {m}m"
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m"


def _format_age(dt) -> str:
    """Format a datetime as a human-readable age string."""
    if not dt:
        return "—"
    delta = datetime.utcnow() - dt
    days = delta.days
    if days > 30:
        return f"{days // 30}mo {days % 30}d"
    if days > 0:
        return f"{days}d"
    hours = delta.seconds // 3600
    return f"{hours}h"
