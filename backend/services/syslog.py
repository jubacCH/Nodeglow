"""
Syslog receiver – asyncio UDP + TCP server with RFC 3164/5424 parsing,
write-buffered DB inserts, and auto-host assignment.
"""
import asyncio
import ipaddress
import logging
import os
import re
import socket
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select

from models.base import AsyncSessionLocal
from models.ping import PingHost
from models.tenant import DEFAULT_TENANT_ID
from services.tenancy import system_scope as _system_scope, tenant_scope as _tenant_scope

log = logging.getLogger("nodeglow.syslog")

# ── Per-IP rate limiter for syslog ingestion ────────────────────────────────

def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, minimum: float = 0.05) -> float:
    try:
        return max(minimum, float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


_MAX_MSG_SIZE = 64 * 1024       # 64 KB max syslog message
_MAX_TCP_CONNECTIONS = _env_int("NODEGLOW_SYSLOG_MAX_TCP_CONNECTIONS", 100)
# Seconds a TCP sender may stay silent before the connection is closed; 0 keeps
# it open. rsyslog and syslog-ng hold one persistent connection and only notice
# a server-side close on the next send, which then fails (omfwd error 2027,
# itself forwarded back to us) and loses that message. So no idle timeout by
# default, like rsyslog's imtcp; TCP keepalive reaps peers that went away.
_TCP_IDLE_TIMEOUT = _env_int("NODEGLOW_SYSLOG_TCP_IDLE_TIMEOUT", 0, minimum=0)
_TCP_KEEPALIVE_IDLE = 300       # seconds before the first keepalive probe
_TCP_KEEPALIVE_INTERVAL = 60
_TCP_KEEPALIVE_COUNT = 5
# Rate limits, configurable for fleets that legitimately send more.
_SYSLOG_RATE_WINDOW = _env_int("NODEGLOW_SYSLOG_RATE_WINDOW", 10)          # seconds
_SYSLOG_RATE_MAX = _env_int("NODEGLOW_SYSLOG_RATE_MAX", 500)               # per IP per window
_GLOBAL_RATE_MAX = _env_int("NODEGLOW_SYSLOG_GLOBAL_RATE_MAX", 10_000)     # all IPs per window
_ip_msg_counts: dict[str, list] = {}  # ip -> [count, window_start]
_rate_dropped: dict[str, int] = {}    # ip -> dropped count (for periodic logging)
_global_msg_count: list = [0, 0.0]    # [count, window_start]
_tcp_connection_count: int = 0        # active TCP connections
_tcp_count_lock = asyncio.Lock()


_RATE_CACHE_MAX = 10_000  # max tracked IPs before cleanup


def _syslog_rate_ok(source_ip: str) -> bool:
    """Return True if this IP is within the rate limit, False if it should be dropped."""
    import time
    now = time.monotonic()
    entry = _ip_msg_counts.get(source_ip)
    if entry is None or now - entry[1] >= _SYSLOG_RATE_WINDOW:
        _ip_msg_counts[source_ip] = [1, now]
        # Log and reset drop counter on window reset
        dropped = _rate_dropped.pop(source_ip, 0)
        if dropped:
            log.warning("Syslog rate limit: dropped %d messages from %s in last window", dropped, source_ip)
        # Evict stale entries to prevent unbounded growth
        if len(_ip_msg_counts) > _RATE_CACHE_MAX:
            stale = [ip for ip, v in _ip_msg_counts.items() if now - v[1] >= _SYSLOG_RATE_WINDOW * 6]
            for ip in stale:
                del _ip_msg_counts[ip]
                _rate_dropped.pop(ip, None)
        return True
    entry[0] += 1
    if entry[0] > _SYSLOG_RATE_MAX:
        _rate_dropped[source_ip] = _rate_dropped.get(source_ip, 0) + 1
        _count_drop("rate_limit_ip")
        return False
    return True


def _global_rate_ok() -> bool:
    """Check global rate limit across all IPs."""
    import time
    now = time.monotonic()
    if now - _global_msg_count[1] >= _SYSLOG_RATE_WINDOW:
        _global_msg_count[0] = 1
        _global_msg_count[1] = now
        return True
    _global_msg_count[0] += 1
    if _global_msg_count[0] <= _GLOBAL_RATE_MAX:
        return True
    _count_drop("rate_limit_global")
    return False


def _count_drop(reason: str, n: int = 1) -> None:
    """nodeglow_syslog_messages_dropped_total{reason}; never raises."""
    try:
        from services.metrics import SYSLOG_MESSAGES_DROPPED
        SYSLOG_MESSAGES_DROPPED.labels(reason=reason).inc(n)
    except Exception:
        pass


# ── RFC 3164 (BSD syslog) parser ────────────────────────────────────────────

# <PRI>TIMESTAMP HOSTNAME APP[PID]: MESSAGE
_RFC3164_RE = re.compile(
    r"<(\d{1,3})>"
    r"(\w{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})\s+"  # Mon DD HH:MM:SS
    r"(\S+)\s+"                                      # hostname
    r"(.+)"                                           # rest (app + message)
)

_RFC3164_TS_FMTS = [
    "%b %d %H:%M:%S",
    "%b  %d %H:%M:%S",
]


def _parse_3164_ts(ts_str: str) -> datetime:
    now = datetime.utcnow()
    for fmt in _RFC3164_TS_FMTS:
        try:
            dt = datetime.strptime(ts_str, fmt)
            return dt.replace(year=now.year)
        except ValueError:
            continue
    return now


def _split_app_message(rest: str) -> tuple[Optional[str], str]:
    """Split 'app[pid]: message' or 'app: message' into (app_name, message)."""
    m = re.match(r"(\S+?)(?:\[\d+\])?:\s*(.*)", rest, re.DOTALL)
    if m:
        return m.group(1), m.group(2)
    return None, rest


# ── RFC 5424 parser ─────────────────────────────────────────────────────────

# <PRI>VERSION TIMESTAMP HOSTNAME APP-NAME PROCID MSGID [SD] MSG
_RFC5424_RE = re.compile(
    r"<(\d{1,3})>"
    r"(\d+)\s+"                                      # version
    r"(\S+)\s+"                                      # timestamp (ISO 8601)
    r"(\S+)\s+"                                      # hostname
    r"(\S+)\s+"                                      # app-name
    r"(\S+)\s+"                                      # procid
    r"(\S+)\s*"                                      # msgid
    # structured data (skipped): the NILVALUE "-" or one or more SD elements.
    # Quoted param values may contain "]" and escaped quotes.
    r"(?:-(?:\s+|$)|(?:\[(?:[^\]\"]|\"(?:[^\"\\]|\\.)*\")*\])+\s*)?"
    r"(.*)"                                           # message
)


def _parse_5424_ts(ts_str: str) -> datetime:
    if ts_str == "-":
        return datetime.utcnow()
    # ISO 8601 with optional fractional seconds and timezone
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
    ):
        try:
            return datetime.strptime(ts_str, fmt)
        except ValueError:
            continue
    return datetime.utcnow()


# ── Unified parser ──────────────────────────────────────────────────────────

