"""Firewall integration – OPNsense and pfSense monitoring."""
from __future__ import annotations

import base64
import logging
import re

import httpx

from utils.net_safety import safe_async_client

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField, Threshold

logger = logging.getLogger(__name__)


# ── OPNsense API Client ──────────────────────────────────────────────────────


class OPNsenseError(ValueError):
    """An OPNsense answer an operator has to act on, worded for the UI."""


# Endpoints read on every collection, in snake_case: OPNsense matches its
# privileges against these spellings, so a non-admin key with the privileges
# below is refused (403) for the camelCase aliases admins can also call. The
# first one is the auth probe: an error there fails the collection. The others
# are best effort, and a section that cannot be read is listed in
# ``unreadable`` instead of showing as zero. All are part of the base system
# (checked against 26.7).
OPNSENSE_INFO = "/api/diagnostics/system/system_information"
OPNSENSE_SECTIONS = {
    "resources": "/api/diagnostics/system/system_resources",
    "time": "/api/diagnostics/system/system_time",
    "activity": "/api/diagnostics/activity/get_activity",
    "interfaces": "/api/interfaces/overview/interfaces_info",
    "gateways": "/api/routes/gateway/status",
}
# The OPNsense privilege (System → Access → Users → Privileges) per endpoint.
OPNSENSE_PRIVILEGES = {
    OPNSENSE_INFO: "Lobby: Dashboard",
    OPNSENSE_SECTIONS["resources"]: "Lobby: Dashboard",
    OPNSENSE_SECTIONS["time"]: "Lobby: Dashboard",
    OPNSENSE_SECTIONS["activity"]: "Diagnostics: System Activity",
    OPNSENSE_SECTIONS["interfaces"]: "Status: Interfaces",
    OPNSENSE_SECTIONS["gateways"]: "System: Gateways",
}
SECTION_PRIVILEGES = {key: OPNSENSE_PRIVILEGES[path] for key, path in OPNSENSE_SECTIONS.items()}


def _opnsense_http_error(path: str, resp: httpx.Response) -> OPNsenseError:
    code = resp.status_code
    if code == 401:
        return OPNsenseError(
            "OPNsense did not accept the API key and secret (401 Authentication Failed). Check both values; "
            "keys are created under System → Access → Users, button \"Create and download API key\".")
    if code == 403:
        priv = OPNSENSE_PRIVILEGES.get(path)
        need = f"the privilege \"{priv}\"" if priv else "the matching privilege"
        return OPNsenseError(
            f"The API key's user may not read {path} (403). Give the user {need} under "
            "System → Access → Users, or use a member of the admins group.")
    return OPNsenseError(f"OPNsense answered {code} for {path}.")


class OPNsenseAPI:
    def __init__(self, host: str, api_key: str, api_secret: str, verify_ssl: bool = True):
        if not host.startswith("http://") and not host.startswith("https://"):
            host = f"https://{host}"
        self.base = host.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.verify_ssl = verify_ssl

    def _headers(self) -> dict:
        cred = base64.b64encode(f"{self.api_key}:{self.api_secret}".encode()).decode()
        return {"Authorization": f"Basic {cred}"}

    async def _get(self, client: httpx.AsyncClient, path: str) -> dict:
        resp = await client.get(f"{self.base}{path}", headers=self._headers())
        if resp.status_code >= 400:
            raise _opnsense_http_error(path, resp)
        try:
            body = resp.json()
        except ValueError as exc:
            raise OPNsenseError(
                f"OPNsense sent no JSON for {path}: is the host URL the OPNsense web GUI?") from exc
        if not isinstance(body, dict):
            raise OPNsenseError(f"OPNsense sent an unexpected answer for {path}.")
        return body

    async def fetch_all(self) -> dict:
        async with safe_async_client(verify=self.verify_ssl, timeout=20) as client:
            info = await self._get(client, OPNSENSE_INFO)
            sections: dict = {}
            unreadable: list[str] = []
            for key, path in OPNSENSE_SECTIONS.items():
                try:
                    sections[key] = await self._get(client, path)
                except (OPNsenseError, httpx.HTTPError) as exc:
                    logger.debug("OPNsense %s unavailable: %s", path, exc)
                    unreadable.append(key)
        return {"fw_type": "opnsense", "info": info, **sections, "unreadable": unreadable}

    async def health_check(self) -> bool:
        try:
            async with safe_async_client(verify=self.verify_ssl, timeout=10) as client:
                resp = await client.get(f"{self.base}{OPNSENSE_INFO}", headers=self._headers())
                return resp.status_code < 400
        except Exception:
            return False


