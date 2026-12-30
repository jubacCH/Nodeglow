import asyncio
import os
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qs

from logging_config import configure_logging  # first: later imports log at import time
configure_logging()
# Before anything resolves hostnames: cache getaddrinfo process-wide.
from utils import dns_cache

dns_cache.install()

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from database import AsyncSessionLocal, get_setting, init_db
from scheduler import start_scheduler, stop_scheduler
from services import tenancy as _tenancy
from services import live_metrics
from services.host_state import iso
from routers import (
    auth, dashboard, ping, setup, settings, users,
    syslog as syslog_router,
    system,
    integrations as integrations_router,
    agents as agents_router,
    agent_deploy as agent_deploy_router,
    probe_deploy as probe_deploy_router,
    subnet_scanner,
    credentials,
    snmp as snmp_router,
    ssl_monitor,
    update,
    api_v1,
    api_v2,
    rules as rules_router,
    digest as digest_router,
    bandwidth as bandwidth_router,
    backups as backups_router,
    maintenance as maintenance_router,
    events as events_router,
    sites as sites_router,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialise OpenTelemetry first so subsequent SQLAlchemy / scheduler /
    # ClickHouse activity is captured. Safe no-op if no OTLP endpoint is set.
    from services.tracing import init_tracing
    init_tracing()

    await init_db()
    from models import init_db as init_new_db
    await init_new_db()
    # Say loudly when row-level security is switched on but does not protect
    # this connection (superuser, BYPASSRLS), or is on in the database while
    # NODEGLOW_RLS is off (every tenant table would look empty).
    from models.base import engine as _engine
    from services.pg_rls import log_runtime_status
    await log_runtime_status(_engine)
    # First run: say where the setup token is.
    try:
        from database import AsyncSessionLocal as _SetupSession, is_setup_complete as _setup_done
        from services import setup_token as _setup_token
        async with _SetupSession() as _db:
            if not await _setup_done(_db):
                _setup_token.announce()
    except Exception:
        import logging as _logging
        _logging.getLogger("nodeglow.setup").exception("Setup token check failed")
    # AI became opt-in: installations that already had a Claude key keep AI on (once).
    try:
        from services.ai_config import migrate_ai_opt_in
        await migrate_ai_opt_in()
    except Exception:
        import logging as _logging
        _logging.getLogger("nodeglow.ai").exception("AI opt-in upgrade check failed")
    # Telegram/Discord/webhook secrets used to be stored in plaintext.
    try:
        from services.channel_secrets import encrypt_plaintext_channel_secrets
        await encrypt_plaintext_channel_secrets()
    except Exception:
        import logging as _logging
        _logging.getLogger("nodeglow").exception("Encrypting notification channel secrets failed")
    # Tenant secrets still under the installation key (written by the old
    # backend during the update, restored backups) move to the tenant's key.
    try:
        from services.tenant_keys import upgrade_legacy_secrets
        await upgrade_legacy_secrets()
    except Exception:
        import logging as _logging
        _logging.getLogger("nodeglow").exception("Moving tenant secrets to tenant keys failed")
    # Multi-tenant mode (agent update trust, SSH deploy auto) follows the
    # tenants in the database, read before the first agent request.
    from services import agent_release as _agent_release
    await _agent_release.refresh_multi_tenant_mode()
    _mt_refresh = asyncio.create_task(_agent_release.run_multi_tenant_refresh())
    # Before the scheduler: its jobs write metrics from the first run on.
    from services import metric_buffer as _metric_buffer
    await _metric_buffer.start()
    await start_scheduler()
    os.environ["NODEGLOW_START_TIME"] = str(time.time())
    from services.syslog import start_syslog_server, stop_syslog_server
    try:
        async with AsyncSessionLocal() as _db:
            syslog_port = int(await get_setting(_db, "syslog_port", ""))
    except (ValueError, TypeError):
        syslog_port = int(os.environ.get("SYSLOG_PORT", "1514"))
    await start_syslog_server(udp_port=syslog_port, tcp_port=syslog_port)
    yield
    _mt_refresh.cancel()
    await stop_syslog_server()
    stop_scheduler()
    await _metric_buffer.stop()
    from utils.ping import close_http_clients
    await close_http_clients()


_debug = os.environ.get("DEBUG", "").lower() in ("1", "true", "yes")
from config import get_version
from request_id import install as install_request_id
app = FastAPI(
    title="NODEGLOW",
    version=get_version(),
    description="Network monitoring and incident correlation platform",
    docs_url="/api/docs" if _debug else None,
    redoc_url="/api/redoc" if _debug else None,
    openapi_url="/api/openapi.json" if _debug else None,
    lifespan=lifespan,
)
install_request_id(app)  # outermost layer, regardless of where this line sits


@app.exception_handler(live_metrics.MetricsUnavailable)
async def _metrics_unavailable(request, exc):
    """A chart whose data is in ClickHouse while ClickHouse is unreachable:
    503 with a reason the UI can show, not a 500 after the read timeout."""
    from fastapi.responses import JSONResponse

    return JSONResponse({"detail": live_metrics.REASON}, status_code=503,
                        headers={"Retry-After": str(int(live_metrics.BACKOFF_SECONDS))})

app.mount("/static", StaticFiles(directory="static"), name="static")

# Wire FastAPI auto-instrumentation onto the running app instance.
# No-op if init_tracing() did not configure the OTel SDK.
try:
    from services.tracing import instrument_app as _otel_instrument_app
    _otel_instrument_app(app)
except Exception:
    pass

# ── CORS (configurable via CORS_ORIGINS env var, defaults to none in production) ──
from starlette.middleware.cors import CORSMiddleware

_cors_origins = os.environ.get("CORS_ORIGINS", "").strip()
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in _cors_origins.split(",")],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "X-API-Key", "X-CSRF-Token"],
    )


