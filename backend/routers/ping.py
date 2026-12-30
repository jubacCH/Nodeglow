from services.host_state import iso
import asyncio
import ipaddress
import json
import socket
from datetime import datetime, timedelta, timezone
from typing import List

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from utils.ping import check_host, http_port, port_after_check_change, web_port_move
from database import PingHost, get_db
from models.discovered_port import DiscoveredPort
from models.agent import Agent
from routers.api_v1 import require_editor
from services.audit import log_action

router = APIRouter(prefix="/hosts")

# Every mutating route below changes monitoring state. The middleware already
# refuses read-only sessions, but the requirement belongs on the route too, so
# it survives a middleware refactor and shows up in the route's dependants.
_EDITOR = [Depends(require_editor)]


async def _dns_resolve(hostname: str) -> dict:
    """Resolve hostname→IP or IP→hostname. Returns {ip, fqdn}, either may be None."""
    # Strip URL scheme / path to get raw host
    raw = hostname
    for prefix in ("https://", "http://"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    raw = raw.split("/")[0].split(":")[0]

    loop = asyncio.get_event_loop()
    result: dict = {"ip": None, "fqdn": None}
    try:
        ipaddress.ip_address(raw)
        # It's an IP → reverse lookup
        result["ip"] = raw
        try:
            fqdn = await asyncio.wait_for(
                loop.run_in_executor(None, lambda: socket.gethostbyaddr(raw)[0]),
                timeout=2.0,
            )
            result["fqdn"] = fqdn
        except Exception:
            pass
    except ValueError:
        # It's a hostname → forward lookup
        result["fqdn"] = raw
        try:
            ip = await asyncio.wait_for(
                loop.run_in_executor(None, lambda: socket.gethostbyname(raw)),
                timeout=2.0,
            )
            result["ip"] = ip
        except Exception:
            pass
    return result


def _heatmap_30d(results_30d: list) -> list[dict]:
    """Return list of 30 dicts {date, color} for heatmap, oldest first."""
    now = datetime.utcnow().date()
    by_day: dict = {}
    for r in results_30d:
        d = r.timestamp.date()
        if d not in by_day:
            by_day[d] = {"total": 0, "ok": 0}
        by_day[d]["total"] += 1
        if r.success:
            by_day[d]["ok"] += 1

    result = []
    for i in range(29, -1, -1):
        day = now - timedelta(days=i)
        if day in by_day:
            pct = by_day[day]["ok"] / by_day[day]["total"] * 100
            color = "emerald" if pct >= 95 else "yellow" if pct >= 80 else "red"
        else:
            color = "slate"
        result.append({"date": day.strftime("%d.%m"), "color": color})
    return result


def _json_or_none(raw: str | None):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _uptime_pct(results: list) -> float:
    if not results:
        return 0.0
    return round(sum(1 for r in results if r.success) / len(results) * 100, 1)


# ── API (JSON) ─────────────────────────────────────────────────────────────────

@router.get("/api/status")
async def api_status(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(PingHost).where(PingHost.enabled == True))
    hosts = result.scalars().all()
    host_ids = [h.id for h in hosts]

    # All time-series data comes from ClickHouse.
    # Optional: without ClickHouse the hosts read "unknown" (#203).
    from services import live_metrics
    from services.clickhouse_client import (
        get_ping_uptime,
        query as ch_query,
    )

    async def uptime(hours: int) -> dict:
        if not host_ids:
            return {}
        return await live_metrics.read("uptime", get_ping_uptime, host_ids, hours=hours)

    latest_by_host = await live_metrics.latest_pings(host_ids)
    up_24h = await uptime(24)
    up_7d = await uptime(24 * 7)
    up_30d = await uptime(24 * 30)

    # Last successful ping per host — single CH query
    last_seen_by_host: dict[int, datetime] = {}
    if host_ids:
        rows = await live_metrics.read(
            "last successful check", ch_query,
            "SELECT host_id, max(timestamp) AS last_ok "
            "FROM ping_checks WHERE tenant_id = {nodeglow_tenant:UInt32} AND success = 1 AND host_id IN ({hids:Array(UInt32)}) "
            "GROUP BY host_id",
            {"hids": host_ids},
        )
        last_seen_by_host = {int(r["host_id"]): r["last_ok"] for r in rows if r.get("last_ok")}

    from services import host_state as hs
    from services.maintenance import api_fields, load_windows
    now = datetime.utcnow()
    windows = await load_windows(db)
    states = await hs.host_states(db, hosts, now, latest=latest_by_host, windows=windows)

    out = []
    for host in hosts:
        lr = latest_by_host.get(host.id)
        st = states[host.id]
        # `online` follows the unified state: a host nobody currently observes
        # (silent probe, no recent result) is None — unknown — instead of
        # repeating its last value, which kept it green in lists and sidebar.
        online = None if st.state == hs.STATE_UNKNOWN else (bool(lr.get("success")) if lr else None)
        out.append({
            "id": host.id,
            "name": host.name,
            "hostname": host.hostname,
            "ip_address": getattr(host, "ip_address", None),
            "check_type": host.check_type or "icmp",
            **api_fields(host, now, windows),
            **st.fields(),
            "probe_id": host.probe_id,
            "enabled": host.enabled,
            "source": host.source or "manual",
            "source_detail": host.source_detail,
            "online": online,
            "latency_ms": lr.get("latency_ms") if lr else None,
            "port_error": host.port_error or False,
            "check_detail": json.loads(host.check_detail) if host.check_detail else None,
            "check_errors": _json_or_none(host.check_errors),
            "uptime_h24": up_24h.get(host.id, {}).get("uptime_pct"),
            "uptime_d7":  up_7d.get(host.id, {}).get("uptime_pct"),
            "uptime_d30": up_30d.get(host.id, {}).get("uptime_pct"),
            "last_seen": (
                iso(last_seen_by_host[host.id])
                if host.id in last_seen_by_host and isinstance(last_seen_by_host[host.id], datetime)
                else None
            ),
        })
    return out


@router.get("/api/test/{host_id}")
async def test_ping(host_id: int, db: AsyncSession = Depends(get_db)):
    host = await db.get(PingHost, host_id)
    if not host:
        return JSONResponse({"error": "Host not found"}, status_code=404)
    res = await check_host(host)
    ok, port_error, latency, detail = res
    return {"success": ok, "port_error": port_error, "latency_ms": latency, "check_detail": detail,
            "check_errors": getattr(res, "errors", None) or None}



# ── Manual ping ────────────────────────────────────────────────────────────────

@router.post("/{host_id}/check", dependencies=_EDITOR)
async def ping_check_now(host_id: int, db: AsyncSession = Depends(get_db)):
    """Run an immediate ping check for a single host and store the result."""
    host = await db.get(PingHost, host_id)
    if not host:
        return JSONResponse({"error": "Host not found"}, status_code=404)

    # For agent-sourced hosts, check agent heartbeat instead of ICMP
    if host.source == "agent":
        from sqlalchemy import func as sa_func
        agent_r = await db.execute(
            select(Agent).where(sa_func.lower(Agent.hostname) == host.name.lower())
        )
        agent = agent_r.scalars().first()
        success = False
        if agent and agent.last_seen:
            success = (datetime.utcnow() - agent.last_seen).total_seconds() < 120
        latency = 0 if success else None
    else:
        import json as _json
        res = await check_host(host)
        success, port_err, latency, detail = res
        host.port_error = port_err
        host.check_detail = _json.dumps(detail) if detail else None
        errs = getattr(res, "errors", None)
        host.check_errors = _json.dumps(errs, sort_keys=True) if errs else None

    if host.source != "agent":
        await db.commit()  # persist port_error / check_detail

    from services.clickhouse_client import insert_ping_checks
    try:
        await insert_ping_checks([{
            "tenant_id": host.tenant_id,
            "timestamp": datetime.utcnow(),
            "host_id": host.id,
            "host_name": host.name,
            "success": success,
            "latency_ms": latency,
        }])
    except Exception as ch_exc:
        # Manual checks are best-effort UI actions; log but keep redirecting.
        import logging as _logging
        _logging.getLogger(__name__).warning("ClickHouse manual ping insert failed: %s", ch_exc)

    return RedirectResponse(url=f"/hosts/{host_id}", status_code=303)


# ── CRUD actions ───────────────────────────────────────────────────────────────

@router.post("/add", dependencies=_EDITOR)
async def add_ping_host(
    name: str = Form(...),
    hostname: str = Form(...),
    check_types: List[str] = Form(default=["icmp"]),
    port: str = Form(""),
    latency_threshold_ms: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    from routers.integrations import validate_host_async
    host_err = await validate_host_async(hostname.strip())
    if host_err:
        return RedirectResponse(url=f"/hosts?error={host_err}", status_code=303)
    check_type = ",".join(t.strip() for t in check_types if t.strip()) or "icmp"
    db.add(PingHost(
        name=name.strip(),
        hostname=hostname.strip(),
        check_type=check_type,
        port=int(port) if port.strip() else None,
        latency_threshold_ms=float(latency_threshold_ms) if latency_threshold_ms.strip() else None,
    ))
    await db.commit()
    return RedirectResponse(url="/hosts", status_code=303)


@router.post("/api/create", dependencies=_EDITOR)
async def api_create_host(request: Request, db: AsyncSession = Depends(get_db)):
    """JSON endpoint for creating a host from the SPA frontend."""
    body = await request.json()
    name = (body.get("name") or "").strip()
    hostname = (body.get("hostname") or "").strip()
    check_type = (body.get("check_type") or "icmp").strip()
    port_str = str(body.get("port") or "").strip()
    if not name or not hostname:
        return JSONResponse({"error": "name and hostname required"}, status_code=400)
    from routers.integrations import validate_host_async
    host_err = await validate_host_async(hostname)
    if host_err:
        return JSONResponse({"error": host_err}, status_code=400)
    from utils import http_options as http_opts
    try:
        clean_http = await http_opts.normalize_checked(body.get("http_options"))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    host = PingHost(
        name=name,
        hostname=hostname,
        check_type=check_type,
        port=int(port_str) if port_str else None,
        http_options=http_opts.dump(clean_http),
    )
    db.add(host)
    await db.commit()
    await db.refresh(host)
    return {"ok": True, "id": host.id}


@router.post("/{host_id}/edit", dependencies=_EDITOR)
async def edit_ping_host(
    host_id: int,
    name: str = Form(...),
    hostname: str = Form(...),
    check_types: List[str] = Form(default=["icmp"]),
    port: str = Form(""),
    latency_threshold_ms: str = Form(""),
    parent_id: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    from urllib.parse import quote

    from routers.integrations import validate_host_async
    host = await db.get(PingHost, host_id)
    if not host:
        return JSONResponse({"error": "Host not found"}, status_code=404)
    host_err = await validate_host_async(hostname.strip())
    if host_err:
        return RedirectResponse(url=f"/hosts/{host_id}?tab=info&error={quote(host_err)}", status_code=303)
    new_parent = int(parent_id) if parent_id.strip() else None
    # The parent must be another host of this tenant (the lookup is
    # tenant-filtered): an id of another tenant's host is refused, not stored.
    if new_parent is not None and (new_parent == host_id or await db.get(PingHost, new_parent) is None):
        return RedirectResponse(url=f"/hosts/{host_id}?tab=info&error={quote('Unknown parent host')}",
                                status_code=303)
    host.name = name.strip()
    if hostname.strip() != host.hostname:
        from utils.ping import address_after_hostname_edit
        host.ip_address = address_after_hostname_edit(hostname)
    host.hostname = hostname.strip()
    host.check_type = ",".join(t.strip() for t in check_types if t.strip()) or "icmp"
    host.port = int(port) if port.strip() else None
    host.latency_threshold_ms = float(latency_threshold_ms) if latency_threshold_ms.strip() else None
    host.parent_id = new_parent
    await db.commit()
    return RedirectResponse(url=f"/hosts/{host_id}?tab=info&saved=1", status_code=303)


@router.post("/api/{host_id}/delete", dependencies=_EDITOR)
async def delete_ping_host(host_id: int, db: AsyncSession = Depends(get_db)):
    host = await db.get(PingHost, host_id)
    if not host:
        return JSONResponse({"error": "Host not found"}, status_code=404)
    await db.delete(host)
    await db.commit()
    return RedirectResponse(url="/hosts", status_code=303)


@router.post("/{host_id}/toggle", dependencies=_EDITOR)
async def toggle_ping_host(host_id: int, db: AsyncSession = Depends(get_db)):
    host = await db.get(PingHost, host_id)
    if not host:
        return JSONResponse({"error": "Host not found"}, status_code=404)
    host.enabled = not host.enabled
    await db.commit()
    return RedirectResponse(url=f"/hosts/{host_id}?tab=info", status_code=303)


@router.post("/{host_id}/maintenance", dependencies=_EDITOR)
async def toggle_maintenance(
    host_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    host = await db.get(PingHost, host_id)
    if not host:
        return JSONResponse({"error": "Host not found"}, status_code=404)

    form = await request.form()
    duration = form.get("duration", "")

    if host.maintenance and not duration:
        # Toggle off
        host.maintenance = False
        host.maintenance_until = None
    else:
        # Toggle on with optional duration
        host.maintenance = True
        if duration == "1h":
            host.maintenance_until = datetime.utcnow() + timedelta(hours=1)
        elif duration == "2h":
            host.maintenance_until = datetime.utcnow() + timedelta(hours=2)
        elif duration == "4h":
            host.maintenance_until = datetime.utcnow() + timedelta(hours=4)
        elif duration == "8h":
            host.maintenance_until = datetime.utcnow() + timedelta(hours=8)
        elif duration == "24h":
            host.maintenance_until = datetime.utcnow() + timedelta(hours=24)
        elif duration == "indefinite":
            host.maintenance_until = None
        else:
            # Default: indefinite (backwards compatible)
            host.maintenance_until = None
    await db.commit()
    return RedirectResponse(url=f"/hosts/{host_id}?tab=info", status_code=303)


@router.post("/api/{host_id}/maintenance", dependencies=_EDITOR)
async def toggle_maintenance_api(
    host_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """JSON API for toggling maintenance mode on a host."""
    host = await db.get(PingHost, host_id)
    if not host:
        return JSONResponse({"error": "Host not found"}, status_code=404)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    duration = body.get("duration", "")
    if host.maintenance and not duration:
        host.maintenance = False
        host.maintenance_until = None
    else:
        host.maintenance = True
        hours_map = {"1h": 1, "2h": 2, "4h": 4, "8h": 8, "24h": 24}
        if duration in hours_map:
            host.maintenance_until = datetime.utcnow() + timedelta(hours=hours_map[duration])
        else:
            host.maintenance_until = None
    await db.commit()
    return JSONResponse({"ok": True, "maintenance": host.maintenance})


@router.get("/api/search")
async def api_search_hosts(q: str = "", db: AsyncSession = Depends(get_db)):
    """Search hosts by name, hostname, or IP. Returns JSON for sidebar search."""
    query = (q or "").strip().lower()
    if not query or len(query) < 2:
        return []

    result = await db.execute(
        select(PingHost)
        .where(
            func.lower(PingHost.name).contains(query)
            | func.lower(PingHost.hostname).contains(query)
        )
        .order_by(PingHost.name)
        .limit(10)
    )
    hosts = result.scalars().all()
    if not hosts:
        return []

    # Get latest ping result for online status from ClickHouse
    from services import live_metrics
    host_ids = [h.id for h in hosts]
    latest_map = await live_metrics.latest_pings(host_ids)

    return [
        {
            "id": h.id,
            "name": h.name or h.hostname,
            "hostname": h.hostname,
            "enabled": h.enabled,
            "online": bool(latest_map[h.id].get("success")) if h.id in latest_map else None,
        }
        for h in hosts
    ]


# ── Port Discovery ────────────────────────────────────────────────────────────

def _port_dict(p: DiscoveredPort) -> dict:
    return {
        "id": p.id, "port": p.port, "protocol": p.protocol,
        "service": p.service, "status": p.status,
        "has_ssl": p.has_ssl, "ssl_issuer": p.ssl_issuer,
        "ssl_subject": p.ssl_subject, "ssl_expiry_days": p.ssl_expiry_days,
        "ssl_expiry_date": p.ssl_expiry_date, "ssl_status": p.ssl_status,
        "first_seen": iso(p.first_seen),
        "last_seen": iso(p.last_seen),
        "last_open": p.last_open,
    }


def _next_port_scan(sched=None) -> datetime | None:
    """When the scheduled port discovery runs next on this node.

    None when no scan is due here: the scheduler is stopped, or paused as on
    an HA standby (APScheduler's ``running`` is also true while paused, and a
    paused job keeps a frozen ``next_run_time``), or the time already passed.
    """
    try:
        from apscheduler.schedulers.base import STATE_RUNNING

        if sched is None:
            from scheduler import scheduler as sched
        if sched.state != STATE_RUNNING:
            return None
        job = sched.get_job("port_discovery")
    except Exception:
        return None
    next_run = job.next_run_time if job else None
    if next_run is None or next_run <= datetime.now(timezone.utc):
        return None
    return next_run


@router.get("/api/{host_id}/discovered-ports")
async def get_discovered_ports(host_id: int, db: AsyncSession = Depends(get_db)):
    """Discovered ports for a host, with when it was last and is next scanned.

    ``scanned_at`` is None until the first scan: then the empty list means
    "not measured", not "no open ports".
    """
    host = await db.get(PingHost, host_id)
    if host is None:
        return JSONResponse({"error": "Host not found"}, status_code=404)
    ports = (await db.execute(
        select(DiscoveredPort)
        .where(DiscoveredPort.host_id == host_id)
        .order_by(DiscoveredPort.port)
    )).scalars().all()
    # The job skips disabled hosts and hosts in maintenance (manual flag or an
    # active window), so promise no next scan for them.
    from services.maintenance import is_in_maintenance, load_windows
    skipped = not host.enabled or is_in_maintenance(host, windows=await load_windows(db))
    return {
        "scanned_at": iso(host.ports_scanned_at),
        "next_scan_at": None if skipped else iso(_next_port_scan()),
        "ports": [_port_dict(p) for p in ports],
    }


def _reset_port_streaks(host_id: int) -> None:
    """Clear the scheduler's port-error hysteresis for this host.

    Imported lazily: scheduler pulls in the routers at startup, so a module
    level import here would close the cycle.
    """
    from scheduler import reset_port_error_state

    reset_port_error_state(host_id)


@router.patch("/api/{host_id}/discovered-ports/{port_id}", dependencies=_EDITOR)
async def update_discovered_port(host_id: int, port_id: int, request: Request,
                                  db: AsyncSession = Depends(get_db)):
    """Accept or dismiss a discovered port / SSL cert."""
    dp = (await db.execute(
        select(DiscoveredPort).where(
            DiscoveredPort.id == port_id,
            DiscoveredPort.host_id == host_id,
        )
    )).scalar_one_or_none()
    if not dp:
        return JSONResponse({"error": "Not found"}, status_code=404)

    body = await request.json()
    action = body.get("action")         # monitor_port | dismiss_port | monitor_ssl | dismiss_ssl

    host = (await db.execute(
        select(PingHost).where(PingHost.id == host_id)
    )).scalar_one_or_none()
    if not host:
        return JSONResponse({"error": "Host not found"}, status_code=404)

    if action == "monitor_port":
        # Add this port to host monitoring (tcp check type)
        existing_types = set(t.strip() for t in (host.check_type or "").split(",") if t.strip())
        if host.port and (host.port != dp.port or http_port(host)):
            # The port field belongs to another check (the web check, or a
            # plain tcp check on another port); taking it over would move that
            # check, so the TCP check carries its own port.
            existing_types.add(f"tcp:{dp.port}")
        else:
            existing_types.add("tcp")
            host.port = dp.port
        host.check_type = ",".join(sorted(existing_types))
        dp.status = "monitored"
        _reset_port_streaks(host.id)
        await log_action(db, request, "host.monitor.port", "host", host.id,
                         host.name, details={"port": dp.port})

    elif action == "unmonitor_port":
        existing_types = set(t.strip() for t in (host.check_type or "").split(",") if t.strip())
        existing_types.discard(f"tcp:{dp.port}")
        if "tcp" in existing_types and (host.port or 80) == dp.port:
            # The plain tcp check is this port's (it uses `host.port or 80`). Its port goes with it: left
            # behind, it would become the port of the host's web checks.
            existing_types.discard("tcp")
            host.port = None
        host.check_type = ",".join(sorted(existing_types)) or "icmp"
        host.port_error = False
        host.check_detail = None
        host.check_errors = None
        dp.status = "new"
        _reset_port_streaks(host.id)
        await log_action(db, request, "host.unmonitor.port", "host", host.id,
                         host.name, details={"port": dp.port})

    elif action == "dismiss_port":
        dp.status = "dismissed"

    elif action == "monitor_ssl":
        # Add https check type and update SSL monitoring
        existing_types = set(t.strip() for t in (host.check_type or "").split(",") if t.strip())
        existing_types.add("https")
        new_check_type = ",".join(sorted(existing_types))
        moved = web_port_move(host.check_type, host.port, new_check_type, host.port)
        if moved:
            # E.g. an http check on 8443: the https check would take the port.
            return JSONResponse({"error": moved}, status_code=409)
        host.check_type = new_check_type
        if dp.ssl_expiry_days is not None:
            host.ssl_expiry_days = dp.ssl_expiry_days
        dp.ssl_status = "monitored"
        _reset_port_streaks(host.id)
        await log_action(db, request, "host.monitor.ssl", "host", host.id,
                         host.name, details={"port": dp.port})

    elif action == "unmonitor_ssl":
        # Remove https from check types
        existing_types = set(t.strip() for t in (host.check_type or "").split(",") if t.strip())
        existing_types.discard("https")
        new_check_type = ",".join(sorted(existing_types)) or "icmp"
        # If the https check had the port, it goes with it (the http check stays put).
        host.port = port_after_check_change(host.check_type, new_check_type, host.port)
        host.check_type = new_check_type
        host.port_error = False
        host.check_detail = None
        host.check_errors = None
        dp.ssl_status = "new"
        _reset_port_streaks(host.id)
        await log_action(db, request, "host.unmonitor.ssl", "host", host.id,
                         host.name, details={"port": dp.port})

    elif action == "dismiss_ssl":
        dp.ssl_status = "dismissed"

    else:
        return JSONResponse({"error": "Invalid action"}, status_code=400)

    await db.commit()
    return {"ok": True, "status": dp.status, "ssl_status": dp.ssl_status}


@router.post("/api/{host_id}/scan-ports", dependencies=_EDITOR)
async def trigger_port_scan(host_id: int, db: AsyncSession = Depends(get_db)):
    """Manually trigger a port scan for a specific host."""
    host = (await db.execute(
        select(PingHost).where(PingHost.id == host_id)
    )).scalar_one_or_none()
    if not host:
        return JSONResponse({"error": "Host not found"}, status_code=404)

    from services.port_discovery import discover_ports_for_host
    await discover_ports_for_host(db, host)
    await db.refresh(host)

    # Return updated ports
    ports = (await db.execute(
        select(DiscoveredPort)
        .where(DiscoveredPort.host_id == host_id)
        .order_by(DiscoveredPort.port)
    )).scalars().all()
    return {
        "ok": True,
        "scanned_at": iso(host.ports_scanned_at),
        "ports": [_port_dict(p) for p in ports],
    }
