"""VMware ESXi integration – a standalone host (no vCenter) through the vSphere Web Services API.

A standalone ESXi has no vSphere Automation REST API, so this talks SOAP to
``/sdk``: RetrieveServiceContent, Login, one ContainerView over hosts, VMs and
datastores read with the PropertyCollector, the realtime network and disk
counters, then Logout (always, also on errors). Read-only: no method that
changes state is ever called, a read-only ESXi role is enough.
"""
from __future__ import annotations

import logging
import math
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from xml.sax.saxutils import escape

import httpx

from utils.net_safety import safe_async_client

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField, Threshold

log = logging.getLogger(__name__)

# vim25 7.0 is understood by ESXi 7.0 and 8.0; the properties used here are older.
SOAP_ACTION = "urn:vim25/7.0"
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
PAGE_SIZE = 500
# PerformanceManager realtime interval (20 s samples, kept for about an hour).
REALTIME_INTERVAL = 20

_XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"
_INT_TYPES = {"long", "int", "short", "byte"}
_FLOAT_TYPES = {"double", "float"}

HOST_PROPS = (
    "name", "overallStatus",
    "runtime.connectionState", "runtime.powerState", "runtime.inMaintenanceMode", "runtime.bootTime",
    "summary.hardware.vendor", "summary.hardware.model", "summary.hardware.cpuModel",
    "summary.hardware.cpuMhz", "summary.hardware.numCpuCores", "summary.hardware.numCpuThreads",
    "summary.hardware.memorySize",
    "summary.quickStats.overallCpuUsage", "summary.quickStats.overallMemoryUsage",
    "summary.quickStats.uptime",
)
VM_PROPS = (
    "name", "overallStatus", "runtime.powerState",
    "summary.config.numCpu", "summary.config.memorySizeMB", "summary.config.template",
    "summary.config.guestFullName",
    "summary.guest.ipAddress", "summary.guest.hostName", "summary.guest.toolsRunningStatus",
    "summary.quickStats.overallCpuUsage", "summary.quickStats.guestMemoryUsage",
    "summary.quickStats.hostMemoryUsage", "summary.quickStats.uptimeSeconds",
    "summary.storage.committed",
)
DATASTORE_PROPS = (
    "name", "overallStatus", "summary.type", "summary.capacity", "summary.freeSpace", "summary.accessible",
)
# Host counters read from the PerformanceManager: (group, name, rollup) -> snapshot key, KB/s.
PERF_COUNTERS = {
    ("net", "usage", "average"): "net_kbps",
    ("disk", "usage", "average"): "disk_kbps",
}

_BAD_STATUS = {"yellow": "warning", "red": "critical"}


class SoapError(Exception):
    """A SOAP call failed; ``fault`` is the server's fault string if it sent one."""

    def __init__(self, message: str, fault: str | None = None):
        super().__init__(message)
        self.fault = fault


# ── XML helpers ───────────────────────────────────────────────────────────────


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name: str):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _children(el, name: str) -> list:
    return [c for c in el if _local(c.tag) == name]


def _text(el, name: str) -> str | None:
    c = _child(el, name) if el is not None else None
    return c.text if c is not None and c.text is not None else None


def _typed(el):
    """A primitive vim25 value with its xsi:type applied; enums and strings stay text."""
    text = el.text or ""
    kind = (el.get(_XSI_TYPE) or "").rsplit(":", 1)[-1]
    try:
        if kind in _INT_TYPES:
            return int(text)
        if kind in _FLOAT_TYPES:
            return float(text)
    except ValueError:
        return None
    if kind == "boolean":
        return text == "true"
    return text


def _body(xml: bytes):
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        raise SoapError("invalid XML response") from None
    body = _child(root, "Body")
    if body is None or len(body) == 0:
        raise SoapError("empty SOAP response")
    return body[0]


def _fault_text(xml: bytes) -> str | None:
    try:
        first = _body(xml)
    except SoapError:
        return None
    if _local(first.tag) != "Fault":
        return None
    fault = _text(first, "faultstring")
    return fault.strip()[:300] if fault else None


def _moref(el) -> tuple[str, str] | None:
    if el is None or not el.text:
        return None
    return el.get("type") or "", el.text


def _x(value: str) -> str:
    return escape(value, {'"': "&quot;"})


# ── Pure parsers ──────────────────────────────────────────────────────────────


