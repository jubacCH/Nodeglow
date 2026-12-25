"""Redfish / iDRAC integration – hardware health monitoring."""
from __future__ import annotations

import base64
import logging
from typing import Any

import httpx

from utils.net_safety import safe_async_client

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField

logger = logging.getLogger(__name__)

_SYSTEM_PATHS = [
    "/redfish/v1/Systems/System.Embedded.1",
    "/redfish/v1/Systems/1",
    "/redfish/v1/Systems/Self",
]

_CHASSIS_PATHS = [
    "/redfish/v1/Chassis/System.Embedded.1",
    "/redfish/v1/Chassis/1",
    "/redfish/v1/Chassis/Self",
]


# ── Parser ────────────────────────────────────────────────────────────────────

# Worst first. "Unknown" means the BMC said nothing about it.
_HEALTH_RANK = {"Critical": 3, "Warning": 2, "OK": 1}
# More members than this in a collection (fans, power supplies) are not read:
# every member is one request to a BMC that answers slowly.
_MAX_MEMBERS = 32


def _worst_health(status: Any) -> str:
    """Health of a Redfish Status object: the worse of Health and
    HealthRollup (the rollup covers the parts below it, e.g. a failed DIMM
    under an otherwise healthy system). The State ("Absent", "Disabled")
    when neither is given."""
    if not isinstance(status, dict):
        return "Unknown"
    values = [v for v in (status.get("Health"), status.get("HealthRollup")) if v in _HEALTH_RANK]
    if values:
        return max(values, key=_HEALTH_RANK.__getitem__)
    return status.get("State") or "Unknown"


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _first_num(*values: Any) -> float | None:
    """First value that is a number, 0 included (a stopped fan reads 0)."""
    for value in values:
        num = _num(value)
        if num is not None:
            return num
    return None


def _fan_row(f: dict) -> dict:
    speed = f.get("SpeedPercent") if isinstance(f.get("SpeedPercent"), dict) else {}
    rpm = _first_num(f.get("Reading"), f.get("CurrentReading"), speed.get("SpeedRPM"))
    return {"name": f.get("Name") or f.get("FanName") or f.get("MemberId") or f.get("Id") or "",
            "rpm": int(rpm) if rpm is not None else None,
            "status": _worst_health(f.get("Status"))}


def _psu_row(ps: dict) -> dict:
    # Classic Power resource only; PowerSubsystem keeps readings in a
    # separate Metrics resource per supply, not read here.
    watts = _first_num(ps.get("PowerInputWatts"), ps.get("LastPowerOutputWatts"))
    return {"name": ps.get("Name") or ps.get("MemberId") or ps.get("Id") or "",
            "status": _worst_health(ps.get("Status")),
            "model": ps.get("Model") or "",
            "capacity_w": _num(ps.get("PowerCapacityWatts")),
            "input_w": round(watts, 1) if watts is not None else None,
            "line_input": ps.get("LineInputStatus") or ""}