def parse_syslog(raw: str, source_ip: str) -> dict:
    """Parse a raw syslog message. Returns dict ready for SyslogMessage fields."""
    raw = raw.strip()
    if not raw:
        return None

    # Try RFC 5424 first (has version number after PRI)
    m = _RFC5424_RE.match(raw)
    if m:
        pri = min(int(m.group(1)), 191)  # RFC max: facility 23 * 8 + severity 7
        facility = pri >> 3
        severity = pri & 7
        ts = _parse_5424_ts(m.group(3))
        hostname = m.group(4) if m.group(4) != "-" else None
        app_name = m.group(5) if m.group(5) != "-" else None
        message = m.group(8) or ""
        return {
            "timestamp": ts,
            "source_ip": source_ip,
            "hostname": hostname,
            "facility": facility,
            "severity": severity,
            "app_name": app_name,
            "message": message.strip(),
        }

    # Try RFC 3164
    m = _RFC3164_RE.match(raw)
    if m:
        pri = min(int(m.group(1)), 191)  # RFC max: facility 23 * 8 + severity 7
        facility = pri >> 3
        severity = pri & 7
        ts = _parse_3164_ts(m.group(2))
        hostname = m.group(3)
        rest = m.group(4)

        # Detect dual-timestamp format (UniFi etc.): hostname is actually an ISO timestamp
        # e.g. <PRI>Mon DD HH:MM:SS 2026-03-07T07:26:58.42112 HOSTNAME APP: message
        if re.match(r"\d{4}-\d{2}-\d{2}T", hostname):
            parts = rest.split(None, 1)
            if parts:
                hostname = parts[0]
                rest = parts[1] if len(parts) > 1 else ""

        app_name, message = _split_app_message(rest)
        return {
            "timestamp": ts,
            "source_ip": source_ip,
            "hostname": hostname,
            "facility": facility,
            "severity": severity,
            "app_name": app_name,
            "message": message.strip(),
        }

    # Fallback: just PRI + message
    pri_match = re.match(r"<(\d{1,3})>(.*)", raw, re.DOTALL)
    if pri_match:
        pri = int(pri_match.group(1))
        return {
            "timestamp": datetime.utcnow(),
            "source_ip": source_ip,
            "hostname": None,
            "facility": pri >> 3,
            "severity": pri & 7,
            "app_name": None,
            "message": pri_match.group(2).strip(),
        }

    # No PRI — try RFC 3164 timestamp pattern without PRI header
    m = re.match(
        r"(\w{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})\s+"
        r"(\S+)\s+"
        r"(.+)", raw, re.DOTALL
    )
    if m:
        ts = _parse_3164_ts(m.group(1))
        hostname = m.group(2)
        rest = m.group(3)

        # Dual-timestamp (UniFi): hostname slot is actually an ISO timestamp
        if re.match(r"\d{4}-\d{2}-\d{2}T", hostname):
            parts = rest.split(None, 1)
            if parts:
                hostname = parts[0]
                rest = parts[1] if len(parts) > 1 else ""

        app_name, message = _split_app_message(rest)
        return {
            "timestamp": ts,
            "source_ip": source_ip,
            "hostname": hostname,
            "facility": None,
            "severity": 6,  # informational (no PRI to derive from)
            "app_name": app_name,
            "message": message.strip(),
        }

    return {
        "timestamp": datetime.utcnow(),
        "source_ip": source_ip,
        "hostname": None,
        "facility": None,
        "severity": 6,  # informational
        "app_name": None,
        "message": raw,
    }


# ── Host cache for auto-assignment ──────────────────────────────────────────
#
# Keyed by tenant and site: the same RFC1918 address or host name is a
# different device in every customer network — and in every branch office of
# one customer — so a lookup is "(tenant, site, ip | name) -> host".
#
# * The direct UDP/TCP listener knows only the source address; it feeds the
#   default tenant (LISTENER_TENANT_ID, see the spec's "Syslog ingestion") and
#   resolves tenant-wide, without a site (the single-tenant behaviour).
# * Probe-relayed syslog (phase 10) resolves inside the probe's site first.
#   A key the site does not know falls back to the whole tenant only where
#   that cannot pick a device of another branch: a host name or a public
#   address, and only when no other site has the same key. A private address
#   never resolves outside its site — 192.168.1.1 in branch A is not
#   192.168.1.1 in branch B. Another tenant's hosts are never candidates.
# * An agent's own logs are attributed to the agent's own host by name.

LISTENER_TENANT_ID = DEFAULT_TENANT_ID
_host_cache: dict[int, dict[str, int]] = {}  # tenant_id -> ip_or_hostname -> host_id
_site_host_cache: dict[tuple[int, int], dict[str, int]] = {}  # (tenant, site) -> key -> host_id
# Per tenant: keys that name hosts in more than one site — never resolved
# tenant-wide from a site (which branch's "gw" would it be?).
_cross_site_keys: dict[int, set[str]] = {}
_host_cache_ts: float = 0.0
_HOST_CACHE_TTL = 120  # seconds
# Per tenant: only accept syslog from known hosts (syslog_allowlist_only).
_allowlist_only: dict[int, bool] = {}
_allowlist_ips: dict[int, set[str]] = {}  # tenant_id -> resolved IPs of known hosts
_site_allowlist_ips: dict[tuple[int, int], set[str]] = {}  # (tenant, site) -> IPs
# Active tenants at the last cache refresh; the direct listener in "auto"
# mode only accepts while there is one (see _listener_accepts). None until a
# refresh has counted them: the listener fails closed until then, so a DB
# that is unreachable at startup cannot turn a multi-tenant installation's
# listener into "everything goes to the default tenant".
_active_tenant_count: Optional[int] = None


def reset_host_cache() -> None:
    """Forget every host, allowlist and the tenant count (tests)."""
    global _host_cache, _site_host_cache, _cross_site_keys, _host_cache_ts
    global _allowlist_only, _allowlist_ips, _site_allowlist_ips, _active_tenant_count
    global _refused_unlogged, _allowlist_logged, _listener_ports
    _listener_ports = None
    _refused.clear()
    _refused_warn_window[0], _refused_warn_window[1] = 0.0, 0
    _refused_unlogged = 0
    _allowlist_logged = None
    _host_cache, _site_host_cache, _cross_site_keys = {}, {}, {}
    _allowlist_only, _allowlist_ips, _site_allowlist_ips = {}, {}, {}
    _host_cache_ts = 0.0
    _active_tenant_count = None


def _ip_or_none(value):
    try:
        return ipaddress.ip_address(str(value))
    except ValueError:
        return None


def _site_fallback_ok(key: str, tenant_id: int) -> bool:
    """May ``key`` (an IP or a lower-cased name) be looked up tenant-wide by
    a site that does not know it? Names and public addresses may, private
    addresses may not; nor may a key several sites use."""
    if key in _cross_site_keys.get(tenant_id, ()):
        return False
    ip = _ip_or_none(key)
    return ip is None or ip.is_global


def _is_allowed_source(
    source_ip: str, tenant_id: int = LISTENER_TENANT_ID, site_id: Optional[int] = None,
) -> bool:
    """Check if source IP is from a known host of the tenant (of its site, for
    relayed syslog). Only enforced when that tenant's allowlist is enabled."""
    if not _allowlist_only.get(tenant_id, False):
        return True
    if site_id is None:
        return source_ip in _allowlist_ips.get(tenant_id, ())
    if source_ip in _site_allowlist_ips.get((tenant_id, site_id), ()):
        return True
    return (_site_fallback_ok(source_ip, tenant_id)
            and source_ip in _allowlist_ips.get(tenant_id, ()))


# ── Refused sources (allowlist) ─────────────────────────────────────────────
#
# A device that sends syslog before it is added as a host is refused by the
# allowlist. That must not look like "the device sends nothing": every refusal
# is counted (reason "unknown_source" for the direct listener; the probe relay
# counts "relay_not_allowed"), logged as a rate-limited warning naming the
# source, and the latest refused sources per tenant are kept for the logs page.

_REFUSED_MAX = 100                 # sources remembered per tenant
_REFUSED_KEEP_SECONDS = 24 * 3600  # forgotten after a day without a refusal
_REFUSED_WARN_INTERVAL = 300.0     # seconds between two warnings for one source
_REFUSED_WARN_BURST = 10           # warnings per minute for all sources together
# tenant_id -> source ip -> entry; insertion order = least recently refused first.
_refused: dict[int, "OrderedDict[str, dict]"] = {}
_refused_warn_window: list = [0.0, 0]   # [window start (monotonic), warnings in it]
_refused_unlogged: int = 0              # refusals whose warning the burst limit swallowed


