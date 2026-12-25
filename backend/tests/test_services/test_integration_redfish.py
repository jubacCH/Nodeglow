"""Redfish collector against answers shaped like the DMTF Redfish mockup
server 1.3.0 (public-rackmount1), behind a BMC-style login: the service root
answers without credentials, everything else needs them.

Found there: power supplies were never read (a PSU in Warning stayed green),
a component the BMC rolls up (a failed DIMM under a system whose own Health
is OK) never alerted, a fan at 0 RPM showed no reading, a wrong password was
reported as a raw 401 for a fallback path the BMC does not have, and BMCs
without the deprecated Thermal/Power resources showed no fans at all.
"""
import base64
import copy

import httpx
import pytest

from integrations import redfish
from integrations.redfish import RedfishIntegration, parse_redfish_data
from services.integration_alerts import explain_failure

BASE = "https://bmc.lab.test"
USER, PASSWORD = "root", "right-password"
OK = {"State": "Enabled", "Health": "OK"}

ROOT = {"Systems": {"@odata.id": "/redfish/v1/Systems"}, "Chassis": {"@odata.id": "/redfish/v1/Chassis"}}
SYSTEM = {
    "Name": "WebFrontEnd483", "HostName": "web483", "Manufacturer": "Contoso", "Model": "3500",
    "SerialNumber": "437XR1138R2", "BiosVersion": "P79 v1.45", "PowerState": "On",
    "Status": {"State": "Enabled", "Health": "OK", "HealthRollup": "OK"},
    "ProcessorSummary": {"Count": 2, "LogicalProcessorCount": 16, "Status": dict(OK, HealthRollup="OK")},
    "MemorySummary": {"TotalSystemMemoryGiB": 96, "Status": dict(OK, HealthRollup="OK")},
}
CHASSIS = {
    "Thermal": {"@odata.id": "/redfish/v1/Chassis/1U/Thermal"},
    "Power": {"@odata.id": "/redfish/v1/Chassis/1U/Power"},
    "ThermalSubsystem": {"@odata.id": "/redfish/v1/Chassis/1U/ThermalSubsystem"},
    "PowerSubsystem": {"@odata.id": "/redfish/v1/Chassis/1U/PowerSubsystem"},
    "EnvironmentMetrics": {"@odata.id": "/redfish/v1/Chassis/1U/EnvironmentMetrics"},
}
THERMAL = {
    "Temperatures": [
        {"Name": "CPU1 Temp", "ReadingCelsius": 41, "UpperThresholdNonCritical": 42,
         "UpperThresholdCritical": 45, "Status": OK},
        {"Name": "CPU2 Temp", "ReadingCelsius": None, "Status": {"State": "Disabled"}},
    ],
    "Fans": [
        {"Name": "BaseBoard System Fan", "Reading": 2100, "ReadingUnits": "RPM", "Status": OK},
        {"Name": "BaseBoard System Fan Backup", "Reading": 2050, "ReadingUnits": "RPM", "Status": OK},
    ],
}
POWER = {
    "PowerControl": [{"Name": "System Input Power", "PowerConsumedWatts": 344, "Status": OK}],
    "PowerSupplies": [{"Name": "Power Supply Bay", "Model": "499253-B21", "PowerCapacityWatts": 800,
                       "LastPowerOutputWatts": 325, "LineInputStatus": "ACGood",
                       "Status": {"State": "Enabled", "Health": "Warning"}}],
}
THERMAL_SUBSYSTEM = {"Fans": {"@odata.id": "/redfish/v1/Chassis/1U/ThermalSubsystem/Fans"},
                     "ThermalMetrics": {"@odata.id": "/redfish/v1/Chassis/1U/ThermalSubsystem/ThermalMetrics"}}
FANS = {"Members": [{"@odata.id": "/redfish/v1/Chassis/1U/ThermalSubsystem/Fans/Bay1"},
                    {"@odata.id": "/redfish/v1/Chassis/1U/ThermalSubsystem/Fans/Bay2"}]}
