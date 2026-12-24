"""UPS/NUT integration – connects to Network UPS Tools daemon."""
from __future__ import annotations

import asyncio
import logging

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField, Threshold

logger = logging.getLogger(__name__)

_STATUS_LABELS = {
    "OL": "On Line", "OB": "On Battery", "LB": "Low Battery",
    "HB": "High Battery", "RB": "Replace Battery", "CHRG": "Charging",
    "DISCHRG": "Discharging", "BYPASS": "Bypass", "OFF": "Offline",
    "OVER": "Overloaded", "TRIM": "Trimming", "BOOST": "Boosting",
    "FSD": "Forced Shutdown",
}


# ── Helpers ───────────────────────────────────────────────────────────────────


def _safe_float(val: str | None) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _safe_int(val: str | None) -> int | None:
    f = _safe_float(val)
    return int(f) if f is not None else None


def parse_nut_vars(lines: list[str]) -> dict:
    raw: dict[str, str] = {}
    for line in lines:
        parts = line.split(" ", 3)
        if len(parts) == 4 and parts[0] == "VAR":
            raw[parts[2]] = parts[3].strip('"')

    status_str = raw.get("ups.status", "")
    tokens = status_str.split()
    status_label = " + ".join(_STATUS_LABELS.get(t, t) for t in tokens) if tokens else "Unknown"
    on_battery = "OB" in tokens

    temp = _safe_float(raw.get("battery.temperature") or raw.get("ups.temperature"))
    power_w = _safe_float(raw.get("ups.power") or raw.get("ups.realpower"))

    # A value the UPS does not report stays None: many small units send no
    # voltages or load, and 0 V / 0 % would read as a real measurement.
    return {
        # All flags ("OB LB DISCHRG"): the alerts below look at every one,
        # not only the first.
        "status": " ".join(tokens), "status_flags": tokens,
        "status_label": status_label, "on_battery": on_battery,
        "battery_pct": _safe_float(raw.get("battery.charge")),
        "runtime_s": _safe_int(raw.get("battery.runtime")),
        "load_pct": _safe_float(raw.get("ups.load")),
        "input_voltage": _safe_float(raw.get("input.voltage")),
        "output_voltage": _safe_float(raw.get("output.voltage")),
        "battery_voltage": _safe_float(raw.get("battery.voltage")),
        "temp": temp, "power_w": power_w,
        "manufacturer": raw.get("ups.mfr") or raw.get("device.mfr", ""),
        "model": raw.get("ups.model") or raw.get("device.model", ""),
        "serial": raw.get("ups.serial") or raw.get("device.serial", ""),
        "firmware": raw.get("ups.firmware", ""),
        "raw": raw,
    }


def _pct(v) -> str:
    return f"{v:g}%" if isinstance(v, (int, float)) else "unknown"


def _runtime(v) -> str:
    if not isinstance(v, (int, float)):
        return "unknown"
    m, s = divmod(int(v), 60)
    return f"{m} min {s} s" if m else f"{s} s"


# upsd's error codes (docs/net-protocol.txt) in words an operator can act on.
def _explain_error(err: str, client: "NutClient") -> str:
    code = err[4:].split(" ", 1)[0] if err.startswith("ERR ") else err
    ups = client.ups_name
    if code == "UNKNOWN-UPS":
        return f"upsd at {client.host}:{client.port} has no UPS named '{ups}'"
    if code == "DRIVER-NOT-CONNECTED":
        # Worded without "connect": explain_failure would add a hint about
        # the network, which answers fine here.
        return (f"upsd runs, but gets no data from the driver for '{ups}': "
                "check that the driver is started (upsdrvctl) and the UPS is plugged in")
    if code == "DATA-STALE":
        return (f"The driver for '{ups}' sends no fresh data (DATA-STALE): "
                "check the cable to the UPS and the driver log")
    if code == "ACCESS-DENIED":
        return f"upsd refused access ({err}): check the username and password in upsd.users"
    return f"upsd error for '{ups}': {err}"


# ── Client ────────────────────────────────────────────────────────────────────


