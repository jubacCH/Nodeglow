"""Pi-hole integration – DNS stats via Pi-hole API (v5 + v6 support)."""
from __future__ import annotations

import datetime
import logging

import httpx

from utils.net_safety import connection_reason, safe_async_client

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField

log = logging.getLogger(__name__)


# ── API Client ────────────────────────────────────────────────────────────────


class PiholeError(Exception):
    """A collection error worth showing as it is (no secrets in it)."""


NO_V6 = object()  # the server has no Pi-hole 6 API: try the v5 one


def _status_error(exc: httpx.HTTPStatusError) -> PiholeError:
    """An HTTP error without the query string: Pi-hole 5 carries the API
    token in it (``auth=``), and the error is shown in the UI and stored."""
    req = exc.request
    return PiholeError(f"HTTP {exc.response.status_code} from {req.url.copy_with(query=None)}")


class PiholeAPI:
    def __init__(self, host: str, api_key: str | None = None, verify_ssl: bool = True):
        self.base = host.rstrip("/")
        self.api_key = api_key
        self.verify_ssl = verify_ssl

    async def _login_v6(self, client: httpx.AsyncClient):
        """Log in to the Pi-hole 6 API.

        Returns the request headers to use, or ``NO_V6`` if the server has no
        such API. A Pi-hole 6 without a password answers with a valid session
        and no SID: then the API is read without one. A refused login raises
        with Pi-hole's own reason instead of falling back to the v5 API, whose
        error would hide it.
        """
        resp = await client.post(f"{self.base}/api/auth", json={"password": self.api_key or ""})
        try:
            body = resp.json()
        except Exception:
            body = None
        session = body.get("session") if isinstance(body, dict) else None
        error = body.get("error") if isinstance(body, dict) else None
        if not isinstance(session, dict) and isinstance(error, dict) and error.get("key"):
            # Pi-hole 6's own error object: with two-factor authentication on,
            # the web password alone is answered with 400 "No 2FA token found
            # in JSON payload" and no session. Not a Pi-hole 5.
            # Other error objects (rate limiting, no free API session) are
            # not about the password: show Pi-hole's reason without a hint.
            reason = str(error.get("message") or error["key"]).rstrip(".")
            hint = ""
            if error["key"] in ("bad_request", "unauthorized"):
                hint = " Check the password (the web interface password or an app password)."
            if "2fa" in reason.lower():
                hint = (" Two-factor authentication is on, so the web interface password alone is not "
                        "enough: create an app password in Pi-hole (Settings > Web interface / API) "
                        "and use it here.")
            raise PiholeError(f"Pi-hole did not accept the login: {reason}.{hint}")
        if not isinstance(session, dict):
            log.debug("Pi-hole v6 auth returned %s without a session", resp.status_code)
            return NO_V6
        if session.get("valid"):
            sid = session.get("sid")
            return {"sid": sid} if sid else {}
        reason = str(session.get("message") or "login refused")
        hint = "Check the password (the web interface password or an app password)."
        if "another website" in reason:
            hint = ("Without a password Pi-hole accepts requests for its own names only: use its "
                    "IP address in the Host URL, or set webserver.domain in Pi-hole to the name used here.")
        elif session.get("totp"):
            hint = ("Check the password. Two-factor authentication is on, so only an app password "
                    "works here (Settings > Web interface / API in Pi-hole).")
        # No status code and no "connect" in the text: the UI would add a
        # generic login or connection hint to it (explain_failure).
        raise PiholeError(f"Pi-hole did not accept the login: {reason}. {hint}")

    async def _try_v6(self, client: httpx.AsyncClient):
        """Read the Pi-hole 6 API. Returns parsed data or ``NO_V6``."""
        headers = await self._login_v6(client)
        if headers is NO_V6:
            return NO_V6
        try:
            return await self._read_v6(client, headers)
        finally:
            if headers.get("sid"):
                try:
                    await client.delete(f"{self.base}/api/auth", headers=headers)
                except Exception:
                    pass

    async def _read_v6(self, client: httpx.AsyncClient, headers: dict) -> dict:

        stats_resp = await client.get(
            f"{self.base}/api/stats/summary", headers=headers)
        try:
            stats_resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise _status_error(exc) from None
        raw = stats_resp.json()

        # The v6 summary does not say whether blocking is on; this does
        # ("enabled", "disabled", "failed" or "unknown").
        try:
            blocking_resp = await client.get(f"{self.base}/api/dns/blocking", headers=headers)
            if blocking_resp.status_code == 200:
                raw = {**raw, "blocking": blocking_resp.json().get("blocking")}
        except Exception:
            pass

        top_resp = await client.get(
            f"{self.base}/api/stats/top_domains", headers=headers,
            params={"blocked": "false", "count": 10})
        top_blocked_resp = await client.get(
            f"{self.base}/api/stats/top_domains", headers=headers,
            params={"blocked": "true", "count": 10})

        top_queries = []
        top_blocked = []
        if top_resp.status_code == 200:
            domains = top_resp.json().get("domains", [])
            top_queries = [{"domain": d.get("domain", ""), "count": d.get("count", 0)}
                           for d in domains[:10]]
        if top_blocked_resp.status_code == 200:
            domains = top_blocked_resp.json().get("domains", [])
            top_blocked = [{"domain": d.get("domain", ""), "count": d.get("count", 0)}
                           for d in domains[:10]]

        # Fetch local DNS records (v6: /api/config/dns/hosts)
        local_dns = []
        try:
            dns_resp = await client.get(
                f"{self.base}/api/config/dns/hosts", headers=headers)
            if dns_resp.status_code == 200:
                entries = dns_resp.json().get("config", {}).get("dns", {}).get("hosts", [])
                for entry in entries:
                    parts = entry.split(None, 1)
                    if len(parts) == 2:
                        local_dns.append({"domain": parts[1], "ip": parts[0]})
        except Exception:
            pass

        # Fetch local CNAME records (v6)
        try:
            cname_resp = await client.get(
                f"{self.base}/api/config/dns/cnameRecords", headers=headers)
            if cname_resp.status_code == 200:
                cnames = cname_resp.json().get("config", {}).get("dns", {}).get("cnameRecords", [])
                for entry in cnames:
                    if isinstance(entry, str) and "," in entry:
                        domain, target = entry.split(",", 1)
                        local_dns.append({"domain": domain, "ip": target, "type": "CNAME"})
        except Exception:
            pass

        return parse_pihole_v6_data(raw, top_queries, top_blocked, local_dns)

    async def _try_v5(self, client: httpx.AsyncClient) -> dict:
        """Attempt Pi-hole v5 API.

        NOTE: The legacy Pi-hole v5 PHP API (/admin/api.php) only accepts the API
        token via the `auth` GET query parameter — it does not read it from a POST
        body or an Authorization header. The token therefore unavoidably appears in
        the request URL (and any access logs) for v5. The v6 API (handled in
        _try_v6) sends the session token in a header instead, which is preferred.
        """
        params: dict = {"summaryRaw": ""}
        if self.api_key:
            params["auth"] = self.api_key  # v5-only: query param is the sole option

        resp = await client.get(f"{self.base}/admin/api.php", params=params)
        try:
            resp.raise_for_status()
            raw = resp.json()
        except httpx.HTTPStatusError as exc:
            raise _status_error(exc) from None
        except ValueError:
            raw = None

        if raw == []:
            # Pi-hole 5 answers a wrong or missing token with an empty list.
            raise PiholeError(
                "Pi-hole 5 did not accept the API token. Copy it from Settings → API "
                "(\"Show API token\") in the Pi-hole web interface")
        if not isinstance(raw, dict) or "status" not in raw:
            raise PiholeError(
                f"{self.base} answers neither the Pi-hole 6 API (/api) nor the Pi-hole 5 API "
                "(/admin/api.php); check the Host URL")

        top_queries = []
        top_blocked = []
        if self.api_key:
            tq_params = {"topItems": 10, "auth": self.api_key}
        else:
            tq_params = {"topItems": 10}
        try:
            tq_resp = await client.get(f"{self.base}/admin/api.php", params=tq_params)
            if tq_resp.status_code == 200:
                tq_data = tq_resp.json()
                tq_raw = tq_data.get("top_queries") or {}
                tb_raw = tq_data.get("top_ads") or {}
                top_queries = [{"domain": d, "count": c}
                               for d, c in sorted(tq_raw.items(), key=lambda x: -x[1])][:10]
                top_blocked = [{"domain": d, "count": c}
                               for d, c in sorted(tb_raw.items(), key=lambda x: -x[1])][:10]
        except Exception:
            pass

        # Fetch local DNS records (v5)
        local_dns = []
        if self.api_key:
            try:
                dns_params = {"customdns": "", "action": "get", "auth": self.api_key}
                dns_resp = await client.get(f"{self.base}/admin/api.php", params=dns_params)
                if dns_resp.status_code == 200:
                    dns_data = dns_resp.json()
                    for entry in dns_data.get("data", []):
                        if isinstance(entry, list) and len(entry) >= 2:
                            local_dns.append({"domain": entry[0], "ip": entry[1]})
            except Exception:
                pass
            # Also try CNAME records
            try:
                cname_params = {"customcname": "", "action": "get", "auth": self.api_key}
                cname_resp = await client.get(f"{self.base}/admin/api.php", params=cname_params)
                if cname_resp.status_code == 200:
                    cname_data = cname_resp.json()
                    for entry in cname_data.get("data", []):
                        if isinstance(entry, list) and len(entry) >= 2:
                            local_dns.append({"domain": entry[0], "ip": entry[1], "type": "CNAME"})
            except Exception:
                pass

        return parse_pihole_data(raw, top_queries, top_blocked, local_dns)

    async def fetch_all(self) -> dict:
        async with safe_async_client(verify=self.verify_ssl, timeout=10.0, follow_redirects=True) as client:
            try:
                result = await self._try_v6(client)
                if result is not NO_V6:
                    return result
                return await self._try_v5(client)
            except httpx.TransportError as exc:
                # Often without text, and the text could carry a v5 token URL:
                # name the cause from the exception chain instead.
                why = connection_reason(exc) or type(exc).__name__
                raise PiholeError(f"{why} while requesting {self.base}") from None

    async def health_check(self) -> bool:
        try:
            await self.fetch_all()
            return True
        except Exception:
            return False