FAN_BAY1 = {"Name": "Fan Bay 1", "Status": OK, "SpeedPercent": {"Reading": 45, "SpeedRPM": 2200}}
FAN_BAY2 = {"Name": "Fan Bay 2", "Status": {"State": "Enabled", "Health": "Critical"},
            "SpeedPercent": {"Reading": 0, "SpeedRPM": 0}}
THERMAL_METRICS = {"TemperatureReadingsCelsius": [{"DeviceName": "Intake", "Reading": 24.8},
                                                  {"DeviceName": "Exhaust", "Reading": 40.5}]}
POWER_SUBSYSTEM = {"PowerSupplies": {"@odata.id": "/redfish/v1/Chassis/1U/PowerSubsystem/PowerSupplies"}}
PSUS = {"Members": [{"@odata.id": "/redfish/v1/Chassis/1U/PowerSubsystem/PowerSupplies/Bay1"}]}
PSU_BAY1 = {"Name": "Power Supply Bay 1", "Model": "RKS-440DC", "PowerCapacityWatts": 400,
            "LineInputStatus": "Normal", "Status": {"State": "Enabled", "Health": "Warning"}}
ENVIRONMENT = {"PowerWatts": {"Reading": 374}}


class Bmc:
    def __init__(self, classic: bool = True):
        self.paths: list[str] = []
        self.docs = {
            "/redfish/v1/": ROOT,
            "/redfish/v1/Systems": {"Members": [{"@odata.id": "/redfish/v1/Systems/437XR1138R2"}]},
            "/redfish/v1/Systems/437XR1138R2": copy.deepcopy(SYSTEM),
            "/redfish/v1/Chassis": {"Members": [{"@odata.id": "/redfish/v1/Chassis/1U"}]},
            "/redfish/v1/Chassis/1U": CHASSIS,
            "/redfish/v1/Chassis/1U/ThermalSubsystem": THERMAL_SUBSYSTEM,
            "/redfish/v1/Chassis/1U/ThermalSubsystem/Fans": FANS,
            "/redfish/v1/Chassis/1U/ThermalSubsystem/Fans/Bay1": FAN_BAY1,
            "/redfish/v1/Chassis/1U/ThermalSubsystem/Fans/Bay2": FAN_BAY2,
            "/redfish/v1/Chassis/1U/ThermalSubsystem/ThermalMetrics": THERMAL_METRICS,
            "/redfish/v1/Chassis/1U/PowerSubsystem": POWER_SUBSYSTEM,
            "/redfish/v1/Chassis/1U/PowerSubsystem/PowerSupplies": PSUS,
            "/redfish/v1/Chassis/1U/PowerSubsystem/PowerSupplies/Bay1": PSU_BAY1,
            "/redfish/v1/Chassis/1U/EnvironmentMetrics": ENVIRONMENT,
        }
        if classic:
            self.docs["/redfish/v1/Chassis/1U/Thermal"] = copy.deepcopy(THERMAL)
            self.docs["/redfish/v1/Chassis/1U/Power"] = copy.deepcopy(POWER)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if path != "/redfish/v1/":
            expected = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
            if request.headers.get("authorization") != expected:
                return httpx.Response(401, json={"error": {"code": "Base.1.0.GeneralError"}})
        doc = self.docs.get(path)
        return httpx.Response(200, json=doc) if doc is not None else httpx.Response(404)


@pytest.fixture
def bmc(monkeypatch):
    state = {"bmc": Bmc()}

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda r: state["bmc"](r)), **kwargs)

    monkeypatch.setattr(redfish, "safe_async_client", factory)
    return state


def _integration(password=PASSWORD):
    return RedfishIntegration(config={"host": BASE, "username": USER, "password": password, "verify_ssl": False})


async def _collect(password=PASSWORD):
    return await _integration(password).collect()


