"""phpIPAM integration – imports IP addresses as PingHosts."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import httpx

from utils.net_safety import safe_async_client

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField, backend_only

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


# ── API Client ────────────────────────────────────────────────────────────────

# Subnets kept in the snapshot (all over their threshold, then the fullest);
# the count covers all of them.
SUBNET_LIMIT = 500
# phpIPAM's address tag "Offline" (tag ids are fixed: 1 Offline, 2 Used,
# 3 Reserved, 4 DHCP).
TAG_OFFLINE = "1"


class PhpIpamError(Exception):
    """A collection error worded for the operator."""


def _message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    return str(body.get("message") or "") if isinstance(body, dict) else ""


def _check(resp: httpx.Response, app_id: str) -> None:
    """Raise a worded error for phpIPAM's failure answers (it sends a JSON
    body with ``success: false`` and a message on every one of them)."""
    if resp.status_code < 400:
        return
    msg = _message(resp)
    low = msg.lower()
    if "ssl connection is required" in low:
        raise PhpIpamError(
            "phpIPAM answers this API app only over HTTPS. Enter the https:// address of "
            "phpIPAM (behind a reverse proxy, phpIPAM needs IPAM_TRUST_X_FORWARDED); with a "
            "self-signed certificate, turn off Verify SSL."
        )
    if "api server disabled" in low:
        raise PhpIpamError(
            "The phpIPAM API is turned off. Enable it under Administration → phpIPAM "
            "settings → Feature settings → API."
        )
    if "invalid application id" in low:
        raise PhpIpamError(
            f"phpIPAM does not know the App ID '{app_id}'. Create an API app under "
            "Administration → API and enter its App ID."
        )
    if "invalid username or password" in low:
        raise PhpIpamError("phpIPAM did not accept the username or password.")
    if resp.status_code == 401:
        raise PhpIpamError(
            "phpIPAM did not accept the login. With App code security, enter the app code "
            "from Administration → API as App Secret; with User token security, leave the "
            "App Secret empty and enter a username and password."
        )
    if resp.status_code == 403:
        raise PhpIpamError(
            f"phpIPAM refused the request (403{': ' + msg if msg else ''}). Give the API app "
            "at least Read permission."
        )
    if msg:
        raise PhpIpamError(f"phpIPAM answered {resp.status_code}: {msg}")
    resp.raise_for_status()


class PhpIpamClient:
    def __init__(self, base_url: str, app_id: str, app_secret: str | None = None,
                 username: str | None = None, password: str | None = None,
                 verify_ssl: bool = True):
        self.base = base_url.rstrip("/")
        self.app_id = app_id
        self.app_secret = app_secret
        self.username = username
        self.password = password
        self.verify_ssl = verify_ssl
        self._token: str | None = None

    def _api(self, path: str) -> str:
        return f"{self.base}/api/{self.app_id}/{path.lstrip('/')}"

    async def authenticate(self) -> None:
        # App Code auth: token = app_secret, no login needed
        if self.app_secret:
            self._token = self.app_secret
            return
        # User auth: POST /user/ with basic auth
        if not self.username or not self.password:
            raise PhpIpamError(
                "Enter the App Secret (App code security) or a username and password "
                "(User token security)."
            )
        async with safe_async_client(verify=self.verify_ssl, timeout=10) as client:
            resp = await client.post(self._api("user/"), auth=(self.username, self.password))
            _check(resp, self.app_id)
            body = resp.json()
            if not body.get("success"):
                raise PhpIpamError(f"phpIPAM login failed: {body.get('message', 'unknown')}")
            self._token = body["data"]["token"]

    def _headers(self) -> dict:
        if self._token:
            return {"token": self._token, "phpipam-token": self._token}
        return {}

    async def _list(self, client: httpx.AsyncClient, path: str) -> list[dict]:
        resp = await client.get(self._api(path), headers=self._headers())
        # phpIPAM answers an empty list with its own 404 ("No subnets
        # found"), or, for addresses/all/ on a table without addresses, with
        # 500 "Unable to read addresses" (1.9.5; a database error ends with
        # its own message instead). Any other 404 (phpIPAM's "Invalid Id", a
        # reverse proxy without a JSON body) means a wrong URL and must not
        # pass as "nothing there".
        msg = _message(resp)
        if resp.status_code == 404 and msg.startswith("No "):
            return []
        if resp.status_code == 500 and msg == "Unable to read addresses":
            return []
        if resp.status_code == 404:
            raise PhpIpamError(
                f"phpIPAM answered 404{': ' + msg if msg else ''} for {path}. Check that the "
                "address points at phpIPAM itself (without /api)."
            )
        _check(resp, self.app_id)
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            # A redirect to the login page or a proxy's HTML page.
            raise PhpIpamError(
                f"{self._api(path)} did not answer like the phpIPAM API (HTTP "
                f"{resp.status_code}). Check that the address points at phpIPAM itself "
                "(without /api)."
            )
        if not body.get("success"):
            raise PhpIpamError(f"phpIPAM answered: {body.get('message', 'unknown error')}")
        data = body.get("data") or []
        return data if isinstance(data, list) else []

    async def get_addresses(self) -> list[dict]:
        async with safe_async_client(verify=self.verify_ssl, timeout=15) as client:
            return await self._list(client, "addresses/all/")

    async def get_subnets(self) -> list[dict]:
        """Every subnet of every section, with phpIPAM's usage figures (only
        the per-section list carries them) and the section name."""
        out: list[dict] = []
        async with safe_async_client(verify=self.verify_ssl, timeout=15) as client:
            for section in await self._list(client, "sections/"):
                for subnet in await self._list(client, f"sections/{section.get('id')}/subnets/"):
                    subnet["_section"] = section.get("name") or ""
                    out.append(subnet)
        return out


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def summarise_subnets(subnets: list[dict]) -> list[dict]:
    """Subnets as shown and alerted on: folders skipped, fullest first."""
    rows = []
    for s in subnets:
        if str(s.get("isFolder") or "0") == "1" or not s.get("subnet"):
            continue
        usage = s.get("usage") or {}
        used = _int(usage.get("used"))
        maxhosts = _int(usage.get("maxhosts"))
        try:
            percent = round(100 - float(usage.get("freehosts_percent")), 1)
        except (TypeError, ValueError):
            percent = round(used * 100 / maxhosts, 1) if maxhosts else 0.0
        rows.append({
            "id": _int(s.get("id")),
            "cidr": f"{s['subnet']}/{s.get('mask')}" if s.get("mask") else s["subnet"],
            "description": s.get("description") or "",
            "section": s.get("_section") or "",
            "used": used,
            # IPv6 subnets report 2^64 and more: kept as text.
            "maxhosts": str(usage.get("maxhosts") or ""),
            "percent": max(0.0, percent),
            # phpIPAM's own alert threshold for the subnet, 0 = none.
            "threshold": _int(s.get("threshold")),
        })
    rows.sort(key=lambda r: (-r["percent"], r["cidr"]))
    return rows


def _over_threshold(s: dict) -> bool:
    threshold = s.get("threshold") or 0
    return threshold > 0 and (s.get("percent") or 0) >= threshold


def _keep_subnets(rows: list[dict]) -> list[dict]:
    """The subnets kept in the snapshot: every one over its threshold (the
    alerts are read from the snapshot), then the fullest up to the limit."""
    over = [r for r in rows if _over_threshold(r)]
    rest = [r for r in rows if not _over_threshold(r)][:max(0, SUBNET_LIMIT - len(over))]
    kept = over + rest
    kept.sort(key=lambda r: (-r["percent"], r["cidr"]))
    return kept


def _inactive(addr: dict) -> bool:
    # phpIPAM marks an address that is out of service with the tag
    # "Offline"; older exports carried an "active" flag.
    return str(addr.get("tag") or "") == TAG_OFFLINE or str(addr.get("active", "1")) == "0"


# ── Host Sync ─────────────────────────────────────────────────────────────────
#
# Split into "fetch" and "apply": fetching is collect() (the address list is
# part of the snapshot data, so a probe can do it inside the customer
# network); applying the list to the host table is backend-only and works
# from data alone.


@backend_only
async def apply_phpipam_hosts(db: "AsyncSession", data: dict, source_detail: str, *,
                              commit: bool = True) -> dict:
    """Import/merge the addresses of a phpIPAM snapshot as ping hosts.

    Callers serialise it with ``integration_ingest.snapshot_write_lock()``:
    ``ping_hosts.hostname`` is not unique, so two overlapping imports would
    both add the same address. ``commit=False`` only flushes, for a caller
    that runs it in a savepoint of its own transaction."""
    from models.ping import PingHost
    from sqlalchemy import select

    addresses = data.get("addresses") or []
    # collect() keeps only active addresses with an IP; the rest were skipped.
    skipped = max(0, int(data.get("addresses_total") or 0) - len(addresses))

    existing_q = await db.execute(select(PingHost))
    existing: dict[str, PingHost] = {h.hostname: h for h in existing_q.scalars().all()}

    added = merged = 0
    errors: list[str] = []
    dirty = False

    for addr in addresses:
        ip = (addr.get("ip") or "").strip()
        if not ip:
            skipped += 1
            continue
        name = (addr.get("hostname") or ip).strip() or ip

        try:
            if ip in existing:
                host = existing[ip]
                changed = False
                # Update name if it changed in phpIPAM (only for phpipam-sourced or unnamed hosts)
                if name != ip and host.name != name[:128] and host.source in ("phpipam", "manual"):
                    logger.info("phpIPAM rename: %s → %s (%s)", host.name, name[:128], ip)
                    host.name = name[:128]
                    changed = True
                if host.source == "manual":
                    host.source = "phpipam"
                    changed = True
                if changed:
                    dirty = True
                merged += 1
            else:
                db.add(PingHost(
                    name=name[:128], hostname=ip, check_type="icmp",
                    enabled=True, source="phpipam", source_detail=source_detail,
                ))
                existing[ip] = True  # type: ignore[assignment]
                added += 1
                dirty = True
        except Exception as exc:
            errors.append(f"{ip}: {exc}")

    if dirty:
        await (db.commit() if commit else db.flush())

    return {"added": added, "merged": merged, "skipped": skipped, "errors": errors}


async def fetch_phpipam_hosts(config: dict) -> tuple[dict | None, str | None]:
    """Live fetch for a config the core collects (collect()): ``(data, None)``
    or ``(None, error)``. Kept apart from :func:`apply_phpipam_hosts` so the
    slow network part runs outside the snapshot write lock."""
    if not config.get("host", "") or not config.get("app_id", ""):
        return None, "phpIPAM not configured (URL or App-ID missing)"
    result = await PhpIpamIntegration(config=config).collect()
    if not result.success:
        logger.error("phpIPAM fetch failed: %s", result.error)
        return None, str(result.error)
    return result.data, None


# ── Integration Plugin ────────────────────────────────────────────────────────


class PhpIpamIntegration(BaseIntegration):
    name = "phpipam"
    display_name = "phpIPAM"
    icon = "phpipam"
    color = "purple"
    icon_svg = '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-1 17.93c-3.95-.49-7-3.85-7-7.93 0-.62.08-1.21.21-1.79L9 15v1c0 1.1.9 2 2 2v1.93zm6.9-2.54c-.26-.81-1-1.39-1.9-1.39h-1v-3c0-.55-.45-1-1-1H8v-2h2c.55 0 1-.45 1-1V7h2c1.1 0 2-.9 2-2v-.41c2.93 1.19 5 4.06 5 7.41 0 2.08-.8 3.97-2.1 5.39z"/></svg>'
    description = "Import IP addresses from phpIPAM as ping hosts."

    config_fields = [
        ConfigField(key="host", label="phpIPAM URL", field_type="url",
                    placeholder="https://phpipam.local"),
        ConfigField(key="app_id", label="App ID", placeholder="nodeglow"),
        ConfigField(key="app_secret", label="App Secret / API Token", field_type="password",
                    encrypted=True, required=False,
                    placeholder="For App Code auth (no username needed)"),
        ConfigField(key="username", label="Username", required=False,
                    placeholder="Only for User auth (leave empty for App Code)"),
        ConfigField(key="password", label="Password", field_type="password",
                    encrypted=True, required=False),
        ConfigField(key="verify_ssl", label="Verify SSL", field_type="checkbox",
                    required=False, default=True),
        ConfigField(key="import_hours", label="Import into Hosts every N hours", field_type="number",
                    required=False,
                    placeholder="Empty or 0 = only with the Import button"),
    ]

    async def collect(self) -> CollectorResult:
        try:
            client = PhpIpamClient(
                base_url=self.config.get("host", ""),
                app_id=self.config.get("app_id", ""),
                app_secret=self.config.get("app_secret"),
                username=self.config.get("username"),
                password=self.config.get("password"),
                verify_ssl=self.config.get("verify_ssl", True),
            )
            await client.authenticate()
            addresses = await client.get_addresses()
            subnets = summarise_subnets(await client.get_subnets())
            cidr_by_id = {s["id"]: s["cidr"] for s in subnets}

            active = [a for a in addresses if not _inactive(a)]

            # Build full address list
            all_addrs = []
            for a in sorted(active, key=lambda a: a.get("ip") or ""):
                if not a.get("ip"):
                    continue
                all_addrs.append({
                    "ip": a.get("ip", ""),
                    "hostname": a.get("hostname") or a.get("description") or "",
                    # phpIPAM stores "never seen" as the epoch, not as NULL.
                    "last_seen": "" if (a.get("lastSeen") or "").startswith("1970-01-01") else a.get("lastSeen") or "",
                    "mac": a.get("mac") or "",
                    "subnet_id": a.get("subnetId") or "",
                    "subnet": cidr_by_id.get(_int(a.get("subnetId")), ""),
                })

            return CollectorResult(success=True, data={
                "addresses_total": len(addresses),
                "addresses_active": len(active),
                "addresses_inactive": len(addresses) - len(active),
                "subnets_count": len(subnets),
                "subnets": _keep_subnets(subnets),
                "addresses": all_addrs,
                # Where the addresses came from: the imported hosts'
                # source_detail when they are applied from this snapshot.
                "source_url": self.config.get("host", ""),
            })
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc))

    async def on_snapshot(self, data: dict, config: dict, db) -> None:
        """The interval host import ("Import into Hosts every N hours"), from
        this snapshot; off (0) unless the instance set an interval."""
        if self.config_id is None:
            return
        from services.phpipam_import import scheduled_import
        await scheduled_import(db, self.config_id, data, config or {})

    def parse_alerts(self, data: dict) -> list[Alert]:
        # Only subnets with a threshold set in phpIPAM itself: without one,
        # a full /30 or a DHCP pool is normal.
        alerts: list[Alert] = []
        for s in data.get("subnets") or []:
            if _over_threshold(s):
                name = f" ({s['description']})" if s.get("description") else ""
                section = f" in section {s['section']}" if s.get("section") else ""
                # The title and entity are the incident key: they stay the
                # same while the usage changes; the figures go into detail.
                # The same CIDR can exist in several sections or VRFs, so the
                # entity carries phpIPAM's subnet id, which a rename keeps.
                alerts.append(Alert(
                    severity="warning",
                    title=f"Subnet {s['cidr']} is over its phpIPAM threshold",
                    detail=f"Subnet {s['cidr']}{name}{section} is {s['percent']:g}% used: "
                           f"{s.get('used')} of {s.get('maxhosts')} addresses; the phpIPAM "
                           f"threshold of this subnet is {s['threshold']}%.",
                    entity=f"subnet: {s['cidr']} (id {s.get('id')})",
                ))
        return alerts