def _num(value) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    return None


def _s(value) -> str | None:
    return str(value) if value not in (None, "") else None


def _pct(part, total) -> float | None:
    part, total = _num(part), _num(total)
    if part is None or total is None or total <= 0:
        return None
    return round(min(max(part, 0) / total * 100, 100.0), 1)


def parse_service_content(response) -> dict:
    """The managed objects and the ``about`` block from RetrieveServiceContent."""
    rv = _child(response, "returnval")
    if rv is None:
        raise SoapError("no service content")
    refs = {}
    for key in ("rootFolder", "propertyCollector", "viewManager", "sessionManager", "perfManager"):
        ref = _moref(_child(rv, key))
        refs[key] = ref[1] if ref else None
    about = _child(rv, "about")
    refs["about"] = {
        "full_name": _s(_text(about, "fullName")),
        "version": _s(_text(about, "version")),
        "build": _s(_text(about, "build")),
        "api_version": _s(_text(about, "apiVersion")),
        "product_line": _s(_text(about, "productLineId")),
        "api_type": _s(_text(about, "apiType")),
    }
    return refs


def parse_objects(response) -> tuple[list[dict], str | None]:
    """ObjectContents of a (Continue)RetrievePropertiesEx answer and the paging token."""
    rv = _child(response, "returnval")
    if rv is None:  # nothing matched
        return [], None
    out = []
    for obj in _children(rv, "objects"):
        ref = _moref(_child(obj, "obj"))
        if not ref:
            continue
        props = {}
        for ps in _children(obj, "propSet"):
            name, val = _text(ps, "name"), _child(ps, "val")
            if name and val is not None:
                props[name] = _typed(val) if len(val) == 0 else val
        out.append({"type": ref[0], "id": ref[1], "props": props})
    return out, _text(rv, "token")


def parse_perf_counters(objects: list[dict]) -> dict[int, str]:
    """counter id -> snapshot key for the counters in PERF_COUNTERS."""
    out: dict[int, str] = {}
    for o in objects:
        arr = o["props"].get("perfCounter")
        if arr is None or isinstance(arr, (str, int, float, bool)):
            continue
        for info in _children(arr, "PerfCounterInfo"):
            group = _text(_child(info, "groupInfo"), "key")
            name = _text(_child(info, "nameInfo"), "key")
            key = PERF_COUNTERS.get((group, name, _text(info, "rollupType")))
            try:
                cid = int(_text(info, "key") or "")
            except ValueError:
                continue
            if key:
                out[cid] = key
    return out


def parse_perf_values(response, counters: dict[int, str]) -> dict[str, dict[str, float]]:
    """entity id -> {snapshot key: latest value} from a QueryPerf answer (aggregate instance only)."""
    out: dict[str, dict[str, float]] = {}
    for rv in _children(response, "returnval"):
        ref = _moref(_child(rv, "entity"))
        if not ref:
            continue
        for series in _children(rv, "value"):
            mid = _child(series, "id")
            if mid is None or (_text(mid, "instance") or ""):
                continue
            try:
                key = counters.get(int(_text(mid, "counterId") or ""))
            except ValueError:
                continue
            samples = [s.text for s in _children(series, "value") if s.text]
            if not key or not samples:
                continue
            try:
                value = float(samples[-1])
            except ValueError:
                continue
            if value >= 0:  # -1 means "no sample"
                out.setdefault(ref[1], {})[key] = value
    return out


def parse_host(o: dict) -> dict:
    p = o["props"]
    mhz, cores = _num(p.get("summary.hardware.cpuMhz")), _num(p.get("summary.hardware.numCpuCores"))
    cpu_total = mhz * cores if mhz is not None and cores is not None else None
    cpu_used = _num(p.get("summary.quickStats.overallCpuUsage"))
    mem_total = _num(p.get("summary.hardware.memorySize"))
    mem_used_mb = _num(p.get("summary.quickStats.overallMemoryUsage"))
    mem_used = mem_used_mb * 1024 * 1024 if mem_used_mb is not None else None
    maint = p.get("runtime.inMaintenanceMode")
    return {
        "id": o["id"],
        "name": str(p.get("name") or o["id"]),
        "connection_state": _s(p.get("runtime.connectionState")),
        "power_state": _s(p.get("runtime.powerState")),
        "maintenance": maint if isinstance(maint, bool) else None,
        "overall_status": _s(p.get("overallStatus")),
        "vendor": _s(p.get("summary.hardware.vendor")),
        "model": _s(p.get("summary.hardware.model")),
        "cpu_model": _s(p.get("summary.hardware.cpuModel")),
        "cpu_cores": cores,
        "cpu_threads": _num(p.get("summary.hardware.numCpuThreads")),
        "cpu_mhz_total": cpu_total,
        "cpu_used_mhz": cpu_used,
        "cpu_pct": _pct(cpu_used, cpu_total),
        "mem_total": mem_total,
        "mem_used": mem_used,
        "mem_pct": _pct(mem_used, mem_total),
        "uptime_s": _num(p.get("summary.quickStats.uptime")),
        "boot_time": _s(p.get("runtime.bootTime")),
        "net_kbps": None,
        "disk_kbps": None,
    }


