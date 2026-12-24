"""UPS / NUT integration against the answers of a real upsd.

The answers (errors included) were recorded from Network UPS Tools 2.8.2
(upsd with the dummy-ups driver, Alpine 3.21), see the integration test
matrix (#157). A fake upsd on a local port replays them line by line.
"""
from __future__ import annotations

import asyncio

import pytest

from integrations.nut import NutClient, NutIntegration, parse_nut_vars

MYUPS = {
    "battery.charge": "12", "battery.charge.low": "20", "battery.runtime": "3540",
    "battery.temperature": "29.5", "battery.voltage": "27.3", "device.mfr": "APC",
    "device.model": "Smart-UPS 1500", "device.serial": "AS1234567890", "device.type": "ups",
    "driver.name": "dummy-ups", "input.voltage": "231.0", "output.voltage": "230.0",
    "ups.firmware": "UPS 09.3 / ID = 18", "ups.load": "23", "ups.mfr": "APC",
    "ups.model": "Smart-UPS 1500", "ups.serial": "AS1234567890", "ups.status": "OB LB DISCHRG",
}
# A small unit that reports only status and charge.
RACK2 = {"ups.status": "OL CHRG", "battery.charge": "64", "device.mfr": "Eaton", "device.model": "5E 850i"}


def _var_lines(name: str, values: dict) -> list[str]:
    return [f'VAR {name} {k} "{v}"' for k, v in values.items()]


class FakeUpsd:
    """Answers like upsd 2.8.2: USERNAME/PASSWORD always OK, LIST UPS, LIST VAR."""

    def __init__(self, upses: dict, *, stale: tuple = (), close_at_once: bool = False, silent: bool = False):
        self.upses, self.stale, self.close_at_once, self.silent = upses, stale, close_at_once, silent
        self.commands: list[str] = []

    async def handle(self, reader, writer):
        if self.close_at_once:  # what tcp-wrappers do with a denied address
            writer.close()
            return
        while line := (await reader.readline()).decode().strip():
            self.commands.append(line)
            if self.silent:
                continue
            words = line.split()
            if words[0] in ("USERNAME", "PASSWORD"):
                out = ["OK"]
            elif words[:2] == ["LIST", "UPS"]:
                out = ["BEGIN LIST UPS", *(f'UPS {n} "Description unavailable"' for n in self.upses), "END LIST UPS"]
            elif words[:2] == ["LIST", "VAR"]:
                name = words[2]
                if name not in self.upses:
                    out = ["ERR UNKNOWN-UPS"]
                elif name in self.stale:
                    out = ["ERR DRIVER-NOT-CONNECTED"]
                else:
                    out = [f"BEGIN LIST VAR {name}", *_var_lines(name, self.upses[name]), f"END LIST VAR {name}"]
            else:
                out = ["ERR UNKNOWN-COMMAND"]
            writer.write(("\n".join(out) + "\n").encode())
            await writer.drain()
        writer.close()


async def _fetch(fake: FakeUpsd, ups: str, **kw):
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        return await NutClient("127.0.0.1", port, ups, **kw).fetch_all()
    finally:
        server.close()


def _alerts(data: dict) -> list[str]:
    integ = NutIntegration.__new__(NutIntegration)
    integ.config = {}
    return [a.title for a in integ.parse_alerts(data)]


async def test_values_match_upsd():
    d = await _fetch(FakeUpsd({"myups": MYUPS}), "myups")
    assert d["status"] == "OB LB DISCHRG"
    assert d["status_label"] == "On Battery + Low Battery + Discharging"
    assert d["on_battery"] is True
    assert (d["battery_pct"], d["runtime_s"], d["load_pct"]) == (12.0, 3540, 23.0)
    assert (d["input_voltage"], d["output_voltage"], d["battery_voltage"], d["temp"]) == (231.0, 230.0, 27.3, 29.5)
    assert (d["manufacturer"], d["model"], d["serial"]) == ("APC", "Smart-UPS 1500", "AS1234567890")


async def test_low_battery_alert_fires_when_not_the_first_flag():
    d = await _fetch(FakeUpsd({"myups": MYUPS}), "myups")
    assert _alerts(d) == ["UPS on battery", "UPS low battery"]


@pytest.mark.parametrize("status,expected", [
    ("OL RB", ["UPS battery needs replacement"]),
    ("OL OVER", ["UPS overloaded"]),
    ("OB LB FSD", ["UPS on battery", "UPS low battery", "UPS forced shutdown"]),
    ("OL CHRG", []),
])
def test_alerts_look_at_every_flag(status, expected):
    assert _alerts(parse_nut_vars(_var_lines("u", {"ups.status": status}))) == expected


async def test_values_the_ups_does_not_report_stay_unknown():
    d = await _fetch(FakeUpsd({"rack2": RACK2}), "rack2")
    assert d["battery_pct"] == 64.0
    for key in ("runtime_s", "load_pct", "input_voltage", "output_voltage", "battery_voltage"):
        assert d[key] is None, key
    # device.* is what NUT 2.8 drivers use when ups.mfr/ups.model are absent.
    assert (d["manufacturer"], d["model"]) == ("Eaton", "5E 850i")
    assert _alerts(d) == []


async def test_unknown_ups_name_lists_the_names_upsd_has():
    with pytest.raises(ValueError) as exc:
        await _fetch(FakeUpsd({"myups": MYUPS, "rack2": RACK2}), "ups")
    assert "no UPS named 'ups'" in str(exc.value)
    assert "myups, rack2" in str(exc.value)


async def test_driver_not_connected_is_named_without_a_network_hint():
    from services.integration_alerts import explain_failure
    with pytest.raises(ValueError) as exc:
        await _fetch(FakeUpsd({"rack2": RACK2}, stale=("rack2",)), "rack2")
    assert "no data from the driver for 'rack2'" in str(exc.value)
    assert "No connection" not in explain_failure(str(exc.value))


async def test_credentials_are_sent_but_not_needed():
    fake = FakeUpsd({"myups": MYUPS})
    await _fetch(fake, "myups", username="monuser", password="secret123")
    assert fake.commands[:3] == ["USERNAME monuser", "PASSWORD secret123", "LIST VAR myups"]


async def test_closed_connection_fails_instead_of_spinning():
    with pytest.raises(ConnectionError, match="closed the connection"):
        await asyncio.wait_for(_fetch(FakeUpsd({}, close_at_once=True), "myups"), timeout=5)


async def test_refused_connection_is_named():
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    with pytest.raises(ConnectionError, match="refused: is upsd running"):
        await NutClient("127.0.0.1", port, "myups").fetch_all()


async def test_collect_never_reports_an_empty_error(monkeypatch):
    async def boom(self):
        raise asyncio.TimeoutError()
    monkeypatch.setattr(NutClient, "fetch_all", boom)
    integ = NutIntegration.__new__(NutIntegration)
    integ.config = {"host": "127.0.0.1"}
    res = await integ.collect()
    assert res.success is False and res.error
