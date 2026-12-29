"""
Agent router — register agents, receive metrics, serve UI + WebSocket live feed.
"""
from services.host_state import iso
import hashlib
import hmac
import json
import logging
import os
import secrets
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select, update

from database import AsyncSessionLocal, PingHost, get_setting, set_setting
from ratelimit import rate_limit
from models.agent import Agent
from models.agent_install_token import AgentInstallToken
from models.tenant import DEFAULT_TENANT_ID
from services import agent_deploy, agent_release, agent_signing
from services import agent_clock, tenancy
from services.tenancy import system_scope, tenant_scope
from services.agent_services import watched_list
from services.websocket import broadcast_agent_metric


def _hash_agent_token(token: str) -> str:
    """HMAC-SHA256 hash an agent token for secure storage."""
    from config import SECRET_KEY
    return hmac.new(SECRET_KEY.encode(), token.encode(), hashlib.sha256).hexdigest()


def _hash_agent_token_legacy(token: str) -> str:
    """Legacy plain SHA256 — for migration from pre-HMAC tokens."""
    return hashlib.sha256(token.encode()).hexdigest()


def _hash_install_token(token: str) -> str:
    """Same pepper as agent tokens so we share the key-derivation pattern."""
    from config import SECRET_KEY
    return hmac.new(SECRET_KEY.encode(), token.encode(), hashlib.sha256).hexdigest()


def _shared_enrollment_allowed() -> bool:
    """Opt-in escape hatch for existing installs still using the shared key."""
    return os.environ.get("NODEGLOW_ALLOW_SHARED_ENROLLMENT", "").strip() in ("1", "true", "yes")


def _require_admin(request: Request):
    """Return None on admin, or a 403 JSONResponse otherwise."""
    # The role in the request's tenant (membership), never users.role.
    if not getattr(request.state, "current_user", None) or not tenancy.request_is_admin(request):
        return JSONResponse({"error": "Admin access required"}, status_code=403)
    return None


def _require_access_admin(request: Request):
    """Issuing or revoking install tokens: an admin, not through support
    access (a token made by a support session would outlive its grant)."""
    if err := _require_admin(request):
        return err
    if tenancy.request_via_support(request):
        return JSONResponse({"error": tenancy.SUPPORT_IAM_REFUSED, "code": "support_access"},
                            status_code=403)
    return None


from services.audit import log_action

logger = logging.getLogger(__name__)
router = APIRouter()


async def resolve_server_url(request: Request) -> str:
    """The address an agent out on the network should call back on.

    Every browser request reaches this app through the frontend's proxy, which
    rewrites ``Host`` to its upstream target and puts the real one in
    ``X-Forwarded-Host``. Reading ``request.url.netloc`` therefore yielded the
    internal service name, and the installers handed customers a
    ``http://nodeglow:8000`` that resolves nowhere outside the container
    network — the agent could not enrol at all.

    Order: the operator's explicit setting, then what the proxy reports, then
    the request's own host as a last resort.
    """
    async with AsyncSessionLocal() as db:
        configured = (await get_setting(db, "agent_server_url", "") or "").strip()
    if configured:
        return configured.rstrip("/")

    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host") or request.url.netloc
    # A proxy chain sends a comma-separated list; the client-facing one is first.
    host = host.split(",")[0].strip()
    return f"{scheme}://{host}"


def _presented_agent_token_matches(request: Request, body: dict, agent) -> bool:
    """Does the enrol request carry ``agent``'s current bearer token?

    Accepted in the body (``agent_token``, what the installers send) or as
    ``Authorization: Bearer``. Compared as HMAC (or legacy SHA256) hashes in
    constant time.
    """
    presented = body.get("agent_token") if isinstance(body, dict) else None
    if not presented:
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            presented = auth[7:]
    if not presented or not isinstance(presented, str):
        return False
    presented = presented.strip()
    stored = agent.token or ""
    if not presented or not stored:
        return False
    return (
        hmac.compare_digest(_hash_agent_token(presented), stored)
        or hmac.compare_digest(_hash_agent_token_legacy(presented), stored)
    )


async def _get_enrollment_key() -> str:
    """Legacy shared enrollment key. Only used when
    NODEGLOW_ALLOW_SHARED_ENROLLMENT=1 is set on the backend container.
    New deployments must use per-install tokens (AgentInstallToken)."""
    async with AsyncSessionLocal() as db:
        key = await get_setting(db, "agent_enrollment_key")
        if not key:
            key = secrets.token_hex(16)
            await set_setting(db, "agent_enrollment_key", key)
            await db.commit()
        return key


async def _consume_install_token(
    db, raw_token: str, hostname: str,
) -> tuple[bool, str, AgentInstallToken | None]:
    """Validate and consume an install token. The `reason` in the return value
    is for server-side logging ONLY — the caller must not surface it to the
    client, otherwise the distinct error cases enable token-existence
    enumeration via timing/response-body differences.

    The token is looked up before any tenant is known (system scope); on
    success the returned row is what decides the new agent's tenant and site.
    """
    import fnmatch
    token_hash = _hash_install_token(raw_token)
    with system_scope("agent enrolment: look up install token"):
        result = await db.execute(
            select(AgentInstallToken).where(AgentInstallToken.token_hash == token_hash)
        )
        row = result.scalar_one_or_none()
    if not row:
        return False, "unknown", None
    if not await tenancy.tenant_is_active(db, row.tenant_id):
        return False, "tenant_inactive", None
    if row.revoked:
        return False, "revoked", None
    if row.expires_at <= datetime.utcnow():
        return False, "expired", None
    if row.hostname_pattern:
        # fnmatch is case-sensitive by default; lower() both sides so patterns
        # like "web-*.example.com" are host-case-insensitive but still anchored
        # (substring matching was replaced because ".example.com" would otherwise
        # accept evil.example.com.attacker.com).
        pat = row.hostname_pattern.strip().lower()
        if pat and not fnmatch.fnmatchcase(hostname.lower(), pat):
            return False, "hostname_mismatch", None
    if row.agent_id is not None:
        # A reinstall token: single use, and only for its own agent's host.
        # Checked before it is counted, so a wrong host does not spend it.
        if (row.used_count or 0) >= 1:
            return False, "spent", None
        with tenant_scope(row.tenant_id):
            agent = (await db.execute(
                select(Agent).where(Agent.id == row.agent_id, Agent.tenant_id == row.tenant_id)
            )).scalar_one_or_none()
        if agent is None:
            return False, "bound_agent_missing", None
        if (agent.hostname or "").lower() != hostname.lower():
            return False, "bound_hostname_mismatch", None
        # Spend it in the database, not from what this session read: of two
        # installers racing with the same token only one gets the row.
        from sqlalchemy import update
        with system_scope("agent enrolment: spend a reinstall token"):
            spent = await db.execute(
                update(AgentInstallToken)
                .where(AgentInstallToken.id == row.id, AgentInstallToken.used_count == 0)
                .values(used_count=1, last_used_at=datetime.utcnow())
                .execution_options(synchronize_session=False)
            )
        if spent.rowcount != 1:
            return False, "spent", None
        return True, "ok", row
    row.used_count = (row.used_count or 0) + 1
    row.last_used_at = datetime.utcnow()
    return True, "ok", row


async def _find_agent_by_token(db, token: str) -> Agent | None:
    """The enabled agent holding this bearer token, or None.

    Runs before the tenant is known — the token hash is unique across the
    installation, and the row found names the tenant the rest of the request
    runs in. A legacy plain-SHA256 hash is migrated to HMAC on the way (the
    caller commits in the agent's tenant scope).
    """
    token_hash = _hash_agent_token(token)
    legacy = False
    with system_scope("agent auth: look up agent by token"):
        result = await db.execute(select(Agent).where(Agent.token == token_hash, Agent.enabled == True))
        agent = result.scalar_one_or_none()
        if agent is None:
            legacy_hash = _hash_agent_token_legacy(token)
            result = await db.execute(select(Agent).where(Agent.token == legacy_hash, Agent.enabled == True))
            agent = result.scalar_one_or_none()
            legacy = agent is not None
    if agent is None:
        return None
    # Check the tenant before changing the row: the check queries, and a
    # pending change on the agent would be autoflushed here, outside any
    # tenant context, which the tenancy guard rejects.
    if not await tenancy.tenant_is_active(db, agent.tenant_id):
        return None  # the agent's tenant is suspended: its token stops working
    if legacy:
        # Flushed with the caller's next query or commit, both of which run
        # in tenant_scope(agent.tenant_id).
        agent.token = token_hash  # migrate to HMAC
    return agent