@app.get("/api/v2/nav-counts")
async def nav_counts_api():
    """Sidebar badge counts for the Next.js frontend."""
    from database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        counts = await _get_nav_counts(db)
    return counts


@app.post("/api/tasks/scan-all")
async def scan_all_hosts():
    """Trigger port discovery on all enabled hosts."""
    from services.port_discovery import run_port_discovery
    await run_port_discovery()
    return {"ok": True}


_READY_CHECK_TIMEOUT = 3.0  # seconds per dependency; probes must answer fast


async def _check_postgres() -> bool:
    import asyncio
    from sqlalchemy import text as sa_text

    async def _ping():
        async with AsyncSessionLocal() as db:
            await db.execute(sa_text("SELECT 1"))

    try:
        await asyncio.wait_for(_ping(), timeout=_READY_CHECK_TIMEOUT)
        return True
    except (OSError, SQLAlchemyError, asyncio.TimeoutError):
        return False
    except Exception:
        return False


async def _check_clickhouse() -> bool:
    import asyncio
    from services import clickhouse_client as _ch
    try:
        from services.tenancy import system_scope
        # get_client() retries with back-off on a cold start; bound it so a
        # probe never hangs for the whole retry ladder. Installation health:
        # no tenant data is read.
        with system_scope("ClickHouse readiness probe", audit=False):
            await asyncio.wait_for(_ch.query_scalar("SELECT 1"), timeout=_READY_CHECK_TIMEOUT)
        return True
    except Exception:
        return False


@app.get("/livez")
async def livez():
    """Liveness: the process is up and serving. No dependency checks — a
    database outage must not make an orchestrator restart a healthy process."""
    return {"status": "ok"}


# /readyz needs no session: only these scheduler fields go out there. The
# error text of the last Redis failure can name internal addresses; it stays
# in the signed-in System status and in the backend log.
_PUBLIC_SCHEDULER_FIELDS = ("mode", "state", "jobs_running", "redis_unanswered_seconds")


def _public_scheduler_state(state: dict) -> dict:
    return {k: state[k] for k in _PUBLIC_SCHEDULER_FIELDS if k in state}