# ── pfSense API Client ───────────────────────────────────────────────────────


class PfsenseError(ValueError):
    """A pfSense answer an operator has to act on, worded for the UI."""


# pfSense has no API of its own; the integration reads the REST API package
# (github.com/jaredhendrickson13/pfsense-api). Version 2 (/api/v2) is current;
# version 1 (/api/v1) is still read for older installations. Checked against
# pfSense CE 2.7.2 with package v2.4.3 and v1.9.1. The first path is the auth
# probe; the others are best effort and listed in ``unreadable`` on failure.
PFSENSE_PATHS = {
    "v2": {
        "system": "/api/v2/status/system",
        "version": "/api/v2/system/version",
        "hostname": "/api/v2/system/hostname",
        "interfaces": "/api/v2/status/interfaces",
        "gateways": "/api/v2/status/gateways",
        # The status endpoint reports enable=false for every interface (v2.4.3);
        # whether an interface is enabled comes from its configuration.
        "interface_config": "/api/v2/interfaces",
    },
    # v1 endpoints are directories: without the trailing slash nginx redirects
    # to the default port, which breaks any setup behind a port forward.
    "v1": {
        "system": "/api/v1/status/system/",
        "version": "/api/v1/system/version/",
        "hostname": "/api/v1/system/hostname/",
        "interfaces": "/api/v1/status/interface/",
        "gateways": "/api/v1/status/gateway/",
    },
}


def pfsense_privilege(path: str) -> str | None:
    """The REST API privilege that allows reading ``path``.

    Package v2 names them after the endpoint (``/api/v2/status/system`` →
    ``api-v2-status-system-get``, as listed in its OpenAPI document). The v1
    names are not checked here, so none is given for v1.
    """
    if not path.startswith("/api/v2/"):
        return None
    return "api-v2-" + path[len("/api/v2/"):].strip("/").replace("/", "-").replace("_", "-") + "-get"


def _pfsense_http_error(path: str, resp: httpx.Response) -> PfsenseError:
    code = resp.status_code
    if code == 401:
        return PfsenseError(
            "pfSense did not accept the user name or password (401 Authentication failed). Use a pfSense user "
            "(e.g. admin) and its password; the REST API package must allow Local Database authentication.")
    if code == 403:
        priv = pfsense_privilege(path)
        need = f"the privilege \"{priv}\"" if priv else "the REST API privilege for it"
        return PfsenseError(
            f"The pfSense user may not read {path} (403). Give the user {need} "
            "(System → User Manager → Privileges), or use a member of the admins group.")
    return PfsenseError(f"pfSense answered {code} for {path}.")


class PfsenseAPI:
    def __init__(self, host: str, username: str, password: str, verify_ssl: bool = True):
        if not host.startswith("http://") and not host.startswith("https://"):
            host = f"https://{host}"
        self.base = host.rstrip("/")
        self.username = username
        self.password = password
        self.verify_ssl = verify_ssl

    def _auth(self) -> tuple[str, str]:
        return (self.username, self.password)

    async def _get(self, client: httpx.AsyncClient, path: str) -> object:
        resp = await client.get(f"{self.base}{path}", auth=self._auth())
        if resp.status_code >= 400:
            raise _pfsense_http_error(path, resp)
        try:
            body = resp.json()
        except ValueError:
            raise PfsenseError(f"pfSense answered {path} with something other than JSON.") from None
        return body.get("data") if isinstance(body, dict) else None

    async def _probe(self, client: httpx.AsyncClient) -> tuple[str, dict]:
        """Read the system status with v2, falling back to v1 when v2 is missing."""
        v2 = PFSENSE_PATHS["v2"]["system"]
        resp = await client.get(f"{self.base}{v2}", auth=self._auth())
        if resp.status_code == 404:
            v1 = PFSENSE_PATHS["v1"]["system"]
            resp = await client.get(f"{self.base}{v1}", auth=self._auth())
            if resp.status_code == 404:
                raise PfsenseError(
                    "pfSense has no REST API (404 for /api/v2 and /api/v1). Install the REST API package "
                    "(github.com/jaredhendrickson13/pfsense-api) on the firewall; pfSense has no API of its own.")
            api, path = "v1", v1
        else:
            api, path = "v2", v2
        if resp.status_code >= 400:
            raise _pfsense_http_error(path, resp)
        try:
            body = resp.json()
        except ValueError:
            raise PfsenseError(f"pfSense answered {path} with something other than JSON.") from None
        data = body.get("data") if isinstance(body, dict) else None
        return api, data if isinstance(data, dict) else {}

    async def fetch_all(self) -> dict:
        async with safe_async_client(verify=self.verify_ssl, timeout=20) as client:
            api, system = await self._probe(client)
            raw: dict = {"fw_type": "pfsense", "api": api, "system": system, "unreadable": []}
            for key, path in PFSENSE_PATHS[api].items():
                if key == "system":
                    continue
                try:
                    raw[key] = await self._get(client, path)
                except (PfsenseError, httpx.HTTPError):
                    logger.debug("pfSense %s unavailable", path, exc_info=True)
                    raw["unreadable"].append(key)
        return raw

    async def health_check(self) -> bool:
        try:
            async with safe_async_client(verify=self.verify_ssl, timeout=10) as client:
                await self._probe(client)
                return True
        except Exception:
            return False