def _note_refused(source_ip: str, tenant_id: int, site_id: Optional[int], via: str) -> None:
    """Remember and log one refused message; never raises."""
    global _refused_unlogged
    try:
        import time
        mono = time.monotonic()
        sources = _refused.setdefault(tenant_id, OrderedDict())
        entry = sources.get(source_ip)
        if entry is None:
            entry = {"count": 0, "first_seen": datetime.utcnow(), "warned": -1e9,
                     "via": via, "site_id": site_id}
            sources[source_ip] = entry
            while len(sources) > _REFUSED_MAX:
                sources.popitem(last=False)
        else:
            sources.move_to_end(source_ip)
        entry["count"] += 1
        entry["last_seen"] = datetime.utcnow()
        entry["via"] = via
        entry["site_id"] = site_id
        if mono - entry["warned"] < _REFUSED_WARN_INTERVAL:
            return
        if mono - _refused_warn_window[0] >= 60:
            _refused_warn_window[0], _refused_warn_window[1] = mono, 0
        if _refused_warn_window[1] >= _REFUSED_WARN_BURST:
            _refused_unlogged += 1
            return
        _refused_warn_window[1] += 1
        entry["warned"] = mono
        more, _refused_unlogged = _refused_unlogged, 0
        log.warning(
            "Syslog from %s refused%s: it is not a known host and the host allowlist "
            "is on (Settings, Monitoring). Add it as a host to accept its messages "
            "(%d refused so far%s).",
            source_ip, " (relayed by a probe)" if via == "probe" else "",
            entry["count"],
            f"; {more} refusals of other sources not logged" if more else "",
        )
    except Exception:
        log.debug("Recording a refused syslog source failed", exc_info=True)


_allowlist_logged: Optional[bool] = None   # the state last logged
_listener_ports: Optional[tuple[int, int]] = None  # (udp, tcp) while listening


def _log_allowlist_state() -> None:
    """Log the listener's allowlist state once, and again when it changes.

    Only while the direct listener takes messages for the default tenant:
    otherwise the listener refuses everything anyway and says so itself."""
    global _allowlist_logged
    if _listener_ports is None:
        return
    if not (_listener_mode == "on" or (_listener_mode == "auto"
                                       and _active_tenant_count is not None
                                       and _active_tenant_count <= 1)):
        return
    state = bool(_allowlist_only.get(LISTENER_TENANT_ID, False))
    if state == _allowlist_logged:
        return
    _allowlist_logged = state
    udp_port, tcp_port = _listener_ports
    if state:
        log.info("Syslog host allowlist is on: port %d/%d accepts syslog only from "
                 "known hosts; other sources are refused, counted and listed on the "
                 "logs page.", udp_port, tcp_port)
    else:
        log.warning(
            "Syslog host allowlist is off: every UDP/TCP source on port %d/%d can "
            "inject log entries and trigger host auto-assignment. Turn on 'Host "
            "allowlist' in Settings, Monitoring for production or internet-exposed "
            "deployments.",
            udp_port, tcp_port,
        )


def _listener_source_allowed(source_ip: str) -> bool:
    """The allowlist gate of the direct UDP/TCP listener, with accounting."""
    if _is_allowed_source(source_ip):
        return True
    _count_drop("unknown_source")
    _note_refused(source_ip, LISTENER_TENANT_ID, None, "listener")
    return False


def _prune_refused() -> None:
    """Forget refusals that are old, or whose source is accepted now (host
    added, allowlist switched off). Called after each host cache refresh."""
    cutoff = datetime.utcnow().timestamp() - _REFUSED_KEEP_SECONDS
    for tenant_id, sources in list(_refused.items()):
        for ip, entry in list(sources.items()):
            if (entry["last_seen"].timestamp() < cutoff
                    or _is_allowed_source(ip, tenant_id, entry.get("site_id"))):
                del sources[ip]
        if not sources:
            del _refused[tenant_id]


def refused_sources(tenant_id: int, limit: int = 20) -> dict:
    """Sources of ``tenant_id`` whose syslog the allowlist refused recently,
    most recent first."""
    sources = _refused.get(tenant_id) or OrderedDict()
    rows = [
        {
            "source_ip": ip,
            "count": e["count"],
            "first_seen": e["first_seen"].replace(tzinfo=timezone.utc).isoformat(),
            "last_seen": e["last_seen"].replace(tzinfo=timezone.utc).isoformat(),
            "via": e["via"],
        }
        for ip, e in reversed(sources.items())
    ]
    return {
        "allowlist_only": bool(_allowlist_only.get(tenant_id, False)),
        "total": len(rows),
        "sources": rows[:limit],
    }


_DNS_CONCURRENCY = _env_int("NODEGLOW_SYSLOG_DNS_CONCURRENCY", 16)
_DNS_TIMEOUT = _env_float("NODEGLOW_SYSLOG_DNS_TIMEOUT", 3.0)


async def _resolve_many(names: list[str], resolver) -> dict[str, Optional[str]]:
    """Run a blocking resolver for many names concurrently.

    ``resolver(name)`` runs in the default executor; at most _DNS_CONCURRENCY
    run at once and each is abandoned after _DNS_TIMEOUT. Returns
    {name: result or None}. ``resolver`` may return a str or a tuple whose
    first element is the name (gethostbyaddr).
    """
    loop = asyncio.get_running_loop()
    sem = asyncio.Semaphore(_DNS_CONCURRENCY)

    async def one(name: str):
        async with sem:
            try:
                res = await asyncio.wait_for(
                    loop.run_in_executor(None, resolver, name), timeout=_DNS_TIMEOUT,
                )
            except Exception:
                return name, None
            if isinstance(res, tuple):
                res = res[0] if res else None
            return name, res

    return dict(await asyncio.gather(*(one(n) for n in names)))