def parse_redfish_data(system: dict, thermal: dict | None, power: dict | None,
                       fans_new: list[dict] | None = None, psus_new: list[dict] | None = None,
                       thermal_metrics: dict | None = None,
                       environment: dict | None = None) -> dict:
    """Snapshot of one Redfish system and its chassis.

    ``thermal``/``power`` are the classic Chassis Thermal and Power resources.
    The ``*_new`` arguments come from ThermalSubsystem, PowerSubsystem and
    EnvironmentMetrics (Redfish 2020.4 and later), used where the classic
    resources are missing or say nothing.
    """
    overall = _worst_health(system.get("Status"))
    mem_summary = system.get("MemorySummary") or {}
    cpu_summary = system.get("ProcessorSummary") or {}
    mem_health = _worst_health(mem_summary.get("Status"))
    cpu_health = _worst_health(cpu_summary.get("Status"))

    mem_gib = _first_num(mem_summary.get("TotalSystemMemoryGiB"), mem_summary.get("TotalSystemMemoryGB"))
    memory_gb = round(mem_gib, 1) if mem_gib is not None else 0.0
    cpus = _first_num(cpu_summary.get("Count"), cpu_summary.get("LogicalProcessorCount"))
    cpu_count = int(cpus) if cpus is not None else 0

    temperatures: list[dict] = []
    for t in (thermal or {}).get("Temperatures") or []:
        if not isinstance(t, dict):
            continue
        reading = _num(t.get("ReadingCelsius"))
        if reading is None:
            continue
        thresh = _first_num(t.get("UpperThresholdCritical"), t.get("UpperThresholdNonCritical"))
        temperatures.append({
            "name": t.get("Name") or t.get("MemberId") or "", "reading_c": round(reading, 1),
            "status": _worst_health(t.get("Status")),
            "threshold_c": round(thresh, 1) if thresh is not None else None,
        })
    if not temperatures and thermal_metrics:
        # ThermalMetrics carries readings only; health and thresholds live in
        # one Sensor resource each, which would be a request per sensor.
        for t in thermal_metrics.get("TemperatureReadingsCelsius") or []:
            reading = _num(t.get("Reading")) if isinstance(t, dict) else None
            if reading is not None:
                temperatures.append({"name": t.get("DeviceName") or "", "reading_c": round(reading, 1),
                                     "status": "", "threshold_c": None})

    fans = [_fan_row(f) for f in (thermal or {}).get("Fans") or [] if isinstance(f, dict)]
    if not fans and fans_new:
        fans = [_fan_row(f) for f in fans_new if isinstance(f, dict)]

    power_supplies = [_psu_row(ps) for ps in (power or {}).get("PowerSupplies") or [] if isinstance(ps, dict)]
    if not power_supplies and psus_new:
        power_supplies = [_psu_row(ps) for ps in psus_new if isinstance(ps, dict)]

    power_watts: float | None = None
    for ctrl in (power or {}).get("PowerControl") or []:
        if isinstance(ctrl, dict) and _num(ctrl.get("PowerConsumedWatts")) is not None:
            power_watts = round(_num(ctrl["PowerConsumedWatts"]), 1)
            break
    if power_watts is None and environment:
        reading = environment.get("PowerWatts")
        watts = _num(reading.get("Reading")) if isinstance(reading, dict) else None
        power_watts = round(watts, 1) if watts is not None else None

    parts = []
    if mem_health in ("Warning", "Critical"):
        parts.append(f"Memory: {mem_health}")
    if cpu_health in ("Warning", "Critical"):
        parts.append(f"CPU: {cpu_health}")
    for ps in power_supplies:
        if ps["status"] in ("Warning", "Critical"):
            parts.append(f"{ps['name'] or 'Power supply'}: {ps['status']}")
    for kind, rows in (("Fan", fans), ("Temperature", temperatures)):
        bad = [r for r in rows if r["status"] in ("Warning", "Critical")]
        if bad:
            parts.append(f"{len(bad)} {kind.lower()}{'s' if len(bad) > 1 else ''} not OK")
    # A part the BMC itself reports worse than the system (some BMCs leave
    # the system's own Health at OK) makes the whole server that bad.
    component_worst = max([mem_health, cpu_health] + [r["status"] for r in power_supplies + fans + temperatures],
                          key=lambda h: _HEALTH_RANK.get(h, 0), default="Unknown")
    if _HEALTH_RANK.get(component_worst, 0) > _HEALTH_RANK.get(overall, 0) and component_worst in ("Warning", "Critical"):
        overall = component_worst
    health_summary = ", ".join(parts) if parts else overall

    return {
        "hostname": system.get("HostName") or system.get("Name") or "",
        "manufacturer": system.get("Manufacturer") or "",
        "model": system.get("Model") or "",
        "serial": system.get("SerialNumber") or "",
        "bios_version": system.get("BiosVersion") or "",
        "status": overall, "healthy": overall == "OK",
        "power_state": system.get("PowerState") or "Unknown",
        "cpu_count": cpu_count, "memory_gb": memory_gb,
        "memory_health": mem_health, "cpu_health": cpu_health,
        "temperatures": temperatures, "fans": fans, "power_supplies": power_supplies,
        "power_watts": power_watts, "health_summary": health_summary,
    }


# ── API Client ────────────────────────────────────────────────────────────────


class RedfishError(Exception):
    """A collection failure, worded for the operator."""


def _named_http_error(exc: httpx.HTTPStatusError, what: str) -> RedfishError:
    code = exc.response.status_code
    if code == 401:
        return RedfishError(
            f"The BMC rejected the login (401 Unauthorized) when reading {what}. Check the user name and "
            "password; a local BMC account with at least the read-only role is enough.")
    if code == 403:
        return RedfishError(
            f"The BMC user may not read {what} (403 Forbidden). Give the account at least the "
            "read-only (Login) privilege.")
    return RedfishError(f"The BMC answered {code} when reading {what}.")


