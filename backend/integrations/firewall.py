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
            "OPNsense refused the API key and secret (401 Authentication Failed). Check both values; "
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

    async def fetch_all(self) -> dict:
        async with safe_async_client(verify=self.verify_ssl, timeout=20) as client:
            sys_info: dict = {}
            interfaces: dict = {}
            # system/info is the primary auth probe: an auth/transport error here
            # (401/403/5xx, connection failure) must fail the snapshot instead of
            # producing a green empty result that hides a credential problem.
            resp = await client.get(f"{self.base}/api/v1/system/info", auth=self._auth())
            resp.raise_for_status()
            sys_info = resp.json()
            # Interfaces are best-effort and must not fail an authenticated collect.
            try:
                resp = await client.get(f"{self.base}/api/v1/interface", auth=self._auth())
                resp.raise_for_status()
                interfaces = resp.json()
            except Exception:
                logger.debug("pfSense interfaces unavailable", exc_info=True)
        return {"fw_type": "pfsense", "sys_info": sys_info, "interfaces": interfaces}

    async def health_check(self) -> bool:
        try:
            async with safe_async_client(verify=self.verify_ssl, timeout=10) as client:
                resp = await client.get(f"{self.base}/api/v1/system/info", auth=self._auth())
                return resp.status_code < 400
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


def parse_pfsense_data(info: dict) -> dict:
    data = info.get("data", info) if isinstance(info, dict) else {}
    hostname = data.get("hostname", data.get("name", "unknown"))
    version = data.get("version", {})
    if isinstance(version, dict):
        version = version.get("version", "unknown")
    elif not isinstance(version, str):
        version = str(version)

    uptime_s = _parse_uptime(data.get("uptime", ""))
    cpu_pct = 0.0
    cpu_raw = data.get("cpu_usage", data.get("cpu", None))
    if cpu_raw is not None:
        try:
            cpu_pct = float(cpu_raw)
        except (TypeError, ValueError):
            cpu_pct = 0.0

    mem_pct = 0.0
    mem_raw = data.get("mem_usage", data.get("memory", None))
    if mem_raw is not None:
        try:
            mem_pct = float(mem_raw)
        except (TypeError, ValueError):
            mem_pct = 0.0

    return {
        "fw_type": "pfsense", "version": version, "hostname": hostname,
        "cpu_pct": cpu_pct, "mem_pct": mem_pct, "uptime_s": uptime_s,
        "interfaces": [], "alerts": 0,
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
                raw = await self._pfsense_api().fetch_all()
                data = parse_pfsense_data(raw.get("sys_info", {}))
            else:
                raw = await self._opnsense_api().fetch_all()
                data = parse_opnsense_data(raw)
            return CollectorResult(success=True, data=data)
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc))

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
            privs = sorted({SECTION_PRIVILEGES[k] for k in unreadable if k in SECTION_PRIVILEGES})
            alerts.append(Alert(
                severity="warning", title="Firewall data not readable",
                detail="OPNsense refused or failed: " + ", ".join(unreadable)
                       + (". The API key's user needs: " + ", ".join(privs) if privs else "") + "."))
        return alerts

    async def health_check(self) -> bool:
        fw_type = self.config.get("fw_type", "opnsense")
        if fw_type == "pfsense":
            return await self._pfsense_api().health_check()
        return await self._opnsense_api().health_check()