@app.get("/readyz")
async def readyz():
    """Readiness: Postgres and ClickHouse both answer. 503 otherwise."""
    from fastapi.responses import JSONResponse
    pg_ok = await _check_postgres()
    ch_ok = await _check_clickhouse()
    ok = pg_ok and ch_ok
    # Informational, not part of the verdict: an instance that is not the
    # scheduler leader is ready without ever ticking, and a scheduler that
    # waits for Redis must not take the UI that reports it out of service.
    import time

    import scheduler as _scheduler
    tick = _scheduler.last_tick
    return JSONResponse(
        {
            "status": "ok" if ok else "error",
            "db": "connected" if pg_ok else "connection failed",
            "clickhouse": "connected" if ch_ok else "connection failed",
            "scheduler_last_tick_seconds_ago": None if tick is None else round(time.time() - tick),
            "scheduler": _public_scheduler_state(_scheduler.scheduler_state()),
        },
        status_code=200 if ok else 503,
    )


@app.get("/health")
async def health():
    """Backwards-compatible health check (Postgres only, same body as before).
    Now answers 503 instead of 200 when the database is unreachable, so a
    monitor that only looks at the status code sees the outage."""
    from fastapi.responses import JSONResponse
    if await _check_postgres():
        return {"status": "ok", "db": "connected"}
    return JSONResponse({"status": "error", "db": "connection failed"}, status_code=503)


@app.get("/metrics")
async def metrics():
    """Prometheus-format self-monitoring metrics. Auth-bypassed (see middleware)."""
    from fastapi.responses import Response
    from services.metrics import render_metrics
    body, content_type = render_metrics()
    return Response(content=body, media_type=content_type)


# ── Nav counts cache (60s TTL, single GROUP BY query) ────────────────────────

# Both keyed by tenant id: the counts and the name are the tenant's own.
_nav_cache: dict[int, dict] = {}       # tenant_id -> {"counts": {...}, "ts": float}
_settings_cache: dict[int, dict] = {}  # tenant_id -> {"site_name", "timezone", "ts"}
_NAV_CACHE_TTL = 60


def _cache_tenant(tenant_id: int | None) -> int | None:
    if tenant_id is not None:
        return tenant_id
    ctx = _tenancy.current()
    return ctx.tenant_id if ctx is not None and not ctx.system else None


def invalidate_settings_cache(tenant_id: int | None = None):
    """Call after saving settings to force refresh on next request.

    ``tenant_id`` defaults to the current tenant; without one (system scope,
    no context) every tenant's entry is dropped.
    """
    tid = _cache_tenant(tenant_id)
    if tid is None:
        _settings_cache.clear()
    else:
        _settings_cache.pop(tid, None)


def invalidate_nav_cache(tenant_id: int | None = None):
    """Call after adding/removing integrations to force refresh on next request.

    Same tenant rule as :func:`invalidate_settings_cache`.
    """
    tid = _cache_tenant(tenant_id)
    if tid is None:
        _nav_cache.clear()
    else:
        _nav_cache.pop(tid, None)

_NAV_KEYS = (
    "proxmox", "unifi", "unas", "pihole", "adguard", "portainer",
    "truenas", "synology", "firewall", "hass", "gitea", "phpipam",
    "speedtest", "ups", "redfish", "swisscom", "cloudflare", "npm",
    "technitium",
    "pbs", "veeam", "synobackup", "prometheus", "domain", "m365", "vsphere",
    "fortigate", "kubernetes", "netbox", "hetzner", "infomaniak", "exoscale",
)