def _raw_host(hostname: str) -> str:
    """Hostname/IP part of a PingHost.hostname (URL parts stripped)."""
    raw = hostname
    for prefix in ("https://", "http://"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
    return raw.split("/")[0].split(":")[0]


def _host_site(tenancy, host) -> Optional[int]:
    """The site a host's syslog belongs to: its own, else the tenant's default."""
    if host.site_id is not None:
        return host.site_id
    return tenancy.default_site_id(host.tenant_id)


async def _refresh_host_cache():
    global _host_cache, _host_cache_ts, _allowlist_only, _allowlist_ips
    global _site_host_cache, _site_allowlist_ips, _cross_site_keys, _active_tenant_count
    import time
    now = time.time()
    if now - _host_cache_ts < _HOST_CACHE_TTL and _host_cache:
        return
    try:
        from database import get_setting
        from services.tenancy import backend as _tenancy_backend
        tenancy = _tenancy_backend()
        # One listener serves the installation, so the refresh reads every
        # tenant's hosts (system scope) and files them per tenant and site.
        # (Two statements: system_scope is a plain context manager — inside
        # an ``async with`` it raised, and the cache silently stayed empty.)
        with _system_scope("syslog: host cache"):
            async with AsyncSessionLocal() as db:
                hosts = (await db.execute(select(PingHost))).scalars().all()
                active = set(await tenancy.active_tenant_ids())
                # Stored at once: the listener's gate must not depend on the
                # rest of the refresh (one tenant's failing setting) succeeding.
                _active_tenant_count = len(active)
                tenant_ids = active | {h.tenant_id for h in hosts}
                allowlist_only = {
                    t: (await get_setting(db, "syslog_allowlist_only", "0", tenant_id=t)) == "1"
                    for t in sorted(tenant_ids)
                }
        cache: dict[int, dict[str, int]] = {t: {} for t in tenant_ids}
        site_cache: dict[tuple[int, int], dict[str, int]] = {}
        allowed_ips: dict[int, set[str]] = {t: set() for t in tenant_ids}
        site_allowed: dict[tuple[int, int], set[str]] = {}
        key_sites: dict[tuple[int, str], set] = {}  # (tenant, key) -> sites using it
        raws: list[tuple[int, Optional[int], str, int]] = []

        def _file(tenant_id: int, site_id: Optional[int], key: str, host_id: int) -> None:
            cache[tenant_id][key] = host_id
            key_sites.setdefault((tenant_id, key), set()).add(site_id)
            if site_id is not None:
                site_cache.setdefault((tenant_id, site_id), {})[key] = host_id

        def _allow(tenant_id: int, site_id: Optional[int], ip: str) -> None:
            allowed_ips[tenant_id].add(ip)
            if site_id is not None:
                site_allowed.setdefault((tenant_id, site_id), set()).add(ip)

        for h in hosts:
            site_id = _host_site(tenancy, h)
            _file(h.tenant_id, site_id, h.hostname.lower(), h.id)
            if h.name:
                _file(h.tenant_id, site_id, h.name.lower(), h.id)

            raw = _raw_host(h.hostname)
            _file(h.tenant_id, site_id, raw.lower(), h.id)
            raws.append((h.tenant_id, site_id, raw, h.id))

            # If raw is already an IP, add it directly
            try:
                socket.inet_aton(raw)
                _allow(h.tenant_id, site_id, raw)
            except OSError:
                pass

        # Agents and most syslog daemons send the short name ("ipam") of a
        # host configured by its FQDN ("ipam.example.com"). File the first
        # label as well — unless two of the tenant's hosts share it, or it is
        # already a key of its own.
        shorts: dict[tuple[int, str], set[tuple[Optional[int], int]]] = {}
        for h in hosts:
            for name in (_raw_host(h.hostname), h.name):
                if (not name or "." not in name or any(c in name for c in " /:")
                        or _ip_or_none(name) is not None):
                    continue
                label = name.split(".", 1)[0].lower()
                if label:
                    shorts.setdefault((h.tenant_id, label), set()).add(
                        (_host_site(tenancy, h), h.id)
                    )
        for (tenant_id, label), owners in shorts.items():
            if label in cache[tenant_id] or len({hid for _, hid in owners}) != 1:
                continue
            for site_id, host_id in owners:
                _file(tenant_id, site_id, label, host_id)

        # Forward DNS: resolve hostname to IP (catches FQDNs → IPs). These ran
        # one after another, so a few unresolvable names (each waiting for the
        # resolver timeout) stalled the refresh for minutes. Now concurrent,
        # bounded, and each lookup capped. (Resolved by this installation's
        # resolver; the answer is filed under the host's own tenant and site.)
        resolved = await _resolve_many(
            sorted({raw for _, _, raw, _ in raws}), socket.gethostbyname,
        )
        for tenant_id, site_id, raw, host_id in raws:
            ip = resolved.get(raw)
            if ip:
                _file(tenant_id, site_id, ip, host_id)
                _allow(tenant_id, site_id, ip)

        cross: dict[int, set[str]] = {t: set() for t in tenant_ids}
        for (tenant_id, key), sites in key_sites.items():
            if len(sites) > 1:
                cross[tenant_id].add(key)

        _host_cache = cache
        _site_host_cache = site_cache
        _cross_site_keys = cross
        _allowlist_ips = allowed_ips
        _site_allowlist_ips = site_allowed
        _allowlist_only = allowlist_only
        _host_cache_ts = now
        log.debug("Syslog host cache refreshed: %d hosts in %d tenant(s), %d site(s) "
                  "(allowlist=%s)", len(hosts), len(tenant_ids), len(site_cache), allowlist_only)
        _prune_refused()
        _log_allowlist_state()
    except Exception as e:
        log.warning("Failed to refresh host cache: %s", e)


# Reverse DNS cache for unknown source IPs
_rdns_cache: dict[str, Optional[str]] = {}
_RDNS_CACHE_TTL = 300  # 5 minutes
_RDNS_CACHE_MAX = 5_000  # max cached entries
_rdns_cache_ts: float = 0.0


def _lookup(cache: dict[str, int], source_ip: Optional[str], hostname: Optional[str],
            rdns: bool, accept=None) -> Optional[int]:
    """Match a message against one cache: name, address, reverse-DNS name.
    ``accept(key)`` may veto a key (the tenant-wide fallback of a site)."""
    def hit(key: Optional[str]) -> Optional[int]:
        if not key or key not in cache:
            return None
        if accept is not None and not accept(key):
            return None
        return cache[key]

    found = hit(hostname.lower() if hostname else None)
    if found is None and source_ip:
        found = hit(source_ip)
        if found is None:
            found = hit(source_ip.lower())
    if found is not None or not rdns or not source_ip:
        return found

    # Try reverse DNS on source_ip (cached). The rDNS cache holds what this
    # installation's resolver says about an address — no tenant data; the
    # match against a host is per tenant like everything above.
    rdns_name = _rdns_cache.get(source_ip)
    if rdns_name:
        found = hit(rdns_name.lower())
        # Also try short hostname from FQDN (e.g. "gw.example.com" → "gw")
        if found is None and "." in rdns_name:
            found = hit(rdns_name.split(".")[0].lower())
    return found


def _resolve_host_id(
    source_ip: Optional[str], hostname: Optional[str], tenant_id: int = LISTENER_TENANT_ID,
    site_id: Optional[int] = None, *, rdns: bool = True,
) -> Optional[int]:
    """Try to match source_ip or hostname to a PingHost of ``tenant_id``.

    Only that tenant's hosts are candidates: an address or name another
    customer also uses never resolves to the other customer's host. With a
    ``site_id`` (probe-relayed syslog) the site's hosts come first, the rest
    of the tenant only for keys that cannot belong to another branch
    (``_site_fallback_ok``). ``rdns=False`` skips the reverse-DNS step — the
    installation's resolver knows nothing about a customer's private network.
    """
    if site_id is None:
        return _lookup(_host_cache.get(tenant_id) or {}, source_ip, hostname, rdns)
    found = _lookup(_site_host_cache.get((tenant_id, site_id)) or {}, source_ip, hostname, rdns)
    if found is not None:
        return found
    return _lookup(_host_cache.get(tenant_id) or {}, source_ip, hostname, rdns,
                   accept=lambda key: _site_fallback_ok(key, tenant_id))


def resolve_agent_host_id(
    client_ip: Optional[str], hostname: Optional[str], tenant_id: int, site_id: Optional[int],
) -> Optional[int]:
    """The host an agent's own logs belong to.

    By the agent's name inside its tenant and site first. Failing that, by
    the request's address — but only inside the agent's own site (never the
    tenant-wide fallback, never reverse DNS), and only where that address can
    be the agent's own: a private address (the agent reached us over a LAN
    or VPN), or any address when all of the tenant's hosts live in one site
    (the single-site installation, where this was always the behaviour). A
    public address of a multi-site tenant is the customer's NAT more often
    than not, so it is not used.
    """
    found = _resolve_host_id(None, hostname, tenant_id, site_id, rdns=False)
    if found is not None or not client_ip or site_id is None:
        return found
    ip = _ip_or_none(client_ip)
    if ip is None:
        return None
    if ip.is_global:
        sites = {s for (t, s) in _site_host_cache if t == tenant_id}
        if len(sites) > 1:
            return None
    return _lookup(_site_host_cache.get((tenant_id, site_id)) or {}, client_ip, None, False)


async def _rdns_resolve_loop():
    """Periodically resolve reverse DNS for unknown source IPs."""
    global _rdns_cache, _rdns_cache_ts
    import time
    while True:
        await asyncio.sleep(30)
        now = time.time()
        if now - _rdns_cache_ts < _RDNS_CACHE_TTL:
            continue
        # Evict entire cache periodically to prevent unbounded growth
        if len(_rdns_cache) > _RDNS_CACHE_MAX:
            _rdns_cache.clear()
        _rdns_cache_ts = now
        # Collect unique source IPs from recent buffer entries that had no host_id.
        # Snapshot the shared buffer under the lock — other tasks reassign/mutate it.
        ips_to_resolve = set()
        async with _buffer_lock:
            snapshot = list(_buffer)
        for entry in snapshot:
            # Not for relayed messages: their address is one in the customer's
            # network, which this installation's resolver knows nothing about.
            if entry.get(RELAYED_KEY):
                continue
            if not entry.get("host_id") and entry.get("source_ip"):
                ips_to_resolve.add(entry["source_ip"])
        # Also resolve IPs we haven't seen before (concurrently, bounded)
        todo = sorted(ip for ip in ips_to_resolve if ip not in _rdns_cache)
        if todo:
            _rdns_cache.update(await _resolve_many(todo, socket.gethostbyaddr))


# ── Live tail broadcast ────────────────────────────────────────────────────

# Every subscriber queue is registered with the one tenant it may see; a
# message is only ever put into queues of its own tenant.
_subscribers: list[tuple[int, asyncio.Queue]] = []

# Internal key on a parsed message: the tenant it belongs to. Set by every
# producer (direct listener: LISTENER_TENANT_ID, agent logs: the agent's
# tenant); written to the row's tenant_id column on insert (_clean_rows).
TENANT_KEY = "_tenant_id"
# Internal key: the message was relayed by a probe (phase 10). Its source
# address belongs to the probe's site, not to this installation's network.
RELAYED_KEY = "_relayed"


def subscribe(tenant_id: int) -> asyncio.Queue:
    """Subscribe to the live syslog stream of ``tenant_id``. Returns an asyncio.Queue."""
    if tenant_id is None:
        raise ValueError("subscribe() needs the subscriber's tenant")
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    _subscribers.append((int(tenant_id), q))
    return q


def unsubscribe(q: asyncio.Queue):
    """Unsubscribe from live syslog stream."""
    _subscribers[:] = [(t, sq) for t, sq in _subscribers if sq is not q]


# ── Write buffer ────────────────────────────────────────────────────────────
#
# Messages are appended to _buffer and written to ClickHouse in batches by a
# single flusher task: whenever _BUFFER_SIZE messages are waiting, or every
# _FLUSH_INTERVAL seconds, whichever comes first. The lock only guards the
# list swap — the insert itself runs outside it. It used to be awaited while
# holding the lock, so every receiver stalled for the duration of each
# ClickHouse round trip, in batches of only 100.

_buffer: list[dict] = []
_buffer_lock = asyncio.Lock()
_insert_lock = asyncio.Lock()  # one insert at a time, in order
_BUFFER_SIZE = _env_int("NODEGLOW_SYSLOG_BATCH_SIZE", 1000)
_BUFFER_MAX = _env_int("NODEGLOW_SYSLOG_BUFFER_MAX", 50_000)  # hard cap — drop oldest
_FLUSH_INTERVAL = _env_float("NODEGLOW_SYSLOG_FLUSH_INTERVAL", 1.0)  # seconds
_flush_event: Optional[asyncio.Event] = None  # set while the flusher task runs

# UDP datagrams are parsed in the protocol callback and handed to a bounded
# queue drained by a worker, instead of one unbounded task per datagram — a
# burst could otherwise create hundreds of thousands of pending tasks.
_UDP_QUEUE_MAX = _env_int("NODEGLOW_SYSLOG_UDP_QUEUE", 10_000)
_udp_queue: Optional[asyncio.Queue] = None


def _trim_buffer_locked() -> None:
    """Drop the oldest messages beyond the hard cap. Caller holds the lock."""
    global _buffer
    if len(_buffer) > _BUFFER_MAX:
        dropped = len(_buffer) - _BUFFER_MAX
        _buffer = _buffer[dropped:]
        _count_drop("buffer_overflow", dropped)
        log.warning("Syslog buffer overflow: dropped %d oldest messages", dropped)


async def _enqueue(parsed: dict):
    tenant_id = parsed.get(TENANT_KEY)
    if tenant_id is None:
        # Fail closed: a message nobody attributed to a tenant is neither
        # learned from, shown nor stored.
        log.error("Syslog message without tenant dropped (source %s)", parsed.get("source_ip"))
        _count_drop("no_tenant")
        return
    # Run through intelligence pipeline (template extraction + tagging)
    try:
        from services.log_intelligence import process_message
        enrichment = process_message(
            parsed.get("message", ""), parsed.get("severity"), tenant_id=tenant_id,
        )
        parsed["template_hash"] = enrichment["template_hash"]
        parsed["tags"] = enrichment["tags"]
        parsed["noise_score"] = enrichment["noise_score"]
        parsed["is_new_template"] = enrichment["is_new_template"]
        parsed["extracted_fields"] = enrichment.get("extracted_fields", {})
    except Exception:
        log.debug("Log intelligence enrichment failed", exc_info=True)

    # GeoIP enrichment (resolve external IPs in message to country/city)
    try:
        from services.geoip import enrich_message
        geo = enrich_message(parsed.get("message", ""))
        parsed["geo_country"] = geo["geo_country"]
        parsed["geo_city"] = geo["geo_city"]
    except Exception:
        log.debug("GeoIP enrichment failed", exc_info=True)

    # Ingest time is when we received it, not when the batch happens to flush.
    parsed.setdefault("received_at", datetime.utcnow())

    # Broadcast to the live tail subscribers of this message's tenant only
    for sub_tenant, q in _subscribers[:]:
        if sub_tenant != tenant_id:
            continue
        try:
            q.put_nowait(parsed)
        except asyncio.QueueFull:
            pass
    async with _buffer_lock:
        _buffer.append(parsed)
        _trim_buffer_locked()
        full = len(_buffer) >= _BUFFER_SIZE
    if full:
        if _flush_event is not None:
            _flush_event.set()  # wake the flusher; never wait for ClickHouse here
        else:
            # No flusher running (server not started, e.g. agent log ingest
            # in isolation): write inline, still outside the buffer lock.
            await _flush_buffer()


async def _flush_buffer():
    """Write buffered messages to ClickHouse.

    Takes the whole buffer under the lock, then inserts without holding it, so
    receivers keep appending while the insert is in flight. Inserts are
    serialised by _insert_lock. Must NOT be called with _buffer_lock held.
    """
    global _buffer
    async with _insert_lock:
        async with _buffer_lock:
            if not _buffer:
                return
            batch = _buffer
            _buffer = []
        await _write_batch(batch)


def _clean_rows(batch: list[dict]) -> list[dict]:
    """Insert rows for ClickHouse: the in-process tenant becomes ``tenant_id``.

    A message without a tenant is dropped here — _enqueue already refuses
    them, so this only guards against a producer that bypassed it; a batch
    with such a row would otherwise fail as a whole and be retried forever.
    """
    _transient = {"is_new_template", "severity_label", TENANT_KEY, RELAYED_KEY}
    cleaned = []
    for msg in batch:
        tenant_id = msg.get(TENANT_KEY, msg.get("tenant_id"))
        if tenant_id is None:
            log.error("Syslog message without tenant not stored (source %s)", msg.get("source_ip"))
            _count_drop("no_tenant")
            continue
        row = {k: v for k, v in msg.items() if k not in _transient}
        row["tenant_id"] = int(tenant_id)
        if isinstance(row.get("tags"), list):
            row["tags"] = ",".join(str(t) for t in row["tags"]) if row["tags"] else ""
        row.setdefault("tags", "")
        row.setdefault("template_hash", "")
        row.setdefault("noise_score", 50)
        row.setdefault("received_at", datetime.utcnow())
        _coerce_row_types(row)
        cleaned.append(row)
    return cleaned


def _small_int(value, lo: int, hi: int, default):
    """``value`` as an int in ``lo..hi`` (an int or a string of digits), else
    ``default``. Booleans and fractions are not numbers here."""
    if isinstance(value, str):
        text = value.strip()
        if not re.fullmatch(r"-?[0-9]{1,10}", text):
            return default
        value = int(text)
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return value if lo <= value <= hi else default


def clean_severity(value) -> int:
    """A syslog severity (0..7) from what a sender gave; 6 (info) otherwise."""
    return _small_int(value, 0, 7, 6)


def clean_facility(value) -> Optional[int]:
    """A syslog facility (0..23) from what a sender gave; None otherwise."""
    return _small_int(value, 0, 23, None)


_STRING_COLUMNS = ("source_ip", "hostname", "app_name", "message", "template_hash", "tags",
                   "geo_country", "geo_city")


def _utf8_safe(text: str) -> str:
    """``text`` with every code point UTF-8 cannot encode (a lone surrogate)
    replaced by "?", so the insert can encode it."""
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8", errors="replace").decode("utf-8")


def _coerce_row_types(row: dict) -> None:
    """Fit a row to the column types of ``syslog_messages``, in place:
    numbers in their range, strings as UTF-8-safe strings, a value that fits
    neither replaced by the column's default."""
    row["severity"] = clean_severity(row.get("severity"))
    row["facility"] = clean_facility(row.get("facility"))
    row["noise_score"] = _small_int(row.get("noise_score"), 0, 100, 50)
    row["site_id"] = _small_int(row.get("site_id"), 0, 2**32 - 1, 0)
    row["host_id"] = _small_int(row.get("host_id"), -2**31, 2**31 - 1, None)
    for key in _STRING_COLUMNS:
        value = row.get(key)
        if value is None:
            row[key] = ""
        elif not isinstance(value, str):
            row[key] = str(value) if isinstance(value, (int, float)) else ""
        else:
            row[key] = _utf8_safe(value)
    now = datetime.utcnow()
    for key in ("timestamp", "received_at"):
        if not isinstance(row.get(key), datetime):
            row[key] = now
    fields = row.get("extracted_fields")
    row["extracted_fields"] = (
        {_utf8_safe(str(k)): _utf8_safe(str(v)) for k, v in fields.items() if v is not None}
        if isinstance(fields, dict) else {}
    )


async def _write_batch(batch: list[dict]) -> None:
    global _buffer
    cleaned = _clean_rows(batch)
    try:
        from services.clickhouse_client import insert_batch
        await insert_batch(cleaned)
    except Exception as e:
        log.error("Failed to flush syslog buffer to ClickHouse (%d msgs): %s", len(cleaned), e)
        # Re-prepend the failed batch so the next flush retries it instead of
        # losing it on a transient ClickHouse error. Respect the hard cap by
        # dropping the oldest messages if the combined buffer would overflow.
        async with _buffer_lock:
            _buffer = batch + _buffer
            _trim_buffer_locked()


async def _flush_loop():
    """Flush when a batch is full or every _FLUSH_INTERVAL, whichever first."""
    event = _flush_event
    while True:
        if event is not None:
            try:
                await asyncio.wait_for(event.wait(), timeout=_FLUSH_INTERVAL)
            except asyncio.TimeoutError:
                pass
            event.clear()
        else:
            await asyncio.sleep(_FLUSH_INTERVAL)
        try:
            await _flush_buffer()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.error("Syslog flush loop error", exc_info=True)


async def _udp_worker():
    """Drain the UDP queue into the enrichment + buffer pipeline."""
    queue = _udp_queue
    while True:
        parsed = await queue.get()
        try:
            await _enqueue(parsed)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("Syslog UDP enqueue failed", exc_info=True)
        finally:
            queue.task_done()


# ── UDP socket receive buffer ───────────────────────────────────────────────
# Datagrams that arrive while the receive buffer is full are dropped by the
# kernel before Nodeglow sees them. A larger buffer rides out bursts while the
# event loop is busy (a check round, a ClickHouse flush); the kernel caps the
# request at net.core.rmem_max. 0 keeps the kernel default.
_UDP_RCVBUF = _env_int("NODEGLOW_SYSLOG_UDP_RCVBUF", 4 * 1024 * 1024, minimum=0)
_SOCKET_DROP_POLL_SECONDS = 10
_SOCKET_DROP_WARN_SECONDS = 300
_udp_rcvbuf_granted: Optional[int] = None   # bytes the kernel granted
_udp_socket_inode: Optional[int] = None
_socket_drops_seen = 0                      # kernel counter at the last poll
_socket_drops_total = 0                     # lost since the listener started
_socket_drops_unwarned = 0
_socket_drops_last_at: Optional[float] = None   # time.time() of the last loss
_socket_drops_last_warn: Optional[float] = None   # monotonic; None = never warned
_socket_drop_task = None
_PROC_UDP_FILES = ("/proc/self/net/udp", "/proc/self/net/udp6")


def _make_udp_socket(port: int) -> socket.socket:
    """Bound, non-blocking UDP socket with the receive buffer asked for."""
    global _udp_rcvbuf_granted
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    asked = False
    try:
        if _UDP_RCVBUF:
            try:
                # Above net.core.rmem_max only with CAP_NET_ADMIN; usually refused.
                sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_RCVBUFFORCE", 33), _UDP_RCVBUF)
                asked = True
            except OSError:
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, _UDP_RCVBUF)
                    asked = True
                except OSError as e:
                    log.warning("Syslog UDP: could not set the receive buffer to %d bytes: %s",
                                _UDP_RCVBUF, e)
        sock.bind(("0.0.0.0", port))
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    reported = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
    # Linux doubles a value set with setsockopt for its bookkeeping and reports
    # the doubled figure; the kernel default (rmem_default) is reported as is.
    granted = reported // 2 if asked and os.uname().sysname == "Linux" else reported
    _udp_rcvbuf_granted = granted
    if _UDP_RCVBUF and granted < _UDP_RCVBUF:
        log.warning("Syslog UDP receive buffer: asked for %d bytes, the kernel granted %d "
                    "(capped by net.core.rmem_max). Bursts above that are lost; raise "
                    "net.core.rmem_max on the Docker host for high syslog rates.",
                    _UDP_RCVBUF, granted)
    else:
        log.info("Syslog UDP receive buffer: %d bytes", granted)
    return sock


