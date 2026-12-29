"""Shared SSRF guards for outbound connections.

Nodeglow monitors LANs, so RFC1918 / ULA private ranges are deliberately
ALLOWED: the devices, integrations and webhook receivers it talks to live
there. What is blocked is what no legitimate target ever is — loopback,
link-local, ``0.0.0.0``, multicast, cloud metadata endpoints and our own
compose services (whose addresses are RFC1918 like any LAN host, so only the
name gives them away).

Two layers:

* :func:`validate_host` / :func:`is_safe_url` — checked when a target is
  saved and again right before a request (literal + DNS resolution).
* :class:`GuardedAsyncTransport` / :func:`safe_async_client` — re-checks the
  address at *connect time* and connects to exactly the IP it checked, so a
  name rebound between validation and use (DNS rebinding) or a redirect to an
  internal address still cannot reach a blocked target. TLS SNI and
  certificate verification keep using the hostname from the URL.

``public_only`` (both layers) tightens the rule for targets a stranger may
choose on a shared installation, such as the identity provider of another
customer's tenant: then every address that is not globally routable is
refused too, RFC1918 and ULA included.
"""
from __future__ import annotations

import asyncio
import errno
import ipaddress
import logging
import socket
import ssl
from typing import Any, Iterable
from urllib.parse import urlparse

import httpcore
import httpx

logger = logging.getLogger(__name__)

METADATA_IPS = frozenset({
    ipaddress.ip_address("169.254.169.254"),  # AWS / GCP / OpenStack metadata
    ipaddress.ip_address("168.63.129.16"),    # Azure wireserver
    ipaddress.ip_address("100.100.100.200"),  # Alibaba Cloud metadata
    ipaddress.ip_address("fd00:ec2::254"),    # AWS IMDS over IPv6
})
METADATA_HOSTS = frozenset({
    "metadata.google.internal", "metadata", "instance-data",
    "metadata.internal", "kubernetes.default.svc", "kubernetes.default",
})
# Our own compose services (docker-compose.yml service + container names).
INTERNAL_HOSTS = frozenset({
    "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback",
    "db", "postgres", "clickhouse", "nodeglow-ch", "updater", "nodeglow-updater",
    "nodeglow", "frontend", "nodeglow-frontend",
})
_ZERO_NET = ipaddress.ip_network("0.0.0.0/8")  # "this host" on Linux

# IPv6 ranges that carry an IPv4 address in their last 32 bits. Python calls
# several of them global, but behind DNS64/NAT64 (or a translator) a
# connection to them reaches the embedded IPv4 host: 64:ff9b::a9fe:a9fe is
# the metadata service. Such an address is judged by its IPv4 address too.
_EMBEDS_IPV4_LAST32 = (
    ipaddress.ip_network("64:ff9b::/96"),     # NAT64 well-known prefix (RFC 6052)
    ipaddress.ip_network("64:ff9b:1::/48"),   # NAT64 local-use prefix (RFC 8215)
    ipaddress.ip_network("::/96"),            # IPv4-compatible (deprecated)
    ipaddress.ip_network("::ffff:0:0:0/96"),  # IPv4-translated (SIIT, RFC 2765)
)
_NAT64_LOCAL = _EMBEDS_IPV4_LAST32[1]


def embedded_ipv4(addr) -> list:
    """IPv4 addresses an IPv6 address carries (NAT64, IPv4-compatible,
    IPv4-translated, 6to4, Teredo), else ``[]``. Mapped addresses
    (``::ffff:a.b.c.d``) are unwrapped by :func:`blocked_ip_reason` itself."""
    if addr.version != 6:
        return []
    out = []
    packed = int(addr)
    if any(addr in net for net in _EMBEDS_IPV4_LAST32):
        out.append(ipaddress.IPv4Address(packed & 0xFFFFFFFF))
    if addr in _NAT64_LOCAL:
        # A /48 NAT64 prefix places the IPv4 address in bits 48-63 and 72-87
        # (RFC 6052, section 2.2); which prefix length an operator uses inside
        # 64:ff9b:1::/48 is unknown, so both layouts are judged.
        high = (packed >> 64) & 0xFFFF
        low = (packed >> 40) & 0xFFFF
        out.append(ipaddress.IPv4Address((high << 16) | low))
    if addr.sixtofour is not None:
        out.append(addr.sixtofour)
    if addr.teredo is not None:
        out.append(addr.teredo[1])
    return out