# ── API: Agent self-enrollment ────────────────────────────────────────────────

@router.post("/api/agent/enroll")
@rate_limit(max_requests=5, window_seconds=60)
async def agent_enroll(request: Request):
    """Agent self-registers using an install token (preferred) or the legacy
    shared enrollment key when NODEGLOW_ALLOW_SHARED_ENROLLMENT=1 is set.
    Returns a permanent bearer token."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    enroll_key = body.get("enrollment_key", "")
    hostname = body.get("hostname", "").strip()
    plat = body.get("platform", "")
    arch = body.get("arch", "")

    if not enroll_key or not hostname:
        return JSONResponse({"error": "enrollment_key and hostname required"}, status_code=400)

    import re
    if len(hostname) > 253 or not re.match(r'^[a-zA-Z0-9][a-zA-Z0-9.\-]*$', hostname):
        return JSONResponse({"error": "Invalid hostname"}, status_code=400)

    client_ip_log = request.client.host if request.client else "unknown"
    logger.info("Agent enrollment attempt: hostname=%s, ip=%s", hostname, client_ip_log)

    # Preferred path: per-install token (scoped, expiring, revocable).
    async with AsyncSessionLocal() as token_db:
        token_ok, token_err, token_row = await _consume_install_token(
            token_db, enroll_key, hostname,
        )
        bound_agent_id = None
        bound_prefix = None
        if token_ok:
            # The token decides where the agent lands — never the request body.
            tenant_id, site_id = token_row.tenant_id, token_row.site_id
            bound_agent_id = token_row.agent_id
            bound_prefix = token_row.prefix
            with tenant_scope(tenant_id):
                await token_db.commit()
        else:
            await token_db.rollback()

    if not token_ok:
        # Legacy fallback — only when explicitly enabled by the operator.
        # In all failure paths we return the SAME generic error so the client
        # cannot distinguish "unknown token" from "revoked/expired/hostname
        # mismatch" via the response body. Detailed reasons go to logs.
        generic_403 = JSONResponse(
            {"error": "Invalid enrollment credential"}, status_code=403,
        )
        if not _shared_enrollment_allowed():
            logger.warning(
                "Rejected enrollment from %s (hostname=%s): token %s; shared-key flow disabled",
                client_ip_log, hostname, token_err,
            )
            return generic_403
        expected_key = await _get_enrollment_key()
        if not hmac.compare_digest(enroll_key, expected_key):
            logger.warning(
                "Rejected enrollment from %s (hostname=%s): token %s; legacy shared-key mismatch",
                client_ip_log, hostname, token_err,
            )
            return generic_403
        logger.warning(
            "Legacy shared-key enrollment accepted for %s — migrate to install tokens",
            hostname,
        )
        # A shared key cannot carry a tenant: it only ever enrols into the
        # default tenant, and is refused once there is more than one.
        with system_scope("agent enrolment: count tenants for the shared key"):
            tenant_count = len(await tenancy.backend().active_tenant_ids())
        if tenant_count > 1:
            logger.warning("Rejected shared-key enrollment from %s: several tenants", client_ip_log)
            return generic_403
        tenant_id = DEFAULT_TENANT_ID
        site_id = tenancy.backend().default_site_id(tenant_id)

    # Use the client's real IP for PingHost (hostname may not be resolvable from server)
    client_ip = request.client.host if request.client else None

    with tenant_scope(tenant_id):
        return await _enroll_in_tenant(request, body, hostname, plat, arch, client_ip, site_id,
                                       bound_agent_id=bound_agent_id, bound_prefix=bound_prefix)


async def _enroll_in_tenant(
    request: Request, body: dict, hostname: str, plat: str, arch: str,
    client_ip: str | None, site_id: int | None, bound_agent_id: int | None = None,
    bound_prefix: str | None = None,
):
    """Create or re-enrol the agent inside the token's tenant (and site).

    Runs in that tenant's scope, so the hostname match and the PingHost match
    below only ever see this tenant's rows: two customers with a host called
    ``srv01`` no longer meet.
    """
    client_ip_log = request.client.host if request.client else "unknown"
    async with AsyncSessionLocal() as db:
        # Check if agent with this hostname already exists → return existing token (case-insensitive)
        from sqlalchemy import func as sa_func
        if bound_agent_id is not None:
            # A reinstall token names the agent and was checked against its
            # hostname; it is the proof the 409 below asks for.
            existing = await db.get(Agent, bound_agent_id)
            if existing is None:
                return JSONResponse({"error": "Invalid enrollment credential"}, status_code=403)
            raw_token = secrets.token_hex(24)
            existing.token = _hash_agent_token(raw_token)
            existing.platform = plat or existing.platform
            existing.arch = arch or existing.arch
            # last_seen is left to the first report: enrolling is not running.
            await log_action(db, request, "agent.reinstalled", "agent", existing.id, existing.name,
                             {"via": "bound_install_token", "token_prefix": bound_prefix,
                              "ip": client_ip_log})
            await db.commit()
            logger.info("Agent reinstalled: hostname=%s, id=%d", hostname, existing.id)
            return {"ok": True, "token": raw_token, "agent_id": existing.id}
        result = await db.execute(select(Agent).where(sa_func.lower(Agent.hostname) == hostname.lower()))
        existing = result.scalars().first()
        if existing:
            # Re-enrolment of a known hostname must prove it IS that agent.
            # It used to rotate the token and hand the new one to whoever
            # asked — so anyone holding an install token (or the legacy shared
            # key) could take over any enrolled agent by naming its hostname,
            # and the real agent was locked out with a dead token.
            # Legitimate re-runs of the installer send the token from the
            # existing config; a host that lost its config must be deleted by
            # an admin first, after which it enrols as new.
            if not _presented_agent_token_matches(request, body, existing):
                logger.warning(
                    "Refused re-enrollment of existing agent %s (id=%d) from %s: "
                    "no valid current agent token presented",
                    hostname, existing.id, client_ip_log,
                )
                return JSONResponse({
                    "error": (
                        "An agent with this hostname is already enrolled. Use 'Reinstall "
                        "agent' on its page in Nodeglow, or re-run the installer with the "
                        "existing config."
                    ),
                    "code": "agent_exists",
                }, status_code=409)
            # Rotate token on re-enrollment for security
            raw_token = secrets.token_hex(24)
            existing.token = _hash_agent_token(raw_token)
            existing.platform = plat or existing.platform
            existing.arch = arch or existing.arch
            existing.previous_seen = existing.last_seen
            existing.last_seen = datetime.utcnow()
            await db.commit()
            logger.info("Agent re-enrolled successfully: hostname=%s, id=%d", hostname, existing.id)
            return {"ok": True, "token": raw_token, "agent_id": existing.id}

        # Create new agent
        raw_token = secrets.token_hex(24)
        token_hash = _hash_agent_token(raw_token)
        agent = Agent(name=hostname, hostname=hostname, token=token_hash, platform=plat, arch=arch,
                      site_id=site_id)
        db.add(agent)

        # Auto-create PingHost — try reverse DNS for FQDN, store IP separately
        agent_ip = client_ip or ""
        fqdn = hostname
        if agent_ip:
            try:
                import socket as _socket
                rev = _socket.gethostbyaddr(agent_ip)[0]
                if rev and "." in rev:
                    fqdn = rev
            except Exception:
                pass
        ping_result = await db.execute(
            select(PingHost).where(
                sa_func.lower(PingHost.hostname).in_([hostname.lower(), fqdn.lower(), agent_ip.lower()])
            )
        )
        if not ping_result.scalars().first():
            db.add(PingHost(
                name=hostname,
                hostname=fqdn,
                ip_address=agent_ip or None,
                check_type="icmp",
                source="agent",
                source_detail=f"auto-enrolled agent ({hostname})",
                site_id=site_id,
            ))

        await db.commit()
        await db.refresh(agent)
        logger.info("Agent auto-enrolled: %s (id=%d)", hostname, agent.id)
        return {"ok": True, "token": raw_token, "agent_id": agent.id}


# ── API: Agent reports metrics ───────────────────────────────────────────────

@router.post("/api/agent/report")
async def agent_report(request: Request):
    """Receive metrics from a Nodeglow agent."""
    # Auth via Bearer token
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return JSONResponse({"error": "Missing token"}, status_code=401)
    token = auth[7:].strip()
    if not token:
        return JSONResponse({"error": "Empty token"}, status_code=401)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    async with AsyncSessionLocal() as db:
        agent = await _find_agent_by_token(db, token)
        if agent is None:
            return JSONResponse({"error": "Invalid or disabled token"}, status_code=403)
        # The rest of the request — service incidents, probe results and
        # assignments, the audit row — belongs to the agent's tenant.
        with tenant_scope(agent.tenant_id):
            return await _handle_report(db, agent, body)


def _pick(body: dict, flat_key: str, group: str, nested_key: str):
    """Flat top-level key first, the legacy nested ``group.nested_key`` as fallback."""
    value = body.get(flat_key)
    if value is not None:
        return value
    nested = body.get(group)
    return nested.get(nested_key) if isinstance(nested, dict) else None


def _host_metrics(body: dict) -> dict:
    """Memory, load and traffic counters from a heartbeat, in either shape.

    The Rust agent reports flat top-level keys (``mem_pct``, ``load_1``,
    ``rx_bytes``); the legacy Python agents nest them (``memory.pct``,
    ``load.load_1``, ``network.rx_bytes``). Flat keys win; a reported 0 is kept.
    """
    return {
        "mem_pct": _pick(body, "mem_pct", "memory", "pct"),
        "mem_used_mb": _pick(body, "mem_used_mb", "memory", "used_mb"),
        "mem_total_mb": _pick(body, "mem_total_mb", "memory", "total_mb"),
        "load_1": _pick(body, "load_1", "load", "load_1"),
        "load_5": _pick(body, "load_5", "load", "load_5"),
        "load_15": _pick(body, "load_15", "load", "load_15"),
        "rx_bytes": _pick(body, "rx_bytes", "network", "rx_bytes"),
        "tx_bytes": _pick(body, "tx_bytes", "network", "tx_bytes"),
    }


async def _handle_report(db, agent: Agent, body: dict):
    """The heartbeat after authentication, inside the agent's tenant scope."""
    # Update agent metadata
    # The previous heartbeat bounds how old the lines of the next log batch
    # can be with a correct clock (services.agent_clock).
    agent.previous_seen = agent.last_seen
    agent.last_seen = datetime.utcnow()
    agent.hostname = body.get("hostname", agent.hostname)
    agent.platform = body.get("platform", agent.platform)
    agent.arch = body.get("arch", agent.arch)
    new_version = body.get("agent_version", agent.agent_version)
    version_changed = bool(agent.agent_version and new_version
                           and new_version != agent.agent_version)
    if agent.agent_version and new_version and new_version != agent.agent_version:
        # The only record of an update: agents keep no version history,
        # and the change feed ("agent updated") is derived from this row.
        from services.audit import log_action
        await log_action(db, None, "agent.version_change", "agent", agent.id, agent.name,
                         details={"from": agent.agent_version, "to": new_version})
    agent.agent_version = new_version

    # Extract primary disk (highest usage or root)
    disks = body.get("disks", [])
    primary_disk_pct = None
    if disks:
        root = next((d for d in disks if d.get("mount") == "/"), None)
        primary_disk_pct = root["pct"] if root else disks[0].get("pct")

    host_metrics = _host_metrics(body)

    snap_ts = datetime.utcnow()
    # Command answers and the deploy report are not metrics: kept out of the
    # stored snapshot, which is served back by the API as is.
    from services.agent_commands import HEARTBEAT_KEYS
    snap_data_json = json.dumps({k: v for k, v in body.items() if k not in HEARTBEAT_KEYS})

    # Extract bandwidth samples from agent network data (writes to ClickHouse)
    try:
        from services.bandwidth import extract_agent_bandwidth
        await extract_agent_bandwidth(
            agent.id, body, snap_ts, tenant_id=agent.tenant_id, source_name=agent.name,
        )
    except Exception as bw_exc:
        logger.warning("Bandwidth extraction failed for agent %d: %s", agent.id, bw_exc)

    # Consume pending command (deliver once, then clear)
    command = agent.pending_command
    if command:
        agent.pending_command = None

    # Syslog relay counters (probes with the relay on); kept for the API.
    from services import probe_syslog
    if agent.is_probe and "syslog_relay" in body:
        agent.syslog_relay_status = probe_syslog.sanitize_status(body.get("syslog_relay"))

    # A self-update that keeps failing (issue #204). Every agent that knows
    # about it reports its last update check; before the first check after a
    # start it sends nothing and the stored state stays. An older agent never
    # sends the key and is shown as fine.
    from services.agent_update import merge_status
    agent.update_status = merge_status(agent.update_status, body.get("update"),
                                       agent.last_seen, version_changed)

    # Volume use against the disk limits (issue #246). A heartbeat without a
    # disk list keeps what is stored; nothing here may cost the report.
    try:
        from services import agent_disks
        agent.disk_states = agent_disks.merge_report(
            agent.disk_states, disks, agent.last_seen, *await agent_disks.limits(db),
            agent_name=agent.name)
    except Exception as disk_exc:  # noqa: BLE001
        logger.error("Disk evaluation failed for agent %d: %s", agent.id, disk_exc)

    # Structured commands (probes only, part C): results in, new ones out,
    # in the same transaction as the heartbeat.
    from services import agent_commands
    commands = await agent_commands.handle_heartbeat(db, agent, body)

    await db.commit()

    # Watched services. Only agents that know the feature send the key; for
    # older agents nothing is evaluated and nothing is raised.
    if isinstance(body.get("service_states"), list):
        await _evaluate_service_states(agent.id, body["service_states"])

    # Time-series snapshot lives in ClickHouse only (post-cutover).
    try:
        from services.clickhouse_client import insert_agent_metrics
        await insert_agent_metrics([{
            "tenant_id": agent.tenant_id,
            "timestamp": snap_ts,
            "agent_id": agent.id,
            "agent_name": agent.name,
            "cpu_pct": body.get("cpu_pct"),
            "mem_pct": host_metrics["mem_pct"],
            "mem_used_mb": host_metrics["mem_used_mb"],
            "mem_total_mb": host_metrics["mem_total_mb"],
            "disk_pct": primary_disk_pct,
            "load_1": host_metrics["load_1"],
            "load_5": host_metrics["load_5"],
            "load_15": host_metrics["load_15"],
            "uptime_s": body.get("uptime_s"),
            "rx_bytes": host_metrics["rx_bytes"],
            "tx_bytes": host_metrics["tx_bytes"],
            "data_json": snap_data_json,
        }])
    except Exception as ch_exc:
        logger.error("ClickHouse insert (agent_metrics) failed: %s", ch_exc)

    # Broadcast to the agent's tenant's WebSocket clients
    await broadcast_agent_metric(agent.id, agent.name, tenant_id=agent.tenant_id, metrics={
        "hostname": body.get("hostname"),
        "cpu_pct": body.get("cpu_pct"),
        "mem_pct": host_metrics["mem_pct"],
        "disk_pct": primary_disk_pct,
        "load_1": host_metrics["load_1"],
        "uptime_s": body.get("uptime_s"),
    })

    # Check results the probe performed for us since its last heartbeat.
    if agent.is_probe and body.get("check_results"):
        try:
            await _record_probe_results(agent.id, body["check_results"])
        except Exception as exc:  # noqa: BLE001
            # ERROR, not warning: the degraded-run detector collects ERROR only,
            # and results silently failing to land is precisely how hosts end up
            # rendering a stale green.
            logger.error("Probe %d result insert failed: %s", agent.id, exc)

    # Return config + optional command to agent
    resp = {"ok": True, "config": {
        "log_levels": agent.log_levels or "1,2,3",
        "log_channels": agent.log_channels or "System,Application",
        "log_file_paths": agent.log_file_paths or "",
        "agent_log_level": agent.agent_log_level or "errors",
        # Older agents ignore the extra key.
        "watched_services": watched_list(agent),
        # Update trust (spec rule 4): agents latch both flags — they can only
        # make an agent's update verification stricter, never relax it.
        "probe": bool(agent.is_probe),
        "multi_tenant": agent_release.multi_tenant_mode(),
    }}
    # Probe syslog relay: on/off and port, for probes only (an agent without
    # the key — every non-probe — keeps its relay off).
    relay = probe_syslog.relay_config(agent)
    if relay is not None:
        resp["config"]["syslog_relay"] = relay
    if command:
        resp["command"] = command
    if commands is not None:
        resp["commands"] = commands

    # Probe assignments ride the heartbeat: no second endpoint, no second
    # authentication path, and an assignment change takes effect within one
    # interval. Absent for every agent that is not a probe, which is all of them
    # until someone enables it.
    if agent.is_probe:
        resp["checks"] = await _probe_assignments(agent.id)
    return resp