class RedfishAPI:
    def __init__(self, host: str, username: str, password: str, verify_ssl: bool = True):
        self.base = host.rstrip("/")
        self.username = username
        self.password = password
        self.verify_ssl = verify_ssl

    def _headers(self) -> dict:
        cred = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
        return {"Authorization": f"Basic {cred}", "Accept": "application/json"}

    async def _get(self, client: httpx.AsyncClient, path: str) -> dict:
        resp = await client.get(f"{self.base}{path}", headers=self._headers(), timeout=20.0)
        resp.raise_for_status()
        return resp.json()

    async def _optional(self, client: httpx.AsyncClient, path: str | None) -> dict | None:
        """A resource that not every BMC has: None when it cannot be read."""
        if not path:
            return None
        try:
            data = await self._get(client, path)
            return data if isinstance(data, dict) else None
        except Exception:
            logger.debug("Redfish resource %s unavailable", path, exc_info=True)
            return None

    async def _members(self, client: httpx.AsyncClient, path: str | None) -> list[dict]:
        coll = await self._optional(client, path)
        out: list[dict] = []
        for member in ((coll or {}).get("Members") or [])[:_MAX_MEMBERS]:
            link = member.get("@odata.id") if isinstance(member, dict) else None
            # Expanded collections carry the members themselves.
            item = member if isinstance(member, dict) and "Status" in member else await self._optional(client, link)
            if item:
                out.append(item)
        return out

    async def _try_paths(self, client: httpx.AsyncClient, paths: list[str]) -> tuple[str, dict]:
        last_exc: Exception | None = None
        for path in paths:
            try:
                data = await self._get(client, path)
                return path, data
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (401, 403):
                    raise _named_http_error(exc, "the system") from exc
                last_exc = exc
            except Exception as exc:
                last_exc = exc
        if isinstance(last_exc, httpx.HTTPStatusError):
            raise RedfishError(
                "No Redfish computer system found at this address (the BMC answered "
                f"{last_exc.response.status_code}). Check the Host URL: it is the BMC's address, "
                "e.g. https://idrac.example.") from last_exc
        raise last_exc or RuntimeError("No valid path found")

    @staticmethod
    def _link(doc: dict | None, key: str) -> str | None:
        value = (doc or {}).get(key)
        return value.get("@odata.id") if isinstance(value, dict) else None

    async def fetch_all(self) -> dict:
        # Client-level timeout so the chained fallback path walks (multiple
        # sequential requests) cannot stack into an unbounded total wait.
        async with safe_async_client(verify=self.verify_ssl, timeout=20.0) as client:
            try:
                root = await self._get(client, "/redfish/v1/")
                system_link = self._link(root, "Systems")
                chassis_link = self._link(root, "Chassis")
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (401, 403):
                    raise _named_http_error(exc, "the service root") from exc
                logger.debug("Redfish service root unavailable, probing known paths", exc_info=True)
                system_link = None
                chassis_link = None
            except (httpx.TransportError, httpx.InvalidURL):
                # No connection at all: probing other paths cannot help.
                raise
            except Exception:
                logger.debug("Redfish service root unreadable, probing known paths", exc_info=True)
                system_link = None
                chassis_link = None

            system: dict = {}
            if system_link:
                # The service root answers without a login on every BMC; the
                # systems collection is the first request that needs one.
                try:
                    coll = await self._get(client, system_link)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in (401, 403):
                        raise _named_http_error(exc, "the system list") from exc
                    logger.debug("Redfish systems collection %s unreadable", system_link, exc_info=True)
                    coll = {}
                members = coll.get("Members") or []
                if members:
                    try:
                        system = await self._get(client, members[0].get("@odata.id"))
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code in (401, 403):
                            raise _named_http_error(exc, "the system") from exc
                        logger.debug("Redfish system unreadable", exc_info=True)

            if not system:
                _, system = await self._try_paths(client, _SYSTEM_PATHS)

            chassis_path: str | None = None
            if chassis_link:
                coll = await self._optional(client, chassis_link) or {}
                members = coll.get("Members") or []
                if members and isinstance(members[0], dict):
                    chassis_path = members[0].get("@odata.id")
            if not chassis_path:
                try:
                    chassis_path, _ = await self._try_paths(client, _CHASSIS_PATHS)
                except Exception:
                    logger.debug("no Redfish chassis path found", exc_info=True)
                    chassis_path = None

            thermal = power = thermal_metrics = environment = None
            fans_new: list[dict] = []
            psus_new: list[dict] = []
            if chassis_path:
                chassis = await self._optional(client, chassis_path) or {}
                thermal = await self._optional(client, self._link(chassis, "Thermal") or f"{chassis_path}/Thermal")
                power = await self._optional(client, self._link(chassis, "Power") or f"{chassis_path}/Power")
                # Newer BMCs drop the deprecated Thermal/Power resources.
                if not (thermal or {}).get("Fans") or not (thermal or {}).get("Temperatures"):
                    subsystem = await self._optional(client, self._link(chassis, "ThermalSubsystem"))
                    if not (thermal or {}).get("Fans"):
                        fans_new = await self._members(client, self._link(subsystem, "Fans"))
                    if not (thermal or {}).get("Temperatures"):
                        thermal_metrics = await self._optional(client, self._link(subsystem, "ThermalMetrics"))
                if not (power or {}).get("PowerSupplies"):
                    subsystem = await self._optional(client, self._link(chassis, "PowerSubsystem"))
                    psus_new = await self._members(client, self._link(subsystem, "PowerSupplies"))
                if not (power or {}).get("PowerControl"):
                    environment = await self._optional(client, self._link(chassis, "EnvironmentMetrics"))

        return parse_redfish_data(system, thermal, power, fans_new=fans_new, psus_new=psus_new,
                                  thermal_metrics=thermal_metrics, environment=environment)

    async def health_check(self) -> bool:
        try:
            async with safe_async_client(verify=self.verify_ssl, timeout=20.0) as client:
                await self._get(client, "/redfish/v1/")
            return True
        except Exception:
            return False


