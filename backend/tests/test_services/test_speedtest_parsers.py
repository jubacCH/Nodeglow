"""Parsing both speedtest tools.

speedtest-cli has been unmaintained since 2021 and reports ping = 1800000.0
against some connections. The Ookla CLI is the maintained replacement, but its
output shape differs in a way that is easy to get wrong: bandwidth is given in
*bytes* per second, while the legacy tool reported *bits*.

Both parsers are kept so an existing installation without the Ookla binary
keeps working rather than losing its speedtest on upgrade.
"""
import json

from integrations.speedtest import parse_legacy_result, parse_ookla_result

# Trimmed from real `speedtest --format=json` output.
OOKLA = {
    "type": "result",
    "timestamp": "2026-08-28T08:19:37Z",
    "ping": {"jitter": 0.8, "latency": 18.5},
    "download": {"bandwidth": 26125000, "bytes": 300000000, "elapsed": 9000},
    "upload": {"bandwidth": 2612500, "bytes": 30000000, "elapsed": 9000},
    "isp": "Swisscom",
    "server": {"name": "Netzwerge GmbH", "location": "Hamburg", "country": "Germany"},
}

LEGACY = {
    "download": 209002567.35,
    "upload": 20530000.0,
    "ping": 18.5,
    "client": {"isp": "Swisscom"},
    "server": {"name": "Hamburg", "country": "Germany", "sponsor": "Netzwerge GmbH"},
    "timestamp": "2026-08-28T08:19:37.446939Z",
}


def test_ookla_bandwidth_is_bytes_per_second():
    """26'125'000 B/s is 209 Mbit/s. Reading it as bits would report 26."""
    result = parse_ookla_result(OOKLA)
    assert result["download_mbps"] == 209.0
    assert result["upload_mbps"] == 20.9


def test_ookla_ping_comes_from_the_nested_latency():
    assert parse_ookla_result(OOKLA)["ping_ms"] == 18.5


def test_ookla_server_and_isp():
    result = parse_ookla_result(OOKLA)
    assert result["server_name"] == "Netzwerge GmbH"
    assert result["server_location"] == "Hamburg, Germany"
    assert result["isp"] == "Swisscom"


def test_legacy_server_and_location():
    result = parse_legacy_result(LEGACY)
    assert result["server_name"] == "Netzwerge GmbH"
    assert result["server_location"] == "Hamburg, Germany"


def test_legacy_bandwidth_is_bits_per_second():
    result = parse_legacy_result(LEGACY)
    assert result["download_mbps"] == 209.0
    assert result["upload_mbps"] == 20.53


def test_legacy_broken_ping_is_still_rejected():
    """The reason for moving tools must not regress in the fallback path."""
    assert parse_legacy_result({**LEGACY, "ping": 1800000.0})["ping_ms"] is None


def test_both_parsers_produce_the_same_shape():
    assert set(parse_ookla_result(OOKLA)) == set(parse_legacy_result(LEGACY))


def test_missing_fields_do_not_raise():
    for parser in (parse_ookla_result, parse_legacy_result):
        result = parser({})
        assert result["download_mbps"] is None
        assert result["ping_ms"] is None


def test_ookla_tolerates_a_missing_server_block():
    result = parse_ookla_result({**OOKLA, "server": None})
    assert result["server_name"] == ""


def test_ookla_binary_name_cannot_collide_with_the_pip_entry_point():
    """The Ookla binary must not be looked up as plain "speedtest".

    The speedtest-cli pip package installs an entry point of that name, and in
    the image `COPY --from=builder /install /usr/local` lands after the Ookla
    download — so the plain name resolved to the Python script. Detection would
    then have found the legacy tool and invoked it with Ookla's arguments,
    taking the integration out entirely.
    """
    from integrations.speedtest import LEGACY_BIN, OOKLA_BIN

    assert OOKLA_BIN != "speedtest"
    assert OOKLA_BIN != LEGACY_BIN


def test_tool_timeout_follows_the_setting(monkeypatch):
    """The tool ran with a fixed 180 s whatever NODEGLOW_SPEEDTEST_TIMEOUT said,
    so a raised limit still ended runs at 180 s and a lowered one left the tool
    loading the uplink after the scheduler had given up. It now ends a little
    before the scheduler's limit."""
    from integrations.speedtest import run_timeout_seconds

    monkeypatch.delenv("NODEGLOW_SPEEDTEST_TIMEOUT", raising=False)
    assert run_timeout_seconds() == 175
    monkeypatch.setenv("NODEGLOW_SPEEDTEST_TIMEOUT", "300")
    assert run_timeout_seconds() == 295
    monkeypatch.setenv("NODEGLOW_SPEEDTEST_TIMEOUT", "5")
    assert run_timeout_seconds() == 10
    monkeypatch.setenv("NODEGLOW_SPEEDTEST_TIMEOUT", "soon")
    assert run_timeout_seconds() == 175