async def _evaluate_service_states(agent_id: int, reported: list) -> None:
    """Fold a heartbeat's service states into the agent and raise / resolve
    incidents, in a transaction of its own.

    Runs after the heartbeat itself has committed: a failure here must never
    cost the report (the agent would resend it, and the metrics with it).
    Notifications go out only once the incident change is durable.
    """
    from services.agent_services import apply_service_report, send_notifications

    try:
        async with AsyncSessionLocal() as db:
            agent = await db.get(Agent, agent_id)
            if agent is None:
                return
            notifications = await apply_service_report(db, agent, reported)
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.error("Service evaluation failed for agent %d: %s", agent_id, exc)
        return
    send_notifications(notifications)


async def _record_probe_results(probe_id: int, results: list) -> None:
    """Store check results a probe performed on our behalf.

    Rows carry the probe id so freshness can be judged per probe. A global
    freshness check cannot see one probe dying while the others keep writing.
    """
    import json as _json
    from datetime import datetime as _dt

    from database import PingHost
    from services.clickhouse_client import insert_ping_checks

    if not results:
        return

    # Only hosts assigned to this probe count — the probe names host ids, and
    # an id of a host it does not check (or of another tenant: the query runs
    # in the probe's tenant scope) must not get its results written.
    async with AsyncSessionLocal() as db:
        assigned = dict((await db.execute(
            select(PingHost.id, PingHost.tenant_id).where(PingHost.probe_id == probe_id)
        )).all())

    rows = []
    dropped = 0
    for r in results:
        try:
            host_id = int(r["host_id"])
        except (KeyError, TypeError, ValueError):
            continue
        if host_id not in assigned:
            dropped += 1
            continue
        ts = r.get("ts")
        if isinstance(ts, str):
            try:
                ts = _dt.fromisoformat(ts.replace("Z", "+00:00")).replace(tzinfo=None)
            except ValueError:
                ts = None
        rows.append({
            "tenant_id": assigned[host_id],  # the host's tenant (= the probe's)
            "timestamp": ts or _dt.utcnow(),
            "host_id": host_id,
            "host_name": str(r.get("host_name") or ""),
            "success": bool(r.get("success")),
            "latency_ms": r.get("latency_ms"),
            "probe_id": probe_id,
        })

    if dropped:
        logger.warning("Probe %d reported %d result(s) for hosts not assigned to it; dropped",
                       probe_id, dropped)
    if rows:
        # Deliberately not wrapped in a bare except: a probe whose results never
        # land must surface as a failure, not as a quiet gap that reads as
        # healthy hosts.
        await insert_ping_checks(rows)

    # Mirror the per-check breakdown onto the host, the way the core path does.
    # Without this a probe-checked host would show no detail at all in the UI,
    # and the difference would look like a product bug rather than a missing
    # write. port_error is deliberately left alone: the protocol has no field
    # for it, and latching a flag from data the probe never sent would be a
    # claim nobody made.
    details = {
        int(r["host_id"]): r.get("detail")
        for r in results
        if isinstance(r, dict) and r.get("host_id") is not None and r.get("detail")
        and str(r.get("host_id")).isdigit() and int(r["host_id"]) in assigned
    }
    if details:
        async with AsyncSessionLocal() as db:
            hosts = (await db.execute(
                select(PingHost).where(PingHost.id.in_(list(details)))
            )).scalars().all()
            for h in hosts:
                h.check_detail = _json.dumps(details[h.id])
            await db.commit()