# ── Parsers ───────────────────────────────────────────────────────────────────


def _parse_uptime(raw) -> int:
    if raw is None:
        return 0
    if isinstance(raw, (int, float)):
        return int(raw)
    raw = str(raw).strip()
    total = 0
    try:
        if "day" in raw:
            parts = raw.split(",")
            days_part = parts[0].strip()
            days = int(days_part.split()[0])
            total += days * 86400
            raw = parts[1].strip() if len(parts) > 1 else ""
        if ":" in raw:
            hms = raw.strip().split(":")
            if len(hms) == 3:
                total += int(hms[0]) * 3600 + int(hms[1]) * 60 + int(hms[2].split(".")[0])
            elif len(hms) == 2:
                total += int(hms[0]) * 60 + int(hms[1])
        elif raw.isdigit():
            total = int(raw)
    except (ValueError, IndexError):
        pass
    return total


_CPU_IDLE = re.compile(r"([\d.]+)% idle")


def _opnsense_version(info: dict) -> str:
    # versions[0] is e.g. "OPNsense 26.7.1-amd64"
    versions = info.get("versions")
    if isinstance(versions, list) and versions and isinstance(versions[0], str):
        first = versions[0].strip()
        if first.startswith("OPNsense "):
            first = first[len("OPNsense "):]
        return first.rsplit("-", 1)[0] if "-" in first else first
    return "unknown"


def _opnsense_cpu(activity: dict) -> float | None:
    # get_activity is one `top` run; its header carries "CPU: … 98.6% idle".
    for line in activity.get("headers") or []:
        if isinstance(line, str) and line.startswith("CPU:"):
            m = _CPU_IDLE.search(line)
            if m:
                return round(max(0.0, 100.0 - float(m.group(1))), 1)
    return None


def _opnsense_mem(resources: dict) -> float | None:
    mem = resources.get("memory")
    if not isinstance(mem, dict):
        return None
    try:
        used, total = float(mem.get("used")), float(mem.get("total"))
    except (TypeError, ValueError):
        return None
    return round(used / total * 100, 1) if total > 0 else None


def _opnsense_interfaces(overview: dict) -> list[dict]:
    """Assigned interfaces only: OPNsense also lists pflog0, enc0 and other
    unassigned devices, which are down by design."""
    out = []
    for row in overview.get("rows") or []:
        if not isinstance(row, dict) or not row.get("identifier"):
            continue
        cfg = row.get("config") if isinstance(row.get("config"), dict) else {}
        if row.get("device") == "lo0" or cfg.get("internal_dynamic"):
            continue
        device = row.get("device") or ""
        descr = row.get("description") or row.get("identifier")
        out.append({
            "name": f"{descr} ({device})" if device else descr,
            "status": row.get("status") or None,
            "enabled": bool(row.get("enabled", True)),
            "ipaddr": row.get("addr4") or row.get("addr6") or "",
            "media": row.get("media") or "",
        })
    return out


def _opnsense_gateways(status: dict) -> list[dict]:
    def value(v):
        # "~" is OPNsense's placeholder for "no value" (no address yet, not monitored)
        return None if v in (None, "", "~") else v

    out = []
    for item in status.get("items") or []:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        out.append({
            "name": item["name"],
            "address": value(item.get("address")) or "",
            # dpinger state: none (online or not monitored), down, force_down, loss, delay, delay+loss
            "status": item.get("status") or "none",
            "status_text": item.get("status_translated") or "",
            "loss": value(item.get("loss")),
            "delay": value(item.get("delay")),
        })
    return out


