"""Internet speed measurement.

Two tools are supported. The Ookla CLI is preferred: the older `speedtest-cli`
has been unmaintained since 2021 and reports a fixed ping = 1800000.0 (half an
hour) against some connections instead of a measurement.

The legacy path is kept rather than removed so an installation that has not yet
got the Ookla binary keeps measuring instead of silently losing the integration
on upgrade.

Their output differs in a way that is easy to get wrong: Ookla reports
bandwidth in *bytes* per second, the legacy tool in *bits*.
"""
import asyncio
import json
import logging
import os
import shutil
import subprocess

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField, Threshold

logger = logging.getLogger(__name__)

# speedtest-cli returns a fixed 1800000.0 instead of measuring on some
# connections. Anything past this ceiling is a sentinel, not a slow link — even
# satellite and congested mobile stay well under it.
MAX_PLAUSIBLE_PING_MS = 10_000

# Deliberately not "speedtest": the speedtest-cli pip package installs an entry
# point of that name, so the plain name cannot distinguish the two tools.
OOKLA_BIN = "ookla-speedtest"
LEGACY_BIN = "speedtest-cli"


def run_timeout_seconds() -> float:
    """How long the tool itself may run.

    The scheduler cuts a speedtest off after NODEGLOW_SPEEDTEST_TIMEOUT. The
    tool had its own fixed 180 s: a raised setting still ended runs at 180 s,
    and a lowered one left the tool saturating the uplink in the background
    after the collection had been given up. A few seconds below the
    scheduler's limit, so the tool ends first and the error says why.
    """
    try:
        limit = float(os.environ.get("NODEGLOW_SPEEDTEST_TIMEOUT", "180"))
    except ValueError:
        limit = 180.0
    return max(10.0, limit - 5)


def plausible_ping(value) -> float | None:
    """Return the ping if it can be a real measurement, else None.

    None means "not measured" and is rendered as such. Showing an invented
    number is worse than showing nothing — the point of a reading is that it can
    be trusted.
    """
    try:
        ping = float(value)
    except (TypeError, ValueError):
        return None
    if ping <= 0 or ping > MAX_PLAUSIBLE_PING_MS:
        return None
    return round(ping, 1)


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def measured_mbps(bits_per_second, transferred=None) -> float | None:
    """Mbit/s, or None when the direction was not measured.

    Both tools can exit 0 with a bandwidth of 0 when a direction failed:
    speedtest-cli 2.1.3 printed "download": 0.0 with bytes_received 0. Stored
    as 0.0 it showed as a measurement, drew a dead line in the chart and kept
    the minimum alert silent. A reported transfer of 0 bytes means the same.
    """
    mbps = _num(bits_per_second)
    if mbps <= 0:
        return None
    if transferred is not None and _num(transferred, default=1.0) <= 0:
        return None
    return round(mbps / 1_000_000, 2)


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _server_id(value) -> str:
    """Server ID as the operator types it into the config ("" if unknown)."""
    if isinstance(value, bool) or value is None:
        return ""
    return str(value).strip()


def _distance_km(value) -> float | None:
    """speedtest-cli's distance to the chosen server, None if not reported."""
    try:
        km = float(value)
    except (TypeError, ValueError):
        return None
    return round(km) if 0 <= km < 40_000 else None


def parse_ookla_result(raw: dict) -> dict:
    """Parse `speedtest --format=json` output.

    bandwidth is bytes per second; Mbit/s is bytes * 8 / 1e6.
    """
    raw = _as_dict(raw)
    server = _as_dict(raw.get("server"))
    location = ", ".join(
        p for p in (server.get("location", ""), server.get("country", "")) if p
    )
    down, up = _as_dict(raw.get("download")), _as_dict(raw.get("upload"))
    return {
        "download_mbps": measured_mbps(_num(down.get("bandwidth")) * 8, down.get("bytes")),
        "upload_mbps": measured_mbps(_num(up.get("bandwidth")) * 8, up.get("bytes")),
        "ping_ms": plausible_ping(_as_dict(raw.get("ping")).get("latency")),
        "server_name": server.get("name", ""),
        "server_location": location,
        "isp": raw.get("isp", "") or "",
        "timestamp": raw.get("timestamp", "") or "",
        # Which tool measured decides what the detail view can say about a
        # missing ping, so it travels with the reading.
        "tool": "ookla",
        "server_id": _server_id(server.get("id")),
        "server_distance_km": None,
    }