async def _probe_assignments(probe_id: int) -> list[dict]:
    """The hosts this probe is responsible for checking."""
    from database import PingHost

    async with AsyncSessionLocal() as db:
        hosts = (await db.execute(
            select(PingHost).where(
                PingHost.probe_id == probe_id,
                PingHost.enabled == True,  # noqa: E712
            )
        )).scalars().all()
        # Manual flag or an active maintenance window.
        from services.maintenance import without_maintenance
        hosts = await without_maintenance(db, list(hosts))

    return [{
        "host_id": h.id,
        "hostname": h.hostname,
        "ip": h.ip_address,
        "check_type": h.check_type or "icmp",
        "port": h.port,
        "timeout_seconds": 5.0,
    } for h in hosts]


# ── API: Agent log submission ────────────────────────────────────────────────

@router.post("/api/agent/logs")
async def agent_logs(request: Request):
    """Receive log entries from a Nodeglow agent and feed into syslog system."""
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return JSONResponse({"error": "Missing token"}, status_code=401)
    token = auth[7:].strip()
    if not token:
        return JSONResponse({"error": "Empty token"}, status_code=401)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    async with AsyncSessionLocal() as db:
        agent = await _find_agent_by_token(db, token)
        if agent is None:
            return JSONResponse({"error": "Invalid or disabled token"}, status_code=403)
        if db.dirty:  # legacy token hash migrated
            with tenant_scope(agent.tenant_id):
                await db.commit()

    with tenant_scope(agent.tenant_id):
        return await _handle_logs(request, agent, body)


async def _handle_logs(request: Request, agent: Agent, body: dict):
    """Log submission after authentication, inside the agent's tenant scope."""
    hostname = body.get("hostname", agent.hostname or "unknown")
    if not isinstance(hostname, str):
        hostname = agent.hostname or "unknown"
    logs = body.get("logs", [])
    if not isinstance(logs, list) or not logs:
        return {"ok": True, "count": 0}

    from services import syslog as syslog_svc

    # The agent's site; a probe relays syslog of exactly this site. An agent
    # enrolled without one is filed under its tenant's default site.
    site_id = agent.site_id
    if site_id is None:
        site_id = tenancy.backend().default_site_id(agent.tenant_id)

    try:
        await syslog_svc._refresh_host_cache()
    except Exception:
        pass

    # The agent's own logs: attributed to the agent's own host, matched by
    # name inside its tenant and site; by the request's address only where
    # that cannot be a customer's NAT (see resolve_agent_host_id). The
    # column keeps the request's address for display.
    client_ip = request.client.host if request.client else "0.0.0.0"
    try:
        own_host_id = syslog_svc.resolve_agent_host_id(
            client_ip, hostname, agent.tenant_id, site_id,
        )
    except Exception:
        logger.warning("Agent %d: resolving its own host failed", agent.id, exc_info=True)
        own_host_id = None

    # Feed logs through the syslog pipeline (_enqueue handles ClickHouse write + live tail)
    count = 0
    dropped: dict[str, int] = {}
    now = datetime.utcnow()
    batch = logs[:syslog_svc.RELAY_MAX_ENTRIES]

    # The agent's clock, measured on its own lines (issue #208): off by more
    # than the tolerance, the batch is shifted onto the server's time and the
    # offset is shown on the agent.
    own_times = [syslog_svc.parse_agent_time(e.get("timestamp"))
                 for e in batch if isinstance(e, dict) and "raw" not in e]
    oldest, measured = agent_clock.batch_offsets(own_times, now)
    verdict = agent_clock.judge(measured, now, agent.previous_seen,
                                agent.clock_offset_seconds, agent.clock_suspect_seconds,
                                oldest=oldest, ok_at=agent.clock_ok_at)
    shift = verdict.shift
    await _store_clock_offset(agent, verdict, now)

    for entry in batch:
        if not isinstance(entry, dict):
            dropped["invalid"] = dropped.get("invalid", 0) + 1
            continue

        if "raw" in entry:
            # Probe syslog relay: a device's line, with the device's address.
            # Only a probe may speak for other devices; tenant and site are
            # the probe's whatever the entry says. The relay is the admin's
            # (audited) switch per probe: a probe whose relay is off — or a
            # tampered one ignoring its config — relays nothing.
            if not agent.is_probe:
                reason = "relay_not_a_probe"
                parsed = None
            elif not agent.syslog_relay_enabled:
                reason = "relay_disabled"
                parsed = None
            else:
                parsed, reason = syslog_svc.parse_relayed_entry(
                    entry, tenant_id=agent.tenant_id, site_id=site_id, now=now,
                )
            if parsed is None:
                dropped[reason] = dropped.get(reason, 0) + 1
                syslog_svc._count_drop(reason)
                continue
            await syslog_svc._enqueue(parsed)
            count += 1
            continue

        # The time the agent logged the line (journal, syslog file or event
        # log), not the time it arrived; the receive time when it is missing
        # or the agent's clock is off.
        ts = syslog_svc.agent_time(entry.get("timestamp"), now, shift)

        parsed = {
            "timestamp": ts,
            "received_at": now,
            "source_ip": client_ip,
            "hostname": hostname,
            # Values as the columns take them (see syslog._coerce_row_types).
            "facility": syslog_svc.clean_facility(entry.get("facility")),
            "severity": syslog_svc.clean_severity(entry.get("severity")),
            "app_name": app_name[:128] if isinstance(app_name := entry.get("app_name"), str) else "",
            "message": str(entry.get("message", ""))[:2000],
            "host_id": own_host_id,
            "site_id": site_id or 0,
            syslog_svc.TENANT_KEY: agent.tenant_id,
        }
        await syslog_svc._enqueue(parsed)
        count += 1

    if dropped:
        # The allowlist doing its job is not worth a warning per batch; a
        # malformed entry or a non-probe relaying is.
        level = (logging.DEBUG if set(dropped) <= {"relay_not_allowed", "relay_empty"}
                 else logging.WARNING)
        logger.log(level, "Agent %d: dropped %d log entr(ies): %s",
                   agent.id, sum(dropped.values()), dropped)
    logger.debug("Agent %s sent %d log entries", hostname, count)
    return {"ok": True, "count": count, "dropped": sum(dropped.values())}