def parse_opnsense_data(raw: dict) -> dict:
    info = raw.get("info") if isinstance(raw.get("info"), dict) else {}

    def section(key: str) -> dict:
        value = raw.get(key)
        return value if isinstance(value, dict) else {}

    time_ = section("time")
    uptime_s = _parse_uptime(time_["uptime"]) if time_.get("uptime") else None
    return {
        "fw_type": "opnsense",
        "version": _opnsense_version(info),
        "hostname": info.get("name") or "unknown",
        "cpu_pct": _opnsense_cpu(section("activity")),
        "mem_pct": _opnsense_mem(section("resources")),
        "uptime_s": uptime_s,
        "interfaces": _opnsense_interfaces(section("interfaces")),
        "gateways": _opnsense_gateways(section("gateways")),
        "unreadable": list(raw.get("unreadable") or []),
    }


_PF_UPTIME = re.compile(r"(\d+)\s*(day|hour|minute|second)", re.IGNORECASE)
_PF_UPTIME_UNITS = {"day": 86400, "hour": 3600, "minute": 60, "second": 1}


def _pfsense_uptime(raw) -> int | None:
    """pfSense words its uptime: "1 Day 02 Hours 03 Minutes 04 Seconds"."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    parts = _PF_UPTIME.findall(raw)
    if not parts:
        return None
    return sum(int(n) * _PF_UPTIME_UNITS[unit.lower()] for n, unit in parts)


def _pf_number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_pfsense_data(raw: dict) -> dict:
    api = raw.get("api", "v2")
    system = raw.get("system") if isinstance(raw.get("system"), dict) else {}
    version = raw.get("version") if isinstance(raw.get("version"), dict) else {}
    hostname = raw.get("hostname") if isinstance(raw.get("hostname"), dict) else {}

    mem_pct = _pf_number(system.get("mem_usage"))
    # v1 reports memory as a fraction (0.15), v2 as a percentage (16).
    if mem_pct is not None and api == "v1":
        mem_pct = round(mem_pct * 100, 1)
    # v1 has neither CPU usage nor uptime; they stay unknown, not 0.
    cpu_pct = _pf_number(system.get("cpu_usage"))

    name = hostname.get("hostname") or "unknown"
    if hostname.get("hostname") and hostname.get("domain"):
        name = f"{hostname['hostname']}.{hostname['domain']}"

    # v2: enable from the interface configuration, keyed by the interface ID
    # (wan, lan, opt1) that the status rows carry as "name". v1 status rows
    # carry a usable "enable" themselves.
    config = raw.get("interface_config")
    enabled_by_id = {
        row["id"]: bool(row.get("enable"))
        for row in (config if isinstance(config, list) else [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }

    interfaces = []
    for row in raw.get("interfaces") or []:
        if not isinstance(row, dict) or not row.get("name"):
            continue
        descr = row.get("descr") or row["name"]
        device = row.get("hwif") or row.get("if") or ""
        interfaces.append({
            "name": f"{descr} ({device})" if device else descr,
            "status": row.get("status") or None,
            # pfSense lists disabled interfaces too, as "down" or "no carrier".
            # Unknown (configuration not readable) counts as enabled; the
            # unreadable section raises its own warning.
            "enabled": (enabled_by_id.get(row["name"], True) if api == "v2"
                        else bool(row.get("enable", True))),
            "ipaddr": row.get("ipaddr") or row.get("ipaddrv6") or "",
            "media": row.get("media") or "",
        })

    gateways = []
    for gw in raw.get("gateways") or []:
        if not isinstance(gw, dict) or not gw.get("name"):
            continue
        # dpinger state: online, down, loss, delay, highloss, highdelay, force_down
        state = (gw.get("status") or "none").lower()
        state = {"online": "none", "highloss": "loss", "highdelay": "delay"}.get(state, state)
        loss, delay = gw.get("loss"), gw.get("delay")
        gateways.append({
            "name": gw["name"],
            "address": gw.get("monitorip") or "",
            "status": state,
            "status_text": gw.get("status") or "",
            "loss": f"{loss} %" if loss is not None else None,
            "delay": f"{delay} ms" if delay is not None else None,
        })

    return {
        "fw_type": "pfsense", "api": api,
        "version": version.get("version") or "unknown",
        "hostname": name,
        "cpu_pct": cpu_pct, "mem_pct": mem_pct,
        "uptime_s": _pfsense_uptime(system.get("uptime")),
        "interfaces": interfaces,
        "gateways": gateways,
        "unreadable": list(raw.get("unreadable") or []),
        "missing_privileges": [
            priv for key in raw.get("unreadable") or []
            if (priv := pfsense_privilege(PFSENSE_PATHS.get(api, {}).get(key, "")))
        ],
    }


# ── Integration Plugin ────────────────────────────────────────────────────────


class FirewallIntegration(BaseIntegration):
    name = "firewall"
    display_name = "Firewall"
    icon = "opnsense"
    color = "orange"
    description = "Monitor OPNsense or pfSense firewalls."

    config_fields = [
        ConfigField(key="host", label="Host URL", field_type="url",
                    placeholder="https://firewall.local"),
        ConfigField(key="fw_type", label="Firewall Type", field_type="select",
                    options=[{"value": "opnsense", "label": "OPNsense"},
                             {"value": "pfsense", "label": "pfSense"}],
                    default="opnsense"),
        ConfigField(key="api_key", label="API Key / Username", encrypted=False),
        ConfigField(key="api_secret", label="API Secret / Password",
                    field_type="password", encrypted=True),
        ConfigField(key="verify_ssl", label="Verify SSL", field_type="checkbox",
                    required=False, default=True),
    ]

    def _opnsense_api(self) -> OPNsenseAPI:
        return OPNsenseAPI(
            host=self.config["host"],
            api_key=self.config["api_key"],
            api_secret=self.config["api_secret"],
            verify_ssl=self.config.get("verify_ssl", True),
        )

    def _pfsense_api(self) -> PfsenseAPI:
        return PfsenseAPI(
            host=self.config["host"],
            username=self.config["api_key"],
            password=self.config["api_secret"],
            verify_ssl=self.config.get("verify_ssl", True),
        )

    async def collect(self) -> CollectorResult:
        try:
            fw_type = self.config.get("fw_type", "opnsense")
            if fw_type == "pfsense":
                data = parse_pfsense_data(await self._pfsense_api().fetch_all())
            else:
                raw = await self._opnsense_api().fetch_all()
                data = parse_opnsense_data(raw)
            return CollectorResult(success=True, data=data)
        except httpx.TimeoutException:
            return CollectorResult(success=False, error="The firewall did not answer in time (timed out).")
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc) or f"{type(exc).__name__} without a message.")

    alert_thresholds = (
        Threshold("cpu_pct", "CPU", 90, "%", 1, 100),
        Threshold("mem_pct", "Memory", 90, "%", 1, 100),
    )

    def parse_alerts(self, data: dict) -> list[Alert]:
        alerts: list[Alert] = []
        for field, title in (("cpu_pct", "Firewall CPU high"), ("mem_pct", "Firewall memory high")):
            if (data.get(field) or 0) >= self.threshold(field):
                alerts.append(Alert(severity="warning", title=title, detail=f"{data.get(field)}%"))
        for iface in data.get("interfaces") or []:
            if not iface.get("enabled", True):
                continue
            if (iface.get("status") or "").lower() in ("down", "no carrier"):
                alerts.append(Alert(
                    severity="warning", title="Firewall interface down", entity=f"interface: {iface.get('name')}",
                    detail=f"{iface.get('name')}: {iface.get('status')}"))
        for gw in data.get("gateways") or []:
            state = (gw.get("status") or "").lower()
            # force_down is an operator's choice, not a failure.
            if state == "down":
                alerts.append(Alert(
                    severity="critical", title="Firewall gateway down", entity=f"gateway: {gw.get('name')}",
                    detail=f"{gw.get('name')} ({gw.get('address')}) does not answer the gateway monitor"))
            elif state in ("loss", "delay", "delay+loss"):
                alerts.append(Alert(
                    severity="warning", title="Firewall gateway degraded", entity=f"gateway: {gw.get('name')}",
                    detail=f"{gw.get('name')}: {gw.get('status_text') or state}, "
                           f"loss {gw.get('loss') or '?'}, delay {gw.get('delay') or '?'}"))
        unreadable = data.get("unreadable") or []
        if unreadable:
            if data.get("fw_type") == "pfsense":
                privs = data.get("missing_privileges") or []
                detail = ("pfSense refused or failed: " + ", ".join(unreadable)
                          + (". The user needs: " + ", ".join(privs) if privs
                             else ". The user needs the REST API privileges for these endpoints") + ".")
            else:
                privs = sorted({SECTION_PRIVILEGES[k] for k in unreadable if k in SECTION_PRIVILEGES})
                detail = ("OPNsense refused or failed: " + ", ".join(unreadable)
                          + (". The API key's user needs: " + ", ".join(privs) if privs else "") + ".")
            alerts.append(Alert(severity="warning", title="Firewall data not readable", detail=detail))
        return alerts

    async def health_check(self) -> bool:
        fw_type = self.config.get("fw_type", "opnsense")
        if fw_type == "pfsense":
            return await self._pfsense_api().health_check()
        return await self._opnsense_api().health_check()