class NutClient:
    def __init__(self, host: str, port: int = 3493, ups_name: str = "ups",
                 username: str | None = None, password: str | None = None):
        self.host = host
        self.port = port
        self.ups_name = ups_name
        self.username = username
        self.password = password

    async def _list_ups(self, reader, writer) -> list[str]:
        """Names of the UPSes upsd knows, for the "no UPS named x" error."""
        try:
            writer.write(b"LIST UPS\n")
            await writer.drain()
            names: list[str] = []
            while True:
                line = (await asyncio.wait_for(reader.readline(), timeout=5.0)).decode().strip()
                if not line or line.startswith(("END LIST UPS", "ERR")):
                    return names
                parts = line.split(" ", 2)
                if len(parts) >= 2 and parts[0] == "UPS":
                    names.append(parts[1])
        except Exception:
            return []

    async def fetch_all(self) -> dict:
        where = f"{self.host}:{self.port}"
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), timeout=10.0)
        except asyncio.TimeoutError:
            raise ConnectionError(f"No answer from {where} within 10 s: "
                                  "check the host, the port and a firewall") from None
        except ConnectionRefusedError:
            raise ConnectionError(f"Connection to {where} refused: is upsd running and does "
                                  "upsd.conf LISTEN on this address?") from None
        except OSError as exc:
            raise ConnectionError(f"Cannot connect to {where}: {exc.strerror or exc}") from None

        # upsd (or tcp-wrappers in front of it) dropped the connection.
        closed = (f"upsd at {where} closed the connection: check that this "
                  "address may connect (upsd.conf, tcp-wrappers)")

        async def readline() -> str:
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=10.0)
            except asyncio.TimeoutError:
                raise ConnectionError(f"upsd at {where} stopped answering (no reply within 10 s)") from None
            if not raw:
                raise ConnectionError(closed)
            return raw.decode(errors="replace").strip()

        try:
            async def send(cmd: str) -> str:
                writer.write((cmd + "\n").encode())
                await writer.drain()
                return await readline()

            if self.username:
                # upsd answers OK to both and checks the password only for
                # privileged commands; reading the values needs no login.
                resp = await send(f"USERNAME {self.username}")
                if resp.startswith("ERR"):
                    raise ValueError(_explain_error(resp, self))
                resp = await send(f"PASSWORD {self.password or ''}")
                if resp.startswith("ERR"):
                    raise ValueError(_explain_error(resp, self))

            writer.write(f"LIST VAR {self.ups_name}\n".encode())
            await writer.drain()

            lines: list[str] = []
            while True:
                line = await readline()
                if not line:
                    continue
                if line.startswith("END LIST VAR"):
                    break
                if line.startswith("ERR"):
                    msg = _explain_error(line, self)
                    if line.startswith("ERR UNKNOWN-UPS"):
                        names = await self._list_ups(reader, writer)
                        msg += (f"; it has: {', '.join(names)}" if names
                                else "; it reports no UPS at all (ups.conf)")
                    raise ValueError(msg)
                lines.append(line)
        except (ConnectionResetError, BrokenPipeError):
            raise ConnectionError(closed) from None
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                logger.debug("NUT connection did not close cleanly", exc_info=True)

        return parse_nut_vars(lines)

    async def health_check(self) -> bool:
        try:
            await self.fetch_all()
            return True
        except Exception:
            return False


# ── Integration Plugin ────────────────────────────────────────────────────────


class NutIntegration(BaseIntegration):
    name = "ups"
    display_name = "UPS / NUT"
    icon = "apc"
    color = "yellow"
    icon_svg = '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M16 4h-2V2h-4v2H8C6.9 4 6 4.9 6 6v14c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V6c0-1.1-.9-2-2-2zm0 16H8V6h8v14zm-4-4c.55 0 1-.45 1-1v-3c0-.55-.45-1-1-1s-1 .45-1 1v3c0 .55.45 1 1 1z"/></svg>'
    description = "Monitor UPS devices via Network UPS Tools."

    config_fields = [
        ConfigField(key="host", label="NUT Host", placeholder="localhost"),
        ConfigField(key="port", label="Port", field_type="number",
                    placeholder="3493", required=False, default=3493),
        ConfigField(key="ups_name", label="UPS Name", placeholder="ups",
                    required=False, default="ups"),
        # upsd needs no login to read values and does not check these.
        ConfigField(key="username", label="Username", required=False,
                    placeholder="Not needed to read values"),
        ConfigField(key="password", label="Password", field_type="password",
                    encrypted=True, required=False, placeholder="Not needed to read values"),
    ]

    def _client(self) -> NutClient:
        return NutClient(
            host=self.config["host"],
            port=int(self.config.get("port", 3493) or 3493),
            ups_name=self.config.get("ups_name", "ups") or "ups",
            username=self.config.get("username"),
            password=self.config.get("password"),
        )

    async def collect(self) -> CollectorResult:
        try:
            data = await self._client().fetch_all()
            return CollectorResult(success=True, data=data)
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc) or type(exc).__name__)

    alert_thresholds = (
        Threshold("load_warn_pct", "UPS load warning", 90, "%", 1, 100),
        Threshold("load_crit_pct", "UPS load critical", 95, "%", 1, 100),
    )

    def parse_alerts(self, data: dict) -> list[Alert]:
        alerts: list[Alert] = []
        flags = {f.upper() for f in (data.get("status_flags") or (data.get("status") or "").split())}
        if "OB" in flags:
            alerts.append(Alert(
                severity="critical",
                title="UPS on battery",
                detail=f"Status: {data.get('status') or '?'} – Charge: {_pct(data.get('battery_pct'))}",
            ))
        if "LB" in flags:
            alerts.append(Alert(
                severity="critical",
                title="UPS low battery",
                detail=f"Battery: {_pct(data.get('battery_pct'))} – Runtime: {_runtime(data.get('runtime_s'))}",
            ))
        if "RB" in flags:
            alerts.append(Alert(
                severity="warning",
                title="UPS battery needs replacement",
                detail=f"Model: {data.get('model', '?')}",
            ))
        if "OVER" in flags:
            alerts.append(Alert(
                severity="critical",
                title="UPS overloaded",
                detail=f"Load: {_pct(data.get('load_pct'))}",
            ))
        if "FSD" in flags:
            alerts.append(Alert(
                severity="critical",
                title="UPS forced shutdown",
                detail="upsmon has started the shutdown of the systems on this UPS",
            ))
        load = data.get("load_pct")
        if load is not None and load >= self.threshold("load_warn_pct"):
            alerts.append(Alert(
                severity="critical" if load >= self.threshold("load_crit_pct") else "warning",
                title="UPS high load",
                detail=f"Load: {load}%",
            ))
        return alerts

    async def health_check(self) -> bool:
        return await self._client().health_check()
