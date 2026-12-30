"""
REST API v1 – External JSON API with API key authentication.

All endpoints are under /api/v1/ and require an API key via
the `X-API-Key` HTTP header. Query-string keys are NOT accepted
(would leak through logs, browser history and proxies).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database import PingHost
from models.agent import Agent
from models.api_key import ApiKey
from models.audit import AuditLog
from models.base import get_db
from models.incident import Incident, IncidentEvent
from models.integration import IntegrationConfig, Snapshot
from services.clickhouse_client import query as ch_query, query_syslog_messages, syslog_apps, syslog_sources
from ratelimit import rate_limit
from services import ping as ping_svc
from services import snapshot as snap_svc
from services import maintenance as maint_svc
from services import tenancy
from services.audit import log_action
from services.host_state import iso
from services.probe_syslog import relay_view
from services.agent_services import (
    apply_watch_list_change,
    normalize_watch_list,
    send_notifications as send_service_notifications,
    service_view,
    watched_list,
)
from utils import http_options as http_opts

logger = logging.getLogger(__name__)


# ── API key usage tracking ───────────────────────────────────────────────────
#
# last_used answers "was this key used recently", not "exactly when". Writing it
# on every authenticated request made a two-row table the most expensive
# statement in the database — 17'059 writes totalling 380 s, with 22 ms of that
# sitting in each request's own path — and left a dead tuple behind every time.
API_KEY_LAST_USED_RESOLUTION = timedelta(minutes=5)


def should_record_use(last_used, now) -> bool:
    """Whether last_used is stale enough to be worth a write."""
    if last_used is None:
        return True
    # A timestamp in the future (clock adjustment, restored backup) must not
    # freeze recording until it catches up.
    if last_used > now:
        return True
    return (now - last_used) >= API_KEY_LAST_USED_RESOLUTION

router = APIRouter(prefix="/api/v1", tags=["API v1"])


# ── Auth dependency ──────────────────────────────────────────────────────────


def _hash_key(key: str) -> str:
    """HMAC-SHA256 with SECRET_KEY as pepper (preferred)."""
    import hmac
    from config import SECRET_KEY
    return hmac.new(SECRET_KEY.encode(), key.encode(), hashlib.sha256).hexdigest()


def _hash_key_legacy(key: str) -> str:
    """Plain SHA256 — kept for backward compatibility with existing keys."""
    return hashlib.sha256(key.encode()).hexdigest()


async def require_api_key(request: Request, db: AsyncSession = Depends(get_db)) -> ApiKey:
    """Validate API key from the X-API-Key header (or ``Authorization: Bearer
    ng_…``), or fall back to session auth."""
    # Header only: query-string keys would leak via proxy/access logs + browser history.
    from utils.api_key_header import presented_api_key
    key = presented_api_key(request.headers)
    if not key and request.query_params.get("api_key"):
        logger.warning(
            "Rejected API request with key in query-string from %s (path=%s). "
            "Clients must use the X-API-Key header.",
            request.client.host if request.client else "?",
            request.url.path,
        )
        raise HTTPException(
            status_code=400,
            detail="API key must be sent via the X-API-Key header. "
                   "Query-string authentication was removed for security reasons.",
        )
    if key:
        # Try HMAC hash first, fall back to legacy SHA256
        for hasher in (_hash_key, _hash_key_legacy):
            hashed = hasher(key)
            # The key is looked up before the tenant is known; the row found
            # names the tenant (key hashes are unique across the installation).
            with tenancy.system_scope("API key auth: look up key"):
                result = await db.execute(
                    select(ApiKey).where(ApiKey.key_hash == hashed, ApiKey.enabled == True)
                )
                api_key = result.scalar_one_or_none()
            if api_key:
                # A key belongs to one tenant: a request naming another one
                # gets 404 (as for sessions), a suspended tenant's keys stop.
                requested = tenancy.requested_tenant(request)
                if requested is not None and requested != api_key.tenant_id:
                    raise HTTPException(status_code=404, detail="Not found")
                if not await tenancy.tenant_is_active(db, api_key.tenant_id):
                    raise HTTPException(status_code=401, detail="Invalid or disabled API key.")
                # The rest of the request — this dependency's commit, the
                # route, its background tasks — runs in the key's tenant. The
                # middleware set no context for API-key requests, and the
                # route runs in its own task, so nothing leaks past it.
                tenancy.set_context(tenancy.TenantContext(tenant_id=api_key.tenant_id))
                # Migrate legacy key to HMAC on successful auth
                dirty = False
                hmac_hash = _hash_key(key)
                if api_key.key_hash != hmac_hash:
                    api_key.key_hash = hmac_hash
                    dirty = True
                    logger.warning("Migrated legacy SHA256 API key '%s' to HMAC. Consider rotating this key.", api_key.name)
                # Mark the algo even when the hash already matched — legacy
                # rows created before migration column existed are NULL.
                if api_key.hash_algo != "hmac":
                    api_key.hash_algo = "hmac"
                    dirty = True

                now = datetime.utcnow()
                if should_record_use(api_key.last_used, now):
                    api_key.last_used = now
                    dirty = True

                if dirty:
                    await db.commit()
                # Lets the audit log attribute actions to the key: an
                # API-key request has no session user.
                request.state.api_key = api_key
                return api_key
        raise HTTPException(status_code=401, detail="Invalid or disabled API key.")

    # Fall back to session auth (set by middleware)
    user = getattr(request.state, "current_user", None)
    if user:
        # Create a virtual ApiKey-like object from the session user
        # The session user's role in the request's tenant (membership).
        role = tenancy.request_role(request)
        if role is None:
            raise HTTPException(status_code=404, detail="Not found")
        return ApiKey(id=0, name=f"session:{user.username}", key_hash="", prefix="session",
                      role=role, enabled=True, tenant_id=getattr(request.state, "tenant_id", None))

    raise HTTPException(status_code=401, detail="API key or session required.")


def actor_name(api_key: ApiKey) -> str:
    """Who acted, as people read it: the user name for a browser session
    (its stand-in key is called ``session:<user>``), else ``API key <name>``."""
    if not api_key.id and api_key.prefix == "session":
        return api_key.name.removeprefix("session:")[:128]
    return f"API key {api_key.name}"[:128]


async def require_editor(api_key: ApiKey = Depends(require_api_key)) -> ApiKey:
    if api_key.role not in ("editor", "admin"):
        raise HTTPException(status_code=403, detail="Editor or admin role required.")
    return api_key


async def require_admin(api_key: ApiKey = Depends(require_api_key)) -> ApiKey:
    if api_key.role != "admin":
        raise HTTPException(status_code=403, detail="Admin role required.")
    return api_key


async def require_operator(request: Request, api_key: ApiKey = Depends(require_admin)) -> ApiKey:
    """Installation-level operations — the whole-database backup, which
    reads and replaces every tenant's rows. In the core the operator is the
    admin of the default tenant, so this is ``require_admin`` there."""
    user = getattr(request.state, "current_user", None)
    if not tenancy.backend().is_operator(user, api_key.role, api_key.tenant_id,
                                         via=tenancy.request_acting_via(request)):
        raise HTTPException(status_code=403, detail="Installation operator required.")
    return api_key


async def require_access_admin(request: Request, api_key: ApiKey = Depends(require_admin)) -> ApiKey:
    """Managing the tenant's API keys: an admin, but not through support
    access (a key made by a support session would outlive its grant)."""
    if tenancy.request_via_support(request):
        raise HTTPException(status_code=403, detail=tenancy.SUPPORT_IAM_REFUSED)
    return api_key


# ── Integration device extraction ────────────────────────────────────────────


def _extract_device_data(int_type: str, raw: dict, host: PingHost) -> dict | None:
    """Extract device-specific data from an integration snapshot for the given host."""
    ip = (host.hostname or "").lower().strip()
    mac = (host.mac_address or "").lower().strip()

    if int_type == "unifi":
        # Match by IP or MAC in the devices list
        for d in raw.get("devices", []):
            d_ip = (d.get("ip") or "").lower().strip()
            d_mac = (d.get("mac") or "").lower().strip()
            if (ip and d_ip == ip) or (mac and d_mac == mac):
                # Find clients connected to this device
                connected_clients = []
                for c in raw.get("clients", []):
                    # Wireless clients connected to this AP
                    if c.get("ap_mac", "").lower() == d_mac:
                        connected_clients.append(c)
                    # Wired clients connected to this switch
                    elif (c.get("sw_mac") or "").lower() == d_mac:
                        connected_clients.append(c)
                return {
                    **{k: v for k, v in d.items()},
                    "connected_clients": connected_clients,
                }
        return None

    if int_type == "proxmox":
        # Match by hostname in VMs/containers
        name_lower = (host.name or "").lower()
        for vm in raw.get("vms", []) + raw.get("containers", []):
            vm_name = (vm.get("name") or "").lower()
            if vm_name == name_lower or vm_name == ip:
                return vm
        return None

    return None


# ── API Key Management ───────────────────────────────────────────────────────


@router.post("/keys", summary="Create API key", dependencies=[Depends(require_access_admin)])
async def create_api_key(request: Request, db: AsyncSession = Depends(get_db)):
    body = await request.json()
    name = (body.get("name") or "").strip()
    role = body.get("role", "readonly")
    note = body.get("note", "")
    if not name:
        raise HTTPException(400, "name is required")
    if role not in ("readonly", "editor", "admin"):
        raise HTTPException(400, "role must be readonly, editor, or admin")

    raw_key = f"ng_{os.urandom(24).hex()}"
    prefix = raw_key[:8]
    key_hash = _hash_key(raw_key)

    api_key = ApiKey(
        name=name, key_hash=key_hash, prefix=prefix,
        role=role, note=note, hash_algo="hmac",
    )
    db.add(api_key)
    await db.flush()
    await log_action(db, request, "api_key.create", "api_key", api_key.id, name,
                     {"role": role, "prefix": prefix})
    await db.commit()
    return {"id": api_key.id, "key": raw_key, "name": name, "role": role,
            "note": "Store this key securely — it cannot be retrieved again."}


@router.get("/keys", summary="List API keys", dependencies=[Depends(require_admin)])
async def list_api_keys(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(ApiKey).order_by(ApiKey.created_at.desc()))
    return [
        {"id": k.id, "name": k.name, "prefix": k.prefix, "role": k.role,
         "enabled": k.enabled, "last_used": iso(k.last_used),
         "created_at": iso(k.created_at)}
        for k in result.scalars().all()
    ]


@router.delete("/keys/{key_id}", summary="Delete API key", dependencies=[Depends(require_access_admin)])
async def delete_api_key(key_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    key = await db.get(ApiKey, key_id)
    if not key:
        raise HTTPException(404, "API key not found")
    await log_action(db, request, "api_key.delete", "api_key", key.id, key.name,
                     {"role": key.role, "prefix": key.prefix})
    await db.delete(key)
    await db.commit()
    return {"ok": True}


# ── System ───────────────────────────────────────────────────────────────────


@router.get("/status", summary="System status overview")
async def system_status(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    hosts_q = await db.execute(select(func.count(PingHost.id)))
    hosts_total = hosts_q.scalar() or 0
    hosts_enabled_q = await db.execute(
        select(func.count(PingHost.id)).where(PingHost.enabled == True)
    )
    hosts_enabled = hosts_enabled_q.scalar() or 0

    agents_q = await db.execute(select(func.count(Agent.id)))
    agents_total = agents_q.scalar() or 0

    integrations_q = await db.execute(select(func.count(IntegrationConfig.id)))
    integrations_total = integrations_q.scalar() or 0

    incidents_q = await db.execute(
        select(func.count(Incident.id)).where(Incident.status == "open")
    )
    open_incidents = incidents_q.scalar() or 0

    return {
        "hosts": {"total": hosts_total, "enabled": hosts_enabled},
        "agents": {"total": agents_total},
        "integrations": {"total": integrations_total},
        "incidents": {"open": open_incidents},
    }


# ── Hosts ────────────────────────────────────────────────────────────────────


def _csv_filter(raw: str | None, allowed, name: str) -> set[str] | None:
    """'a,b' → {'a','b'}, validated against ``allowed`` (400 on unknown values)."""
    if raw is None or not raw.strip():
        return None
    values = {v.strip() for v in raw.split(",") if v.strip()}
    bad = sorted(values - set(allowed))
    if bad:
        raise HTTPException(400, f"unknown {name} value(s): {', '.join(bad)}; "
                                 f"allowed: {', '.join(allowed)}")
    return values


@router.get("/hosts", summary="List all hosts with current status")
async def list_hosts(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
    status: str = Query(None, description="Filter: online, offline, unknown, maintenance, disabled"),
    state: str = Query(None, description="Filter by unified state, comma-separated: "
                                          "up, degraded, warning, down, unknown, maintenance, disabled"),
    source: str = Query(None, description="Filter by source: manual, proxmox, agent, phpipam"),
    enabled: bool = Query(None, description="Filter by enabled status"),
    site: int = Query(None, description="Filter by effective site id (own site, else the probe's, else the default)"),
):
    from services import host_state as hs
    from services import sites as site_svc

    wanted_states = _csv_filter(state, hs.STATES, "state")
    q = select(PingHost).order_by(PingHost.name)
    if enabled is not None:
        q = q.where(PingHost.enabled == enabled)
    if source:
        q = q.where(PingHost.source == source)
    result = await db.execute(q)
    hosts = result.scalars().all()

    # Live values are optional: without ClickHouse the rows still come from
    # Postgres, hosts read "unknown" (services.live_metrics, #203).
    from services import live_metrics
    latest_map = await live_metrics.latest_pings([h.id for h in hosts])
    uptime_map = await live_metrics.uptime_map() if hosts else {}
    now = datetime.utcnow()
    windows = await maint_svc.load_windows(db)
    # One probe-aware rule for every list: a host behind a silent probe is
    # "unknown", not its last value (it used to stay "online" here forever).
    states = await hs.host_states(db, hosts, now, latest=latest_map, windows=windows)
    site_ctx = await site_svc.load_context(db)

    out = []
    for h in hosts:
        effective_site = site_ctx.effective(h.site_id, h.probe_id)
        if site is not None and effective_site != site:
            continue
        lr = latest_map.get(h.id)
        st = states[h.id]
        host_status = hs.legacy_status(st.state)
        if status and host_status != status:
            continue
        if wanted_states and st.state not in wanted_states:
            continue
        um = uptime_map.get(h.id, {})
        _lat = lr.get("latency_ms") if lr else None
        _ts = lr.get("timestamp") if lr else None
        out.append({
            "id": h.id,
            "name": h.name,
            "hostname": h.hostname,
            "status": host_status,
            **st.fields(),
            "probe_id": h.probe_id,
            "site_id": effective_site,
            "site_set": site_ctx.explicit(h.site_id),
            "check_type": h.check_type or "icmp",
            "port": h.port,
            "source": h.source or "manual",
            "source_detail": h.source_detail,
            "latency_ms": round(float(_lat), 2) if _lat is not None else None,
            "last_check": iso(_ts) if _ts is not None else None,
            "uptime": {
                "h24": um.get("h24"),
                "d7": um.get("d7"),
                "d30": um.get("d30"),
            },
            **maint_svc.api_fields(h, now, windows),
            "enabled": h.enabled,
        })
    return out


@router.get("/hosts/{host_id}", summary="Host detail with latest metrics")
async def get_host(
    host_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    host = await db.get(PingHost, host_id)
    if not host:
        raise HTTPException(404, "Host not found")

    from services import live_metrics
    from services.clickhouse_client import get_ping_uptime
    latest_map = await live_metrics.latest_pings([host_id])
    lr = latest_map.get(host_id)  # dict or None

    um = (await live_metrics.read("uptime", get_ping_uptime, [host_id], hours=24)).get(host_id, {})
    um_7d = (await live_metrics.read("uptime", get_ping_uptime, [host_id], hours=24 * 7)).get(host_id, {})
    um_30d = (await live_metrics.read("uptime", get_ping_uptime, [host_id], hours=24 * 30)).get(host_id, {})

    # Agent metrics (if host is agent-sourced)
    agent_metrics = None
    if host.source == "agent":
        # Try matching by hostname (IP), name, or source_detail containing the agent hostname
        candidates = [s.lower() for s in [host.hostname or "", host.name or ""] if s]
        agent = None
        for cand in candidates:
            if not cand:
                continue
            agent_q = await db.execute(
                select(Agent).where(
                    (func.lower(Agent.hostname) == cand) | (func.lower(Agent.name) == cand)
                ).limit(1)
            )
            agent = agent_q.scalar_one_or_none()
            if agent:
                break
        # Fallback: match via source_detail (e.g. "auto-enrolled agent (PC-JULIAN)")
        if not agent and host.source_detail:
            import re
            m = re.search(r"\((.+?)\)", host.source_detail or "")
            if m:
                agent_name = m.group(1).lower()
                agent_q = await db.execute(
                    select(Agent).where(
                        (func.lower(Agent.hostname) == agent_name) | (func.lower(Agent.name) == agent_name)
                    ).limit(1)
                )
                agent = agent_q.scalar_one_or_none()
        if agent:
            snaps = await live_metrics.latest_agent_metrics([agent.id])
            snap = snaps.get(agent.id)
            agent_metrics = {
                "agent_id": agent.id,
                "agent_name": agent.name,
                "platform": agent.platform,
                "arch": agent.arch,
                "agent_version": agent.agent_version,
                "update_error": update_view(agent),
                "clock": clock_view(agent),
                "last_seen": iso(agent.last_seen),
                "cpu_pct": snap.get("cpu_pct") if snap else None,
                "mem_pct": snap.get("mem_pct") if snap else None,
                "mem_used_mb": snap.get("mem_used_mb") if snap else None,
                "mem_total_mb": snap.get("mem_total_mb") if snap else None,
                "disk_pct": snap.get("disk_pct") if snap else None,
                "load_1": snap.get("load_1") if snap else None,
                "load_5": snap.get("load_5") if snap else None,
                "load_15": snap.get("load_15") if snap else None,
                "uptime_s": snap.get("uptime_s") if snap else None,
                "rx_bytes": snap.get("rx_bytes") if snap else None,
                "tx_bytes": snap.get("tx_bytes") if snap else None,
                "snapshot_time": iso(snap["timestamp"]) if snap and snap.get("timestamp") else None,
                "extra": json.loads(snap["data_json"]) if snap and snap.get("data_json") else None,
            }

    # Integration snapshots (for non-agent hosts with integration data)
    integration_data = None
    if host.source and host.source not in ("manual", "agent"):
        int_type = host.source
        # Find config by type + match hostname in latest snapshot
        configs_q = await db.execute(
            select(IntegrationConfig).where(
                IntegrationConfig.type == int_type,
                IntegrationConfig.enabled == True,
            )
        )
        type_snaps = await snap_svc.get_latest_batch(db, int_type)
        for cfg in configs_q.scalars().all():
            snap = type_snaps.get(cfg.id)
            if snap and snap.data_json:
                raw = json.loads(snap.data_json) if isinstance(snap.data_json, str) else snap.data_json
                device_data = _extract_device_data(int_type, raw, host)
                integration_data = {
                    "type": int_type,
                    "config_id": cfg.id,
                    "config_name": cfg.name,
                    "ok": snap.ok,
                    "timestamp": iso(snap.timestamp),
                    "data": device_data if device_data else raw,
                    "device": device_data,
                }
                break

    # ── Health score (0.0 = healthy, 1.0 = critical) ──────────────────────
    _online = bool(lr.get("success")) if lr else None
    _lat = lr.get("latency_ms") if lr else None
    _thr = host.latency_threshold_ms
    _now = datetime.utcnow()
    _windows = await maint_svc.load_windows(db)
    _maint = maint_svc.api_fields(host, _now, _windows)
    from services import host_state as hs
    _state = (await hs.host_states(db, [host], _now, latest=latest_map, windows=_windows,
                                   topology=None))[host.id]
    if _state.state == hs.STATE_DOWN:
        health_score = 1.0
    elif _maint["maintenance"]:
        health_score = 0.5
    elif _online is None or _state.state == hs.STATE_UNKNOWN:
        health_score = 0.8
    else:
        _hs = 0.0
        if _lat is not None and _thr:
            r = _lat / _thr
            if r <= 0.5: _hs += r * 0.05
            elif r <= 0.8: _hs += 0.025 + (r - 0.5) / 0.3 * 0.075
            elif r <= 1.0: _hs += 0.10 + (r - 0.8) / 0.2 * 0.10
            else: _hs += 0.20
        elif _lat is not None:
            _hs += min(_lat / 200.0, 0.20)
        uptime_24h = um.get("uptime_pct") or 100.0
        deficit = 1 - uptime_24h / 100.0
        if deficit > 0:
            _hs += min((deficit ** 0.5) * 0.15, 0.15)
        health_score = round(min(_hs, 1.0), 3)
    health_pct = round((1 - health_score) * 100)

    from services import sites as site_svc
    _ctx = await site_svc.load_context(db)
    _site = {"site_id": _ctx.effective(host.site_id, host.probe_id), "site_set": _ctx.explicit(host.site_id)}
    # What an empty per-host threshold falls back to (None = no threshold),
    # so the UI can name the value in effect instead of guessing one.
    _, _global_thr = await hs.thresholds(db)

    return {
        "id": host.id,
        "name": host.name,
        "hostname": host.hostname,
        "check_type": host.check_type or "icmp",
        "port": host.port,
        "enabled": host.enabled,
        "status": hs.legacy_status(_state.state),
        **_state.fields(),
        "probe_id": host.probe_id,
        **_site,
        **_maint,
        "maintenance_until": iso(host.maintenance_until),
        "source": host.source or "manual",
        "source_detail": host.source_detail,
        "latency_threshold_ms": host.latency_threshold_ms,
        "global_latency_threshold_ms": _global_thr,
        "ssl_expiry_days": host.ssl_expiry_days,
        "mac_address": host.mac_address,
        "parent_id": host.parent_id,
        "port_error": host.port_error or False,
        "check_detail": json.loads(host.check_detail) if host.check_detail else None,
        "check_errors": _json_or_none(host.check_errors),
        "http_options": http_opts.load(host.http_options).to_dict(),
        "created_at": iso(host.created_at),
        "latest": {
            "online": bool(lr.get("success")) if lr else None,
            "latency_ms": round(float(lr["latency_ms"]), 2) if lr and lr.get("latency_ms") is not None else None,
            "timestamp": iso(lr["timestamp"]) if lr and lr.get("timestamp") else None,
        },
        "uptime": {
            "h24": um.get("uptime_pct"),
            "d7": um_7d.get("uptime_pct"),
            "d30": um_30d.get("uptime_pct"),
        },
        "health_score": health_score,
        "health_pct": health_pct,
        "agent": agent_metrics,
        "integration": integration_data,
    }


def _series_points(points: list[dict]) -> list[dict]:
    """Series points with the bucket start as an ISO timestamp."""
    return [
        {**p, "timestamp": iso(p["timestamp"]) if isinstance(p["timestamp"], datetime) else p["timestamp"]}
        for p in points
    ]


@router.get("/hosts/{host_id}/history", summary="Ping history for a host")
async def host_history(
    host_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
    hours: int = Query(24, ge=1, le=720, description="Hours of history (max 720 = 30d)"),
    limit: int = Query(500, ge=1, le=5000),
):
    host = await db.get(PingHost, host_id)
    if not host:
        raise HTTPException(404, "Host not found")

    from services import live_metrics
    from services.clickhouse_client import get_ping_history
    # 503 at once while ClickHouse is unreachable (main.py), not 500 after 30 s.
    rows = await live_metrics.require("host history", get_ping_history, host_id, hours=hours)
    if limit and len(rows) > limit:
        rows = rows[-limit:]
    return {
        "host_id": host_id,
        "count": len(rows),
        "results": [
            {
                "timestamp": iso(r["timestamp"]) if isinstance(r["timestamp"], datetime) else r["timestamp"],
                "success": bool(r["success"]),
                "latency_ms": round(float(r["latency_ms"]), 2) if r.get("latency_ms") is not None else None,
            }
            for r in rows
        ],
    }


@router.get("/hosts/{host_id}/series", summary="Aggregated ping series for a host")
async def host_series(
    host_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
    hours: int = Query(24, ge=1, le=43800, description="Hours of history (max 43800 = 5 years)"),
):
    """Latency and availability per time bucket. The resolution follows the
    range (raw, 5 min, 1 h, 1 d); ``level`` and ``bucket_seconds`` say which."""
    host = await db.get(PingHost, host_id)
    if not host:
        raise HTTPException(404, "Host not found")

    from services import live_metrics, rollups
    res = await live_metrics.require("host series", rollups.ping_series, host_id, hours)
    return {"host_id": host_id, "level": res.level, "bucket_seconds": res.bucket_seconds,
            "points": _series_points(res.points)}


@router.get("/hosts/{host_id}/timeline", summary="Merged event timeline for a host")
async def host_timeline(
    host_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
    hours: int = Query(
        24, ge=1, le=8760,
        description="Lookback window in hours (max 8760 = 1 year)",
    ),
    sources: str = Query(
        "status,incident,syslog,change",
        description="Comma-separated: status, incident, syslog, change",
    ),
    severity_max: int = Query(
        4, ge=0, le=7,
        description="Syslog max severity (4=warning, 3=error, 2=critical)",
    ),
    limit: int = Query(200, ge=10, le=1000),
):
    """Return a time-sorted merged event stream for one host.

    Merges three sources:
    - `status`  — ping success transitions (online↔offline flips) from CH ping_checks
    - `incident` — correlation incidents whose events reference this host name
    - `syslog` — syslog messages ≤ severity_max matching host_id/hostname/source_ip
    - `change` — host creation plus audited configuration edits

    Response rows share a common shape: {ts, type, severity, title, summary,
    details{}}. Newest first. Useful for root-cause analysis — scan the few
    minutes before an offline event for the syslog line that explains it.
    """
    host = await db.get(PingHost, host_id)
    if not host:
        raise HTTPException(404, "Host not found")

    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    # Postgres time columns are TIMESTAMP WITHOUT TIME ZONE holding naive UTC
    # (the models default to datetime.utcnow). asyncpg refuses to bind an aware
    # value against them, so the ORM query below needs the naive form.
    since_naive = since.replace(tzinfo=None)
    wanted = {s.strip() for s in sources.split(",") if s.strip()}
    events: list[dict] = []

    # ── Ping status transitions (CH) ────────────────────────────────────────
    if "status" in wanted:
        from services import live_metrics
        from services.clickhouse_client import get_ping_status_transitions
        try:
            transitions = await live_metrics.require(
                "host timeline", get_ping_status_transitions, host_id, hours=hours)
        except Exception:
            transitions = []
        for t in transitions:
            success = bool(t.get("success"))
            prev = t.get("prev_success")
            latency = t.get("latency_ms")
            if prev is None:
                title = "Initial state: online" if success else "Initial state: offline"
                severity = "info" if success else "critical"
            elif success:
                title = "Host came back online"
                severity = "info"
            else:
                title = "Host went offline"
                severity = "critical"
            events.append({
                "ts": iso(t["timestamp"]) if isinstance(t["timestamp"], datetime) else t["timestamp"],
                "type": "status",
                "severity": severity,
                "title": title,
                "summary": (
                    f"Latency {round(float(latency), 1)}ms" if success and latency is not None
                    else "No response" if not success
                    else None
                ),
                "details": {
                    "success": success,
                    "latency_ms": round(float(latency), 2) if latency is not None else None,
                },
            })

    # ── Correlation incidents (Postgres) ────────────────────────────────────
    if "incident" in wanted and host.name:
        # Match incidents whose events mention this host's name. Mirrors
        # the pattern used by /api/v1/incidents?host_name=…
        iq = await db.execute(
            select(Incident)
            .join(IncidentEvent, IncidentEvent.incident_id == Incident.id)
            .where(
                Incident.created_at >= since_naive,
                IncidentEvent.summary.ilike(f"%{host.name}%"),
            )
            .order_by(Incident.created_at.desc())
            .distinct()
            .limit(limit)
        )
        for inc in iq.scalars().all():
            events.append({
                "ts": iso(inc.created_at),
                "type": "incident",
                "severity": inc.severity or "info",
                "title": inc.title or inc.rule or "Incident",
                "summary": (
                    f"Resolved {inc.resolved_at.strftime('%H:%M')}"
                    if inc.resolved_at else f"Status: {inc.status or 'open'}"
                ),
                "details": {
                    "incident_id": inc.id,
                    "rule": inc.rule,
                    "status": inc.status,
                    "resolved_at": iso(inc.resolved_at),
                },
            })

    # ── Syslog matches (CH) ─────────────────────────────────────────────────
    if "syslog" in wanted:
        from services import live_metrics
        from services.clickhouse_client import get_syslog_events_for_host
        try:
            rows = await live_metrics.require(
                "host timeline", get_syslog_events_for_host,
                host_id=host_id,
                host_name=host.name or "",
                host_source_ip=host.hostname or "",  # hostname col holds IP/DNS target
                since=since,
                max_severity=severity_max,
                limit=limit,
            )
        except Exception:
            rows = []
        # syslog severity int → label
        sev_map = {
            0: "critical", 1: "critical", 2: "critical",
            3: "error", 4: "warning", 5: "info", 6: "info", 7: "info",
        }
        for r in rows:
            sev_int = int(r.get("severity") or 6)
            events.append({
                "ts": iso(r["received_at"]) if isinstance(r["received_at"], datetime) else r["received_at"],
                "type": "syslog",
                "severity": sev_map.get(sev_int, "info"),
                "title": (r.get("app_name") or "syslog") + (f": {r.get('message', '')[:80]}" if r.get("message") else ""),
                "summary": f"{r.get('hostname') or ''} · sev {sev_int}",
                "details": {
                    "severity_int": sev_int,
                    "facility": r.get("facility"),
                    "hostname": r.get("hostname"),
                    "app_name": r.get("app_name"),
                    "message": r.get("message"),
                },
            })

    # ── Configuration changes (Postgres) ────────────────────────────────────
    if "change" in wanted:
        aq = await db.execute(
            select(AuditLog)
            .where(
                AuditLog.target_type == "host",
                AuditLog.target_id == host_id,
                AuditLog.timestamp >= since_naive,
            )
            .order_by(AuditLog.timestamp.desc())
            .limit(limit)
        )
        audit_rows = aq.scalars().all()
        for row in audit_rows:
            try:
                detail = json.loads(row.details) if row.details else {}
            except ValueError:
                detail = {}
            changes = detail.get("changes") or {}
            events.append({
                "ts": iso(row.timestamp),
                "type": "change",
                "severity": "info",
                "title": _CHANGE_TITLES.get(row.action, row.action),
                "summary": _change_summary(row.username, changes),
                "details": {"kind": row.action, "by": row.username, **detail},
            })

        # Fall back to the host row for creation, so hosts that predate audit
        # logging still show when they appeared — that is every host today.
        # Skip it when the audit trail already carries the event, or a host
        # created from now on would be listed twice.
        logged_creation = any(r.action == "host.create" for r in audit_rows)
        if not logged_creation and host.created_at and host.created_at >= since_naive:
            events.append({
                "ts": iso(host.created_at),
                "type": "change",
                "severity": "info",
                "title": "Host created",
                "summary": f"Added as {host.hostname}" if host.hostname else None,
                "details": {"kind": "created", "source": host.source},
            })

    # Cap per source before merging, so a noisy source cannot crowd the others
    # out of the result, then sort the survivors newest first.
    buckets: dict[str, list] = {}
    for event in events:
        buckets.setdefault(event["type"], []).append(event)
    for bucket in buckets.values():
        bucket.sort(key=lambda e: e.get("ts") or "", reverse=True)
    events = _apply_source_quota(buckets, limit)
    events.sort(key=lambda e: e.get("ts") or "", reverse=True)

    return {
        "host_id": host_id,
        "host_name": host.name,
        "hours": hours,
        "since": iso(since),
        "sources": sorted(wanted),
        "total": len(events),
        "events": events,
    }


def _json_or_none(raw: str | None):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


async def _http_options_from_body(body: dict) -> dict | None:
    """Validated http_options from a request body (400 on bad input)."""
    try:
        return await http_opts.normalize_checked(body.get("http_options"))
    except ValueError as exc:
        raise HTTPException(400, f"http_options: {exc}") from None


@router.post("/hosts", summary="Create a new host")
async def create_host(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    body = await request.json()
    name = (body.get("name") or "").strip()
    hostname = (body.get("hostname") or "").strip()
    if not name or not hostname:
        raise HTTPException(400, "name and hostname are required")
    # Same SSRF rules as the UI's create route: the core will connect there.
    from routers.integrations import validate_host_async
    host_err = await validate_host_async(hostname)
    if host_err:
        raise HTTPException(400, host_err)
    clean_http = await _http_options_from_body(body)

    host = PingHost(
        name=name,
        hostname=hostname,
        check_type=body.get("check_type", "icmp"),
        port=body.get("port"),
        latency_threshold_ms=body.get("latency_threshold_ms"),
        enabled=body.get("enabled", True),
        http_options=http_opts.dump(clean_http),
    )
    db.add(host)
    await db.commit()
    await log_action(db, request, "host.create", "host", host.id, host.name)
    await db.commit()
    return {"id": host.id, "name": host.name, "hostname": host.hostname}


def _apply_source_quota(buckets: dict[str, list], limit: int) -> list:
    """Pick up to `limit` events without letting one source crowd out the rest.

    Each source is expected newest-first. Every source with events gets an
    equal share of the budget; whatever a source does not use is handed round
    to the sources that have more. A single source therefore still gets the
    whole budget, while a noisy one can never squeeze the others out.

    Without this, merging everything and truncating by timestamp gave syslog
    every slot — it alone can fill the limit and its rows are the newest — so
    the incidents and changes a long window is opened for never survived.
    """
    active = {k: v for k, v in buckets.items() if v}
    if not active:
        return []

    total = sum(len(v) for v in active.values())
    if total <= limit:
        return [e for v in active.values() for e in v]

    share = limit // len(active)
    taken = {k: v[:share] for k, v in active.items()}

    # Hand the remaining slots round to whoever still has events left.
    remaining = limit - sum(len(v) for v in taken.values())
    while remaining > 0:
        progressed = False
        for key, source in active.items():
            if remaining == 0:
                break
            if len(taken[key]) < len(source):
                taken[key].append(source[len(taken[key])])
                remaining -= 1
                progressed = True
        if not progressed:
            break

    return [e for v in taken.values() for e in v]


# Human-readable titles for audited host actions. Anything not listed falls
# back to the raw action string, so a new action shows up rather than vanishing.
_CHANGE_TITLES = {
    "host.create": "Host created",
    "host.update": "Host settings changed",
    "host.delete": "Host deleted",
    "maintenance.toggle": "Maintenance toggled",
    "host.monitor.port": "Port monitoring enabled",
    "host.unmonitor.port": "Port monitoring disabled",
    "host.monitor.ssl": "SSL monitoring enabled",
    "host.unmonitor.ssl": "SSL monitoring disabled",
}


def _change_summary(username: str | None, changes: dict) -> str | None:
    """One line naming who changed what, e.g. 'julian · name, check_type'."""
    who = username or "system"
    if not changes:
        return who
    return f"{who} · {', '.join(sorted(changes))}"


def _audit_value(value):
    """Make a field value safe to store in the audit log's JSON details."""
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