async def _get_nav_counts(db) -> dict:
    now = time.time()
    tenant_id = _tenancy.session_tenant_id(db)
    entry = _nav_cache.get(tenant_id)
    if entry and now - entry["ts"] < _NAV_CACHE_TTL and entry["counts"]:
        return entry["counts"]

    from services.integration import count_all_by_type
    from sqlalchemy import func
    from models.discovered_port import DiscoveredPort
    raw = await count_all_by_type(db)
    counts = {k: raw.get(k, 0) for k in _NAV_KEYS}

    # Count pending tasks (new ports + new SSL certs)
    new_ports = (await db.execute(
        select(func.count()).select_from(DiscoveredPort)
        .where(DiscoveredPort.last_open == True, DiscoveredPort.status == "new")
    )).scalar() or 0
    new_ssl = (await db.execute(
        select(func.count()).select_from(DiscoveredPort)
        .where(DiscoveredPort.last_open == True, DiscoveredPort.has_ssl == True, DiscoveredPort.ssl_status == "new")
    )).scalar() or 0
    counts["tasks"] = new_ports + new_ssl

    _nav_cache[tenant_id] = {"counts": counts, "ts": now}
    return counts


@app.get("/api/tasks")
async def tasks_api():
    """Aggregate all pending admin tasks."""
    from models.discovered_port import DiscoveredPort
    from models.ping import PingHost

    async with AsyncSessionLocal() as db:
        # Discovered ports needing attention (new ports + new SSL)
        port_rows = (await db.execute(
            select(DiscoveredPort, PingHost.name.label("host_name"), PingHost.hostname.label("host_hostname"))
            .join(PingHost, PingHost.id == DiscoveredPort.host_id)
            .where(DiscoveredPort.last_open == True)
            .order_by(PingHost.name, DiscoveredPort.port)
        )).all()

        port_tasks = []
        ssl_tasks = []
        for row in port_rows:
            dp = row[0]
            host_name = row.host_name
            host_hostname = row.host_hostname
            base = {
                "id": dp.id, "host_id": dp.host_id,
                "host_name": host_name, "host_hostname": host_hostname,
                "port": dp.port, "protocol": dp.protocol,
                "service": dp.service,
                "first_seen": iso(dp.first_seen),
                "last_seen": iso(dp.last_seen),
            }
            port_tasks.append({
                **base,
                "status": dp.status,
            })
            if dp.has_ssl:
                ssl_tasks.append({
                    **base,
                    "ssl_issuer": dp.ssl_issuer,
                    "ssl_subject": dp.ssl_subject,
                    "ssl_expiry_days": dp.ssl_expiry_days,
                    "ssl_expiry_date": dp.ssl_expiry_date,
                    "ssl_status": dp.ssl_status,
                })

        # Summary counts
        new_ports = sum(1 for p in port_tasks if p["status"] == "new")
        new_ssl = sum(1 for s in ssl_tasks if s["ssl_status"] == "new")

        return {
            "port_tasks": port_tasks,
            "ssl_tasks": ssl_tasks,
            "summary": {
                "new_ports": new_ports,
                "new_ssl": new_ssl,
                "total_pending": new_ports + new_ssl,
            },
        }


_MUTATING_METHODS = ("POST", "PUT", "DELETE", "PATCH")
SESSION_COOKIE = "nodeglow_session"

# Paths that skip the middleware's auth entirely. Each one authenticates by
# other means (agent/install tokens, the login itself) or is a probe.
_AUTH_SKIP_EXACT = ("/health", "/livez", "/readyz", "/metrics")
_AUTH_SKIP_PREFIXES = (
    "/static/", "/api/agent/", "/api/auth/",
    "/api/docs", "/api/redoc", "/api/openapi",
    "/ws/", "/install/", "/agents/download/",
)

# Mutations a read-only user may still perform: only on their own account.
# (Login/logout live under /api/auth/, which never reaches the role check.)
_READONLY_MUTATION_ALLOWLIST = frozenset({
    "/users/me/password",
    # Two-factor sign-in of one's own account.
    "/api/account/mfa/setup", "/api/account/mfa/enable", "/api/account/mfa/disable",
})