async def _store_clock_offset(agent: Agent, verdict: "agent_clock.Verdict",
                              now: datetime) -> None:
    """Keep the measured clock offset (and a first suspicion of a clock
    that is off, and when a batch was last in time) on the agent, writing
    only on a change; a failed write costs the warning, never the batch."""
    offset_changed = agent_clock.needs_write(agent.clock_offset_seconds, verdict.offset)
    values: dict = {}
    if offset_changed or agent_clock.needs_write(agent.clock_suspect_seconds, verdict.suspect):
        values.update(clock_offset_seconds=verdict.offset,
                      clock_suspect_seconds=verdict.suspect)
    if agent_clock.needs_ok_write(agent.clock_ok_at, verdict, now):
        values["clock_ok_at"] = now
    if not values:
        return
    if offset_changed and verdict.offset is not None:
        # Once per appearance; a confirmed offset is re-measured on every
        # batch and moves by up to one report interval.
        log = logger.warning if agent.clock_offset_seconds is None else logger.debug
        log("Agent %d: its clock is off by %+d s; its log times are "
            "corrected by that", agent.id, verdict.offset)
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(update(Agent).where(Agent.id == agent.id).values(**values))
            await db.commit()
        for name, value in values.items():
            setattr(agent, name, value)
    except Exception:
        logger.warning("Agent %d: storing its clock offset failed", agent.id, exc_info=True)


# ── Install-token CRUD (admin) ────────────────────────────────────────────────

def _username(request: Request) -> str | None:
    user = getattr(request.state, "current_user", None)
    return user.username if user else None


async def issue_install_token(
    db, *, note: str | None, ttl_hours: int, created_by: str | None,
    site_id: int | None = None, agent_id: int | None = None,
    hostname_pattern: str | None = None,
) -> tuple[AgentInstallToken, str]:
    """Add a new install token to ``db`` (flushed, not committed) and return
    it with its plaintext, which exists only in the caller's hands from here
    on: the row keeps an HMAC hash and the prefix. With ``agent_id`` the token
    is bound to that agent (reinstall, single use)."""
    raw = f"nt_{secrets.token_hex(24)}"
    row = AgentInstallToken(
        token_hash=_hash_install_token(raw),
        prefix=raw[:8],
        note=(note or "")[:256] or None,
        hostname_pattern=hostname_pattern,
        expires_at=datetime.utcnow() + timedelta(hours=ttl_hours),
        created_by=created_by,
        site_id=site_id,
        agent_id=agent_id,
    )
    db.add(row)
    await db.flush()
    return row, raw


@router.post("/api/agents/install-tokens")
@rate_limit(max_requests=10, window_seconds=60)
async def create_install_token(request: Request):
    """Issue a new per-install enrollment token. Admin only. Returns the
    plaintext token once — it is stored only as an HMAC hash afterwards."""
    if err := _require_access_admin(request):
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    note = (body.get("note") or "").strip()[:256]
    hostname_pattern = (body.get("hostname_pattern") or "").strip()[:256] or None
    try:
        ttl_hours = int(body.get("ttl_hours", 24))
    except (TypeError, ValueError):
        ttl_hours = 24
    ttl_hours = max(1, min(ttl_hours, 24 * 30))  # clamp 1h..30d

    async with AsyncSessionLocal() as db:
        token_row, raw = await issue_install_token(
            db, note=note or None, ttl_hours=ttl_hours, created_by=_username(request),
            hostname_pattern=hostname_pattern)
        await log_action(db, request, "install_token.create", "install_token", token_row.id,
                         token_row.prefix, {"ttl_hours": ttl_hours, "note": note or None})
        await db.commit()
        await db.refresh(token_row)

    return _install_token_response(token_row, raw, await resolve_server_url(request))


def _install_token_response(row: AgentInstallToken, raw: str, server_url: str) -> dict:
    """What the admin gets once for a freshly issued token: the token and the
    finished install commands."""
    return {
        "ok": True,
        "id": row.id,
        "token": raw,
        "prefix": row.prefix,
        "expires_at": iso(row.expires_at),
        "install_linux": f"curl -sSL '{server_url}/install/linux?token={raw}' | sudo bash",
        "install_windows": f"irm '{server_url}/install/windows?token={raw}' | iex",
    }


@router.post("/api/agents/{agent_id}/reinstall")
@rate_limit(max_requests=10, window_seconds=60)
async def reinstall_agent(agent_id: int, request: Request):
    """Issue a reinstall command for an existing agent. Admin only.

    The token is bound to this agent: the installer run with it on the
    agent's own host re-enrols the agent under its existing id, once.
    """
    if err := _require_access_admin(request):
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        ttl_hours = int(body.get("ttl_hours") or 1)
    except (TypeError, ValueError, AttributeError):
        ttl_hours = 1
    ttl_hours = max(1, min(ttl_hours, 24))

    async with AsyncSessionLocal() as db:
        agent = await db.get(Agent, agent_id)
        if agent is None:
            return JSONResponse({"error": "Agent not found"}, status_code=404)
        if not agent.enabled:
            # Its token would be refused on every report: enable it first.
            return JSONResponse({"error": "The agent is disabled. Enable it before reinstalling.",
                                 "code": "agent_disabled"}, status_code=409)
        token_row, raw = await issue_install_token(
            db, note=f"reinstall {agent.name}", ttl_hours=ttl_hours,
            created_by=_username(request), site_id=agent.site_id, agent_id=agent.id)
        await log_action(db, request, "install_token.create", "install_token", token_row.id,
                         token_row.prefix,
                         {"ttl_hours": ttl_hours, "reinstall": True, "agent_id": agent.id})
        await db.commit()
        await db.refresh(token_row)

    # issued_at is the server's clock, so the UI can compare it with the
    # agent's last_seen without trusting the browser's.
    return {**_install_token_response(token_row, raw, await resolve_server_url(request)),
            "agent_id": agent_id, "issued_at": iso(token_row.created_at)}


@router.get("/api/agents/install-tokens")
async def list_install_tokens(request: Request):
    """List active install tokens (prefix + metadata only, no secrets)."""
    if err := _require_admin(request):
        return err
    now = datetime.utcnow()
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(
            select(AgentInstallToken).order_by(AgentInstallToken.created_at.desc())
        )).scalars().all()
        bound_ids = {r.agent_id for r in rows if r.agent_id is not None}
        names = dict((await db.execute(
            select(Agent.id, Agent.name).where(Agent.id.in_(bound_ids))
        )).all()) if bound_ids else {}
    return [
        {
            "id": r.id,
            "prefix": r.prefix,
            "note": r.note,
            "hostname_pattern": r.hostname_pattern,
            "expires_at": iso(r.expires_at),
            "expired": r.expires_at <= now,
            "revoked": bool(r.revoked),
            "used_count": r.used_count or 0,
            "last_used_at": iso(r.last_used_at),
            "created_at": iso(r.created_at),
            "created_by": r.created_by,
            "agent_id": r.agent_id,
            "agent_name": names.get(r.agent_id),
        }
        for r in rows
    ]