def _parse_proc_udp_drops(text: str, inode: int) -> Optional[int]:
    """The ``drops`` column of the socket with ``inode`` in /proc/net/udp[6]."""
    for line in text.splitlines()[1:]:
        fields = line.split()
        # sl local rem st tx:rx tr:tm retrnsmt uid timeout inode ref pointer drops
        if len(fields) < 13:
            continue
        try:
            if int(fields[9]) == inode:
                return int(fields[12])
        except ValueError:
            continue
    return None


def _read_socket_drops(inode: int) -> Optional[int]:
    for path in _PROC_UDP_FILES:
        try:
            with open(path) as f:
                drops = _parse_proc_udp_drops(f.read(), inode)
        except OSError:
            continue
        if drops is not None:
            return drops
    return None


def _account_socket_drops(current: int) -> int:
    """Count the increase of the kernel's drop counter; returns the new losses."""
    import time
    global _socket_drops_seen, _socket_drops_total, _socket_drops_unwarned
    global _socket_drops_last_at, _socket_drops_last_warn
    new = current - _socket_drops_seen if current >= _socket_drops_seen else current
    _socket_drops_seen = current
    if new > 0:
        _count_drop("socket_buffer", new)
        _socket_drops_total += new
        _socket_drops_unwarned += new
        _socket_drops_last_at = time.time()
    now = time.monotonic()
    if _socket_drops_unwarned and (_socket_drops_last_warn is None
                                   or now - _socket_drops_last_warn >= _SOCKET_DROP_WARN_SECONDS):
        log.warning("Syslog UDP: %d datagrams lost in the kernel's socket receive buffer "
                    "(%s bytes) before Nodeglow could read them. Raise net.core.rmem_max and "
                    "NODEGLOW_SYSLOG_UDP_RCVBUF, or send over TCP.",
                    _socket_drops_unwarned, _udp_rcvbuf_granted)
        _socket_drops_unwarned = 0
        _socket_drops_last_warn = now
    return new