# ── Parsers ───────────────────────────────────────────────────────────────────


def parse_pihole_data(raw: dict, top_queries: list, top_blocked: list, local_dns: list | None = None) -> dict:
    queries_today = int(raw.get("dns_queries_today", 0))
    blocked_today = int(raw.get("ads_blocked_today", 0))
    blocked_pct = float(raw.get("ads_percentage_today", 0.0))
    domains_blocked = int(raw.get("domains_being_blocked", 0))
    clients = int(raw.get("unique_clients", 0))
    status = str(raw.get("status", "unknown"))

    reply_types = {}
    for key, val in raw.items():
        if key.startswith("reply_"):
            reply_types[key[6:]] = val

    gravity = raw.get("gravity_last_updated", {})
    gravity_str = ""
    if isinstance(gravity, dict):
        relative = gravity.get("relative", {})
        if relative:
            days = relative.get("days", 0)
            hours = relative.get("hours", 0)
            mins = relative.get("minutes", 0)
            gravity_str = f"{days}d {hours}h {mins}m ago"
        elif gravity.get("absolute"):
            ts = gravity["absolute"]
            try:
                gravity_str = datetime.datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
            except Exception:
                gravity_str = str(ts)

    return {
        "status": status, "queries_today": queries_today,
        "blocked_today": blocked_today, "blocked_pct": round(blocked_pct, 1),
        "domains_blocked": domains_blocked,
        "dns_queries_all_types": int(raw.get("dns_queries_all_types", 0)),
        "reply_types": reply_types, "top_queries": top_queries,
        "top_blocked": top_blocked, "clients": clients,
        "gravity_last_updated": gravity_str, "api_version": 5,
        "local_dns": local_dns or [],
    }