def parse_legacy_result(raw: dict) -> dict:
    """Parse `speedtest-cli --json` output, where bandwidth is bits per second."""
    raw = _as_dict(raw)
    server = _as_dict(raw.get("server"))
    # speedtest-cli: "name" is the city, "sponsor" the operator.
    location = ", ".join(
        p for p in (server.get("name", ""), server.get("country", "")) if p
    )
    return {
        "download_mbps": measured_mbps(raw.get("download"), raw.get("bytes_received")),
        "upload_mbps": measured_mbps(raw.get("upload"), raw.get("bytes_sent")),
        "ping_ms": plausible_ping(raw.get("ping")),
        "server_name": server.get("sponsor", ""),
        "server_location": location,
        "isp": _as_dict(raw.get("client")).get("isp", ""),
        "timestamp": raw.get("timestamp", "") or "",
        "tool": "speedtest-cli",
        # Without a working latency test speedtest-cli picks a server by
        # distance alone, often a far one. ID and distance let the operator
        # see that and pin a closer server.
        "server_id": _server_id(server.get("id")),
        "server_distance_km": _distance_km(server.get("d")),
    }


def require_bandwidth(result: dict, tool: str) -> dict:
    """Fail the run when it measured neither direction.

    Such a run is a failed collection, not a reading: reported as an error it
    reaches the integration's failure reporting instead of being stored.
    """
    if result.get("download_mbps") is None and result.get("upload_mbps") is None:
        server = result.get("server_name") or ""
        if result.get("server_id"):
            server = f"{server} (ID {result['server_id']})" if server else f"ID {result['server_id']}"
        raise RuntimeError(f"{tool} measured no download or upload"
                           + (f" against server {server}" if server else ""))
    return result


def _available(binary: str) -> bool:
    return shutil.which(binary) is not None


async def run_speedtest(server_id: str | None = None) -> dict:
    """Measure, preferring the maintained Ookla CLI."""
    use_ookla = _available(OOKLA_BIN)

    if use_ookla:
        # The licence prompts are interactive and would hang a scheduled run.
        cmd = [OOKLA_BIN, "--format=json", "--accept-license", "--accept-gdpr"]
        if server_id:
            cmd += ["--server-id", str(server_id)]
    else:
        cmd = [LEGACY_BIN, "--json", "--secure"]
        if server_id:
            cmd += ["--server", str(server_id)]

    timeout = run_timeout_seconds()

    def _run():
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError(
                f"{cmd[0]} did not finish within {timeout:g} s "
                "(NODEGLOW_SPEEDTEST_TIMEOUT)") from None
        if result.returncode != 0:
            raise RuntimeError(f"{cmd[0]} failed: {result.stderr.strip()[:300]}")
        try:
            return json.loads(result.stdout)
        except ValueError:
            out = result.stdout.strip()
            raise RuntimeError(
                f"{cmd[0]} returned no result" + (f": {out[:200]}" if out else " (empty output)")
            ) from None

    raw = await asyncio.get_event_loop().run_in_executor(None, _run)
    result = parse_ookla_result(raw) if use_ookla else parse_legacy_result(raw)
    return require_bandwidth(result, cmd[0])


async def check_speedtest_available() -> bool:
    return _available(OOKLA_BIN) or _available(LEGACY_BIN)


class SpeedtestIntegration(BaseIntegration):
    name = "speedtest"
    display_name = "Speedtest"
    icon = "speedtest"
    color = "blue"
    single_instance = True
    description = "Measure internet speed using the Ookla speedtest CLI."

    # A speedtest deliberately saturates the connection for 30-60 s. Polled on
    # the default cadence, runs overlapped continuously: readings swung between
    # 1.29 and 176 Mbps on the same line within five minutes, and the uplink was
    # never idle. Hourly is frequent enough to spot a degraded connection.
    default_interval_seconds = 3600
    # Measures the uplink of wherever it runs: only meaningful at the site.
    network_scope = "site"

    config_fields = [
        ConfigField(key="server_id", label="Server ID (optional)",
                    placeholder="Leave empty for auto-select", required=False),
    ]

    async def collect(self) -> CollectorResult:
        try:
            data = await run_speedtest(self.config.get("server_id") or None)
            return CollectorResult(success=True, data=data)
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc))

    alert_thresholds = (
        Threshold("min_download_mbps", "Minimum download (0 = off)", 0, "Mbit/s", 0, zero_disables=True),
        Threshold("min_upload_mbps", "Minimum upload (0 = off)", 0, "Mbit/s", 0, zero_disables=True),
    )

    def parse_alerts(self, data: dict) -> list[Alert]:
        alerts: list[Alert] = []
        for field, key, title in (("download_mbps", "min_download_mbps", "Download below minimum"),
                                  ("upload_mbps", "min_upload_mbps", "Upload below minimum")):
            limit, value = self.threshold(key), data.get(field)
            # An unmeasured direction is None (shown as not measured), not a slow line.
            if limit > 0 and isinstance(value, (int, float)) and 0 < value < limit:
                alerts.append(Alert(severity="warning", title=title,
                                    detail=f"{value} Mbit/s, minimum {limit:g} Mbit/s"))
        return alerts

    async def health_check(self) -> bool:
        return await check_speedtest_available()