async def _socket_drop_loop() -> None:
    while True:
        await asyncio.sleep(_SOCKET_DROP_POLL_SECONDS)
        inode = _udp_socket_inode
        if inode is None:
            continue
        try:
            current = _read_socket_drops(inode)
            if current is not None:
                _account_socket_drops(current)
        except Exception:
            log.debug("Reading the syslog UDP drop counter failed", exc_info=True)


def socket_buffer_status() -> dict:
    """Receive buffer and kernel losses of the UDP listener, for System status."""
    import time
    recent = (_socket_drops_last_at is not None
              and time.time() - _socket_drops_last_at < 600)
    return {
        "udp_rcvbuf": _udp_rcvbuf_granted,
        "socket_buffer_drops": _socket_drops_total,
        "socket_buffer_drops_recent": recent,
        "socket_buffer_drop_counted": _udp_socket_inode is not None,
    }


# ── Protocol handlers ───────────────────────────────────────────────────────

class SyslogUDPProtocol(asyncio.DatagramProtocol):
    def datagram_received(self, data: bytes, addr: tuple):
        if len(data) > _MAX_MSG_SIZE:
            return  # drop oversized message
        source_ip = addr[0]
        if not _listener_accepts():
            return
        if not _listener_source_allowed(source_ip):
            return
        if not _syslog_rate_ok(source_ip):
            return
        if not _global_rate_ok():
            return
        try:
            raw = data.decode("utf-8", errors="replace")
        except Exception:
            return
        parsed = parse_syslog(raw, source_ip)
        if not parsed:
            return
        parsed[TENANT_KEY] = LISTENER_TENANT_ID
        parsed["host_id"] = _resolve_host_id(source_ip, parsed.get("hostname"), LISTENER_TENANT_ID)
        parsed["received_at"] = datetime.utcnow()
        queue = _udp_queue
        if queue is None:
            # Not started through start_syslog_server (tests, tooling).
            asyncio.ensure_future(_enqueue(parsed))
            return
        try:
            queue.put_nowait(parsed)
        except asyncio.QueueFull:
            _count_drop("queue_full")