@router.delete("/api/agents/install-tokens/{token_id}")
@rate_limit(max_requests=10, window_seconds=60)
async def revoke_install_token(token_id: int, request: Request):
    """Revoke an install token without deleting its audit record."""
    if err := _require_access_admin(request):
        return err
    async with AsyncSessionLocal() as db:
        row = await db.get(AgentInstallToken, token_id)
        if not row:
            return JSONResponse({"error": "Not found"}, status_code=404)
        row.revoked = True
        await log_action(db, request, "install_token.revoke", "install_token", row.id, row.prefix)
        await db.commit()
    return {"ok": True}


# ── Enrollment info (JSON API for SPA) ────────────────────────────────────────

@router.get("/api/enrollment-info")
async def enrollment_info(request: Request):
    """Return install hints for the SPA. Admin only. Does NOT leak any
    enrollment secret — the SPA must call POST /api/agents/install-tokens
    to mint one."""
    if err := _require_admin(request):
        return err
    server_url = await resolve_server_url(request)
    return {
        "server_url": server_url,
        "install_linux_template": f"curl -sSL '{server_url}/install/linux?token=<INSTALL_TOKEN>' | sudo bash",
        "install_windows_template": f"irm '{server_url}/install/windows?token=<INSTALL_TOKEN>' | iex",
        "shared_enrollment_enabled": _shared_enrollment_allowed(),
        "ssh_deploy": agent_deploy.deploy_enabled(),
    }


async def _authorize_install_request(request: Request) -> tuple[bool, str | None]:
    """Authorize a /install/* request by validating a ?token=<raw> query
    parameter against AgentInstallToken. Returns (ok, raw_token_or_None).
    NOTE: /install/* is on the auth-middleware skip list in main.py, so we
    cannot rely on session state here; the query-param token is the single
    source of authentication."""
    qp_token = (request.query_params.get("token") or "").strip()
    if not qp_token:
        return False, None
    async with AsyncSessionLocal() as db:
        with system_scope("agent installer: look up install token"):
            result = await db.execute(
                select(AgentInstallToken).where(
                    AgentInstallToken.token_hash == _hash_install_token(qp_token)
                )
            )
            row = result.scalar_one_or_none()
    if not row or row.revoked or row.expires_at <= datetime.utcnow():
        return False, None
    return True, qp_token


# ── Install scripts (universal one-liner endpoints) ──────────────────────────

def _install_update_trust_line() -> str:
    """The update-trust line of the config.json an installer writes.

    Multi-tenant (spec rule 4): the agent must accept release-signed updates
    only — ``require_release_signature``, and no server-held key is handed out
    (it would be a server-delivered trust anchor). Single-tenant: the
    server-held key as before (pre-P2a path, operator = customer); the agent
    still prefers a release signature when one is relayed.
    """
    if agent_release.multi_tenant_mode():
        return '"require_release_signature": true'
    return f'"update_public_key": "{agent_signing.public_key_hex()}"'


def render_linux_installer(server_url: str, enrollment_key: str) -> str:
    """The Linux installer script for ``server_url`` with ``enrollment_key``
    (an install token). Served by ``/install/linux`` and written to stdin by
    the SSH deploy, so both run the same bytes."""
    update_trust = _install_update_trust_line()

    script = f'''#!/bin/bash
set -e

# ── Nodeglow Agent Installer for Linux ──────────────────────────────────────
SERVER="{server_url}"
ENROLLMENT_KEY="{enrollment_key}"
INSTALL_DIR="/opt/nodeglow"
SERVICE_NAME="nodeglow-agent"
CONFIG_FILE="$INSTALL_DIR/config.json"

echo ""
echo "  ╔══════════════════════════════════════════╗"
echo "  ║       Nodeglow Agent Installer           ║"
echo "  ╚══════════════════════════════════════════╝"
echo ""

# Check root
if [ "$(id -u)" -ne 0 ]; then
    echo "  Error: Please run as root (sudo)"
    exit 1
fi

# Check dependencies
if ! command -v curl &>/dev/null; then
    echo "  Error: curl is required but not installed."
    exit 1
fi

HOSTNAME=$(hostname)

echo "  [1/5] Creating install directory..."
mkdir -p "$INSTALL_DIR"

# Re-running the installer on an enrolled host: prove it is the same agent
# with the token from the existing config (the server refuses to re-enrol a
# known hostname without it).
EXISTING_TOKEN=""
if [ -f "$CONFIG_FILE" ]; then
    EXISTING_TOKEN=$(python3 -c "import sys,json; print(json.load(open(sys.argv[1])).get('token',''))" "$CONFIG_FILE" 2>/dev/null || \\
        grep -o '"token": *"[^"]*"' "$CONFIG_FILE" | cut -d'"' -f4)
fi
EXISTING_TOKEN=$(printf '%s' "$EXISTING_TOKEN" | tr -cd '0-9a-fA-F')

echo "  [2/5] Enrolling agent ($HOSTNAME)..."
ENROLL_RESPONSE=$(curl -sSL -X POST "$SERVER/api/agent/enroll" \\
    -H "Content-Type: application/json" \\
    -d "{{\\"enrollment_key\\": \\"$ENROLLMENT_KEY\\", \\"hostname\\": \\"$HOSTNAME\\", \\"platform\\": \\"Linux\\", \\"arch\\": \\"$(uname -m)\\", \\"agent_token\\": \\"$EXISTING_TOKEN\\"}}")

# Extract token from JSON response (try python3 first, then grep fallback)
TOKEN=$(echo "$ENROLL_RESPONSE" | python3 -c "import sys,json; print(json.load(sys.stdin).get('token',''))" 2>/dev/null || \\
    echo "$ENROLL_RESPONSE" | grep -o '"token":"[^"]*"' | cut -d'"' -f4)
if [ -z "$TOKEN" ]; then
    echo "  Error: Enrollment failed. Response: $ENROLL_RESPONSE"
    exit 1
fi
echo "  Enrolled successfully."

echo "  [3/5] Downloading agent..."
curl -sSL "$SERVER/agents/download/linux" -o "$INSTALL_DIR/nodeglow-agent.tmp"
# Detect if binary or Python script
if head -c 2 "$INSTALL_DIR/nodeglow-agent.tmp" | grep -q '#!'; then
  mv "$INSTALL_DIR/nodeglow-agent.tmp" "$INSTALL_DIR/nodeglow-agent.py"
  chmod +x "$INSTALL_DIR/nodeglow-agent.py"
  AGENT_EXEC="python3 /opt/nodeglow/nodeglow-agent.py"
else
  mv "$INSTALL_DIR/nodeglow-agent.tmp" "$INSTALL_DIR/nodeglow-agent"
  chmod +x "$INSTALL_DIR/nodeglow-agent"
  AGENT_EXEC="/opt/nodeglow/nodeglow-agent"
fi

echo "  [4/5] Writing configuration..."
# The file holds this agent's token: readable by root only. Created under a
# tight umask so it is never world-readable, not even for a moment.
OLD_UMASK=$(umask)
umask 077
cat > "$CONFIG_FILE" << CONF
{{
  "server": "$SERVER",
  "token": "$TOKEN",
  "interval": 30,
  {update_trust}
}}
CONF
umask "$OLD_UMASK"
chmod 600 "$CONFIG_FILE"

echo "  [5/5] Creating systemd service..."
cat > /etc/systemd/system/${{SERVICE_NAME}}.service << UNIT
[Unit]
Description=Nodeglow Monitoring Agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/nodeglow
ExecStart=$AGENT_EXEC
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT

echo "  [6/6] Testing connection..."
TEST_RESP=$(curl -sSL -X POST "$SERVER/api/agent/report" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer $TOKEN" \
    -d "{{\\"hostname\\": \\"$HOSTNAME\\", \\"platform\\": \\"Linux\\", \\"agent_version\\": \\"test\\"}}" 2>&1)
if echo "$TEST_RESP" | grep -q '"ok"'; then
    echo "  Connection test: SUCCESS"
else
    echo "  Connection test: FAILED"
    echo "  $TEST_RESP" | head -3 | sed 's/^/  /'
    echo ""
    echo "  The agent will retry when the service starts."
fi

systemctl daemon-reload
systemctl enable ${{SERVICE_NAME}} --quiet
systemctl restart ${{SERVICE_NAME}}

echo ""
echo "  Done! Agent '$HOSTNAME' is running."
echo ""
echo "  Status:  systemctl status ${{SERVICE_NAME}}"
echo "  Logs:    journalctl -u ${{SERVICE_NAME}} -f"
echo "  Remove:  systemctl disable ${{SERVICE_NAME}} && rm /etc/systemd/system/${{SERVICE_NAME}}.service && rm -rf $INSTALL_DIR"
echo ""
'''

    return script


