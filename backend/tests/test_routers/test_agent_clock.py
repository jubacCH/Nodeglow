"""An agent whose clock is wrong (issue #208).

Its log lines kept the agent's time: with a clock three hours behind they were
stored three hours in the past, missing from recent views and log alert rules,
and nothing said why. The log batch now measures the clock, shows the offset on
the agent and stores the lines at the server's time.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from services import syslog
from tests.test_routers.test_probe_syslog_relay_api import _env, _relay

AGENT_ID = 11  # "plain-a", a plain agent of tenant A


def _iso(ts: datetime) -> str:
    return ts.isoformat() + "+00:00"


async def _send(client, times):
    resp = await _relay([{"timestamp": _iso(t), "message": f"m{i}", "severity": 3}
                         for i, t in enumerate(times)],
                        who="plain-a", client=client, hostname="plain-a.example")
    assert resp.status_code == 200, resp.text
    return resp


async def _clock(client):
    detail = (await client.get(f"/api/v1/agents/{AGENT_ID}")).json()
    (listed,) = [a for a in (await client.get("/api/v1/agents")).json() if a["id"] == AGENT_ID]
    assert listed["clock"] == detail["clock"]
    return detail["clock"]


async def test_a_clock_three_hours_behind_is_shown_and_its_lines_land_now():
    async with _env() as (client, sf, captured):
        assert await _clock(client) is None
        behind = datetime.utcnow() - timedelta(hours=3)
        await _send(client, [behind - timedelta(minutes=1), behind])

        clock = await _clock(client)
        assert clock is not None
        assert abs(clock["offset_seconds"] + 3 * 3600) <= 5

        first, second = captured
        # At the server's time, in their order and one minute apart.
        assert abs((second["timestamp"] - second["received_at"]).total_seconds()) <= 5
        assert second["timestamp"] - first["timestamp"] == timedelta(minutes=1)

        # The clock is right again: the warning goes, the times are kept.
        captured.clear()
        logged = datetime.utcnow() - timedelta(seconds=20)
        await _send(client, [logged])
        assert await _clock(client) is None
        assert captured[0]["timestamp"] == logged


async def test_a_clock_ahead_is_shown_and_corrected_not_flattened():
    async with _env() as (client, sf, captured):
        ahead = datetime.utcnow() + timedelta(hours=2)
        await _send(client, [ahead - timedelta(seconds=30), ahead])
        assert abs((await _clock(client))["offset_seconds"] - 2 * 3600) <= 5
        # Shifted, not both replaced by the receive time.
        assert captured[1]["timestamp"] - captured[0]["timestamp"] == timedelta(seconds=30)


async def test_lines_within_the_tolerance_raise_nothing():
    async with _env() as (client, sf, captured):
        logged = datetime.utcnow() - timedelta(minutes=3)
        # One late line in the batch does not count: the newest one does.
        await _send(client, [logged - timedelta(hours=2), logged])
        assert await _clock(client) is None
        assert captured[1]["timestamp"] == logged
        assert captured[0]["timestamp"] == logged - timedelta(hours=2)


async def test_a_batch_without_usable_times_keeps_the_stored_offset():
    async with _env() as (client, sf, captured):
        await _send(client, [datetime.utcnow() - timedelta(hours=3)])
        assert (await _clock(client)) is not None
        resp = await _relay([{"message": "no time"}, {"timestamp": "garbage", "message": "x"}],
                            who="plain-a", client=client, hostname="plain-a.example")
        assert resp.status_code == 200
        assert (await _clock(client)) is not None


async def test_relayed_device_lines_do_not_measure_the_probes_clock():
    async with _env() as (client, sf, captured):
        old = _iso(datetime.utcnow() - timedelta(hours=5))
        resp = await _relay([{"raw": "<13>Oct 11 10:00:00 gw sshd: hello",
                              "source_ip": "192.168.1.1", "received_at": old,
                              "timestamp": old}], client=client)
        assert resp.status_code == 200, resp.text
        probe = (await client.get("/api/v1/agents/10")).json()
        assert probe["clock"] is None
        assert captured[0][syslog.TENANT_KEY] == 1
