"""Standalone ESXi integration: SOAP parsing, alerts and collect() through a mocked transport."""
import re
from datetime import datetime, timezone

import httpx
import pytest

from integrations import esxi
from integrations.esxi import EsxiIntegration, build_snapshot, normalize_base

CONFIG = {"host": "https://esxi.example.com/ui/#/host", "username": "nodeglow-ro",
          "password": "pw-secret", "verify_ssl": False}
GB = 1024 ** 3

_ENV = ('<?xml version="1.0" encoding="UTF-8"?>'
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><soapenv:Body>{}</soapenv:Body></soapenv:Envelope>')

SERVICE_CONTENT = (
    '<RetrieveServiceContentResponse xmlns="urn:vim25"><returnval>'
    '<rootFolder type="Folder">ha-folder-root</rootFolder>'
    '<propertyCollector type="PropertyCollector">ha-property-collector</propertyCollector>'
    '<viewManager type="ViewManager">ViewManager</viewManager>'
    '<about><fullName>VMware ESXi 8.0.3 build-24674464</fullName><version>8.0.3</version>'
    '<build>24674464</build><apiVersion>8.0.3.0</apiVersion><productLineId>embeddedEsx</productLineId>'
    '<apiType>HostAgent</apiType></about>'
    '<sessionManager type="SessionManager">ha-sessionmgr</sessionManager>'
    '<perfManager type="PerformanceManager">ha-perfmgr</perfManager>'
    '</returnval></RetrieveServiceContentResponse>'
)


def _prop(name: str, value, xsi: str = "xsd:string") -> str:
    return f'<propSet><name>{name}</name><val xsi:type="{xsi}">{value}</val></propSet>'


HOST = (
    '<objects><obj type="HostSystem">ha-host</obj>'
    + _prop("name", "esx01.lab")
    + _prop("overallStatus", "green", "ManagedEntityStatus")
    + _prop("runtime.connectionState", "connected", "HostSystemConnectionState")
    + _prop("runtime.powerState", "poweredOn", "HostSystemPowerState")
    + _prop("runtime.inMaintenanceMode", "false", "xsd:boolean")
    + _prop("summary.hardware.cpuMhz", "2000", "xsd:int")
    + _prop("summary.hardware.numCpuCores", "8", "xsd:short")
    + _prop("summary.hardware.memorySize", str(64 * GB), "xsd:long")
    + _prop("summary.quickStats.overallCpuUsage", "4000", "xsd:int")
    + _prop("summary.quickStats.overallMemoryUsage", str(32 * 1024), "xsd:int")
    + _prop("summary.quickStats.uptime", "3600", "xsd:int")
    + "</objects>"
)
VM = (
    '<objects><obj type="VirtualMachine">1</obj>'
    + _prop("name", "web &amp; db")
    + _prop("runtime.powerState", "poweredOn", "VirtualMachinePowerState")
    + _prop("summary.config.template", "false", "xsd:boolean")
    + _prop("summary.config.numCpu", "4", "xsd:int")
    + _prop("summary.config.memorySizeMB", "8192", "xsd:int")
    + _prop("summary.guest.ipAddress", "10.0.0.5")
    + "</objects>"
)
TEMPLATE = (
    '<objects><obj type="VirtualMachine">2</obj>' + _prop("name", "tpl")
    + _prop("summary.config.template", "true", "xsd:boolean") + "</objects>"
)
DATASTORE = (
    '<objects><obj type="Datastore">datastore1</obj>' + _prop("name", "datastore1")
    + _prop("summary.type", "VMFS")
    + _prop("summary.capacity", str(100 * GB), "xsd:long")
    + _prop("summary.freeSpace", str(15 * GB), "xsd:long")
    + _prop("summary.accessible", "true", "xsd:boolean")
    + "</objects>"
)
PERF_COUNTERS = (
    '<objects><obj type="PerformanceManager">ha-perfmgr</obj><propSet><name>perfCounter</name>'
    '<val xsi:type="ArrayOfPerfCounterInfo">'
    '<PerfCounterInfo><key>143</key><nameInfo><key>usage</key></nameInfo><groupInfo><key>net</key></groupInfo>'
    '<rollupType>average</rollupType></PerfCounterInfo>'
    '<PerfCounterInfo><key>125</key><nameInfo><key>usage</key></nameInfo><groupInfo><key>disk</key></groupInfo>'
    '<rollupType>average</rollupType></PerfCounterInfo>'
    '<PerfCounterInfo><key>2</key><nameInfo><key>usage</key></nameInfo><groupInfo><key>cpu</key></groupInfo>'
    '<rollupType>average</rollupType></PerfCounterInfo>'
    '</val></propSet></objects>'
)
QUERY_PERF = (
    '<QueryPerfResponse xmlns="urn:vim25"><returnval xsi:type="PerfEntityMetric">'
    '<entity type="HostSystem">ha-host</entity>'
    '<value xsi:type="PerfMetricIntSeries"><id><counterId>143</counterId><instance></instance></id>'
    '<value>10</value><value>1250</value></value>'
    '<value xsi:type="PerfMetricIntSeries"><id><counterId>143</counterId><instance>vmnic0</instance></id>'
    '<value>999</value></value>'
    '<value xsi:type="PerfMetricIntSeries"><id><counterId>125</counterId><instance></instance></id>'
    '<value>-1</value></value>'
    '</returnval></QueryPerfResponse>'
)
LOGIN_FAULT = (
    '<soapenv:Fault><faultcode>ServerFaultCode</faultcode>'
    '<faultstring>Cannot complete login due to an incorrect user name or password.</faultstring>'
    '<detail><InvalidLoginFault xmlns="urn:vim25" xsi:type="InvalidLogin"></InvalidLoginFault></detail>'
    '</soapenv:Fault>'
)


def _props_response(op: str, objects: str, token: str | None = None) -> str:
    tok = f"<token>{token}</token>" if token else ""
    return f'<{op}Response xmlns="urn:vim25"><returnval>{tok}{objects}</returnval></{op}Response>'


class FakeEsxi:
    """Routes SOAP calls by operation name and records them."""

    def __init__(self, *, login_ok=True, inventory_ok=True, perf_ok=True, paged=True):
        self.login_ok, self.inventory_ok, self.perf_ok, self.paged = login_ok, inventory_ok, perf_ok, paged
        self.ops: list[str] = []
        self.bodies: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/sdk"
        assert request.headers["SOAPAction"] == esxi.SOAP_ACTION
        body = request.content.decode()
        op = re.search(r"<soapenv:Body><(\w+)", body).group(1)
        self.ops.append(op)
        self.bodies.append(body)

        def ok(inner: str) -> httpx.Response:
            return httpx.Response(200, text=_ENV.format(inner))

        def fault(text: str = "<soapenv:Fault><faultstring>boom</faultstring></soapenv:Fault>"):
            return httpx.Response(500, text=_ENV.format(text))

        if op == "RetrieveServiceContent":
            return ok(SERVICE_CONTENT)
        if op == "Login":
            return ok('<LoginResponse xmlns="urn:vim25"><returnval/></LoginResponse>') if self.login_ok \
                else fault(LOGIN_FAULT)
        if op == "CreateContainerView":
            return ok('<CreateContainerViewResponse xmlns="urn:vim25">'
                      '<returnval type="ContainerView">session[1]view</returnval></CreateContainerViewResponse>')
        if op == "RetrievePropertiesEx":
            if "PerformanceManager" in body:
                return ok(_props_response(op, PERF_COUNTERS)) if self.perf_ok else fault()
            if not self.inventory_ok:
                return fault()
            if self.paged:
                return ok(_props_response(op, HOST + VM, token="page2"))
            return ok(_props_response(op, HOST + VM + TEMPLATE + DATASTORE))
        if op == "ContinueRetrievePropertiesEx":
            assert "<token>page2</token>" in body
            return ok(_props_response(op, TEMPLATE + DATASTORE))
        if op == "QueryPerf":
            return ok(QUERY_PERF)
        if op in ("DestroyView", "Logout"):
            return ok(f'<{op}Response xmlns="urn:vim25"></{op}Response>')
        raise AssertionError(f"unexpected operation {op}")


def _install(monkeypatch, fake: FakeEsxi) -> None:
    def factory(**kwargs):
        assert kwargs.get("verify") is False
        return httpx.AsyncClient(transport=httpx.MockTransport(fake))
    monkeypatch.setattr(esxi, "safe_async_client", factory)


# ── collect() ─────────────────────────────────────────────────────────────────


async def test_collect_success(monkeypatch):
    fake = FakeEsxi()
    _install(monkeypatch, fake)
    result = await EsxiIntegration(CONFIG).collect()
    assert result.success, result.error
    data = result.data

    assert fake.ops == ["RetrieveServiceContent", "Login", "CreateContainerView", "RetrievePropertiesEx",
                        "ContinueRetrievePropertiesEx", "DestroyView", "RetrievePropertiesEx",
                        "QueryPerf", "Logout"]
    assert data["about"]["version"] == "8.0.3" and data["about"]["api_type"] == "HostAgent"
    assert data["totals"] == {"hosts_total": 1, "hosts_connected": 1, "vms_total": 1, "vms_powered_on": 1,
                              "templates_total": 1, "datastores_total": 1}

    host = data["hosts"][0]
    assert host["name"] == "esx01.lab" and host["maintenance"] is False
    assert host["cpu_mhz_total"] == 16000 and host["cpu_pct"] == 25.0
    assert host["mem_used"] == 32 * GB and host["mem_pct"] == 50.0
    assert host["net_kbps"] == 1250.0  # latest aggregate sample, per-NIC instance ignored
    assert host["disk_kbps"] is None  # -1 means no sample
    vm = next(v for v in data["vms"] if not v["template"])
    assert vm["name"] == "web & db" and vm["memory_mib"] == 8192 and vm["ip_address"] == "10.0.0.5"
    ds = data["datastores"][0]
    assert ds["pct"] == 85.0 and ds["accessible"] is True
    assert data["unavailable"] == []

    # Only the aggregate instance and the two throughput counters are queried.
    query = fake.bodies[fake.ops.index("QueryPerf")]
    assert sorted(re.findall(r"<counterId>(\d+)</counterId>", query)) == ["125", "143"]


async def test_login_failure_does_not_leak_password(monkeypatch):
    fake = FakeEsxi(login_ok=False)
    _install(monkeypatch, fake)
    result = await EsxiIntegration(CONFIG).collect()
    assert not result.success
    assert result.error == "ESXi login failed: invalid user name or password"
    assert "pw-secret" not in result.error
    assert "Logout" not in fake.ops


async def test_inventory_failure_still_logs_out(monkeypatch):
    fake = FakeEsxi(inventory_ok=False)
    _install(monkeypatch, fake)
    result = await EsxiIntegration(CONFIG).collect()
    assert not result.success and "inventory" in result.error
    assert fake.ops[-1] == "Logout" and "DestroyView" in fake.ops


async def test_perf_failure_is_reported_not_fatal(monkeypatch):
    fake = FakeEsxi(perf_ok=False, paged=False)
    _install(monkeypatch, fake)
    result = await EsxiIntegration(CONFIG).collect()
    assert result.success
    assert result.data["hosts"][0]["net_kbps"] is None
    assert len(result.data["unavailable"]) == 1 and "throughput" in result.data["unavailable"][0]
    assert fake.ops[-1] == "Logout"


async def test_credentials_are_xml_escaped(monkeypatch):
    fake = FakeEsxi()
    _install(monkeypatch, fake)
    await EsxiIntegration({**CONFIG, "password": "a<b&c"}).collect()
    login = fake.bodies[fake.ops.index("Login")]
    assert "<password>a&lt;b&amp;c</password>" in login


async def test_collect_requires_credentials():
    result = await EsxiIntegration({"host": "esxi.example.com"}).collect()
    assert not result.success and "required" in result.error


async def test_health_check(monkeypatch):
    _install(monkeypatch, FakeEsxi())
    assert await EsxiIntegration(CONFIG).health_check() is True
    _install(monkeypatch, FakeEsxi(login_ok=False))
    assert await EsxiIntegration(CONFIG).health_check() is False


# ── Helpers ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw,expected", [
    ("10.10.201.221", "https://10.10.201.221"),
    ("https://10.10.201.221/ui/#/host", "https://10.10.201.221"),
    ("https://esxi.local/sdk", "https://esxi.local"),
    ("https://esxi.local:8443/", "https://esxi.local:8443"),
    ("", ""),
])
def test_normalize_base(raw, expected):
    assert normalize_base(raw) == expected