@router.get("/install/linux")
async def install_linux(request: Request):
    """Universal Linux installer. Usage:
        curl -sSL '<url>/install/linux?token=<INSTALL_TOKEN>' | sudo bash
    Requires a valid per-install token generated via
    POST /api/agents/install-tokens (admin)."""
    ok, install_token = await _authorize_install_request(request)
    if not ok:
        return JSONResponse({"error": "Valid install token required"}, status_code=401)
    server_url = await resolve_server_url(request)
    # Script needs a value for the shell variable. For admin-session access
    # without a token query-param we emit a placeholder that will visibly
    # fail at enrollment time instead of silently using something valid.
    enrollment_key = install_token or "NO_INSTALL_TOKEN_PROVIDED"
    script = render_linux_installer(server_url, enrollment_key)

    from fastapi.responses import Response
    return Response(content=script, media_type="text/plain")


@router.get("/install/windows")
async def install_windows(request: Request):
    """Universal Windows installer. Usage:
        irm '<url>/install/windows?token=<INSTALL_TOKEN>' | iex
    Requires a valid per-install token generated via
    POST /api/agents/install-tokens (admin)."""
    ok, install_token = await _authorize_install_request(request)
    if not ok:
        return JSONResponse({"error": "Valid install token required"}, status_code=401)
    server_url = await resolve_server_url(request)
    enrollment_key = install_token or "NO_INSTALL_TOKEN_PROVIDED"
    update_trust = _install_update_trust_line()

    script = f'''# ── Nodeglow Agent Installer for Windows ─────────────────────────────────────
$ErrorActionPreference = "Stop"
$Server = "{server_url}"
$EnrollmentKey = "{enrollment_key}"
$InstallDir = "$env:ProgramFiles\\Nodeglow"
$TaskName = "NodeglowAgent"
$AgentVersion = "1.0.0"
$UninstallKey = "HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\NodeglowAgent"

Write-Host ""
Write-Host "  === Nodeglow Agent Installer ===" -ForegroundColor Cyan
Write-Host ""

# Check admin
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {{
    Write-Host "  Error: Please run as Administrator" -ForegroundColor Red
    exit 1
}}

$Hostname = $env:COMPUTERNAME

Write-Host "  [1/8] Stopping existing agent..."
# Stop running agent process
Get-Process | Where-Object {{ $_.Path -like "*nodeglow*" }} | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2
# Also stop via scheduled task
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue

Write-Host "  [2/8] Creating install directory..."
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

# Migrate from old ProgramData location if exists
$OldDir = "$env:ProgramData\\Nodeglow"
if (Test-Path "$OldDir\\config.json") {{
    Write-Host "  Migrating from old location..."
    Copy-Item "$OldDir\\config.json" "$InstallDir\\config.json" -Force -ErrorAction SilentlyContinue
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Remove-Item -Path $OldDir -Recurse -Force -ErrorAction SilentlyContinue
}}

# Clean up old files
Remove-Item -Path "$InstallDir\\nodeglow-agent.exe.old" -Force -ErrorAction SilentlyContinue
Remove-Item -Path "$InstallDir\\nodeglow-agent.exe.new" -Force -ErrorAction SilentlyContinue

# Re-running the installer on an enrolled host: prove it is the same agent
# with the token from the existing config (the server refuses to re-enrol a
# known hostname without it).
$ExistingToken = ""
if (Test-Path "$InstallDir\\config.json") {{
    try {{ $ExistingToken = [string](Get-Content "$InstallDir\\config.json" -Raw | ConvertFrom-Json).token }} catch {{ $ExistingToken = "" }}
}}

Write-Host "  [3/8] Enrolling agent ($Hostname)..."
$body = @{{
    enrollment_key = $EnrollmentKey
    hostname = $Hostname
    platform = "Windows"
    arch = $env:PROCESSOR_ARCHITECTURE
    agent_token = $ExistingToken
}} | ConvertTo-Json

$response = Invoke-RestMethod -Uri "$Server/api/agent/enroll" -Method Post -Body $body -ContentType "application/json"
if (-not $response.token) {{
    Write-Host "  Error: Enrollment failed." -ForegroundColor Red
    exit 1
}}
$Token = $response.token
Write-Host "  Enrolled successfully."

Write-Host "  [4/8] Downloading agent..."
Invoke-WebRequest -Uri "$Server/agents/download/windows" -OutFile "$InstallDir\\nodeglow-agent.exe" -UseBasicParsing

Write-Host "  [5/8] Writing configuration..."
@"
{{
  "server": "$Server",
  "token": "$Token",
  "interval": 30,
  {update_trust}
}}
"@ | Set-Content -Path "$InstallDir\\config.json" -Encoding ASCII -Force
# The file holds this agent's token: SYSTEM and Administrators only (by SID,
# the group names are localised). Program Files lets every user read.
& icacls "$InstallDir\\config.json" /inheritance:r /grant:r "*S-1-5-18:F" "*S-1-5-32-544:F" | Out-Null

Write-Host "  [6/8] Creating restart wrapper..."
$WrapperContent = @"
@echo off
title Nodeglow Agent
cd /d "$InstallDir"

:loop
rem Apply staged update if present
if exist "nodeglow-agent.exe.new" (
    echo Applying staged update...
    del /f "nodeglow-agent.exe.old" 2>nul
    ren "nodeglow-agent.exe" "nodeglow-agent.exe.old"
    ren "nodeglow-agent.exe.new" "nodeglow-agent.exe"
)

echo Starting Nodeglow Agent...
"nodeglow-agent.exe"
set EXIT_CODE=%ERRORLEVEL%

del /f "nodeglow-agent.exe.old" 2>nul

if %EXIT_CODE%==42 (
    echo Agent requested restart for update...
    timeout /t 2 /nobreak >nul
    goto loop
)

echo Agent exited with code %EXIT_CODE%, restarting in 10s...
timeout /t 10 /nobreak >nul
goto loop
"@
$WrapperContent | Set-Content -Path "$InstallDir\\nodeglow-wrapper.bat" -Encoding ASCII -Force

Write-Host "  [7/8] Creating scheduled task..."
$Action = New-ScheduledTaskAction -Execute "$InstallDir\\nodeglow-wrapper.bat" -WorkingDirectory $InstallDir
$Trigger = New-ScheduledTaskTrigger -AtStartup
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 365)
$Principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Principal $Principal -Description "Nodeglow Monitoring Agent" | Out-Null

Write-Host "  [8/8] Registering in Windows Apps..."
# Create PowerShell uninstall script with admin elevation
$UninstallPS = @'
$ErrorActionPreference = "SilentlyContinue"
# Self-elevate if not admin
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {{
    Start-Process powershell -ArgumentList "-ExecutionPolicy Bypass -File `"$PSCommandPath`"" -Verb RunAs
    exit
}}
Write-Host "Uninstalling Nodeglow Agent..." -ForegroundColor Cyan
Write-Host ""
Write-Host "  Stopping agent..."
Stop-ScheduledTask -TaskName "NodeglowAgent" -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1
Unregister-ScheduledTask -TaskName "NodeglowAgent" -Confirm:$false -ErrorAction SilentlyContinue
Get-Process | Where-Object {{ $_.Path -like "*nodeglow*" }} | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2
Write-Host "  Removing registry entry..."
Remove-Item -Path "HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\NodeglowAgent" -Force -ErrorAction SilentlyContinue
Write-Host "  Removing files..."
$dir = Split-Path -Parent $PSCommandPath
Start-Process cmd -ArgumentList "/c timeout /t 3 /nobreak >nul & rmdir /s /q `"$dir`"" -WindowStyle Hidden
Write-Host ""
Write-Host "  Nodeglow Agent has been uninstalled." -ForegroundColor Green
Write-Host ""
Start-Sleep -Seconds 2
'@
$UninstallPS | Set-Content -Path "$InstallDir\\uninstall.ps1" -Encoding UTF8 -Force

# Register in Apps & Features (Add/Remove Programs)
if (-not (Test-Path $UninstallKey)) {{
    New-Item -Path $UninstallKey -Force | Out-Null
}}
$ExeSize = (Get-Item "$InstallDir\\nodeglow-agent.exe").Length / 1024
$UninstallCmd = "powershell -ExecutionPolicy Bypass -File `"$InstallDir\\uninstall.ps1`""
Set-ItemProperty -Path $UninstallKey -Name "DisplayName" -Value "Nodeglow Agent"
Set-ItemProperty -Path $UninstallKey -Name "DisplayVersion" -Value $AgentVersion
Set-ItemProperty -Path $UninstallKey -Name "Publisher" -Value "Nodeglow"
Set-ItemProperty -Path $UninstallKey -Name "InstallLocation" -Value $InstallDir
Set-ItemProperty -Path $UninstallKey -Name "UninstallString" -Value $UninstallCmd
Set-ItemProperty -Path $UninstallKey -Name "DisplayIcon" -Value "$InstallDir\\nodeglow-agent.exe"
Set-ItemProperty -Path $UninstallKey -Name "EstimatedSize" -Value ([int]$ExeSize)
Set-ItemProperty -Path $UninstallKey -Name "NoModify" -Value 1 -Type DWord
Set-ItemProperty -Path $UninstallKey -Name "NoRepair" -Value 1 -Type DWord
Set-ItemProperty -Path $UninstallKey -Name "InstallDate" -Value (Get-Date -Format "yyyyMMdd")

Write-Host "  Testing connection..."
try {{
    $testBody = @{{ hostname = $Hostname; platform = "Windows"; agent_version = $AgentVersion }} | ConvertTo-Json
    $testResp = Invoke-RestMethod -Uri "$Server/api/agent/report" -Method Post -Body $testBody -ContentType "application/json" -Headers @{{ Authorization = "Bearer $Token" }} -TimeoutSec 10
    if ($testResp.ok) {{
        Write-Host "  Connection test: SUCCESS" -ForegroundColor Green
    }} else {{
        Write-Host "  Connection test: FAILED (unexpected response)" -ForegroundColor Yellow
    }}
}} catch {{
    Write-Host "  Connection test: FAILED - $($_.Exception.Message)" -ForegroundColor Yellow
    Write-Host "  The agent will retry when the task starts." -ForegroundColor Yellow
}}

Start-ScheduledTask -TaskName $TaskName

Write-Host ""
Write-Host "  Done! Agent '$Hostname' is running." -ForegroundColor Green
Write-Host "  Installed to: $InstallDir" -ForegroundColor Gray
Write-Host "  Visible in: Settings > Apps > Installed apps" -ForegroundColor Gray
Write-Host ""
Write-Host "  Status:     Get-ScheduledTask -TaskName $TaskName"
Write-Host "  Stop:       Stop-ScheduledTask -TaskName $TaskName"
Write-Host "  Uninstall:  & '$InstallDir\\uninstall.bat'"
Write-Host ""
'''

    from fastapi.responses import Response
    return Response(content=script, media_type="text/plain")