class UnsafeTargetError(httpx.ConnectError):
    """Raised by the guarded transport when a connection target is blocked.

    Subclasses ``httpx.ConnectError`` so callers that already handle
    connection failures treat it the same way.
    """


def extract_host(value: str) -> str:
    """Hostname (or IP literal) from a URL, host:port, [v6]:port or bare host."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:  # bare IPv6 literal ("fe80::1") — urlparse would read it as host:port
        return str(ipaddress.ip_address(raw.split("%", 1)[0]))
    except ValueError:
        pass
    if "://" not in raw:
        raw = "//" + raw
    try:
        host = urlparse(raw).hostname or ""
    except ValueError:  # malformed [v6 literal
        host = ""
    return host.strip().rstrip(".").lower()


def blocked_ip_reason(addr, *, public_only: bool = False) -> str | None:
    """Why an address must not be an outbound target, or None if allowed.

    ``public_only``: also refuse every address that is not globally routable
    (private networks, shared address space, documentation ranges)."""
    if getattr(addr, "ipv4_mapped", None) is not None:
        addr = addr.ipv4_mapped
    if addr in METADATA_IPS:
        return "Cloud metadata endpoints are not allowed"
    if addr.is_loopback:
        return "Loopback addresses are not allowed"
    if addr.is_unspecified or (addr.version == 4 and addr in _ZERO_NET):
        return "Unspecified addresses (0.0.0.0) are not allowed"
    if addr.is_link_local:
        return "Link-local addresses are not allowed (cloud metadata risk)"
    if addr.is_multicast:
        return "Multicast addresses are not allowed"
    if public_only and not addr.is_global:
        return "Only public addresses are allowed for this target"
    for inner in embedded_ipv4(addr):
        if reason := blocked_ip_reason(inner, public_only=public_only):
            return f"{reason} ({inner} is embedded in {addr})"
    return None


def blocked_name_reason(host: str) -> str | None:
    """Reason a *name* (not an address) is blocked, or None."""
    host = host.strip().rstrip(".").lower()
    if host in INTERNAL_HOSTS:
        return "Internal service names are not allowed"
    if host in METADATA_HOSTS:
        return "Cloud metadata endpoints are not allowed"
    return None


def _parse_ip(value: str):
    try:
        return ipaddress.ip_address(str(value).split("%", 1)[0])
    except ValueError:
        return None


def resolve_all(host: str) -> list:
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return []
    out = []
    for info in infos:
        addr = _parse_ip(info[4][0])
        if addr is not None:
            out.append(addr)
    return out


def validate_host(value: str, resolve: bool = True, *, public_only: bool = False) -> str | None:
    """Validate a host/URL value against SSRF. Returns an error or None.

    A name that does not resolve is allowed: the device may simply be offline,
    and an unresolvable target reaches nothing. Rebinding after this check is
    caught by :class:`GuardedAsyncTransport`, not here.

    Synchronous and may block on DNS — use :func:`validate_host_async` from
    async code.
    """
    if not value:
        return None
    host = extract_host(str(value))
    if not host:
        return None
    if reason := blocked_name_reason(host):
        return reason
    literal = _parse_ip(host)
    if literal is not None:
        return blocked_ip_reason(literal, public_only=public_only)
    if resolve:
        for addr in resolve_all(host):
            reason = blocked_ip_reason(addr, public_only=public_only)
            if reason:
                return f"{reason} ({host} resolves to {addr})"
    return None


async def validate_host_async(value: str, *, public_only: bool = False) -> str | None:
    return await asyncio.to_thread(validate_host, value, public_only=public_only)


def url_error(url: str, resolve: bool = True) -> str | None:
    """Like :func:`validate_host` for a full URL; also requires http(s)."""
    try:
        parsed = urlparse(str(url or ""))
    except ValueError:
        return "Malformed URL"
    if parsed.scheme not in ("http", "https"):
        return "Only http:// and https:// URLs are allowed"
    try:
        hostname = parsed.hostname
    except ValueError:
        hostname = None
    if not hostname:
        return "URL has no host"
    return validate_host(url, resolve=resolve)


def is_safe_url(url: str, resolve: bool = True) -> bool:
    try:
        return url_error(url, resolve=resolve) is None
    except Exception:  # never let a malformed value pass by raising
        return False


# ── Connect-time guard ──────────────────────────────────────────────────────


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """Network backend that resolves, checks, then connects to the checked IP.

    httpcore passes the URL host to ``connect_tcp``; TLS is started afterwards
    with ``server_hostname`` taken from the request URL, so connecting to the
    IP literal keeps SNI and hostname verification intact.
    """

    def __init__(self, inner: httpcore.AsyncNetworkBackend, *, public_only: bool = False):
        self._inner = inner
        self._public_only = public_only

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                          local_address: str | None = None,
                          socket_options: Iterable[Any] | None = None):
        addrs = await _checked_addresses(host, port, public_only=self._public_only)
        last_exc: Exception | None = None
        for addr in addrs:
            try:
                return await self._inner.connect_tcp(
                    str(addr), port, timeout=timeout,
                    local_address=local_address, socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise httpcore.ConnectError(f"Could not resolve {host}")

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("Unix sockets are not allowed for outbound requests")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


async def _checked_addresses(host: str, port: int, *, public_only: bool = False) -> list:
    name = host.strip().strip("[]")
    if reason := blocked_name_reason(name):
        raise httpcore.ConnectError(f"Blocked outbound connection to {host}: {reason}")
    literal = _parse_ip(name)
    if literal is not None:
        addrs = [literal]
    else:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(name, port, proto=socket.IPPROTO_TCP)
        except (socket.gaierror, UnicodeError, OSError) as exc:
            raise httpcore.ConnectError(f"Could not resolve {host}: {exc}") from exc
        addrs = []
        for info in infos:
            addr = _parse_ip(info[4][0])
            if addr is not None and addr not in addrs:
                addrs.append(addr)
    # Any blocked answer refuses the whole name: an attacker controlling DNS
    # could otherwise mix a public and an internal address.
    for addr in addrs:
        if reason := blocked_ip_reason(addr, public_only=public_only):
            raise httpcore.ConnectError(
                f"Blocked outbound connection to {host} ({addr}): {reason}"
            )
    return addrs


async def checked_addresses(host: str, port: int, *, public_only: bool = False) -> list:
    """The addresses of ``host`` a non-HTTP client may connect to, after the
    same checks the guarded HTTP client applies (raises ``httpcore.ConnectError``
    for a blocked or unresolvable name). Connect to these, not to the name."""
    return await _checked_addresses(host, port, public_only=public_only)


class GuardedAsyncTransport(httpx.AsyncHTTPTransport):
    """``httpx.AsyncHTTPTransport`` that applies the SSRF guard on connect.

    Every new TCP connection — including the ones for redirect hops — goes
    through :class:`_GuardedBackend`. Requests routed through an environment
    proxy (``HTTP(S)_PROXY``) use httpx's proxy transport instead and are
    governed by the proxy; the pre-request URL check still applies to them.
    """

    def __init__(self, *, public_only: bool = False, **kwargs: Any) -> None:
        kwargs.pop("proxy", None)
        kwargs.pop("uds", None)
        super().__init__(**kwargs)
        pool = self._pool
        if not hasattr(pool, "_network_backend"):  # httpcore internals changed
            raise RuntimeError("httpcore pool has no _network_backend; SSRF guard unavailable")
        pool._network_backend = _GuardedBackend(pool._network_backend, public_only=public_only)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await super().handle_async_request(request)
        except httpx.ConnectError as exc:
            if "Blocked outbound connection" in str(exc):
                raise UnsafeTargetError(str(exc), request=request) from exc
            raise


_TRANSPORT_KWARGS = ("verify", "cert", "http1", "http2", "limits", "retries",
                     "trust_env", "local_address", "socket_options")


def safe_async_client(*, public_only: bool = False, **kwargs: Any) -> httpx.AsyncClient:
    """Drop-in for ``httpx.AsyncClient(...)`` with the connect-time SSRF guard.

    Transport-level options (``verify``, ``cert``, ``http2``, …) are handed to
    the guarded transport, because httpx ignores them on the client when an
    explicit transport is given. ``public_only``: see the module docstring.
    """
    if "transport" in kwargs:
        raise TypeError("safe_async_client builds its own transport")
    transport_kwargs = {k: kwargs.pop(k) for k in _TRANSPORT_KWARGS if k in kwargs}
    if "trust_env" in transport_kwargs:
        kwargs["trust_env"] = transport_kwargs["trust_env"]
    kwargs.setdefault("follow_redirects", False)
    return httpx.AsyncClient(
        transport=GuardedAsyncTransport(public_only=public_only, **transport_kwargs), **kwargs)


# ── Describing connection failures ──────────────────────────────────────────
#
# httpx reports a certificate that is not trusted, a name that does not
# resolve and a refused port all as ``ConnectError``; the real cause is further
# down the exception chain (``__cause__``/``__context__``). Callers that hide
# the exception text (it can carry a URL with a token) used to name only the
# class, so every one of these read as "no connection", and operators checked
# the address and the firewall instead of the certificate or the DNS name.
# These texts never contain the request URL or the exception text itself, only
# OpenSSL's verification reason, which names the certificate problem. They
# live here because the probe's collector pack ships this module.

NAME_DOES_NOT_RESOLVE = "name does not resolve"
NAME_LOOKUP_FAILED = "name lookup failed (DNS server not answering)"


def _chain(exc: BaseException | None):
    seen: set[int] = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        yield cur
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__


def cert_failure(exc: BaseException | None) -> ssl.SSLCertVerificationError | None:
    """The certificate verification error behind an exception, if any."""
    return next((e for e in _chain(exc) if isinstance(e, ssl.SSLCertVerificationError)), None)


def cert_reason(err: ssl.SSLCertVerificationError) -> str:
    """OpenSSL's reason ("self-signed certificate", "Hostname mismatch, ..."),
    never the URL."""
    return str(err.verify_message or "not trusted")[:160]


def resolution_failure(exc: BaseException | None) -> str | None:
    """``NAME_DOES_NOT_RESOLVE`` or ``NAME_LOOKUP_FAILED`` when the exception
    comes from resolving the host name, else None."""
    for e in _chain(exc):
        if isinstance(e, socket.gaierror):
            # EAI_AGAIN: the DNS server did not answer, the name may well exist.
            temporary = e.errno == getattr(socket, "EAI_AGAIN", None)
            return NAME_LOOKUP_FAILED if temporary else NAME_DOES_NOT_RESOLVE
        # The SSRF guard (utils.net_safety) raises this when getaddrinfo
        # returns no address at all.
        if type(e).__name__ == "ConnectError" and str(e).startswith("Could not resolve "):
            return NAME_DOES_NOT_RESOLVE
    return None


def connection_reason(exc: BaseException | None) -> str | None:
    """A short, URL-free reason for a failed connection, or None if the
    exception chain says nothing more specific than its class name."""
    bad_cert = cert_failure(exc)
    if bad_cert is not None:
        return f"TLS certificate verify failed ({cert_reason(bad_cert)})"
    name = resolution_failure(exc)
    if name is not None:
        return name
    for e in _chain(exc):
        if isinstance(e, ConnectionRefusedError) or (
                isinstance(e, OSError) and e.errno == errno.ECONNREFUSED):
            return "connection refused"
        if isinstance(e, OSError) and e.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH):
            return "host unreachable"
    return None