# ── Integration Plugin ────────────────────────────────────────────────────────


class RedfishIntegration(BaseIntegration):
    name = "redfish"
    display_name = "Redfish / iDRAC"
    icon = "dell"
    color = "purple"
    icon_svg = '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M4 6h16v2H4zm0 5h16v2H4zm0 5h16v2H4z"/></svg>'
    description = "Monitor server hardware via Redfish (Dell iDRAC, HPE iLO, etc.)."

    config_fields = [
        ConfigField(key="host", label="Host URL", field_type="url",
                    placeholder="https://idrac.local"),
        ConfigField(key="username", label="Username", placeholder="root"),
        ConfigField(key="password", label="Password", field_type="password", encrypted=True),
        ConfigField(key="verify_ssl", label="Verify SSL", field_type="checkbox",
                    required=False, default=True),
    ]

    def _api(self) -> RedfishAPI:
        return RedfishAPI(
            host=self.config["host"],
            username=self.config["username"],
            password=self.config["password"],
            verify_ssl=self.config.get("verify_ssl", True),
        )

    async def collect(self) -> CollectorResult:
        try:
            data = await self._api().fetch_all()
            return CollectorResult(success=True, data=data)
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc))

    def parse_alerts(self, data: dict) -> list[Alert]:
        bad = {"Warning": "warning", "Critical": "critical"}
        alerts: list[Alert] = []
        status = data.get("status")
        if status in bad:
            alerts.append(Alert(severity=bad[status], title="Server health degraded",
                                detail=data.get("health_summary") or f"System health: {status}"))
        if (data.get("power_state") or "").lower() == "off":
            alerts.append(Alert(severity="critical", title="Server powered off",
                                detail=f"{data.get('hostname') or 'Server'} reports power state Off"))
        for kind, label, rows in (("Temperature", "Temperature sensor", data.get("temperatures")),
                                  ("Fan", "Fan sensor", data.get("fans")),
                                  ("Power supply", "Power supply", data.get("power_supplies"))):
            for row in rows or []:
                if row.get("status") in bad:
                    alerts.append(Alert(severity=bad[row["status"]], title=f"{label} {row['status'].lower()}",
                                        detail=f"{row.get('name', '?')}: {row['status']}",
                                        entity=f"{kind.lower()}: {row.get('name', '?')}"))
        return alerts

    async def health_check(self) -> bool:
        return await self._api().health_check()