# ── Download: Agent files (used by install scripts) ──────────────────────────

@router.get("/agents/download/{platform}")
async def agent_download(request: Request, platform: str):
    """Download agent binary for the given platform."""
    if platform == "windows":
        return FileResponse("static/nodeglow-agent.exe",
                            filename="nodeglow-agent.exe", media_type="application/octet-stream")
    # Rust binary for Linux (fallback to old Python script if not available)
    rust_path = Path("static/nodeglow-agent-linux")
    if rust_path.exists():
        return FileResponse(str(rust_path),
                            filename="nodeglow-agent-linux", media_type="application/octet-stream")
    return FileResponse("static/nodeglow-agent-linux.py",
                        filename="nodeglow-agent-linux.py", media_type="text/x-python")


# ── API: Agent version check (for auto-update) ────────────────────────────────

_agent_file_cache: dict[str, tuple[str, float]] = {}  # platform -> (hash, mtime)
_agent_sig_cache: dict[str, tuple[str, float]] = {}    # platform -> (signature, mtime)


def _agent_binary_path(platform: str) -> Path | None:
    """Resolve the file served by agent_download for a platform, or None."""
    if platform == "windows":
        path = Path("static/nodeglow-agent.exe")
    else:
        # Prefer Rust binary, fall back to Python script
        path = Path("static/nodeglow-agent-linux")
        if not path.exists():
            path = Path("static/nodeglow-agent-linux.py")
    return path if path.exists() else None


def _get_agent_hash(platform: str) -> str:
    """Get SHA256 hash of the current agent binary/script. Cached by mtime."""
    path = _agent_binary_path(platform)
    if path is None:
        return ""

    mtime = path.stat().st_mtime
    cached = _agent_file_cache.get(platform)
    if cached and cached[1] == mtime:
        return cached[0]

    h = hashlib.sha256(path.read_bytes()).hexdigest()
    _agent_file_cache[platform] = (h, mtime)
    return h


def _get_agent_signature(platform: str) -> str:
    """Detached ed25519 signature (hex) over the served binary. Cached by mtime.

    Signs the exact bytes agent_download returns so the agent can verify the
    download against its embedded public key. Empty string if no binary exists.
    """
    path = _agent_binary_path(platform)
    if path is None:
        return ""

    mtime = path.stat().st_mtime
    cached = _agent_sig_cache.get(platform)
    if cached and cached[1] == mtime:
        return cached[0]

    sig = agent_signing.sign_bytes(path.read_bytes())
    _agent_sig_cache[platform] = (sig, mtime)
    return sig


@router.get("/api/agent/version/{platform}")
async def agent_version(platform: str):
    """The current agent binary's hash and signatures, for auto-update.

    * ``release_signature`` / ``release_key_id``: the CI release signature
      committed next to the binary (``<binary>.sig``), relayed unchanged. The
      server cannot produce one; agents verify it against the release keys
      compiled into them. ``null`` for an unsigned (dev) build.
    * ``signature``: the server-held key's signature over the raw bytes — the
      pre-P2a path, honoured only by single-tenant agents with a local
      ``update_public_key``. Still sent in multi-tenant mode so agents from
      before P2a (which know no other path) can update to a release-signed
      build; P2a agents in multi-tenant mode ignore it.
    * ``multi_tenant``: agents latch it and then accept release signatures only.
    """
    if platform not in ("windows", "linux"):
        return JSONResponse({"error": "Invalid platform"}, status_code=400)
    sha = _get_agent_hash(platform)
    release = None
    path = _agent_binary_path(platform)
    if path is not None and sha:
        release = agent_release.load_release_signature(path, platform, sha)
    return {
        "hash": sha,
        "signature": _get_agent_signature(platform),
        "release_signature": release["signature"] if release else None,
        "release_key_id": release["key_id"] if release else None,
        "multi_tenant": agent_release.multi_tenant_mode(),
    }


@router.get("/api/agent/update-public-key")
async def agent_update_public_key():
    """Public half of the server-held agent-update key (hex), single-tenant only.

    In multi-tenant mode a server-delivered key must not become an agent's
    trust anchor (spec rule 4), so it is not handed out.
    """
    if agent_release.multi_tenant_mode():
        return JSONResponse(
            {"error": "Not available in multi-tenant mode: agents verify release signatures only"},
            status_code=404,
        )
    return {"public_key": agent_signing.public_key_hex()}


# ── API: List agents (JSON) ─────────────────────────────────────────────────

@router.get("/api/agents")
async def api_agents_list(request: Request):
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Agent).order_by(Agent.name))
        agents = result.scalars().all()
        out = []
        for a in agents:
            online = False
            if a.last_seen:
                online = (datetime.utcnow() - a.last_seen).total_seconds() < 120
            out.append({
                "id": a.id,
                "name": a.name,
                "hostname": a.hostname,
                "platform": a.platform,
                "online": online,
                "last_seen": iso(a.last_seen),
            })
    return out