def _enable_keepalive(writer: asyncio.StreamWriter) -> None:
    """Turn on TCP keepalive so a vanished sender frees its connection slot."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        # Linux-only knobs; elsewhere the OS defaults apply.
        for opt, value in (("TCP_KEEPIDLE", _TCP_KEEPALIVE_IDLE),
                           ("TCP_KEEPINTVL", _TCP_KEEPALIVE_INTERVAL),
                           ("TCP_KEEPCNT", _TCP_KEEPALIVE_COUNT)):
            if hasattr(socket, opt):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), value)
    except OSError as exc:
        log.debug("Syslog TCP keepalive not set: %s", exc)


class SyslogTCPHandler:
    """Handle one TCP connection (one message per line)."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer

    async def handle(self):
        global _tcp_connection_count
        addr = self.writer.get_extra_info("peername")
        source_ip = addr[0] if addr else "0.0.0.0"
        if not _listener_accepts() or not _listener_source_allowed(source_ip):
            self.writer.close()
            return
        async with _tcp_count_lock:
            if _tcp_connection_count >= _MAX_TCP_CONNECTIONS:
                log.warning("Syslog TCP connection limit reached (%d), rejecting %s",
                            _MAX_TCP_CONNECTIONS, source_ip)
                self.writer.close()
                return
            _tcp_connection_count += 1
        _enable_keepalive(self.writer)
        try:
            while True:
                if _TCP_IDLE_TIMEOUT:
                    line = await asyncio.wait_for(
                        self.reader.readline(), timeout=_TCP_IDLE_TIMEOUT
                    )
                else:
                    line = await self.reader.readline()
                if not line:
                    break
                if len(line) > _MAX_MSG_SIZE:
                    continue  # drop oversized message
                raw = line.decode("utf-8", errors="replace").strip()
                if not raw:
                    continue
                if not _listener_accepts():
                    break
                if not _syslog_rate_ok(source_ip):
                    continue
                if not _global_rate_ok():
                    continue
                parsed = parse_syslog(raw, source_ip)
                if not parsed:
                    continue
                parsed[TENANT_KEY] = LISTENER_TENANT_ID
                parsed["host_id"] = _resolve_host_id(
                    source_ip, parsed.get("hostname"), LISTENER_TENANT_ID,
                )
                await _enqueue(parsed)
        except (asyncio.TimeoutError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            async with _tcp_count_lock:
                _tcp_connection_count -= 1
            self.writer.close()


# ── Direct listener mode ────────────────────────────────────────────────────
#
# NODEGLOW_SYSLOG_LISTENER decides whether the backend's own UDP/TCP listener
# runs (spec "Syslog ingestion", owner decision 3: SaaS syslog is probe-only):
#
#   auto (default)  listen; accept messages while the installation has one
#                   active tenant (every core install) — everything lands in
#                   the default tenant as before. Once a second tenant exists
#                   the listener stops accepting (it cannot tell whose a
#                   datagram is) and says so; syslog then goes through probes.
#   on              always accept, into the default tenant (an on-prem
#                   operator who wants the listener for tenant 1 anyway).
#   off             do not bind the port at all (SaaS). Agent logs and
#                   probe-relayed syslog keep working: the write pipeline
#                   runs either way.

LISTENER_MODES = ("auto", "on", "off")
_listener_mode: str = "auto"
_listener_refused_logged: float = -1e9
_LISTENER_REFUSED_LOG_INTERVAL = 300.0  # seconds between two warnings


def listener_mode_from_env() -> str:
    """The configured listener mode (``NODEGLOW_SYSLOG_LISTENER``)."""
    raw = (os.environ.get("NODEGLOW_SYSLOG_LISTENER") or "auto").strip().lower()
    aliases = {"1": "on", "true": "on", "yes": "on", "0": "off", "false": "off", "no": "off"}
    mode = aliases.get(raw, raw)
    if mode not in LISTENER_MODES:
        log.error("NODEGLOW_SYSLOG_LISTENER=%r is not one of %s; using 'auto'",
                  raw, "/".join(LISTENER_MODES))
        return "auto"
    return mode


def _listener_accepts() -> bool:
    """Whether the direct listener takes a message now (see the modes above)."""
    global _listener_refused_logged
    if _listener_mode == "on":
        return True
    if (_listener_mode == "auto" and _active_tenant_count is not None
            and _active_tenant_count <= 1):
        return True
    _count_drop("listener_disabled")
    import time
    now = time.monotonic()
    if now - _listener_refused_logged >= _LISTENER_REFUSED_LOG_INTERVAL:
        _listener_refused_logged = now
        log.warning(
            "Direct syslog listener refuses messages: %s. Send syslog through a "
            "probe with the syslog relay instead (see OPERATIONS.md, 'Probe syslog relay').",
            "NODEGLOW_SYSLOG_LISTENER=off" if _listener_mode != "auto"
            else "the tenant count is not known yet (host cache refresh failing)"
            if _active_tenant_count is None
            else "the installation has more than one tenant",
        )
    return False


# ── Probe syslog relay (phase 10) ───────────────────────────────────────────
#
# A probe listens for syslog inside the customer network and forwards the raw
# lines over its agent token (POST /api/agent/logs, entries with ``raw``).
# Tenant and site come from the probe — never from the message — and the
# device's address travels per entry. Nothing here guesses a tenant.

RELAY_MAX_ENTRIES = 500          # per request, like the agent's own logs
_RELAY_MAX_FUTURE = 300          # seconds an agent's or probe's clock may run ahead
_RELAY_MAX_AGE = 7 * 24 * 3600   # older agent/probe times are clamped to "now"


def parse_agent_time(value) -> Optional[datetime]:
    """A timestamp an agent or probe sent (ISO 8601: ``Z``, an offset or
    none, any fraction) as naive UTC, unchecked; None when absent or
    unparsable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if ts.tzinfo is not None:
            ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError):
        return None
    return ts


def agent_time(value, now: datetime, offset_seconds: float = 0.0) -> datetime:
    """A timestamp an agent or probe sent, as naive UTC (see
    ``parse_agent_time``), less ``offset_seconds`` (how far the sender's clock
    is ahead, see ``services.agent_clock``); ``now`` when absent, unparsable
    or absurd — more than ``_RELAY_MAX_FUTURE`` ahead or ``_RELAY_MAX_AGE``
    behind, so a wrong agent clock cannot place a line outside retention."""
    ts = parse_agent_time(value) if not isinstance(value, datetime) else value
    if ts is None:
        return now
    if offset_seconds:
        try:
            ts = ts - timedelta(seconds=offset_seconds)
        except OverflowError:
            return now
    delta = (ts - now).total_seconds()
    if delta > _RELAY_MAX_FUTURE or -delta > _RELAY_MAX_AGE:
        return now
    return ts


def parse_relayed_entry(
    entry: dict, *, tenant_id: int, site_id: Optional[int], now: Optional[datetime] = None,
) -> tuple[Optional[dict], Optional[str]]:
    """One probe-relayed syslog line → a parsed message of the probe's tenant
    and site, or ``(None, reason)`` when it must be dropped.

    ``tenant_id`` / ``site_id`` are the probe's; the entry cannot change them.
    """
    now = now or datetime.utcnow()
    raw = entry.get("raw")
    if not isinstance(raw, str):
        return None, "relay_invalid"
    ip = _ip_or_none(entry.get("source_ip"))
    if ip is None:
        return None, "relay_invalid"
    source_ip = str(ip)
    if len(raw.encode("utf-8", errors="replace")) > _MAX_MSG_SIZE:
        return None, "relay_oversized"
    if not _is_allowed_source(source_ip, tenant_id, site_id):
        _note_refused(source_ip, tenant_id, site_id, "probe")
        return None, "relay_not_allowed"
    parsed = parse_syslog(raw, source_ip)
    if not parsed:
        return None, "relay_empty"
    parsed["received_at"] = agent_time(entry.get("received_at"), now)
    parsed["host_id"] = _resolve_host_id(
        source_ip, parsed.get("hostname"), tenant_id, site_id, rdns=False,
    )
    parsed["site_id"] = site_id or 0
    parsed[TENANT_KEY] = tenant_id
    parsed[RELAYED_KEY] = True
    return parsed, None


# ── Server lifecycle ────────────────────────────────────────────────────────

_udp_transport = None
_tcp_server = None
_flush_task = None
_cache_task = None
_rdns_task = None
_udp_task = None


async def _cache_refresh_loop():
    """Periodically refresh the host cache."""
    while True:
        await _refresh_host_cache()
        await asyncio.sleep(_HOST_CACHE_TTL)


async def start_syslog_server(udp_port: int = 1514, tcp_port: int = 1514,
                              mode: Optional[str] = None):
    """Start the write pipeline and, unless the mode is ``off``, the UDP + TCP
    listeners. ``mode`` defaults to ``NODEGLOW_SYSLOG_LISTENER``."""
    # _rdns_task used to be assigned without being declared global, so
    # stop_syslog_server never saw (or cancelled) the rDNS loop.
    global _udp_transport, _tcp_server, _flush_task, _cache_task, _rdns_task
    global _udp_task, _udp_queue, _flush_event, _listener_mode, _listener_ports

    loop = asyncio.get_running_loop()
    _listener_mode = mode if mode in LISTENER_MODES else listener_mode_from_env()
    listen = _listener_mode != "off"

    # Initial host cache load (also populates _allowlist_only from DB setting).
    await _refresh_host_cache()

    if not listen:
        log.info("Direct syslog listener disabled (NODEGLOW_SYSLOG_LISTENER=off): "
                 "syslog only through agents and probe relays")
    elif _listener_mode == "auto" and _active_tenant_count is None:
        log.warning("Direct syslog listener on port %d/%d refuses messages until "
                    "the tenant count is known (host cache refresh failed).",
                    udp_port, tcp_port)
    elif _listener_mode == "auto" and _active_tenant_count > 1:
        log.warning("Direct syslog listener on port %d/%d refuses messages: the "
                    "installation has %d tenants. Use probe syslog relays, or set "
                    "NODEGLOW_SYSLOG_LISTENER=off (or =on for the default tenant).",
                    udp_port, tcp_port, _active_tenant_count)

    # Load log intelligence template cache
    try:
        from services.log_intelligence import load_template_cache
        # The direct listener feeds the default tenant (single-tenant
        # behaviour, see the spec's "Syslog ingestion"); so does the cache.
        with _tenant_scope(LISTENER_TENANT_ID):
            async with AsyncSessionLocal() as db:
                await load_template_cache(db)
    except Exception as e:
        log.warning("Failed to load template cache: %s", e)

    # Pipeline primitives first, so no datagram arrives before they exist.
    _flush_event = asyncio.Event()
    _udp_queue = asyncio.Queue(maxsize=_UDP_QUEUE_MAX)
    _flush_task = asyncio.create_task(_flush_loop())
    _udp_task = asyncio.create_task(_udp_worker())

    if listen:
        # UDP
        udp_sock = _make_udp_socket(udp_port)
        _udp_transport, _ = await loop.create_datagram_endpoint(
            SyslogUDPProtocol, sock=udp_sock
        )
        log.info("Syslog UDP listening on port %d", udp_port)
        _start_socket_drop_counter(udp_sock)

        # TCP
        async def _tcp_client_connected(reader, writer):
            handler = SyslogTCPHandler(reader, writer)
            await handler.handle()

        _tcp_server = await asyncio.start_server(
            _tcp_client_connected, "0.0.0.0", tcp_port
        )
        log.info("Syslog TCP listening on port %d", tcp_port)

    # The allowlist state as the listener applies it; logged again whenever a
    # cache refresh sees it change (the setup wizard turns it on later).
    _listener_ports = (udp_port, tcp_port)
    _log_allowlist_state()

    # Background tasks
    _cache_task = asyncio.create_task(_cache_refresh_loop())
    _rdns_task = asyncio.create_task(_rdns_resolve_loop())


def _start_socket_drop_counter(sock: socket.socket) -> None:
    global _udp_socket_inode, _socket_drops_seen, _socket_drop_task
    try:
        inode = os.fstat(sock.fileno()).st_ino
    except OSError:
        inode = None
    start = _read_socket_drops(inode) if inode is not None else None
    if start is None:
        log.warning("Syslog UDP: the kernel's drop counter cannot be read (/proc/net/udp); "
                    "datagrams lost in the socket buffer are not counted.")
        _udp_socket_inode = None
        return
    _udp_socket_inode = inode
    _socket_drops_seen = start
    _socket_drop_task = asyncio.create_task(_socket_drop_loop())


async def stop_syslog_server():
    """Stop syslog listeners and flush remaining buffer."""
    global _udp_transport, _tcp_server, _flush_task, _cache_task, _rdns_task
    global _udp_task, _udp_queue, _flush_event, _socket_drop_task, _udp_socket_inode
    global _listener_ports

    _listener_ports = None
    if _udp_transport:
        _udp_transport.close()
        _udp_transport = None
    if _tcp_server:
        _tcp_server.close()
        await _tcp_server.wait_closed()
        _tcp_server = None
    for task in (_flush_task, _cache_task, _rdns_task, _udp_task, _socket_drop_task):
        if task:
            task.cancel()
    _socket_drop_task = None
    _udp_socket_inode = None

    # Messages still queued from UDP go into the buffer before the last flush.
    queue, _udp_queue = _udp_queue, None
    _flush_event = None
    if queue is not None:
        while not queue.empty():
            try:
                await _enqueue(queue.get_nowait())
            except Exception:
                log.debug("Dropping queued syslog message on shutdown", exc_info=True)

    # Final flush
    await _flush_buffer()

    log.info("Syslog server stopped")