async def test_a_tool_that_hangs_is_named(monkeypatch):
    import subprocess

    from integrations import speedtest

    calls = []

    def hang(cmd, **kwargs):
        calls.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setenv("NODEGLOW_SPEEDTEST_TIMEOUT", "60")
    monkeypatch.setattr(speedtest, "_available", lambda b: b == speedtest.LEGACY_BIN)
    monkeypatch.setattr(speedtest.subprocess, "run", hang)
    result = await speedtest.SpeedtestIntegration({}).collect()
    assert calls == [55]
    assert result.success is False
    assert result.error == "speedtest-cli did not finish within 55 s (NODEGLOW_SPEEDTEST_TIMEOUT)"


async def test_output_that_is_not_a_result_is_named(monkeypatch):
    """A tool that exits 0 without JSON showed the parser's
    "Expecting value: line 1 column 1 (char 0)"."""
    import subprocess

    from integrations import speedtest

    monkeypatch.setattr(speedtest, "_available", lambda b: b == speedtest.LEGACY_BIN)
    for stdout, expected in (("", "speedtest-cli returned no result (empty output)"),
                             ("Retrieving speedtest.net configuration...\n",
                              "speedtest-cli returned no result: Retrieving speedtest.net configuration...")):
        monkeypatch.setattr(speedtest.subprocess, "run",
                            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout, ""))
        result = await speedtest.SpeedtestIntegration({}).collect()
        assert (result.success, result.error) == (False, expected)


# Server block as speedtest-cli 2.1.3 printed it on 2026-12-25 (values
# replaced): every candidate server came back with the 1800000.0 sentinel, so
# the tool fell back to picking a server it could not test for latency.
LEGACY_NO_LATENCY = {
    **LEGACY,
    "ping": 1800000.0,
    "server": {"id": "12345", "sponsor": "Example Net", "name": "Lyon", "country": "France",
               "d": 851.62, "latency": 1800000.0},
}


def test_results_name_the_tool_that_measured():
    """The detail view explains a missing ping differently per tool."""
    assert parse_ookla_result(OOKLA)["tool"] == "ookla"
    assert parse_legacy_result(LEGACY)["tool"] == "speedtest-cli"


def test_legacy_reports_server_id_and_distance():
    """A distant auto-selected server must be visible, with the ID to pin a closer one."""
    result = parse_legacy_result(LEGACY_NO_LATENCY)
    assert result["ping_ms"] is None
    assert result["server_id"] == "12345"
    assert result["server_distance_km"] == 852


def test_ookla_reports_server_id_without_distance():
    result = parse_ookla_result({**OOKLA, "server": {**OOKLA["server"], "id": 4711}})
    assert result["server_id"] == "4711"
    assert result["server_distance_km"] is None


def test_unusable_server_id_and_distance_are_empty():
    result = parse_legacy_result({**LEGACY, "server": {"id": None, "d": "far"}})
    assert result["server_id"] == ""
    assert result["server_distance_km"] is None
    assert parse_legacy_result({**LEGACY, "server": {"d": -1}})["server_distance_km"] is None


# speedtest-cli 2.1.3 on 2026-12-25 (values replaced): exit 0, a normal
# upload, no download at all.
LEGACY_NO_DOWNLOAD = {**LEGACY, "download": 0.0, "bytes_received": 0, "bytes_sent": 26000000}


def test_a_direction_without_bandwidth_is_not_measured():
    """0.0 Mbit/s was stored as a reading: the view showed 0.0, the chart a
    dead line, and the minimum alert stayed silent."""
    result = parse_legacy_result(LEGACY_NO_DOWNLOAD)
    assert result["download_mbps"] is None
    assert result["upload_mbps"] == 20.53
    ookla = parse_ookla_result({**OOKLA, "upload": {"bandwidth": 0, "bytes": 0, "elapsed": 9000}})
    assert ookla["upload_mbps"] is None
    assert ookla["download_mbps"] == 209.0


def test_a_direction_that_transferred_nothing_is_not_measured():
    assert parse_legacy_result({**LEGACY, "bytes_received": 0})["download_mbps"] is None
    assert parse_ookla_result({**OOKLA, "download": {**OOKLA["download"], "bytes": 0}})["download_mbps"] is None
    # A missing byte count says nothing: the bandwidth stands.
    assert parse_legacy_result(LEGACY)["download_mbps"] == 209.0


def _tool_prints(monkeypatch, payload):
    import subprocess

    from integrations import speedtest

    monkeypatch.setattr(speedtest, "_available", lambda b: b == speedtest.LEGACY_BIN)
    monkeypatch.setattr(speedtest.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, json.dumps(payload), ""))
    return speedtest.SpeedtestIntegration({})


async def test_a_run_that_measured_nothing_fails(monkeypatch):
    payload = {**LEGACY_NO_LATENCY, "download": 0.0, "upload": 0.0, "bytes_received": 0, "bytes_sent": 0}
    result = await _tool_prints(monkeypatch, payload).collect()
    assert result.success is False
    assert result.error == "speedtest-cli measured no download or upload against server Example Net (ID 12345)"


async def test_a_run_with_one_direction_is_kept(monkeypatch):
    result = await _tool_prints(monkeypatch, LEGACY_NO_DOWNLOAD).collect()
    assert result.success is True
    assert (result.data["download_mbps"], result.data["upload_mbps"]) == (None, 20.53)