# Declared BEFORE /hosts/{host_id}: Starlette matches routes in order and
# "{host_id}" matches the literal "bulk", so declared after it this route was
# unreachable — every bulk edit answered 422 from the single-host route.
_BULK_FIELDS = {"check_type", "enabled", "latency_threshold_ms", "maintenance",
                "maintenance_hours", "probe_id", "site_id"}
_BULK_MAINTENANCE_MAX_HOURS = 24 * 30
_BULK_MAX_IDS = 5000


@router.patch("/hosts/bulk", summary="Bulk update hosts")
async def bulk_update_hosts(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    body = await request.json()
    raw_ids = body.get("ids", []) if isinstance(body, dict) else []
    updates = body.get("updates", {}) if isinstance(body, dict) else {}
    if not raw_ids or not isinstance(raw_ids, list) or not isinstance(updates, dict) or not updates:
        raise HTTPException(400, "ids and updates required")
    try:
        host_ids = sorted({int(i) for i in raw_ids if not isinstance(i, bool)})
    except (TypeError, ValueError):
        raise HTTPException(400, "ids must be host ids") from None
    if len(host_ids) > _BULK_MAX_IDS:
        raise HTTPException(400, f"at most {_BULK_MAX_IDS} hosts per request")

    values = {k: v for k, v in updates.items() if k in _BULK_FIELDS}
    ignored = sorted(k for k in updates if k not in _BULK_FIELDS)
    if "check_type" in values and values["check_type"] not in ("icmp", "http", "https", "tcp"):
        raise HTTPException(400, "check_type must be icmp, http, https or tcp")
    if "enabled" in values or "maintenance" in values:
        for flag in ("enabled", "maintenance"):
            if flag in values and not isinstance(values[flag], bool):
                raise HTTPException(400, f"{flag} must be true or false")
    # maintenance_hours: how long the maintenance lasts. Without it the hosts
    # stay in maintenance, and silent, until somebody ends it.
    hours = values.pop("maintenance_hours", None)
    if hours is not None:
        if isinstance(hours, bool) or not isinstance(hours, int) \
                or not 1 <= hours <= _BULK_MAINTENANCE_MAX_HOURS:
            raise HTTPException(
                400, f"maintenance_hours must be a whole number from 1 to {_BULK_MAINTENANCE_MAX_HOURS}")
        if values.get("maintenance") is not True:
            raise HTTPException(400, "maintenance_hours needs maintenance: true")
        values["maintenance_until"] = datetime.utcnow() + timedelta(hours=hours)
    elif values.get("maintenance") is True:
        values["maintenance_until"] = None
    if "maintenance" in values and values["maintenance"] is False:
        values["maintenance_until"] = None
    if "probe_id" in values and values["probe_id"] is not None:
        try:
            values["probe_id"] = int(values["probe_id"])
        except (TypeError, ValueError):
            raise HTTPException(400, "probe_id must be an agent id or null") from None
        probe = await db.get(Agent, values["probe_id"])
        if not probe or not probe.is_probe:
            raise HTTPException(400, "probe_id does not refer to a probe agent")

    if "site_id" in values:
        from services import sites as site_svc
        values["site_id"] = await site_svc.resolve(db, values["site_id"])

    existing = [hid for (hid,) in (await db.execute(
        select(PingHost.id).where(PingHost.id.in_(host_ids))
    )).all()]
    if values and existing:
        cleared_ports: list[int] = []
        if "check_type" in values:
            # A plain tcp check's port must not become a web check's port,
            # and a web check that keeps running must keep its port.
            from utils.ping import port_after_check_change, web_port_move
            refused: list[dict] = []
            for hid, name, ct, port in (await db.execute(
                select(PingHost.id, PingHost.name, PingHost.check_type, PingHost.port)
                .where(PingHost.id.in_(existing))
            )).all():
                new_port = port_after_check_change(ct, values["check_type"], port)
                if port and new_port is None:
                    cleared_ports.append(hid)
                moved = web_port_move(ct, port, values["check_type"], new_port)
                if moved:
                    refused.append({"id": hid, "name": name, "reason": moved})
            if refused:
                names = ", ".join(r["name"] for r in refused[:5]) + (" …" if len(refused) > 5 else "")
                raise HTTPException(409, f"Not changed: the new checks would move a web check to "
                                         f"another port on {names}. {refused[0]['reason']}")
        await db.execute(update(PingHost).where(PingHost.id.in_(existing)).values(**values))
        if cleared_ports:
            await db.execute(update(PingHost).where(PingHost.id.in_(cleared_ports)).values(port=None))
        if "check_type" in values:
            from scheduler import reset_port_error_state
            await db.execute(
                update(PingHost).where(PingHost.id.in_(existing))
                .values(port_error=False, check_detail=None, check_errors=None)
            )
            for hid in existing:
                reset_port_error_state(hid)
        await log_action(db, request, "host.bulk_update", "host", None,
                         f"{len(existing)} hosts",
                         details={"ids": existing,
                                  "changes": {k: _audit_value(v) for k, v in values.items()},
                                  **({"port_cleared": cleared_ports} if cleared_ports else {})})
    await db.commit()
    missing = sorted(set(host_ids) - set(existing))
    return {"ok": True, "updated": len(existing) if values else 0,
            "ids": existing, "missing": missing, "ignored_fields": ignored}


@router.patch("/hosts/{host_id}", summary="Update a host")
async def update_host(
    host_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    host = await db.get(PingHost, host_id)
    if not host:
        raise HTTPException(404, "Host not found")
    body = await request.json()
    old_check_type = host.check_type
    old_port = host.port
    old_ip_address = host.ip_address
    if "hostname" in body and (body["hostname"] or "") != host.hostname:
        hostname = (body["hostname"] or "").strip()
        if not hostname:
            raise HTTPException(400, "hostname must not be empty")
        from routers.integrations import validate_host_async
        host_err = await validate_host_async(hostname)
        if host_err:
            raise HTTPException(400, host_err)
        body["hostname"] = hostname
        if hostname != host.hostname:
            from utils.ping import address_after_hostname_edit
            host.ip_address = address_after_hostname_edit(hostname)
    if "http_options" in body:
        body["http_options"] = http_opts.dump(await _http_options_from_body(body))
    if "probe_id" in body and body["probe_id"] is not None:
        try:
            body["probe_id"] = int(body["probe_id"])
        except (TypeError, ValueError):
            raise HTTPException(400, "probe_id must be an agent id or null")
        probe = await db.get(Agent, body["probe_id"])
        if not probe or not probe.is_probe:
            raise HTTPException(400, "probe_id does not refer to a probe agent")
    if "site_id" in body:
        from services import sites as site_svc
        body["site_id"] = await site_svc.resolve(db, body["site_id"])
    # Record what actually changed, so the host timeline can show the edit
    # rather than just the fact that an edit happened. Fields present in the
    # body but unchanged are left out — they are noise, not history.
    changes: dict[str, dict] = {}
    for field in ("name", "hostname", "check_type", "port", "latency_threshold_ms",
                  "enabled", "maintenance", "maintenance_until", "http_options", "probe_id",
                  "site_id"):
        if field in body:
            val = body[field]
            if field == "maintenance_until" and isinstance(val, str):
                val = datetime.fromisoformat(val.replace("Z", "+00:00")).replace(tzinfo=None)
            before = getattr(host, field)
            if before != val:
                changes[field] = {"from": _audit_value(before), "to": _audit_value(val)}
            setattr(host, field, val)
    if host.ip_address != old_ip_address:
        changes["ip_address"] = {"from": _audit_value(old_ip_address),
                                 "to": _audit_value(host.ip_address)}
    if "check_type" in body and "port" not in body:
        from utils.ping import port_after_check_change
        port = port_after_check_change(old_check_type, host.check_type, host.port)
        if port != host.port:
            changes["port"] = {"from": _audit_value(host.port), "to": _audit_value(port)}
            host.port = port
    if "check_type" in body and ("port" not in body or host.port == old_port):
        # A web check that keeps running must keep its port; a port the
        # request changes on purpose is the operator's choice.
        from utils.ping import web_port_move
        moved = web_port_move(old_check_type, old_port, host.check_type, host.port)
        if moved:
            await db.rollback()
            raise HTTPException(409, moved)
    # Reset port_error state when check types change. The scheduler's
    # hysteresis streaks have to go with it — they describe the old check set,
    # and a stale fail streak would re-latch the flag on the next cycle.
    if ("check_type" in body and body["check_type"] != old_check_type) or "http_options" in changes:
        host.port_error = False
        host.check_detail = None
        host.check_errors = None
        from scheduler import reset_port_error_state
        reset_port_error_state(host.id)

    if changes:
        await log_action(db, request, "host.update", "host", host.id, host.name,
                         details={"changes": changes})
    await db.commit()
    return {"ok": True, "id": host.id}


@router.delete("/hosts/{host_id}", summary="Delete a host")
async def delete_host(
    host_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    host = await db.get(PingHost, host_id)
    if not host:
        raise HTTPException(404, "Host not found")
    host_name = host.name
    await db.delete(host)
    await log_action(db, request, "host.delete", "host", host_id, host_name)
    await db.commit()
    return {"ok": True}


# ── Agents ───────────────────────────────────────────────────────────────────


def update_view(agent: Agent) -> dict | None:
    from services.agent_update import update_view as view

    return view(agent)


def clock_view(agent: Agent) -> dict | None:
    from services.agent_clock import clock_view as view

    return view(agent)


def _deploy_view(agent: Agent) -> dict | None:
    from services.agent_commands import capability

    return capability(agent) if agent.is_probe else None


def _probe_fields(agent: Agent, now: datetime, host_count: int | None = None) -> dict:
    """Probe role and freshness of an agent, as the API reports it."""
    from services.probes import ProbeState, is_stale, staleness_window

    epoch = datetime(1970, 1, 1)
    out = {
        "is_probe": bool(agent.is_probe),
        "probe_interval_seconds": agent.probe_interval_seconds,
        "syslog_relay": relay_view(agent),
        "site_id": agent.site_id,
        # What the probe reported about deploying agents (its local opt-in);
        # credential names only. None for agents that are not probes.
        "deploy": _deploy_view(agent),
        # The self-update keeps failing: {error, failed_since, attempts}; None
        # while updates work.
        "update_error": update_view(agent),
        # The agent's clock is off ({offset_seconds}, positive: ahead), as its
        # last log batch showed; None while it is right or unknown.
        "clock": clock_view(agent),
    }
    if agent.is_probe:
        st = ProbeState(
            probe_id=agent.id, name=agent.name or agent.hostname or f"agent-{agent.id}",
            interval_seconds=agent.probe_interval_seconds,
            last_report=(agent.last_seen - epoch).total_seconds() if agent.last_seen else None,
        )
        out["probe"] = {
            "stale": is_stale(st, (now - epoch).total_seconds()),
            "staleness_window_seconds": int(staleness_window(agent.probe_interval_seconds)),
            "last_report": agent.last_seen.isoformat() + "Z" if agent.last_seen else None,
            "host_count": host_count,
        }
    else:
        out["probe"] = None
    return out


@router.get("/agents", summary="List all agents")
async def list_agents(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    result = await db.execute(select(Agent).order_by(Agent.name))
    agents = result.scalars().all()
    now = datetime.utcnow()

    # Latest snapshot per agent from ClickHouse; without it the list still
    # comes from Postgres, just without CPU/memory/disk (#203).
    from services import live_metrics
    snaps_by_agent = await live_metrics.latest_agent_metrics([a.id for a in agents])

    # Lookup PingHost ids for agent-sourced hosts (to link agent → host detail)
    host_by_name: dict[str, int] = {}
    if agents:
        ph_rows = (await db.execute(
            select(PingHost.id, PingHost.hostname, PingHost.name)
            .where(PingHost.source == "agent")
        )).all()
        for ph in ph_rows:
            host_by_name[ph.hostname.lower()] = ph.id
            host_by_name[ph.name.lower()] = ph.id

    # Hosts each probe checks — one GROUP BY, only when probes exist.
    probe_host_counts: dict[int, int] = {}
    if any(a.is_probe for a in agents):
        probe_host_counts = dict((await db.execute(
            select(PingHost.probe_id, func.count())
            .where(PingHost.probe_id.isnot(None), PingHost.enabled == True)  # noqa: E712
            .group_by(PingHost.probe_id)
        )).all())

    out = []
    for a in agents:
        s = snaps_by_agent.get(a.id)
        # Find linked host by agent hostname
        host_id = None
        if a.hostname:
            host_id = host_by_name.get(a.hostname.lower())
        out.append({
            **_probe_fields(a, now, probe_host_counts.get(a.id, 0)),
            "id": a.id,
            "name": a.name,
            "hostname": a.hostname,
            "platform": a.platform,
            "arch": a.arch,
            "agent_version": a.agent_version,
            "online": a.last_seen is not None and (now - a.last_seen).total_seconds() < 120,
            "last_seen": iso(a.last_seen),
            "enabled": a.enabled,
            "cpu_pct": s.get("cpu_pct") if s else None,
            "mem_pct": s.get("mem_pct") if s else None,
            "disk_pct": s.get("disk_pct") if s else None,
            "host_id": host_id,
        })
    return out


@router.get("/agents/{agent_id}/series", summary="Aggregated metric series for an agent")
async def agent_series(
    agent_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
    hours: int = Query(24, ge=1, le=43800, description="Hours of history (max 43800 = 5 years)"),
):
    """CPU, memory, disk and load (avg, min, max, p95) per time bucket. The
    resolution follows the range (raw, 5 min, 1 h, 1 d)."""
    agent = await db.get(Agent, agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    from services import rollups
    from services import live_metrics
    res = await live_metrics.require("agent series", rollups.agent_series, agent_id, hours)
    return {"agent_id": agent_id, "level": res.level, "bucket_seconds": res.bucket_seconds,
            "points": _series_points(res.points)}


@router.get("/agents/{agent_id}", summary="Agent detail with latest metrics")
async def get_agent(
    agent_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    agent = await db.get(Agent, agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    from services.clickhouse_client import get_agent_history
    snaps = await get_agent_history(agent_id, limit=60)

    now = datetime.utcnow()
    host_count = None
    if agent.is_probe:
        host_count = (await db.execute(
            select(func.count(PingHost.id))
            .where(PingHost.probe_id == agent.id, PingHost.enabled == True)  # noqa: E712
        )).scalar() or 0
    return {
        **_probe_fields(agent, now, host_count),
        "id": agent.id,
        "name": agent.name,
        "hostname": agent.hostname,
        "platform": agent.platform,
        "arch": agent.arch,
        "agent_version": agent.agent_version,
        "online": agent.last_seen is not None and (now - agent.last_seen).total_seconds() < 120,
        "last_seen": iso(agent.last_seen),
        "enabled": agent.enabled,
        "log_levels": agent.log_levels or "",
        "log_channels": agent.log_channels or "",
        "log_file_paths": agent.log_file_paths or "",
        "agent_log_level": agent.agent_log_level or "errors",
        # watched_services, services (with last reported state), services_reported_at
        **service_view(agent),
        "snapshots": [
            {
                "agent_id": agent_id,
                "timestamp": iso(s["timestamp"]) if isinstance(s.get("timestamp"), datetime) else s.get("timestamp"),
                "cpu_pct": s.get("cpu_pct"),
                "mem_pct": s.get("mem_pct"),
                "mem_used_mb": s.get("mem_used_mb"),
                "mem_total_mb": s.get("mem_total_mb"),
                "disk_pct": s.get("disk_pct"),
                "uptime_s": s.get("uptime_s"),
                "data_json": json.loads(s["data_json"]) if s.get("data_json") else None,
            }
            for s in snaps
        ],
    }


@router.patch("/agents/{agent_id}", summary="Update agent log settings")
async def patch_agent(
    agent_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    agent = await db.get(Agent, agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    body = await request.json()

    allowed = {"log_levels", "log_channels", "log_file_paths", "agent_log_level", "enabled"}
    updates = {k: v for k, v in body.items() if k in allowed}

    if "agent_log_level" in updates and updates["agent_log_level"] not in ("off", "errors", "all"):
        raise HTTPException(400, "agent_log_level must be 'off', 'errors', or 'all'")

    # Probe role. It used to be silently dropped by the allowlist above while
    # the UI reported success. Making an agent a probe hands it checks for a
    # whole network, so it is admin-only and audited.
    probe_changes: dict[str, dict] = {}
    if "is_probe" in body or "probe_interval_seconds" in body:
        if _key.role != "admin":
            raise HTTPException(403, "Admin role required to change the probe role.")
        if "is_probe" in body:
            if not isinstance(body["is_probe"], bool):
                raise HTTPException(400, "is_probe must be true or false")
            updates["is_probe"] = body["is_probe"]
        if "probe_interval_seconds" in body:
            value = body["probe_interval_seconds"]
            if value is not None:
                if isinstance(value, bool):
                    raise HTTPException(400, "probe_interval_seconds must be 10..3600 or null")
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise HTTPException(400, "probe_interval_seconds must be 10..3600 or null") from None
                if not 10 <= value <= 3600:
                    raise HTTPException(400, "probe_interval_seconds must be 10..3600 or null")
            updates["probe_interval_seconds"] = value
    # Probe syslog relay: the probe listens for syslog of its whole site, so
    # it is admin-only and audited like the probe role itself.
    if "syslog_relay_enabled" in body or "syslog_relay_port" in body:
        if _key.role != "admin":
            raise HTTPException(403, "Admin role required to change the syslog relay.")
        if "syslog_relay_enabled" in body:
            if not isinstance(body["syslog_relay_enabled"], bool):
                raise HTTPException(400, "syslog_relay_enabled must be true or false")
            will_be_probe = updates.get("is_probe", bool(agent.is_probe))
            if body["syslog_relay_enabled"] and not will_be_probe:
                raise HTTPException(400, "the syslog relay needs a probe (is_probe)")
            updates["syslog_relay_enabled"] = body["syslog_relay_enabled"]
        if "syslog_relay_port" in body:
            port = body["syslog_relay_port"]
            if port is not None and (isinstance(port, bool) or not isinstance(port, int)
                                     or not 1 <= port <= 65535):
                raise HTTPException(400, "syslog_relay_port must be 1..65535 or null")
            updates["syslog_relay_port"] = port
    if "site_id" in body:
        # Moving an agent moves the hosts its probe checks: admin-only, audited.
        if _key.role != "admin":
            raise HTTPException(403, "Admin role required to change the site.")
        from services import sites as site_svc
        updates["site_id"] = await site_svc.resolve(db, body["site_id"])
    if updates.get("is_probe") is False:
        # A plain agent never relays: switching the role off switches it off.
        updates["syslog_relay_enabled"] = False

    for field in ("is_probe", "probe_interval_seconds", "syslog_relay_enabled",
                  "syslog_relay_port", "site_id"):
        if field in updates and getattr(agent, field) != updates[field]:
            probe_changes[field] = {"from": getattr(agent, field), "to": updates[field]}

    if updates:
        await db.execute(update(Agent).where(Agent.id == agent_id).values(**updates))
        if probe_changes:
            await log_action(db, request, "agent.probe", "agent", agent_id, agent.name,
                             details={"changes": probe_changes})
        await db.commit()

    await db.refresh(agent)
    return {
        "ok": True,
        "log_levels": agent.log_levels or "",
        "log_channels": agent.log_channels or "",
        "log_file_paths": agent.log_file_paths or "",
        "agent_log_level": agent.agent_log_level or "errors",
        "is_probe": bool(agent.is_probe),
        "probe_interval_seconds": agent.probe_interval_seconds,
        "syslog_relay": relay_view(agent),
    }


@router.delete("/agents/{agent_id}", summary="Delete / decommission an agent")
async def delete_agent(
    agent_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_admin),
):
    agent = await db.get(Agent, agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    # Clean up related PingHost (ClickHouse time-series rows expire via TTL)
    from sqlalchemy import delete as sa_delete
    if agent.hostname:
        hn = agent.hostname.lower()
        ph = await db.execute(
            select(PingHost).where(
                ((func.lower(PingHost.hostname) == hn) | (func.lower(PingHost.name) == hn)),
                PingHost.source == "agent"
            )
        )
        ping_host = ph.scalar_one_or_none()
        if ping_host:
            await db.execute(sa_delete(PingHost).where(PingHost.id == ping_host.id))

    await db.execute(sa_delete(Agent).where(Agent.id == agent_id))
    await db.commit()
    return {"ok": True}


@router.post("/agents/{agent_id}/uninstall", summary="Queue remote uninstall command for an agent")
async def uninstall_agent(
    agent_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_admin),
):
    agent = await db.get(Agent, agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    agent.pending_command = "uninstall"
    await db.commit()
    return {"ok": True, "message": f"Uninstall command queued for {agent.name}"}


# ── Integrations ─────────────────────────────────────────────────────────────


@router.get("/integrations", summary="List all integration instances with latest status")
async def list_integrations(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
    type: str = Query(None, description="Filter by type: proxmox, unifi, pihole, etc."),
):
    q = select(IntegrationConfig).order_by(IntegrationConfig.type, IntegrationConfig.name)
    if type:
        q = q.where(IntegrationConfig.type == type)
    result = await db.execute(q)
    configs = result.scalars().all()

    # Get latest snapshot for each (single query instead of one per config)
    all_snaps = await snap_svc.get_latest_batch_all(db)

    from scheduler import _STANDBY_MARKER
    from services.integration_alerts import explain_failure, open_counts
    incident_counts = await open_counts(db, configs)
    out = []
    for cfg in configs:
        snap = all_snaps.get(cfg.type, {}).get(cfg.id)
        # Standby members write ok=True with the standby marker in `error`.
        # Surface that as a separate UI state — not "error", not "ok primary".
        is_standby = bool(snap and snap.ok and snap.error == _STANDBY_MARKER)
        if is_standby:
            status = "standby"
            display_error = None
        elif snap and snap.ok:
            status = "ok"
            display_error = None
        elif snap:
            status = "error"
            display_error = explain_failure(snap.error)
        else:
            status = "no_data"
            display_error = None

        out.append({
            "id": cfg.id,
            "type": cfg.type,
            "name": cfg.name,
            "enabled": cfg.enabled,
            "cluster_group": cfg.cluster_group,
            "is_standby": is_standby,
            "created_at": iso(cfg.created_at),
            "status": status,
            "last_check": iso(snap.timestamp) if snap else None,
            "error": display_error,
            "open_incidents": incident_counts.get(cfg.id, 0),
        })
    return out


@router.get("/integrations/{config_id}", summary="Integration detail with snapshot data")
async def get_integration(
    config_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    cfg = await db.get(IntegrationConfig, config_id)
    if not cfg:
        raise HTTPException(404, "Integration not found")
    snap = await snap_svc.get_latest(db, cfg.type, cfg.id)
    data = json.loads(snap.data_json) if snap and snap.data_json else None

    from scheduler import _STANDBY_MARKER
    from services.integration_alerts import explain_failure, open_incidents_for
    is_standby = bool(snap and snap.ok and snap.error == _STANDBY_MARKER)
    # A failed collection carries no data. Show the last good one instead of
    # "No data collected yet", with its own time, so a target that is down
    # (or an hourly speedtest that failed once) keeps its last known state.
    data_timestamp = snap.timestamp if data is not None else None
    if snap and data is None and not snap.ok:
        last_good = await snap_svc.get_latest_data(db, cfg.type, cfg.id)
        if last_good is not None:
            data = json.loads(last_good.data_json)
            data_timestamp = last_good.timestamp
    incidents = sorted(await open_incidents_for(db, cfg),
                       key=lambda i: (i.severity != "critical", i.created_at or datetime.min))
    return {
        "id": cfg.id,
        "entity_type": cfg.type,
        "entity_id": cfg.id,
        "name": cfg.name,
        "enabled": cfg.enabled,
        "cluster_group": cfg.cluster_group,
        "is_standby": is_standby,
        "ok": snap.ok if snap else False,
        "timestamp": iso(snap.timestamp) if snap else None,
        "error": explain_failure(snap.error) if snap and not snap.ok and not is_standby else None,
        "data_json": data,
        # When the data comes from an earlier collection than ``timestamp``.
        "data_timestamp": iso(data_timestamp) if data_timestamp else None,
        "open_incidents": [
            {"id": i.id, "title": i.title, "severity": i.severity, "status": i.status,
             "rule": i.rule, "created_at": iso(i.created_at)}
            for i in incidents
        ],
    }


# ── Incidents ────────────────────────────────────────────────────────────────


def _parse_iso_utc(raw: str | None, name: str) -> datetime | None:
    """ISO-8601 → naive UTC (the schema's convention); 400 on garbage."""
    if raw is None or not raw.strip():
        return None
    try:
        value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, f"{name} must be an ISO-8601 date/time") from None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


@router.get("/incidents", summary="List incidents")
async def list_incidents(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
    status: str = Query(None, description="Filter, comma-separated: open, acknowledged, resolved "
                                           "(e.g. status=open,acknowledged)"),
    severity: str = Query(None, description="Filter, comma-separated: critical, warning, info"),
    search: str = Query(None, description="Search in title"),
    host_name: str = Query(None, description="Filter by host name in event summaries"),
    host_id: int = Query(None, description="Only incidents whose recorded hosts include this id"),
    rule: str = Query(None, description="Filter by rule name"),
    created_from: str = Query(None, alias="from", description="created_at >= (ISO-8601)"),
    created_to: str = Query(None, alias="to", description="created_at < (ISO-8601)"),
    sort: str = Query("updated", pattern="^(updated|created|severity)$"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0, le=100_000),
    envelope: bool = Query(False, description="Return {items, total, limit, offset} instead of a bare list"),
):
    from services import incident_view as iv

    statuses = None if (status or "").strip() == "all" else _csv_filter(status, iv.STATUSES, "status")
    severities = _csv_filter(severity, iv.SEVERITIES, "severity")
    conds = iv.build_conditions(
        statuses=statuses, severities=severities, rule=rule, search=search,
        host_name=host_name, host_id=host_id,
        created_from=_parse_iso_utc(created_from, "from"),
        created_to=_parse_iso_utc(created_to, "to"),
    )
    total = (await db.execute(select(func.count(Incident.id)).where(*conds))).scalar() or 0

    q = select(Incident).where(*conds)
    if sort == "created":
        q = q.order_by(Incident.created_at.desc(), Incident.id.desc())
    elif sort == "severity":
        from sqlalchemy import case
        q = q.order_by(
            case(iv.SEVERITY_RANK, value=Incident.severity, else_=9),
            Incident.created_at.desc(), Incident.id.desc(),
        )
    else:
        q = q.order_by(Incident.updated_at.desc(), Incident.id.desc())
    result = await db.execute(q.offset(offset).limit(limit))
    incidents = result.scalars().all()
    summaries = await iv.host_summaries(db, incidents)

    # Fetch latest non-system event summary per incident (explains the WHY).
    # Greatest-per-group via max(id) subquery — long-lived incidents accumulate
    # one event per correlation cycle, so loading all of them just to keep the
    # newest one made this endpoint scale with total event count.
    incident_ids = [i.id for i in incidents]
    summary_map: dict[int, str] = {}
    if incident_ids:
        latest_meaningful = (
            select(func.max(IncidentEvent.id).label("max_id"))
            .where(
                IncidentEvent.incident_id.in_(incident_ids),
                IncidentEvent.event_type.notin_(["acknowledged", "resolved"]),
            )
            .group_by(IncidentEvent.incident_id)
            .scalar_subquery()
        )
        events_q = await db.execute(
            select(IncidentEvent.incident_id, IncidentEvent.summary)
            .where(IncidentEvent.id.in_(latest_meaningful))
        )
        summary_map = {incident_id: summary for incident_id, summary in events_q}

    items = [
        {
            "id": i.id,
            "rule": i.rule,
            "title": i.title,
            "severity": i.severity,
            "status": i.status,
            "acknowledged": i.status == "acknowledged",
            "summary": summary_map.get(i.id),
            "created_at": iso(i.created_at),
            "updated_at": iso(i.updated_at),
            "resolved_at": iso(i.resolved_at),
            "acknowledged_by": i.acknowledged_by,
            **iv.host_fields(i, summaries),
        }
        for i in incidents
    ]
    headers = {"X-Total-Count": str(total)}
    if envelope:
        return JSONResponse({"items": items, "total": total, "limit": limit, "offset": offset,
                             "has_more": offset + len(items) < total}, headers=headers)
    # Bare list for existing clients; the total travels in the header.
    return JSONResponse(items, headers=headers)


SEVERITY_NAMES = {0: "Emergency", 1: "Alert", 2: "Critical", 3: "Error"}


# Rules whose incidents are about the log stream itself rather than about
# hosts: without recorded hosts they get the tenant-wide error view.
LOG_RULES = frozenset({
    "syslog_spike", "log_anomaly", "fleet_wide_issue", "severity_trend", "content_anomaly",
})


async def _incident_log_scope(db: AsyncSession, incident) -> tuple[str | None, tuple[str, dict]]:
    """Which syslog errors belong to an incident (#262).

    Returns ``(scope, (sql_clause, params))``:
    ``"hosts"`` — only messages of the affected hosts, matched like the host
    timeline does (host id, source address = the host's target, hostname);
    ``"tenant"`` — every error in the period, for log incidents without hosts;
    ``None`` — nothing, e.g. a self-check or integration incident.
    """
    from services import host_state as hs

    # 0 is the "no specific host" placeholder of the log rules.
    ids = sorted({i for i in (hs.parse_host_ids(incident.host_ids) or []) if i > 0})
    if ids:
        hosts = (await db.execute(select(PingHost).where(PingHost.id.in_(ids)))).scalars().all()
        sources = sorted({h.hostname for h in hosts if h.hostname})
        names = sorted({n.lower() for h in hosts for n in (h.name, h.hostname) if n})
        matchers = ["host_id IN {log_hids:Array(Int32)}"]
        params: dict = {"log_hids": ids}
        if sources:
            matchers.append("source_ip IN {log_srcs:Array(String)}")
            params["log_srcs"] = sources
        if names:
            matchers.append("lower(hostname) IN {log_names:Array(String)}")
            params["log_names"] = names
        return "hosts", (f" AND ({' OR '.join(matchers)})", params)
    if incident.rule in LOG_RULES:
        return "tenant", ("", {})
    return None, ("", {})


async def _analyze_incident_logs(
    db: AsyncSession, logs: list[dict], window_start, window_end,
    scope: str = "tenant",
) -> dict:
    """Analyze related syslog messages and produce a structured summary."""
    from collections import Counter

    from models.log_template import LogTemplate, PrecursorPattern

    total = len(logs)

    # ── Group by template hash ───────────────────────────────────────
    by_hash: dict[str, list[dict]] = {}
    for log in logs:
        h = log.get("template_hash", "") or "unknown"
        by_hash.setdefault(h, []).append(log)

    # Look up known templates from PostgreSQL
    known_hashes = [h for h in by_hash if h != "unknown"]
    tpl_map: dict[str, LogTemplate] = {}
    if known_hashes:
        tpl_rows = (await db.execute(
            select(LogTemplate).where(LogTemplate.template_hash.in_(known_hashes))
        )).scalars().all()
        tpl_map = {t.template_hash: t for t in tpl_rows}

    # ── Build pattern groups ─────────────────────────────────────────
    patterns = []
    for h, group in sorted(by_hash.items(), key=lambda x: -len(x[1])):
        tpl = tpl_map.get(h)
        hostnames = Counter(l["hostname"] for l in group)
        severities = Counter(l["severity"] for l in group)
        apps = Counter(l["app_name"] for l in group if l.get("app_name"))

        first_ts = min(l["timestamp"] for l in group)
        last_ts = max(l["timestamp"] for l in group)

        pattern: dict = {
            "count": len(group),
            "template": tpl.template if tpl else group[0]["message"][:120],
            "example": group[0]["message"],
            "hosts": [{"name": name, "count": cnt} for name, cnt in hostnames.most_common(5)],
            "apps": [{"name": name, "count": cnt} for name, cnt in apps.most_common(3)],
            "severity_breakdown": {SEVERITY_NAMES.get(s, f"sev{s}"): c for s, c in severities.items()},
            "first_seen": first_ts,
            "last_seen": last_ts,
            "is_known": tpl is not None,
            "noise_score": tpl.noise_score if tpl else None,
            "tags": tpl.tags.split(",") if tpl and tpl.tags else [],
            "avg_rate_per_hour": tpl.avg_rate_per_hour if tpl else None,
        }
        patterns.append(pattern)

    # ── Host distribution ────────────────────────────────────────────
    host_counts = Counter(l["hostname"] for l in logs)
    top_hosts = [{"name": name, "count": cnt} for name, cnt in host_counts.most_common(10)]
    single_source = len(host_counts) == 1

    # ── Severity distribution ────────────────────────────────────────
    sev_counts = Counter(l["severity"] for l in logs)
    worst_severity = min(sev_counts.keys()) if sev_counts else 3

    # ── Generate summary text ────────────────────────────────────────
    summary_parts = []

    # Headline
    n_patterns = len(patterns)
    n_hosts = len(host_counts)
    origin = "from the affected hosts " if scope == "hosts" else "across all hosts "
    summary_parts.append(
        f"{total} error messages {origin}matching {n_patterns} distinct "
        f"pattern{'s' if n_patterns != 1 else ''} from {n_hosts} host{'s' if n_hosts != 1 else ''}."
    )

    # Single source?
    if single_source:
        host = list(host_counts.keys())[0]
        summary_parts.append(f"All errors originate from {host} — likely a localized issue on this host.")

    # Dominant pattern?
    if patterns:
        top = patterns[0]
        pct = round(top["count"] / total * 100)
        if pct >= 60:
            summary_parts.append(
                f"Dominant pattern ({pct}% of errors): \"{top['template'][:80]}\"."
            )
            if top["noise_score"] is not None and top["noise_score"] >= 70:
                summary_parts.append(
                    "This pattern has a high noise score — it may be a known recurring issue rather than a new problem."
                )
            if top["avg_rate_per_hour"] is not None and top["avg_rate_per_hour"] > 0:
                current_rate = top["count"] * 12  # extrapolate from 5min to 1h
                ratio = current_rate / top["avg_rate_per_hour"] if top["avg_rate_per_hour"] > 0 else 0
                if ratio > 5:
                    summary_parts.append(
                        f"Current rate is ~{ratio:.0f}x the normal baseline ({top['avg_rate_per_hour']:.0f}/hr) — this is a significant spike."
                    )

        # New/unknown patterns?
        new_patterns = [p for p in patterns if not p["is_known"]]
        if new_patterns:
            summary_parts.append(
                f"{len(new_patterns)} pattern{'s are' if len(new_patterns) != 1 else ' is'} "
                f"previously unseen — may indicate a new failure mode."
            )

    # Critical severity?
    if worst_severity <= 1:
        summary_parts.append(
            f"Contains {SEVERITY_NAMES[worst_severity]}-level messages — immediate attention recommended."
        )

    # Precursor check
    precursor_hints = []
    try:
        if known_hashes:
            tpl_ids = [t.id for t in tpl_map.values()]
            if tpl_ids:
                prec_rows = (await db.execute(
                    select(PrecursorPattern, LogTemplate)
                    .join(LogTemplate, PrecursorPattern.template_id == LogTemplate.id)
                    .where(
                        PrecursorPattern.template_id.in_(tpl_ids),
                        PrecursorPattern.confidence >= 0.3,
                    )
                    .order_by(PrecursorPattern.confidence.desc())
                    .limit(3)
                )).all()
                for pp, lt in prec_rows:
                    precursor_hints.append({
                        "template": lt.template,
                        "precedes": pp.precedes_event,
                        "confidence": round(pp.confidence * 100),
                        "lead_time_min": round(pp.avg_lead_time_sec / 60, 1) if pp.avg_lead_time_sec else None,
                    })
                if precursor_hints:
                    summary_parts.append(
                        f"These patterns have historically preceded {precursor_hints[0]['precedes']} events "
                        f"({precursor_hints[0]['confidence']}% confidence)."
                    )
    except Exception:
        pass

    return {
        "summary": " ".join(summary_parts),
        "total_messages": total,
        "unique_patterns": n_patterns,
        "affected_hosts": n_hosts,
        "single_source": single_source,
        "worst_severity": SEVERITY_NAMES.get(worst_severity, f"sev{worst_severity}"),
        "patterns": patterns,
        "top_hosts": top_hosts,
        "precursor_hints": precursor_hints,
    }


def _silent_agent_id(incident) -> int | None:
    """The agent an ``agent_silent`` incident is about (dedup key ``ag:<id>``)."""
    key = incident.host_ids_hash or ""
    if incident.rule != "agent_silent" or not key.startswith("ag:"):
        return None
    try:
        return int(key[3:])
    except ValueError:
        return None


async def _incident_alert_rule(db: AsyncSession, incident) -> dict | None:
    """The alert rule an ``alert_rule_<id>`` incident is about (#276): its
    name for the page, and for syslog rules the Logs filter of its matches.
    None for other incidents and for rules deleted since."""
    from models.alert_rule import AlertRule
    from services.rules import syslog_log_filter

    if not incident.rule.startswith("alert_rule_"):
        return None
    try:
        rule_id = int(incident.rule.removeprefix("alert_rule_"))
    except ValueError:
        return None
    rule = await db.get(AlertRule, rule_id)
    if rule is None:
        return None
    return {
        "id": rule.id,
        "name": rule.name,
        "source_type": rule.source_type,
        "log_filter": syslog_log_filter(rule),
    }


@router.get("/incidents/{incident_id}", summary="Incident detail with events timeline")
async def get_incident(
    incident_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    incident = await db.get(Incident, incident_id)
    if not incident:
        raise HTTPException(404, "Incident not found")

    # Long-lived incidents accumulate one event per correlation cycle — cap
    # the timeline at the newest 200 instead of serializing all of them.
    events_total = (await db.execute(
        select(func.count()).select_from(IncidentEvent)
        .where(IncidentEvent.incident_id == incident_id)
    )).scalar_one()
    events_q = await db.execute(
        select(IncidentEvent).where(IncidentEvent.incident_id == incident_id)
        .order_by(IncidentEvent.timestamp.desc())
        .limit(200)
    )
    events = list(reversed(events_q.scalars().all()))

    # Host states first: their small read is the one that notices an
    # unreachable ClickHouse quickly, so the log read below is then skipped.
    from services import incident_view as iv
    host_summary = await iv.host_summaries(db, [incident], limit_per_item=None)

    # Fetch related syslog entries around the incident timeframe: from the
    # affected hosts, tenant-wide only for incidents about the logs (#262).
    related_logs = []
    log_analysis = None
    log_scope, log_filter = await _incident_log_scope(db, incident)
    if log_scope is not None:
        try:
            from services import live_metrics
            from services.clickhouse_client import query as ch_query
            start = incident.created_at - timedelta(minutes=5)
            end = (incident.resolved_at or datetime.utcnow()) + timedelta(minutes=5)
            # Optional: cut short and skipped while ClickHouse is unreachable (#203).
            host_clause, host_params = log_filter
            rows = await live_metrics.read(
                "incident logs", ch_query,
                # A message without a hostname is named by its source address,
                # as the dashboard does, so the analysis never names "".
                "SELECT timestamp, coalesce(nullIf(hostname, ''), source_ip) AS hostname, "
                "severity, app_name, message, template_hash "
                "FROM syslog_messages "
                "WHERE tenant_id = {nodeglow_tenant:UInt32} AND timestamp >= {t0:DateTime64(3)} AND timestamp <= {t1:DateTime64(3)} "
                f"AND severity <= 3{host_clause} "
                "ORDER BY timestamp DESC LIMIT 100",
                {"t0": start, "t1": end, **host_params},
            )
            for r in rows:
                ts = r.get("timestamp")
                related_logs.append({
                    "timestamp": iso(ts) if hasattr(ts, "isoformat") else str(ts),
                    "hostname": r.get("hostname", ""),
                    "severity": r.get("severity", 0),
                    "app_name": r.get("app_name", ""),
                    "message": r.get("message", ""),
                    "template_hash": r.get("template_hash", ""),
                })

            # Build automatic analysis
            if related_logs:
                log_analysis = await _analyze_incident_logs(db, related_logs, start, end,
                                                            scope=log_scope)
        except Exception:
            pass


    from services import integration_alerts
    from services import incident_relations as relations
    from services.topology import cached_topology

    try:
        topology = (await cached_topology(db))[0]
    except Exception:  # noqa: BLE001 — the detail must open without a topology
        logger.warning("topology unavailable for incident %s", incident_id, exc_info=True)
        topology = None
    evidence = (await relations.describe(db, [incident], topology=topology)).get(incident.id, {})

    return {
        **iv.host_fields(incident, host_summary),
        "relations": evidence.get("relations", []),
        "cause": evidence.get("cause"),
        "integration": await integration_alerts.integration_of(db, incident),
        "acknowledged": incident.status == "acknowledged",
        "id": incident.id,
        "rule": incident.rule,
        "agent_id": _silent_agent_id(incident),
        "alert_rule": await _incident_alert_rule(db, incident),
        "title": incident.title,
        "severity": incident.severity,
        "status": incident.status,
        "created_at": iso(incident.created_at),
        "updated_at": iso(incident.updated_at),
        "resolved_at": iso(incident.resolved_at),
        "acknowledged_by": incident.acknowledged_by,
        "postmortem": incident.postmortem,
        "postmortem_generated_at": iso(incident.postmortem_generated_at),
        "feedback": incident.feedback,
        "feedback_at": iso(incident.feedback_at),
        "feedback_by": incident.feedback_by,
        "events": [
            {
                "timestamp": iso(e.timestamp),
                "type": e.event_type,
                "summary": e.summary,
                "detail": e.detail,
            }
            for e in events
        ],
        "events_total": events_total,
        "related_logs": related_logs,
        "log_analysis": log_analysis,
        "log_scope": log_scope,
    }


@router.post("/incidents/{incident_id}/acknowledge", summary="Acknowledge an incident")
async def acknowledge_incident(
    incident_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    incident = await db.get(Incident, incident_id)
    if not incident:
        raise HTTPException(404, "Incident not found")
    if incident.status == "resolved":
        raise HTTPException(400, "Incident is already resolved")

    body = await request.json()
    incident.status = "acknowledged"
    incident.acknowledged_by = (body or {}).get("by") or actor_name(_key)
    incident.updated_at = datetime.utcnow()

    db.add(IncidentEvent(
        incident_id=incident_id,
        event_type="acknowledged",
        summary=f"Acknowledged by {incident.acknowledged_by}",
    ))
    await log_action(db, request, "incident.acknowledge", "incident", incident_id, incident.title)
    await db.commit()
    return {"ok": True, "status": "acknowledged"}


@router.post("/incidents/{incident_id}/resolve", summary="Resolve an incident")
async def resolve_incident(
    incident_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    incident = await db.get(Incident, incident_id)
    if not incident:
        raise HTTPException(404, "Incident not found")
    if incident.status == "resolved":
        # Idempotent: nothing to change, nobody to tell a second time.
        return {"ok": True, "status": "resolved"}

    title = incident.title
    rule = incident.rule
    incident.status = "resolved"
    incident.resolved_at = datetime.utcnow()
    incident.updated_at = datetime.utcnow()

    db.add(IncidentEvent(
        incident_id=incident_id,
        event_type="resolved",
        summary=f"Resolved by {actor_name(_key)}",
    ))
    await log_action(db, request, "incident.resolve", "incident", incident_id, incident.title)
    await db.commit()
    from extensions import fire_incident_resolved
    fire_incident_resolved([incident.id])
    # Tell the channels, like an automatic resolve does. Without this an
    # on-call service (PagerDuty, Opsgenie, …) keeps its alert open after
    # the incident was closed by hand. After the commit, and never a
    # reason to fail the request. A silent rule never told anyone it opened.
    from services.correlation import is_silent_rule
    if is_silent_rule(rule):
        return {"ok": True, "status": "resolved"}
    try:
        from notifications import notify
        await notify(f"✅ Resolved: {title}", f"Resolved by {actor_name(_key)}",
                     severity="info", link_path=f"/incidents/{incident_id}")
    except Exception as exc:
        logger.warning("Failed to send resolve notification: %s", exc)
    return {"ok": True, "status": "resolved"}


@router.post("/incidents/{incident_id}/feedback", summary="Label an incident real or noise")
async def incident_feedback(
    incident_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    """Record an operator verdict on an incident (closed feedback loop).

    A 'noise' verdict on a learned_precursor incident that carries a
    ``precursor_template`` adds that template (regex-escaped) to the predictor
    blacklist so the noisy pattern stops firing.
    """
    import re as _re

    body = await request.json()
    verdict = (body or {}).get("verdict")
    if verdict not in ("real", "noise"):
        raise HTTPException(400, "verdict must be 'real' or 'noise'")

    incident = await db.get(Incident, incident_id)
    if not incident:
        raise HTTPException(404, "Incident not found")

    incident.feedback = verdict
    incident.feedback_at = datetime.utcnow()
    incident.feedback_by = actor_name(_key)
    incident.updated_at = datetime.utcnow()

    db.add(IncidentEvent(
        incident_id=incident_id,
        event_type="feedback",
        summary=f"Labeled '{verdict}' by {incident.feedback_by}",
    ))

    blacklisted = False
    if (
        verdict == "noise"
        and (incident.rule or "").startswith("learned_precursor")
        and incident.precursor_template
    ):
        from services import predictor_config
        try:
            await predictor_config.add_to_blacklist(
                db, _re.escape(incident.precursor_template)
            )
            blacklisted = True
        except Exception as exc:
            logger.warning("Failed to blacklist precursor template: %s", exc)

    await log_action(db, request, "incident.feedback", "incident", incident_id, incident.title)
    await db.commit()
    return {
        "id": incident.id,
        "rule": incident.rule,
        "title": incident.title,
        "status": incident.status,
        "feedback": incident.feedback,
        "feedback_at": iso(incident.feedback_at),
        "feedback_by": incident.feedback_by,
        "blacklisted": blacklisted,
    }


@router.get("/predictor/eval", summary="Predictor quality metrics from operator feedback")
async def predictor_eval(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    from services.predictor_eval import compute_eval
    return await compute_eval(db)


# ── Syslog ───────────────────────────────────────────────────────────────────


@router.get("/syslog/stats", summary="Syslog dashboard statistics")
async def syslog_stats(
    _key: ApiKey = Depends(require_api_key),
    hours: int = Query(24, ge=1, le=720, description="Lookback window in hours"),
):
    """Aggregated syslog statistics for dashboard charts."""
    from models.syslog import SEVERITY_LABELS
    from services.clickhouse_client import query as ch_query, query_scalar as ch_scalar

    since = datetime.utcnow() - timedelta(hours=hours)

    result = {
        "total": 0,
        "severity_distribution": [],
        "top_hosts": [],
        "top_apps": [],
        "message_rate": [],
        "geo_distribution": [],
    }

    # Message rate — choose bucket size based on hours
    if hours <= 6:
        bucket_fn = "toStartOfFiveMinutes"
    elif hours <= 24:
        bucket_fn = "toStartOfFifteenMinutes"
    else:
        bucket_fn = "toStartOfHour"

    try:
        # All six aggregations are independent — run them in parallel.
        params = {"t": since}
        total, sev_rows, host_rows, app_rows, rate_rows, geo_rows = await asyncio.gather(
            ch_scalar(
                "SELECT count() FROM syslog_messages WHERE tenant_id = {nodeglow_tenant:UInt32} AND timestamp >= {t:DateTime64(3)}",
                params,
            ),
            ch_query(
                "SELECT severity, count() AS cnt FROM syslog_messages "
                "WHERE tenant_id = {nodeglow_tenant:UInt32} AND timestamp >= {t:DateTime64(3)} GROUP BY severity ORDER BY severity",
                params,
            ),
            ch_query(
                "SELECT coalesce(nullIf(hostname, ''), source_ip) AS host, "
                "source_ip, count() AS cnt FROM syslog_messages "
                "WHERE tenant_id = {nodeglow_tenant:UInt32} AND timestamp >= {t:DateTime64(3)} "
                "GROUP BY host, source_ip ORDER BY cnt DESC LIMIT 10",
                params,
            ),
            ch_query(
                "SELECT app_name, count() AS cnt FROM syslog_messages "
                "WHERE tenant_id = {nodeglow_tenant:UInt32} AND timestamp >= {t:DateTime64(3)} AND app_name != '' "
                "GROUP BY app_name ORDER BY cnt DESC LIMIT 10",
                params,
            ),
            ch_query(
                f"SELECT {bucket_fn}(timestamp) AS bucket, "
                "count() AS cnt, countIf(severity <= 3) AS errors "
                "FROM syslog_messages WHERE tenant_id = {nodeglow_tenant:UInt32} AND timestamp >= {t:DateTime64(3)} "
                "GROUP BY bucket ORDER BY bucket",
                params,
            ),
            ch_query(
                "SELECT geo_country, count() AS cnt FROM syslog_messages "
                "WHERE tenant_id = {nodeglow_tenant:UInt32} AND timestamp >= {t:DateTime64(3)} AND geo_country != '' "
                "GROUP BY geo_country ORDER BY cnt DESC LIMIT 20",
                params,
            ),
        )

        result["total"] = int(total or 0)
        result["severity_distribution"] = [
            {"severity": r["severity"], "label": SEVERITY_LABELS.get(r["severity"], f"Sev {r['severity']}"), "count": r["cnt"]}
            for r in sev_rows if r["severity"] is not None
        ]
        result["top_hosts"] = [
            {"hostname": r["host"], "source_ip": r["source_ip"], "count": r["cnt"]}
            for r in host_rows
        ]
        result["top_apps"] = [
            {"app_name": r["app_name"], "count": r["cnt"]}
            for r in app_rows
        ]
        result["message_rate"] = [
            {
                "bucket": iso(r["bucket"]) if hasattr(r["bucket"], "isoformat") else str(r["bucket"]),
                "count": r["cnt"],
                "errors": r["errors"],
            }
            for r in rate_rows
        ]
        result["geo_distribution"] = [
            {"country": r["geo_country"], "count": r["cnt"]}
            for r in geo_rows
        ]
    except Exception:
        pass

    return result


def _syslog_since(hours: int, minutes: int | None) -> datetime:
    """Start of a syslog window: ``minutes`` wins over ``hours`` when given."""
    span = timedelta(minutes=minutes) if minutes is not None else timedelta(hours=hours)
    return datetime.utcnow() - span


def _naive_utc(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _iso_utc(value) -> str:
    return (value.isoformat() + "Z") if hasattr(value, "isoformat") else str(value)


@router.get("/syslog", summary="Query syslog messages")
async def query_syslog(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
    host_id: int = Query(None, description="Filter by host ID"),
    hostname: str = Query(None, max_length=255, description="Exact sender hostname"),
    app: str = Query(None, max_length=255, description="Exact program name (syslog app name)"),
    severity: int = Query(None, ge=0, le=7, description="Max severity (0=emergency, 7=debug)"),
    search: str = Query(None, max_length=500, description="Search in message text and program name"),
    hours: int = Query(24, ge=1, le=720),
    minutes: int = Query(None, ge=1, le=43200, description="Time range in minutes; overrides hours"),
    before: datetime = Query(
        None, description="Paging cursor (ISO 8601): the timestamp of the last "
        "message received so far; returns messages received at or before it",
    ),
    skip: int = Query(
        0, ge=0, le=100000, description="With before: how many messages received "
        "so far carry exactly that timestamp, so they are not returned again",
    ),
    limit: int = Query(100, ge=1, le=1000),
):
    rows = await query_syslog_messages(
        _syslog_since(hours, minutes),
        before=_naive_utc(before),
        skip=skip,
        max_severity=severity,
        hostname=hostname or "",
        app=app or "",
        host_id=host_id,
        q=search or "",
        limit=limit,
    )
    return [
        {
            "timestamp": _iso_utc(r["received_at"]),
            "original_timestamp": _iso_utc(r["timestamp"]),
            "source_ip": r["source_ip"],
            "hostname": r["hostname"],
            "facility": r["facility"],
            "severity": r["severity"],
            "app_name": r["app_name"],
            "message": r["message"],
            "host_id": r["host_id"],
            "tags": r["tags"],
            "noise_score": r["noise_score"],
            "extracted_fields": dict(r["extracted_fields"]) if r.get("extracted_fields") else {},
            "geo_country": r.get("geo_country") or "",
            "geo_city": r.get("geo_city") or "",
        }
        for r in rows
    ]


@router.get("/syslog/sources", summary="Hostnames and programs that sent syslog in a time range")
async def list_syslog_sources(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
    hours: int = Query(24, ge=1, le=720),
    minutes: int = Query(None, ge=1, le=43200, description="Time range in minutes; overrides hours"),
):
    since = _syslog_since(hours, minutes)
    rows, truncated = await syslog_sources(since)
    apps, apps_truncated = await syslog_apps(since)
    return {
        "sources": [
            {"hostname": r["hostname"], "host_id": r["host_id"] or None, "messages": int(r["messages"])}
            for r in rows
        ],
        "truncated": truncated,
        "apps": [{"app_name": r["app_name"], "messages": int(r["messages"])} for r in apps],
        "apps_truncated": apps_truncated,
    }


@router.get("/syslog/intelligence", summary="Syslog intelligence summary")
async def syslog_intelligence(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    """Returns active anomalies, fleet patterns, severity trends, and precursors."""
    from models.log_template import LogTemplate, PrecursorPattern, FleetPattern
    from services.log_intelligence import detect_baseline_anomalies, get_active_bursts

    result = {
        "anomalies": [],
        "bursts": [],
        "fleet_patterns": [],
        "trends": [],
        "precursors": [],
    }

    try:
        result["anomalies"] = await detect_baseline_anomalies(db)
    except Exception:
        pass
    result["bursts"] = get_active_bursts()

    try:
        fleet = (await db.execute(
            select(FleetPattern).where(FleetPattern.status == "active")
            .order_by(FleetPattern.host_count.desc()).limit(10)
        )).scalars().all()
        result["fleet_patterns"] = [
            {"template_hash": fp.template_hash, "host_count": fp.host_count,
             "source_ips": fp.source_ips.split(",") if fp.source_ips else []}
            for fp in fleet
        ]
    except Exception:
        pass

    try:
        rising = (await db.execute(
            select(LogTemplate).where(
                LogTemplate.trend_direction == "rising",
                LogTemplate.trend_score > 0.05,
            ).order_by(LogTemplate.trend_score.desc()).limit(10)
        )).scalars().all()
        result["trends"] = [
            {"template_hash": t.template_hash, "template": t.template[:120],
             "trend_score": round(t.trend_score * 100, 1),
             "severity_mode": t.severity_mode, "count": t.count}
            for t in rising
        ]
    except Exception:
        pass

    try:
        precs = (await db.execute(
            select(PrecursorPattern, LogTemplate)
            .join(LogTemplate, PrecursorPattern.template_id == LogTemplate.id)
            .where(PrecursorPattern.confidence >= 0.3)
            .order_by(PrecursorPattern.confidence.desc())
            .limit(10)
        )).all()
        result["precursors"] = [
            {"template_hash": tpl.template_hash, "template": tpl.template[:100],
             "event": p.precedes_event, "confidence": round(p.confidence * 100),
             "avg_lead_time": p.avg_lead_time_sec,
             "min_lead_time": p.min_lead_time_sec,
             "max_lead_time": p.max_lead_time_sec}
            for p, tpl in precs
        ]
    except Exception:
        pass

    return result


# ── Topology ──────────────────────────────────────────────────────────────────


@router.get("/topology", summary="Network topology graph data")
async def get_topology(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    from services import host_state as hs
    from services import sites as site_svc
    from services.topology import build_topology

    provenance: dict[int, str] = {}
    topo = await build_topology(db, provenance)

    # Load hosts for metadata
    result = await db.execute(select(PingHost))
    hosts = result.scalars().all()
    now = datetime.utcnow()

    # Status comes from the recorded checks, via the one helper that knows who
    # is responsible for each host. The previous expression read `status` and
    # `is_down` off PingHost, which has neither, so it evaluated to False for
    # every row and this endpoint reported the entire topology as down.
    from services.probes import statuses_for
    statuses = await statuses_for(db, hosts, now.timestamp())
    windows = await maint_svc.load_windows(db)
    states = await hs.host_states(db, hosts, now, windows=windows, topology=topo)
    site_ctx = await site_svc.load_context(db)

    nodes = []
    edges = []
    for h in hosts:
        nodes.append({
            "id": h.id,
            "name": h.name,
            "hostname": h.hostname,
            "status": statuses.get(h.id, "unknown"),
            **states[h.id].fields(),
            "check_type": h.check_type,
            "source": h.source,
            "maintenance": maint_svc.is_in_maintenance(h, now, windows),
            "site_id": site_ctx.effective(h.site_id, h.probe_id),
        })
        parent = topo.get(h.id)
        if parent is not None:
            edges.append({"source": parent, "target": h.id,
                          "provenance": provenance.get(h.id)})

    return {"nodes": nodes, "edges": edges}


# ── Audit Log ─────────────────────────────────────────────────────────────────


@router.get("/audit", summary="Query audit log")
async def query_audit(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_admin),
    action: str = Query(None, description="Filter by action"),
    user: str = Query(None, description="Filter by username"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    q = select(AuditLog).order_by(AuditLog.timestamp.desc())
    if action:
        q = q.where(AuditLog.action == action)
    if user:
        q = q.where(AuditLog.username == user)
    q = q.offset(offset).limit(limit)

    result = await db.execute(q)
    logs = result.scalars().all()

    # Total count for pagination
    count_q = select(func.count(AuditLog.id))
    if action:
        count_q = count_q.where(AuditLog.action == action)
    if user:
        count_q = count_q.where(AuditLog.username == user)
    total = (await db.execute(count_q)).scalar() or 0

    return {
        "total": total,
        "logs": [
            {
                "id": l.id,
                "timestamp": iso(l.timestamp),
                "user_id": l.user_id,
                "username": l.username,
                "action": l.action,
                "target_type": l.target_type,
                "target_id": l.target_id,
                "target_name": l.target_name,
                "details": json.loads(l.details) if l.details else None,
                "ip_address": l.ip_address,
            }
            for l in logs
        ],
    }


# ── Backup / Restore ─────────────────────────────────────────────────────────


@router.get("/backup/info", summary="Backup info (table counts, DB size)")
async def backup_info(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_operator),
):
    from services.backup import get_backup_info
    return await get_backup_info(db)


@router.post("/backup", summary="Download full database backup (passphrase-encrypted)")
@rate_limit(max_requests=3, window_seconds=60)
async def download_backup(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_operator),
):
    """Body: ``{"passphrase": "..."}`` (min. 12 characters).

    The export contains password hashes, API key hashes, settings and the
    stored credentials, so it is only ever handed out encrypted (scrypt +
    AES-256-GCM). The same passphrase is needed to restore it.
    """
    import asyncio
    from services.backup import (
        MIN_PASSPHRASE_LENGTH, BackupCryptoError, encrypt_backup, export_backup,
    )
    try:
        body = await request.json()
    except ValueError:
        body = None
    passphrase = body.get("passphrase") if isinstance(body, dict) else None
    if not isinstance(passphrase, str) or len(passphrase) < MIN_PASSPHRASE_LENGTH:
        return JSONResponse({
            "error": f"A backup passphrase of at least {MIN_PASSPHRASE_LENGTH} characters is required",
            "code": "passphrase_required",
        }, status_code=400)
    data = await export_backup(db)
    try:
        envelope = await asyncio.to_thread(encrypt_backup, data, passphrase)
    except BackupCryptoError as exc:
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=400)
    await log_action(db, request, "backup.export",
                     details={"tables": len(data.get("tables", {})), "encrypted": True})
    await db.commit()
    return JSONResponse(
        content=envelope,
        headers={"Content-Disposition": f"attachment; filename=nodeglow-backup-{datetime.utcnow().strftime('%Y%m%d-%H%M%S')}.ngbackup.json"},
    )


@router.post("/backup/restore", summary="Restore database from a backup")
@rate_limit(max_requests=3, window_seconds=60)
async def restore_backup(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_operator),
):
    """Body: ``{"backup": <file contents>, "passphrase": "..."}``.

    Old unencrypted exports are still accepted, but only with
    ``"allow_unencrypted": true`` — an explicit acknowledgement that the file
    was stored in plaintext. (The file contents may also be posted directly
    as the body, with ``?allow_unencrypted=true`` for an old export.)
    """
    import asyncio
    from services.backup import (
        BackupCryptoError, decrypt_backup, import_backup, is_encrypted_backup,
    )
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "Body must be JSON", "code": "invalid_backup"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "Invalid backup format", "code": "invalid_backup"}, status_code=400)

    if "backup" in body:
        backup = body.get("backup")
        passphrase = body.get("passphrase")
        allow_unencrypted = body.get("allow_unencrypted") is True
    else:  # raw file contents as the body
        backup, passphrase = body, None
        allow_unencrypted = False
    if request.query_params.get("allow_unencrypted", "").lower() in ("1", "true"):
        allow_unencrypted = True

    encrypted = is_encrypted_backup(backup)
    if encrypted:
        try:
            backup = await asyncio.to_thread(decrypt_backup, backup, passphrase)
        except BackupCryptoError as exc:
            return JSONResponse({"error": str(exc), "code": exc.code}, status_code=400)
    elif not allow_unencrypted:
        return JSONResponse({
            "error": ("This is an unencrypted backup from an older version. Restoring "
                      "it requires explicit confirmation (allow_unencrypted)."),
            "code": "unencrypted_backup",
        }, status_code=400)

    if not isinstance(backup, dict):
        return JSONResponse({"error": "Invalid backup format", "code": "invalid_backup"}, status_code=400)
    try:
        result = await import_backup(db, backup)
    except ValueError as exc:
        return JSONResponse({"error": str(exc), "code": "invalid_backup"}, status_code=400)
    await log_action(db, request, "backup.restore",
                     details={"rows": result.get("total_rows", 0), "encrypted": encrypted})
    await db.commit()
    return result


# ── Maintenance Scheduling ────────────────────────────────────────────────────


@router.post("/hosts/{host_id}/maintenance", summary="Schedule maintenance window")
async def schedule_maintenance(
    host_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    host = await db.get(PingHost, host_id)
    if not host:
        raise HTTPException(404, "Host not found")
    body = await request.json()
    action = body.get("action", "toggle")

    if action == "off":
        host.maintenance = False
        host.maintenance_until = None
    elif action == "schedule":
        until = body.get("until")
        if not until:
            raise HTTPException(400, "until (ISO datetime) is required for scheduling")
        host.maintenance = True
        host.maintenance_until = datetime.fromisoformat(until.replace("Z", "+00:00")).replace(tzinfo=None)
    else:
        # Toggle with optional duration
        if host.maintenance:
            host.maintenance = False
            host.maintenance_until = None
        else:
            host.maintenance = True
            duration = body.get("duration")
            hours_map = {"1h": 1, "2h": 2, "4h": 4, "8h": 8, "12h": 12, "24h": 24}
            if duration in hours_map:
                host.maintenance_until = datetime.utcnow() + timedelta(hours=hours_map[duration])
            elif duration == "custom" and body.get("until"):
                host.maintenance_until = datetime.fromisoformat(body["until"].replace("Z", "+00:00")).replace(tzinfo=None)
            else:
                host.maintenance_until = None

    await log_action(db, request, "maintenance.toggle", "host", host_id, host.name,
                     {"maintenance": host.maintenance, "until": iso(host.maintenance_until)})
    await db.commit()
    return {
        "ok": True,
        "maintenance": host.maintenance,
        "maintenance_until": iso(host.maintenance_until),
    }


# ── Watched Services (Agent) ─────────────────────────────────────────────────


@router.get("/agents/{agent_id}/services", summary="Get watched services for an agent")
async def get_watched_services(
    agent_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    agent = await db.get(Agent, agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    view = service_view(agent)
    return {
        "agent_id": agent_id,
        "services": view["watched_services"],
        "states": view["services"],
        "reported_at": view["services_reported_at"],
    }


@router.put("/agents/{agent_id}/services", summary="Set watched services for an agent")
async def set_watched_services(
    agent_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    agent = await db.get(Agent, agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "Invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be an object with a 'services' list")
    try:
        services = normalize_watch_list(body.get("services", []))
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    before = watched_list(agent)
    notifications = await apply_watch_list_change(db, agent, services)
    if before != services:
        await log_action(db, request, "agent.services", "agent", agent.id, agent.name,
                         {"before": before, "after": services})
    await db.commit()
    send_service_notifications(notifications)
    return {"ok": True, "services": services}


# ── AI status ────────────────────────────────────────────────────────────────
# The AI features themselves (Glow chat, postmortems, daily summary) live in
# features/ai; the opt-in and provider settings they build on are here.


@router.get("/ai/status", summary="Whether AI features are enabled")
async def ai_status(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    """For the UI: show or hide AI features. No secrets, no endpoint URLs."""
    from services.ai_config import load_ai_config
    cfg = await load_ai_config(db)
    return {
        "enabled": cfg.enabled,
        "configured": cfg.configured,
        "available": cfg.enabled and cfg.configured,
        "provider": cfg.provider,
        "provider_label": cfg.provider_label,
        "redaction": cfg.redact,
    }
