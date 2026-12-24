"""Nginx Proxy Manager integration – proxy hosts, SSL certificates & redirections."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import httpx

from utils.net_safety import safe_async_client

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField, Threshold

log = logging.getLogger(__name__)


# ── API Client ────────────────────────────────────────────────────────────────


class NpmError(Exception):
    """A failure with a message meant for the operator."""


# API path → what NPM calls the permission in Users → Permissions.
SECTIONS = {
    "nginx/proxy-hosts": "Proxy Hosts",
    "nginx/redirection-hosts": "Redirection Hosts",
    "nginx/streams": "Streams",
    "nginx/dead-hosts": "404 Hosts",
    "nginx/certificates": "Certificates",
}


def _npm_message(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("error", {}).get("message") or "")
    except (ValueError, AttributeError):
        return ""


class NpmAPI:
    def __init__(self, host: str, email: str, password: str, verify_ssl: bool = True):
        self.base = host.rstrip("/")
        self.email = email
        self.password = password
        self.verify_ssl = verify_ssl
        self.token: str | None = None

    async def _auth(self, client: httpx.AsyncClient) -> None:
        resp = await client.post(
            f"{self.base}/api/tokens",
            json={"identity": self.email, "secret": self.password},
        )
        if resp.status_code in (400, 401, 403):
            # NPM answers a wrong email or password with 400 "Invalid email or
            # password"; the answer is the same for an unknown email.
            reason = _npm_message(resp) or f"HTTP {resp.status_code}"
            raise NpmError(
                f"Nginx Proxy Manager did not accept the login ({reason}). Check the email "
                "and password of the NPM user in this integration's settings."
            )
        resp.raise_for_status()
        data = resp.json()
        if data.get("requires_2fa"):
            raise NpmError(
                "This NPM user has two-factor authentication turned on, which Nodeglow cannot "
                "answer. Create a separate NPM user for Nodeglow without 2FA: View permission "
                "on all items is enough."
            )
        self.token = data.get("token")
        if not self.token:
            raise NpmError("Nginx Proxy Manager answered the login without a token.")

    async def _get(self, client: httpx.AsyncClient, path: str) -> list | dict:
        if not self.token:
            await self._auth(client)
        resp = await client.get(
            f"{self.base}/api/{path}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        resp.raise_for_status()
        return resp.json()

    async def fetch_all(self) -> dict:
        async with safe_async_client(
            verify=self.verify_ssl, timeout=15.0, follow_redirects=True,
        ) as client:
            await self._auth(client)

            results: dict[str, list] = {}
            denied: list[str] = []
            for path, section in SECTIONS.items():
                try:
                    results[path] = await self._get(client, path)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 403:
                        raise
                    denied.append(section)
            if denied:
                raise NpmError(
                    f"The NPM user may not view: {', '.join(denied)}. Give it at least View "
                    "permission on these items in Nginx Proxy Manager (Users → Permissions), "
                    "or use an administrator."
                )
            return _parse(*(results[path] for path in SECTIONS))

    async def health_check(self) -> bool:
        try:
            async with safe_async_client(
                verify=self.verify_ssl, timeout=10.0, follow_redirects=True,
            ) as client:
                await self._auth(client)
                return True
        except Exception:
            return False


# ── Parser ────────────────────────────────────────────────────────────────────


def _expiry(date_str: str | None) -> datetime | None:
    if not date_str:
        return None
    try:
        # NPM returns "2026-06-24 07:09:37" in UTC (no T, no timezone)
        cleaned = date_str.replace("Z", "").replace("T", " ").strip()
        return datetime.strptime(cleaned, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError, AttributeError):
        log.debug("unparseable NPM certificate date %r", date_str)
        return None


def _config_state(item: dict) -> tuple[bool, str]:
    """(online, error) of an enabled NPM host or stream.

    NPM tests the nginx configuration after every change. A host whose
    configuration fails the test is not served; NPM marks it "Offline" and
    keeps the nginx error in ``meta``.
    """
    meta = item.get("meta") or {}
    if meta.get("nginx_online") is False:
        err = str(meta.get("nginx_err") or "").strip()
        return False, err.splitlines()[0] if err else "nginx configuration test failed"
    return True, ""


def _online(item: dict) -> dict:
    enabled = item.get("enabled", 1) == 1
    ok, err = _config_state(item) if enabled else (True, "")
    return {"online": enabled and ok, "config_error": err}


def _parse(
    proxy_hosts: list,
    redir_hosts: list,
    streams: list,
    dead_hosts: list,
    certs: list,
) -> dict:
    now = datetime.now(timezone.utc)

    # ── Proxy hosts ──
    proxies = []
    online_count = 0
    offline_count = 0
    error_count = 0
    ssl_count = 0

    for h in proxy_hosts:
        domain_names = h.get("domain_names", [])
        enabled = h.get("enabled", 1) == 1
        ssl_forced = bool(h.get("ssl_forced", 0))
        cert_id = h.get("certificate_id", 0)
        forward_host = h.get("forward_host", "")
        forward_port = h.get("forward_port", "")
        forward_scheme = h.get("forward_scheme", "http")

        config_ok, config_error = _config_state(h) if enabled else (True, "")
        if enabled:
            online_count += 1
            if not config_ok:
                error_count += 1
        else:
            offline_count += 1

        if cert_id and cert_id > 0:
            ssl_count += 1

        # Access list info
        access_list_id = h.get("access_list_id", 0)

        proxies.append({
            "id": h.get("id"),
            "domains": domain_names,
            "domain_primary": domain_names[0] if domain_names else "",
            "enabled": enabled,
            "ssl_forced": ssl_forced,
            "certificate_id": cert_id,
            "forward": f"{forward_scheme}://{forward_host}:{forward_port}",
            "has_access_list": access_list_id > 0,
            "advanced_config": bool((h.get("advanced_config") or "").strip()),
            "online": enabled and config_ok,
            "config_error": config_error,
        })

    # ── Certificates ──
    cert_list = []
    expiring_soon = 0
    expired = 0

    for c in certs:
        provider = c.get("provider", "other")
        nice_name = c.get("nice_name", "")
        domains = c.get("domain_names", [])
        expires_on = c.get("expires_on")
        exp = _expiry(expires_on)
        # Whole days left, rounded down: 0 = valid for less than a day.
        days_left = max(0, (exp - now).days) if exp else None
        is_expired = exp is not None and exp <= now

        if is_expired:
            expired += 1
        elif days_left is not None and days_left <= 14:
            expiring_soon += 1

        cert_list.append({
            "id": c.get("id"),
            "nice_name": nice_name,
            "provider": provider,
            # NPM renews the certificates it issued itself (Let's Encrypt) on
            # its own, hourly, once fewer than 30 days are left. Uploaded
            # ("other") certificates are renewed by nobody but their owner.
            "auto_renew": provider == "letsencrypt",
            "domains": domains,
            "expires_on": expires_on,
            "days_left": days_left,
            "expired": is_expired,
        })

    # Sort by expiry (soonest first)
    cert_list.sort(key=lambda c: c["days_left"] if c["days_left"] is not None else 9999)

    # ── Redirections ──
    redirs = []
    for r in redir_hosts:
        redirs.append({
            "id": r.get("id"),
            "domains": r.get("domain_names", []),
            "forward_url": r.get("forward_domain_name", ""),
            "forward_scheme": r.get("forward_scheme", ""),
            "forward_code": r.get("forward_http_code", 302),
            "enabled": r.get("enabled", 1) == 1,
            **_online(r),
            "preserve_path": bool(r.get("preserve_path", 0)),
        })

    # ── Streams ──
    stream_list = []
    for s in streams:
        stream_list.append({
            "id": s.get("id"),
            "incoming_port": s.get("incoming_port"),
            "forwarding_host": s.get("forwarding_host", ""),
            "forwarding_port": s.get("forwarding_port"),
            "enabled": s.get("enabled", 1) == 1,
            "tcp": bool(s.get("tcp_forwarding", 1)),
            "udp": bool(s.get("udp_forwarding", 0)),
            **_online(s),
        })

    # ── 404 hosts ──
    dead_list = []
    for d in dead_hosts:
        dead_list.append({
            "id": d.get("id"),
            "domains": d.get("domain_names", []),
            "enabled": d.get("enabled", 1) == 1,
            **_online(d),
        })

    return {
        "proxy_hosts": proxies,
        "proxy_count": len(proxies),
        "online_count": online_count,
        "offline_count": offline_count,
        "error_count": error_count,
        "ssl_host_count": ssl_count,
        "certificates": cert_list,
        "cert_count": len(cert_list),
        "certs_expiring_soon": expiring_soon,
        "certs_expired": expired,
        "redirections": redirs,
        "redir_count": len(redirs),
        "streams": stream_list,
        "stream_count": len(stream_list),
        "dead_hosts": dead_list,
        "dead_count": len(dead_list),
    }


# ── Integration Plugin ────────────────────────────────────────────────────────


class NpmIntegration(BaseIntegration):
    name = "npm"
    display_name = "Nginx Proxy Manager"
    icon = "nginxproxymanager"
    color = "red"
    description = "Monitor proxy hosts, SSL certificates, redirections & streams."

    config_fields = [
        ConfigField(
            key="host",
            label="NPM URL",
            field_type="url",
            placeholder="http://npm.local:81",
            required=True,
        ),
        ConfigField(
            key="email",
            label="Admin Email",
            field_type="text",
            placeholder="admin@example.com",
            required=True,
        ),
        ConfigField(
            key="password",
            label="Password",
            field_type="password",
            encrypted=True,
            required=True,
        ),
        ConfigField(
            key="verify_ssl",
            label="Verify SSL",
            field_type="checkbox",
            required=False,
            default=True,
        ),
    ]

    def _api(self) -> NpmAPI:
        return NpmAPI(
            host=self.config["host"],
            email=self.config["email"],
            password=self.config["password"],
            verify_ssl=self.config.get("verify_ssl", True),
        )

    async def collect(self) -> CollectorResult:
        try:
            data = await self._api().fetch_all()
            return CollectorResult(success=True, data=data)
        except NpmError as exc:
            return CollectorResult(success=False, error=str(exc))
        except httpx.TransportError as exc:
            # Often without text (a stopped NPM): name at least what failed.
            return CollectorResult(
                success=False,
                error=str(exc) or f"{type(exc).__name__} while connecting to {self.config['host']}",
            )
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc) or type(exc).__name__)

    async def health_check(self) -> bool:
        return await self._api().health_check()

    alert_thresholds = (
        Threshold("cert_warn_days", "Certificate expiry warning", 7, "days", 1, 90),
    )

    def parse_alerts(self, data: dict) -> list[Alert]:
        alerts: list[Alert] = []
        groups = (
            ("proxy_hosts", "Proxy host", lambda i: (i.get("domains") or ["?"])[0]),
            ("redirections", "Redirection host", lambda i: (i.get("domains") or ["?"])[0]),
            ("dead_hosts", "404 host", lambda i: (i.get("domains") or ["?"])[0]),
            ("streams", "Stream", lambda i: f":{i.get('incoming_port', '?')}"),
        )
        for key, kind, label in groups:
            for item in data.get(key, []):
                if item.get("config_error"):
                    name = label(item)
                    alerts.append(Alert(
                        severity="critical",
                        title=f"{kind} offline in NPM: {name}",
                        detail=f"nginx rejected its configuration, NPM does not serve it: {item['config_error']}",
                        entity=f"{kind.lower()}: {name}",
                    ))
        for cert in data.get("certificates", []):
            days = cert.get("days_left")
            if cert.get("expired", days is not None and days <= 0):
                alerts.append(Alert(
                    severity="critical",
                    title=f"SSL certificate expired: {cert.get('nice_name', '?')}",
                    detail=f"Expired on {cert.get('expires_on', 'unknown')}",
                    entity=f"cert: {cert.get('nice_name', '?')}",
                ))
            elif days is not None and days <= self.threshold("cert_warn_days"):
                alerts.append(Alert(
                    severity="warning",
                    title=f"SSL certificate expiring soon: {cert.get('nice_name', '?')}",
                    detail=f"{days} days remaining",
                    entity=f"cert: {cert.get('nice_name', '?')}",
                ))
        return alerts