@app.middleware("http")
async def inject_globals(request: Request, call_next):
    path = request.url.path
    # Skip auth entirely for these paths
    if path in _AUTH_SKIP_EXACT or path.startswith(_AUTH_SKIP_PREFIXES):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    is_api = path.startswith("/api/")
    is_api_v1 = path.startswith("/api/v1/")
    is_mutating = request.method in _MUTATING_METHODS

    # Generate CSRF token for this request (sets cookie on first visit)
    from csrf import generate_csrf_token, set_csrf_cookie, validate_csrf, csrf_error_response
    generate_csrf_token(request)

    # A request carrying X-API-Key is authenticated by that key ONLY — the
    # session cookie is never consulted for it (see below). That is what makes
    # skipping CSRF for it safe: a forged cross-site request riding on the
    # victim's cookie gains nothing when the cookie is ignored.
    from utils.api_key_header import presented_api_key
    has_api_key = presented_api_key(request.headers) is not None

    # CSRF protection for state-changing methods. Skipped only for requests
    # authenticated by X-API-Key (header-only — query-string keys are rejected
    # by the auth layer anyway). /api/v1/ is no exception: the frontend calls
    # it with the session cookie, and SameSite=Strict must not be the only
    # thing standing between a forged request and an admin session. A /api/v1
    # request without a session cookie carries no ambient authority, so it is
    # left to the auth layer (401) instead of failing CSRF.
    csrf_required = is_mutating and not has_api_key and (
        not is_api_v1 or SESSION_COOKIE in request.cookies
    )
    if csrf_required:
        content_type = request.headers.get("content-type", "")
        form_data = None
        if "form" in content_type:
            body = await request.body()
            parsed = parse_qs(body.decode("utf-8", errors="replace"))
            form_data = {k: v[0] for k, v in parsed.items()}
        if not validate_csrf(request, form_data):
            return csrf_error_response(request)

    is_public = path.startswith("/setup")

    if not is_public:
        from database import is_setup_complete as _is_setup, get_current_user, AsyncSessionLocal as _ASL
        from fastapi.responses import JSONResponse as _JSON
        async with _ASL() as check_db:
            if not await _is_setup(check_db):
                if is_api:
                    return _JSON({"error": "Setup not complete"}, status_code=503)
                from fastapi.responses import RedirectResponse as _RR
                return _RR(url="/setup", status_code=302)
        user = None
        if not has_api_key:
            async with _ASL() as auth_db:
                user = await get_current_user(request, auth_db)
        if user is None:
            if is_api_v1 and has_api_key:
                # The route's require_api_key dependency validates the key.
                request.state.current_user = None
                return await call_next(request)
            if is_api:
                # Includes /api/v1/* without a key: refused here even when a
                # route forgot its auth dependency (defence in depth).
                return _JSON({"error": "Unauthorized"}, status_code=401)
            # Non-API HTML routes: redirect unauthenticated users to login
            if path not in ("/login", "/favicon.ico"):
                from fastapi.responses import RedirectResponse as _RR
                return _RR(url="/login", status_code=302)
            request.state.current_user = None
            response = await call_next(request)
            return response
        request.state.current_user = user
        # The tenant this request acts for and the user's role in it, from
        # the memberships (header, else the session's active tenant, else the
        # only membership). No access → 404, so a tenant id cannot be probed
        # for existence.
        access = await _tenancy.backend().resolve_access(request, user)
        if access is None:
            return _JSON({"error": "Not found"}, status_code=404)
        request.state.tenant_id = access.tenant_id
        request.state.tenant_role = role = access.role
        request.state.acting_via = access.via
        if is_mutating:
            if path.startswith("/api/users") and role != "admin":
                return _JSON({"error": "Admin access required"}, status_code=403)
            # Read-only means read-only on every path, not only under /api/:
            # the frontend also proxies /rules/*, /settings/*, /hosts/api/* …
            if role == "readonly" and path not in _READONLY_MUTATION_ALLOWLIST:
                return _JSON({"error": "Read-only access"}, status_code=403)
    else:
        request.state.current_user = None

    # CSP nonce for inline scripts
    import secrets as _secrets
    request.state.csp_nonce = _secrets.token_urlsafe(16)

    # Everything downstream (dependencies, the route, background tasks it
    # spawns) runs in this tenant's context. Reset afterwards: the ASGI
    # caller's context must not keep it (the test client runs in-task).
    tenant_id = getattr(request.state, "tenant_id", None)
    ctx_token = _tenancy.set_context(
        _tenancy.TenantContext(tenant_id=tenant_id) if tenant_id is not None else None
    )
    try:
        response = await call_next(request)
    finally:
        _tenancy.reset_context(ctx_token)

    # Set CSRF cookie if newly generated
    set_csrf_cookie(request, response)

    # Security headers
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    nonce = getattr(request.state, "csp_nonce", "")
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "connect-src 'self' ws: wss:; "
        "font-src 'self' data:; "
        "frame-ancestors 'none'"
    )

    # HSTS — only if the request came over HTTPS (or via HTTPS proxy)
    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    return response