async def test_values_and_a_degraded_power_supply(bmc):
    result = await _collect()
    assert result.success, result.error
    data = result.data
    assert (data["hostname"], data["model"], data["cpu_count"], data["memory_gb"], data["power_watts"]) == (
        "web483", "3500", 2, 96.0, 344.0)
    assert [t["name"] for t in data["temperatures"]] == ["CPU1 Temp"]  # disabled sensor without a reading
    assert [f["rpm"] for f in data["fans"]] == [2100, 2050]
    assert data["power_supplies"] == [{"name": "Power Supply Bay", "status": "Warning", "model": "499253-B21",
                                       "capacity_w": 800.0, "input_w": 325.0, "line_input": "ACGood"}]
    # The PSU in Warning makes the server degraded, although the system says OK.
    assert (data["status"], data["healthy"]) == ("Warning", False)
    assert data["health_summary"] == "Power Supply Bay: Warning"
    titles = [(a.severity, a.title, a.entity) for a in _integration().parse_alerts(data)]
    assert titles == [("warning", "Server health degraded", ""),
                      ("warning", "Power supply warning", "power supply: Power Supply Bay")]


async def test_a_failure_only_in_the_health_rollup_alerts(bmc):
    system = bmc["bmc"].docs["/redfish/v1/Systems/437XR1138R2"]
    system["Status"]["HealthRollup"] = "Critical"
    system["MemorySummary"]["Status"]["HealthRollup"] = "Critical"
    bmc["bmc"].docs["/redfish/v1/Chassis/1U/Power"]["PowerSupplies"][0]["Status"]["Health"] = "OK"
    data = (await _collect()).data
    assert (data["status"], data["healthy"], data["memory_health"]) == ("Critical", False, "Critical")
    assert data["health_summary"] == "Memory: Critical"
    assert [(a.severity, a.title) for a in _integration().parse_alerts(data)] == [
        ("critical", "Server health degraded")]


async def test_a_stopped_fan_reads_zero_not_nothing(bmc):
    fan = bmc["bmc"].docs["/redfish/v1/Chassis/1U/Thermal"]["Fans"][1]
    fan.update(Reading=0, Status={"State": "Enabled", "Health": "Critical"})
    data = (await _collect()).data
    assert data["fans"][1] == {"name": "BaseBoard System Fan Backup", "rpm": 0, "status": "Critical"}
    assert ("critical", "Fan sensor critical") in [(a.severity, a.title) for a in _integration().parse_alerts(data)]


async def test_bmc_without_the_deprecated_thermal_and_power_resources(bmc):
    bmc["bmc"] = Bmc(classic=False)
    data = (await _collect()).data
    assert data["fans"] == [{"name": "Fan Bay 1", "rpm": 2200, "status": "OK"},
                            {"name": "Fan Bay 2", "rpm": 0, "status": "Critical"}]
    assert [(t["name"], t["reading_c"]) for t in data["temperatures"]] == [("Intake", 24.8), ("Exhaust", 40.5)]
    assert [(p["name"], p["status"]) for p in data["power_supplies"]] == [("Power Supply Bay 1", "Warning")]
    assert data["power_watts"] == 374.0
    assert data["status"] == "Critical"


async def test_wrong_password_is_named_not_a_fallback_path(bmc):
    result = await _collect(password="wrong")
    assert not result.success
    assert "rejected the login (401 Unauthorized)" in result.error
    assert "Systems/Self" not in result.error and "/redfish/v1/Systems/1" not in result.error
    # The fallback paths are not tried with credentials the BMC refused.
    assert "/redfish/v1/Systems/System.Embedded.1" not in bmc["bmc"].paths
    # No second, generic login hint on top of the named one.
    assert explain_failure(result.error) == result.error


async def test_an_address_without_redfish_is_named(bmc):
    bmc["bmc"].docs.clear()
    result = await _collect()
    assert not result.success
    assert result.error.startswith("No Redfish computer system found at this address")


def test_parser_keeps_old_snapshots_readable():
    data = parse_redfish_data({"Status": {"Health": "OK"}, "PowerState": "On"}, None, None)
    assert (data["status"], data["healthy"], data["fans"], data["power_supplies"]) == ("OK", True, [], [])