def parse_vm(o: dict) -> dict:
    p = o["props"]
    template = p.get("summary.config.template")
    return {
        "id": o["id"],
        "name": str(p.get("name") or o["id"]),
        "power_state": _s(p.get("runtime.powerState")),
        "overall_status": _s(p.get("overallStatus")),
        "template": template if isinstance(template, bool) else None,
        "cpu_count": _num(p.get("summary.config.numCpu")),
        "memory_mib": _num(p.get("summary.config.memorySizeMB")),
        "cpu_used_mhz": _num(p.get("summary.quickStats.overallCpuUsage")),
        "guest_mem_mib": _num(p.get("summary.quickStats.guestMemoryUsage")),
        "host_mem_mib": _num(p.get("summary.quickStats.hostMemoryUsage")),
        "uptime_s": _num(p.get("summary.quickStats.uptimeSeconds")),
        "storage_committed": _num(p.get("summary.storage.committed")),
        "guest_os": _s(p.get("summary.config.guestFullName")),
        "guest_hostname": _s(p.get("summary.guest.hostName")),
        "ip_address": _s(p.get("summary.guest.ipAddress")),
        "tools_status": _s(p.get("summary.guest.toolsRunningStatus")),
    }


def parse_datastore(o: dict) -> dict:
    p = o["props"]
    cap, free = _num(p.get("summary.capacity")), _num(p.get("summary.freeSpace"))
    used = pct = None
    if cap is not None and free is not None and cap > 0:
        used = max(cap - free, 0)
        pct = round(used / cap * 100, 1)
    accessible = p.get("summary.accessible")
    return {
        "id": o["id"],
        "name": str(p.get("name") or o["id"]),
        "type": _s(p.get("summary.type")),
        "accessible": accessible if isinstance(accessible, bool) else None,
        "overall_status": _s(p.get("overallStatus")),
        "capacity": cap,
        "free_space": free,
        "used": used,
        "pct": pct,
    }


def build_snapshot(now: datetime, about: dict | None, objects: list[dict],
                   perf: dict[str, dict[str, float]], unavailable: list[str]) -> dict:
    hosts = sorted((parse_host(o) for o in objects if o["type"] == "HostSystem"),
                   key=lambda h: h["name"].lower())
    vms = sorted((parse_vm(o) for o in objects if o["type"] == "VirtualMachine"),
                 key=lambda v: v["name"].lower())
    datastores = sorted((parse_datastore(o) for o in objects if o["type"] == "Datastore"),
                        key=lambda d: d["name"].lower())
    for h in hosts:
        h.update(perf.get(h["id"], {}))
    real_vms = [v for v in vms if not v["template"]]
    return {
        "collected_at": now.astimezone(timezone.utc).isoformat(),
        "about": about,
        "hosts": hosts,
        "vms": vms,
        "datastores": datastores,
        "totals": {
            "hosts_total": len(hosts),
            "hosts_connected": sum(1 for h in hosts if h["connection_state"] == "connected"),
            "vms_total": len(real_vms),
            "vms_powered_on": sum(1 for v in real_vms if v["power_state"] == "poweredOn"),
            "templates_total": len(vms) - len(real_vms),
            "datastores_total": len(datastores),
        },
        "unavailable": unavailable,
    }


# ── API client ────────────────────────────────────────────────────────────────