def _utc_minutes(ts) -> str:
    try:
        return datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def parse_pihole_v6_data(raw: dict, top_queries: list, top_blocked: list, local_dns: list | None = None) -> dict:
    queries = raw.get("queries", {})
    gravity = raw.get("gravity", {})
    clients = raw.get("clients", {})

    queries_today = int(queries.get("total", 0))
    blocked_today = int(queries.get("blocked", 0))
    blocked_pct = float(queries.get("percent_blocked", 0.0))
    domains_blocked = int(gravity.get("domains_being_blocked", 0))
    # FTL 6 reports clients as {"active", "total"}; "active" matches v5's
    # unique_clients (seen in the last 24 hours).
    unique_clients = int(clients.get("active", clients.get("unique", 0)) or 0)
    blocking = raw.get("blocking")
    if isinstance(blocking, str) and blocking:
        status = blocking
    elif isinstance(blocking, dict) and "enabled" in blocking:
        status = "enabled" if blocking["enabled"] else "disabled"
    else:
        status = "unknown"

    return {
        "status": status, "queries_today": queries_today,
        "blocked_today": blocked_today, "blocked_pct": round(blocked_pct, 1),
        "domains_blocked": domains_blocked,
        "dns_queries_all_types": queries_today,
        "reply_types": {}, "top_queries": top_queries,
        "top_blocked": top_blocked, "clients": unique_clients,
        "gravity_last_updated": _utc_minutes(gravity.get("last_update")), "api_version": 6,
        "local_dns": local_dns or [],
    }


# ── Integration Plugin ────────────────────────────────────────────────────────


class PiholeIntegration(BaseIntegration):
    name = "pihole"
    display_name = "Pi-hole"
    icon = "pihole"
    color = "red"
    description = "Monitor Pi-hole DNS filtering (v5 + v6)."

    config_fields = [
        ConfigField(key="host", label="Host URL", field_type="url",
                    placeholder="http://pihole.local"),
        ConfigField(key="api_key", label="API Key / Password", field_type="password",
                    encrypted=True, required=False),
        ConfigField(key="verify_ssl", label="Verify SSL", field_type="checkbox",
                    required=False, default=True),
    ]

    def _api(self) -> PiholeAPI:
        return PiholeAPI(
            host=self.config["host"],
            api_key=self.config.get("api_key"),
            verify_ssl=self.config.get("verify_ssl", True),
        )

    async def collect(self) -> CollectorResult:
        try:
            data = await self._api().fetch_all()
            return CollectorResult(success=True, data=data)
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc))

    def parse_alerts(self, data: dict) -> list[Alert]:
        if str(data.get("status", "")).lower() == "disabled":
            return [Alert(severity="warning", title="Blocking disabled", detail="Pi-hole blocking is turned off")]
        return []

    async def health_check(self) -> bool:
        return await self._api().health_check()