# ── Global WebSocket ─────────────────────────────────────────────────────────
@app.websocket("/ws/live")
async def ws_live(websocket: WebSocket):
    # Authenticate via session cookie before accepting
    from database import AsyncSessionLocal as _ASL
    from database import get_current_user as _get_user
    if not websocket.cookies.get("nodeglow_session"):
        await websocket.close(code=4401, reason="Unauthorized")
        return
    async with _ASL() as _db:
        user = await _get_user(websocket, _db)
    if user is None:
        await websocket.close(code=4401, reason="Unauthorized")
        return

    # Same resolution as HTTP requests: the tenant comes from ?tenant= (the
    # handshake cannot carry the header), else the session's active tenant,
    # else the only membership — and must be one of the user's.
    access = await _tenancy.backend().resolve_access(websocket, user)
    if access is None:
        await websocket.close(code=4404, reason="Not found")
        return

    from services.websocket import register, unregister
    import asyncio as _asyncio

    async def _revalidate():
        # A revoked membership, a changed role, a tenant switch or a logout
        # ends the stream: the next connect resolves afresh.
        while True:
            await _asyncio.sleep(_tenancy.STREAM_REVALIDATE_SECONDS)
            now = await _tenancy.revalidate_access(websocket, access.tenant_id)
            if now is None or now.role != access.role:
                unregister(websocket)
                try:
                    await websocket.close(code=4403, reason="Access changed")
                except Exception:
                    pass
                return

    with _tenancy.tenant_scope(access.tenant_id):
        await register(websocket, role=access.role, tenant_id=access.tenant_id)
        watcher = _asyncio.create_task(_revalidate())
        try:
            while True:
                await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            watcher.cancel()
            unregister(websocket)


# ── Routers ───────────────────────────────────────────────────────────────────
app.include_router(auth.router)
from routers import mfa as _mfa_router  # noqa: E402

app.include_router(_mfa_router.router)
app.include_router(dashboard.router)
app.include_router(setup.router)
app.include_router(ping.router)
app.include_router(settings.router)
app.include_router(syslog_router.router)
app.include_router(users.router)
app.include_router(users.api_router)
app.include_router(system.router)
app.include_router(integrations_router.router)
app.include_router(agents_router.router)
app.include_router(agent_deploy_router.router)
app.include_router(probe_deploy_router.router)
app.include_router(subnet_scanner.router)
app.include_router(credentials.router)
app.include_router(snmp_router.router)
app.include_router(ssl_monitor.router)
app.include_router(update.router)
app.include_router(api_v1.router)
app.include_router(events_router.router)
app.include_router(api_v2.router)
app.include_router(rules_router.router)
app.include_router(digest_router.router)
app.include_router(bandwidth_router.router)
app.include_router(backups_router.router)
app.include_router(maintenance_router.router)
app.include_router(sites_router.router)

# ── HA, AI, multi-tenancy and SSO ─────────────────────────────────────────────
# They register through the extension points in extensions.py; their routers
# are mounted after the core ones.
import extensions  # noqa: E402
import features  # noqa: E402

features.register(extensions.registry)
for _router in extensions.registry.routers:
    app.include_router(_router)