def normalize_base(host: str) -> str:
    base = (host or "").strip().rstrip("/")
    if base and "://" not in base:
        base = "https://" + base
    for suffix in ("/sdk", "/ui"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base.split("/ui/#", 1)[0].rstrip("/")


def _envelope(body: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
            'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            f"<soapenv:Body>{body}</soapenv:Body></soapenv:Envelope>")


def _prop_spec(kind: str, paths) -> str:
    return (f"<propSet><type>{kind}</type><all>false</all>"
            + "".join(f"<pathSet>{p}</pathSet>" for p in paths) + "</propSet>")


class EsxiAPI:
    def __init__(self, host: str, username: str, password: str, verify_ssl: bool = True):
        self.base = normalize_base(host)
        self.username = username or ""
        self.password = password or ""
        self.verify_ssl = verify_ssl

    async def call(self, client: httpx.AsyncClient, body: str):
        try:
            resp = await client.post(
                f"{self.base}/sdk", content=_envelope(body).encode(),
                headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": SOAP_ACTION},
            )
        except httpx.HTTPError as exc:
            raise SoapError(type(exc).__name__) from None
        if len(resp.content) > MAX_RESPONSE_BYTES:
            raise SoapError("response too large")
        if resp.status_code != 200:
            fault = _fault_text(resp.content)
            raise SoapError(f"HTTP {resp.status_code}" + (f": {fault}" if fault else ""), fault)
        return _body(resp.content)

    async def service_content(self, client: httpx.AsyncClient) -> dict:
        resp = await self.call(
            client, '<RetrieveServiceContent xmlns="urn:vim25">'
                    '<_this type="ServiceInstance">ServiceInstance</_this></RetrieveServiceContent>')
        return parse_service_content(resp)

    async def login(self, client: httpx.AsyncClient, sc: dict) -> None:
        if not sc.get("sessionManager"):
            raise ValueError("ESXi did not announce a session manager")
        try:
            await self.call(
                client,
                f'<Login xmlns="urn:vim25"><_this type="SessionManager">{_x(sc["sessionManager"])}</_this>'
                f"<userName>{_x(self.username)}</userName><password>{_x(self.password)}</password></Login>")
        except SoapError as exc:
            if exc.fault and ("login" in exc.fault.lower() or "password" in exc.fault.lower()):
                raise ValueError("ESXi login failed: invalid user name or password") from None
            raise ValueError(f"ESXi login failed: {exc}") from None

    async def logout(self, client: httpx.AsyncClient, sc: dict) -> None:
        try:
            await self.call(client, f'<Logout xmlns="urn:vim25"><_this type="SessionManager">'
                                    f'{_x(sc["sessionManager"])}</_this></Logout>')
        except Exception as exc:  # the session then expires on its own
            log.warning("ESXi session could not be closed: %s", type(exc).__name__)

    async def retrieve(self, client: httpx.AsyncClient, pc: str, spec: str) -> list[dict]:
        resp = await self.call(
            client, f'<RetrievePropertiesEx xmlns="urn:vim25"><_this type="PropertyCollector">{_x(pc)}</_this>'
                    f"<specSet>{spec}</specSet><options><maxObjects>{PAGE_SIZE}</maxObjects></options>"
                    "</RetrievePropertiesEx>")
        objects, token = parse_objects(resp)
        while token:
            resp = await self.call(
                client, f'<ContinueRetrievePropertiesEx xmlns="urn:vim25">'
                        f'<_this type="PropertyCollector">{_x(pc)}</_this><token>{_x(token)}</token>'
                        "</ContinueRetrievePropertiesEx>")
            more, token = parse_objects(resp)
            objects.extend(more)
        return objects

    async def inventory(self, client: httpx.AsyncClient, sc: dict) -> list[dict]:
        resp = await self.call(
            client, f'<CreateContainerView xmlns="urn:vim25"><_this type="ViewManager">{_x(sc["viewManager"])}</_this>'
                    f'<container type="Folder">{_x(sc["rootFolder"])}</container>'
                    "<type>HostSystem</type><type>VirtualMachine</type><type>Datastore</type>"
                    "<recursive>true</recursive></CreateContainerView>")
        view = _text(resp, "returnval")
        if not view:
            raise SoapError("no container view")
        try:
            spec = (_prop_spec("HostSystem", HOST_PROPS) + _prop_spec("VirtualMachine", VM_PROPS)
                    + _prop_spec("Datastore", DATASTORE_PROPS)
                    + f'<objectSet><obj type="ContainerView">{_x(view)}</obj><skip>true</skip>'
                      '<selectSet xsi:type="TraversalSpec"><name>view</name><type>ContainerView</type>'
                      "<path>view</path><skip>false</skip></selectSet></objectSet>")
            return await self.retrieve(client, sc["propertyCollector"], spec)
        finally:
            try:
                await self.call(client, f'<DestroyView xmlns="urn:vim25"><_this type="ContainerView">'
                                        f"{_x(view)}</_this></DestroyView>")
            except Exception as exc:  # views die with the session
                log.debug("ESXi container view not destroyed: %s", type(exc).__name__)

    async def host_perf(self, client: httpx.AsyncClient, sc: dict, host_ids: list[str]) -> dict:
        pm = sc.get("perfManager")
        if not pm or not host_ids:
            return {}
        objects = await self.retrieve(
            client, sc["propertyCollector"],
            _prop_spec("PerformanceManager", ("perfCounter",))
            + f'<objectSet><obj type="PerformanceManager">{_x(pm)}</obj><skip>false</skip></objectSet>')
        counters = parse_perf_counters(objects)
        if not counters:
            raise SoapError("network and disk counters not offered")
        metric_ids = "".join(f"<metricId><counterId>{cid}</counterId><instance></instance></metricId>"
                             for cid in sorted(counters))
        specs = "".join(f'<querySpec><entity type="HostSystem">{_x(h)}</entity><maxSample>1</maxSample>'
                        f"{metric_ids}<intervalId>{REALTIME_INTERVAL}</intervalId></querySpec>"
                        for h in host_ids)
        resp = await self.call(
            client, f'<QueryPerf xmlns="urn:vim25"><_this type="PerformanceManager">{_x(pm)}</_this>'
                    f"{specs}</QueryPerf>")
        return parse_perf_values(resp, counters)

    async def fetch_all(self) -> dict:
        if not self.base or not self.username or not self.password:
            raise ValueError("Host, username and password are required")
        now = datetime.now(timezone.utc)
        unavailable: list[str] = []
        async with safe_async_client(verify=self.verify_ssl, timeout=30.0) as client:
            try:
                sc = await self.service_content(client)
            except SoapError as exc:
                raise ValueError(f"ESXi not reachable at /sdk: {exc}") from None
            if any(not sc.get(k) for k in ("propertyCollector", "viewManager", "rootFolder")):
                raise ValueError("ESXi service content is incomplete")
            await self.login(client, sc)
            try:
                try:
                    objects = await self.inventory(client, sc)
                except SoapError as exc:
                    raise ValueError(f"ESXi inventory request failed: {exc}") from None
                perf: dict = {}
                try:
                    perf = await self.host_perf(client, sc, [o["id"] for o in objects
                                                             if o["type"] == "HostSystem"])
                except SoapError as exc:
                    unavailable.append(f"network and disk throughput ({exc})")
            finally:
                await self.logout(client, sc)
        return build_snapshot(now, sc.get("about"), objects, perf, unavailable)


# ── Integration Plugin ────────────────────────────────────────────────────────


class EsxiIntegration(BaseIntegration):
    name = "esxi"
    display_name = "VMware ESXi"
    icon = "vmware"
    color = "emerald"
    description = ("Monitor a standalone VMware ESXi host without vCenter (read-only): host CPU, memory, "
                   "network and disk, health status, VMs and datastores.")
    default_interval_seconds = 60

    config_fields = [
        ConfigField(key="host", label="ESXi URL", field_type="url", placeholder="https://esxi.local"),
        ConfigField(key="username", label="Username", field_type="text",
                    placeholder="User with the read-only role, e.g. nodeglow-ro"),
        ConfigField(key="password", label="Password", field_type="password", encrypted=True),
        ConfigField(key="verify_ssl", label="Verify SSL", field_type="checkbox", required=False, default=True),
    ]

    alert_thresholds = (
        Threshold("host_cpu_warn_pct", "Host CPU usage warning", 85, "%", 1, 100),
        Threshold("host_cpu_crit_pct", "Host CPU usage critical", 95, "%", 1, 100),
        Threshold("host_mem_warn_pct", "Host memory usage warning", 90, "%", 1, 100),
        Threshold("host_mem_crit_pct", "Host memory usage critical", 97, "%", 1, 100),
        Threshold("datastore_warn_pct", "Datastore usage warning", 80, "%", 1, 100),
        Threshold("datastore_crit_pct", "Datastore usage critical", 90, "%", 1, 100),
    )

    def _api(self) -> EsxiAPI:
        return EsxiAPI(
            host=self.config.get("host", ""),
            username=self.config.get("username", ""),
            password=self.config.get("password", ""),
            verify_ssl=self.config.get("verify_ssl", True),
        )

    async def collect(self) -> CollectorResult:
        try:
            return CollectorResult(success=True, data=await self._api().fetch_all())
        except ValueError as exc:
            return CollectorResult(success=False, error=str(exc))
        except Exception as exc:  # never echo str(exc): it may carry request details
            log.warning("ESXi collection failed: %s", type(exc).__name__)
            return CollectorResult(success=False, error=f"Collection failed: {type(exc).__name__}")

    def _usage_alert(self, alerts: list[Alert], pct, warn_key: str, crit_key: str,
                     title: str, detail: str, entity: str, host: str = "") -> None:
        if not isinstance(pct, (int, float)) or isinstance(pct, bool):
            return
        if pct >= self.threshold(crit_key):
            sev = "critical"
        elif pct >= self.threshold(warn_key):
            sev = "warning"
        else:
            return
        alerts.append(Alert(severity=sev, title=title, detail=f"{detail}: {pct:.1f}% used",
                            entity=entity, host=host))

    def parse_alerts(self, data: dict) -> list[Alert]:
        alerts: list[Alert] = []
        if not isinstance(data, dict):
            return alerts

        for h in data.get("hosts") or []:
            if not isinstance(h, dict):
                continue
            name = h.get("name") or h.get("id") or "?"
            entity = f"host: {name}"
            state = h.get("connection_state")
            if state and state != "connected":
                label = "not responding" if state == "notResponding" else state
                alerts.append(Alert(severity="critical", title=f"ESXi host {name} {label}",
                                    detail=f"Connection state {state}", entity=entity, host=name))
                continue  # the remaining values are stale
            sev = _BAD_STATUS.get(h.get("overall_status") or "")
            if sev:
                # The colour stays out of the title: yellow -> red is one problem getting worse.
                alerts.append(Alert(severity=sev, title=f"ESXi host {name} health degraded",
                                    detail=f"Overall status is {h['overall_status']} (expected green)",
                                    entity=f"{entity} status", host=name))
            self._usage_alert(alerts, h.get("cpu_pct"), "host_cpu_warn_pct", "host_cpu_crit_pct",
                              f"ESXi host {name} CPU high", f"{name} CPU", f"{entity} cpu", name)
            self._usage_alert(alerts, h.get("mem_pct"), "host_mem_warn_pct", "host_mem_crit_pct",
                              f"ESXi host {name} memory high", f"{name} memory", f"{entity} memory", name)

        for d in data.get("datastores") or []:
            if not isinstance(d, dict):
                continue
            name = d.get("name") or d.get("id") or "?"
            if d.get("accessible") is False:
                alerts.append(Alert(severity="critical", title=f"Datastore {name} inaccessible",
                                    detail=f"ESXi reports datastore {name} as not accessible",
                                    entity=f"datastore: {name} access"))
                continue
            pct = d.get("pct")
            if isinstance(pct, (int, float)) and pct >= self.threshold("datastore_warn_pct"):
                full = pct >= self.threshold("datastore_crit_pct")
                alerts.append(Alert(severity="critical" if full else "warning",
                                    title=f"Datastore {name} {'nearly full' if full else 'filling up'}",
                                    detail=f"{name}: {pct:.1f}% used", entity=f"datastore: {name}"))

        for v in data.get("vms") or []:
            if not isinstance(v, dict):
                continue
            sev = _BAD_STATUS.get(v.get("overall_status") or "")
            if sev:
                name = v.get("name") or v.get("id") or "?"
                alerts.append(Alert(severity=sev, title=f"VM {name} health degraded",
                                    detail=f"Overall status is {v['overall_status']} (expected green)",
                                    entity=f"VM: {name}"))
        return alerts

    async def health_check(self) -> bool:
        api = self._api()
        if not api.base or not api.username or not api.password:
            return False
        try:
            async with safe_async_client(verify=api.verify_ssl, timeout=10.0) as client:
                sc = await api.service_content(client)
                await api.login(client, sc)
                await api.logout(client, sc)
            return True
        except Exception:
            return False