def test_build_snapshot_empty():
    snap = build_snapshot(datetime(2026, 1, 1, tzinfo=timezone.utc), None, [], {}, [])
    assert snap["hosts"] == [] and snap["totals"]["vms_total"] == 0


# ── Alerts ────────────────────────────────────────────────────────────────────


def _alerts(data: dict) -> dict[str, str]:
    return {a.entity: a.severity for a in EsxiIntegration(CONFIG).parse_alerts(data)}


def test_alerts_tolerate_empty():
    p = EsxiIntegration(CONFIG)
    assert p.parse_alerts({}) == [] and p.parse_alerts(None) == []
    assert p.parse_alerts({"hosts": None, "datastores": ["junk"], "vms": None}) == []


def test_host_alerts():
    data = {"hosts": [
        {"name": "ok", "connection_state": "connected", "overall_status": "green", "cpu_pct": 84.9, "mem_pct": 89.9},
        {"name": "busy", "connection_state": "connected", "overall_status": "yellow", "cpu_pct": 85.0,
         "mem_pct": 97.0},
        {"name": "gone", "connection_state": "notResponding", "overall_status": "red", "cpu_pct": 99.0},
    ]}
    assert _alerts(data) == {
        "host: busy status": "warning",
        "host: busy cpu": "warning",
        "host: busy memory": "critical",
        "host: gone": "critical",  # stale values of an unreachable host raise nothing else
    }


def test_datastore_and_vm_alerts():
    data = {
        "datastores": [
            {"name": "a", "accessible": True, "pct": 79.9},
            {"name": "b", "accessible": True, "pct": 80.0},
            {"name": "c", "accessible": True, "pct": 90.0},
            {"name": "d", "accessible": False, "pct": 99.0},
        ],
        "vms": [{"name": "v1", "overall_status": "red"}, {"name": "v2", "overall_status": "gray"}],
    }
    assert _alerts(data) == {
        "datastore: b": "warning",
        "datastore: c": "critical",
        "datastore: d access": "critical",
        "VM: v1": "critical",
    }


def test_thresholds_are_configurable():
    p = EsxiIntegration(CONFIG)
    p.threshold_overrides = {"datastore_warn_pct": 50}
    assert {a.entity for a in p.parse_alerts({"datastores": [{"name": "x", "pct": 60}]})} == {"datastore: x"}


def test_metadata():
    assert EsxiIntegration.name == "esxi"
    keys = {f.key for f in EsxiIntegration.config_fields}
    assert keys == {"host", "username", "password", "verify_ssl"}
    assert next(f for f in EsxiIntegration.config_fields if f.key == "password").encrypted
