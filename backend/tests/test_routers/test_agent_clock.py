"""An agent whose clock is wrong (issue #208).

Its log lines kept the agent's time: with a clock three hours behind they were
stored three hours in the past, missing from recent views and log alert rules,
and nothing said why. The log batch now measures the clock, shows the offset on
the agent and stores the lines at the server's time.

Lines that are merely old must not count as a clock behind: with a long report
interval, or events forwarded late from other machines, a correct clock was
reported as behind and its correct times were overwritten (review of #229).
Behind is therefore judged against the previous heartbeat and needs a second
batch that agrees. Ahead needs a second batch too: a batch of only events
forwarded from a machine that is ahead looks the same as a clock ahead.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select, update

from models.agent import Agent
from services import agent_clock, syslog
from services.tenancy import system_scope
from tests.test_routers.test_probe_syslog_relay_api import _env, _relay, _report

AGENT_ID = 11  # "plain-a", a plain agent of tenant A


def _iso(ts: datetime) -> str:
    return ts.isoformat() + "+00:00"


async def _send(client, times):
    resp = await _relay([{"timestamp": _iso(t), "message": f"m{i}", "severity": 3}
                         for i, t in enumerate(times)],
                        who="plain-a", client=client, hostname="plain-a.example")
    assert resp.status_code == 200, resp.text
    return resp


async def _heartbeat(client, sf, previous_ago: timedelta):
    """A heartbeat whose predecessor came ``previous_ago`` before it."""
    async with sf() as s:
        with system_scope("test: previous heartbeat", audit=False):
            await s.execute(update(Agent).where(Agent.id == AGENT_ID)
                            .values(last_seen=datetime.utcnow() - previous_ago))
            await s.commit()
    resp = await _report(client, "plain-a", hostname="plain-a.example")
    assert resp.status_code == 200, resp.text


async def _clock(client):
    detail = (await client.get(f"/api/v1/agents/{AGENT_ID}")).json()
    (listed,) = [a for a in (await client.get("/api/v1/agents")).json() if a["id"] == AGENT_ID]
    assert listed["clock"] == detail["clock"]
    return detail["clock"]


async def test_a_clock_three_hours_behind_is_shown_and_its_lines_land_now():
    async with _env() as (client, sf, captured):
        assert await _clock(client) is None
        await _heartbeat(client, sf, timedelta(seconds=30))
        behind = datetime.utcnow() - timedelta(hours=3)
        # One batch is only a suspicion: its lines keep their own times.
        await _send(client, [behind - timedelta(minutes=1), behind])
        assert await _clock(client) is None
        assert captured[1]["timestamp"] == behind

        captured.clear()
        await _heartbeat(client, sf, timedelta(seconds=30))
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


async def test_a_long_report_interval_is_not_a_clock_behind():
    async with _env() as (client, sf, captured):
        for _ in range(3):
            captured.clear()
            # interval = 3600: the only line was written right after the
            # previous collection, almost an hour ago.
            await _heartbeat(client, sf, timedelta(hours=1))
            logged = datetime.utcnow() - timedelta(minutes=59)
            await _send(client, [logged])
            assert await _clock(client) is None
            assert captured[0]["timestamp"] == logged


async def test_lines_that_came_late_are_not_a_clock_behind():
    async with _env() as (client, sf, captured):
        # A correct clock, collecting forwarded events: now and then a batch
        # holds only events another machine logged long ago.
        for _ in range(3):
            captured.clear()
            await _heartbeat(client, sf, timedelta(seconds=30))
            late = datetime.utcnow() - timedelta(hours=2)
            await _send(client, [late])
            assert await _clock(client) is None
            assert captured[0]["timestamp"] == late

            await _heartbeat(client, sf, timedelta(seconds=30))
            await _send(client, [datetime.utcnow() - timedelta(seconds=10)])
            assert await _clock(client) is None


async def test_a_clock_ahead_is_shown_and_corrected_not_flattened():
    async with _env() as (client, sf, captured):
        await _heartbeat(client, sf, timedelta(seconds=30))
        ahead = datetime.utcnow() + timedelta(hours=2)
        # One batch is only a suspicion: its future lines are clamped.
        await _send(client, [ahead - timedelta(seconds=30), ahead])
        assert await _clock(client) is None
        assert all(c["timestamp"] == c["received_at"] for c in captured)

        captured.clear()
        await _heartbeat(client, sf, timedelta(seconds=30))
        ahead = datetime.utcnow() + timedelta(hours=2)
        await _send(client, [ahead - timedelta(seconds=30), ahead])
        assert abs((await _clock(client))["offset_seconds"] - 2 * 3600) <= 5
        # Shifted, not both replaced by the receive time.
        assert captured[1]["timestamp"] - captured[0]["timestamp"] == timedelta(seconds=30)
        assert abs((captured[1]["timestamp"] - captured[1]["received_at"]).total_seconds()) <= 5


async def test_forwarded_events_from_a_machine_ahead_are_not_a_clock_ahead():
    async with _env() as (client, sf, captured):
        # A collector with a correct clock: some batches hold only events
        # forwarded from a machine an hour ahead, the next its own line
        # (review of #229).
        for _ in range(3):
            captured.clear()
            await _heartbeat(client, sf, timedelta(seconds=30))
            ahead = datetime.utcnow() + timedelta(hours=1)
            await _send(client, [ahead - timedelta(seconds=10), ahead])
            assert await _clock(client) is None
            assert all(c["timestamp"] == c["received_at"] for c in captured)

            captured.clear()
            logged = datetime.utcnow() - timedelta(seconds=5)
            await _send(client, [logged])
            assert await _clock(client) is None
            assert captured[0]["timestamp"] == logged


async def test_two_batches_ahead_in_a_row_set_the_offset():
    async with _env() as (client, sf, captured):
        for expected_set in (False, True):
            await _heartbeat(client, sf, timedelta(seconds=30))
            ahead = datetime.utcnow() + timedelta(hours=1)
            await _send(client, [ahead - timedelta(seconds=10), ahead])
            clock = await _clock(client)
            if expected_set:
                assert abs(clock["offset_seconds"] - 3600) <= 5
            else:
                assert clock is None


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
        for _ in range(2):
            await _send(client, [datetime.utcnow() + timedelta(hours=3)])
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


async def test_a_future_line_among_lines_in_time_is_not_a_clock_ahead():
    async with _env() as (client, sf, captured):
        # A collector with a correct clock reads forwarded events; one source
        # machine runs an hour ahead (review of #229).
        for _ in range(2):
            captured.clear()
            await _heartbeat(client, sf, timedelta(seconds=30))
            logged = datetime.utcnow() - timedelta(seconds=10)
            await _send(client, [logged, datetime.utcnow() + timedelta(hours=1)])
            assert await _clock(client) is None
            own, future = captured
            assert own["timestamp"] == logged
            # The future line alone is clamped to the receive time, as before.
            assert future["timestamp"] == future["received_at"]


async def test_one_absurd_line_does_not_push_a_clock_ahead_into_the_past():
    async with _env() as (client, sf, captured):
        for _ in range(2):
            captured.clear()
            await _heartbeat(client, sf, timedelta(seconds=30))
            ahead = datetime.utcnow() + timedelta(hours=1)
            await _send(client, [ahead - timedelta(seconds=20), ahead, datetime(2100, 1, 1)])
        offset = (await _clock(client))["offset_seconds"]
        assert 3600 - 5 <= offset <= 3600 + 35
        first, second, _absurd = captured
        assert second["timestamp"] - first["timestamp"] == timedelta(seconds=20)
        # Near the receive time, not an hour or decades before it.
        assert abs((second["timestamp"] - second["received_at"]).total_seconds()) <= 40


async def test_a_collector_in_time_is_not_flagged_between_its_own_lines():
    async with _env() as (client, sf, captured):
        # Second review of #229: a collector with a correct clock sends its
        # own lines rarely and forwarded events from a machine an hour ahead
        # in bursts, so several such batches come in a row.
        await _heartbeat(client, sf, timedelta(seconds=30))
        await _send(client, [datetime.utcnow() - timedelta(seconds=5)])
        for kind in ("fwd", "fwd", "own", "fwd", "fwd", "fwd", "own"):
            captured.clear()
            await _heartbeat(client, sf, timedelta(seconds=30))
            if kind == "fwd":
                ahead = datetime.utcnow() + timedelta(hours=1)
                await _send(client, [ahead - timedelta(seconds=10), ahead])
                assert all(c["timestamp"] == c["received_at"] for c in captured)
            else:
                logged = datetime.utcnow() - timedelta(seconds=5)
                await _send(client, [logged])
                assert captured[0]["timestamp"] == logged
            assert await _clock(client) is None, kind
        # Late forwarded batches in a row do not count as behind either.
        for _ in range(3):
            await _heartbeat(client, sf, timedelta(seconds=30))
            await _send(client, [datetime.utcnow() - timedelta(hours=2)])
            assert await _clock(client) is None


async def test_a_clock_that_goes_off_is_found_once_the_hold_has_passed():
    async with _env() as (client, sf, captured):
        await _heartbeat(client, sf, timedelta(seconds=30))
        await _send(client, [datetime.utcnow() - timedelta(seconds=5)])
        async with sf() as s:
            with system_scope("test: last batch in time", audit=False):
                (ok_at,) = (await s.execute(select(Agent.clock_ok_at)
                                            .where(Agent.id == AGENT_ID))).one()
                assert ok_at is not None
                await s.execute(update(Agent).where(Agent.id == AGENT_ID).values(
                    clock_ok_at=datetime.utcnow()
                    - timedelta(seconds=agent_clock.HOLD + 60)))
                await s.commit()
        for expected_set in (False, True):
            await _heartbeat(client, sf, timedelta(seconds=30))
            ahead = datetime.utcnow() + timedelta(hours=1)
            await _send(client, [ahead - timedelta(seconds=10), ahead])
            clock = await _clock(client)
            assert (clock is not None) is expected_set


async def test_a_clock_ahead_stays_found_after_a_batch_with_a_late_line():
    # Third review of #229: a batch whose newest line is ahead but whose
    # oldest is a late forwarded event must not clear a confirmed offset nor
    # start the hold, or the clock ahead would go unreported for 6 hours.
    async with _env() as (client, sf, captured):
        for _ in range(2):
            await _heartbeat(client, sf, timedelta(seconds=30))
            ahead = datetime.utcnow() + timedelta(hours=2)
            await _send(client, [ahead - timedelta(seconds=10), ahead])
        assert abs((await _clock(client))["offset_seconds"] - 2 * 3600) <= 5

        captured.clear()
        await _heartbeat(client, sf, timedelta(seconds=30))
        late = datetime.utcnow() - timedelta(minutes=10)
        await _send(client, [late, datetime.utcnow() + timedelta(hours=2)])
        assert abs((await _clock(client))["offset_seconds"] - 2 * 3600) <= 5
        # Lines kept as they came: the late one its own time, the future one
        # clamped.
        assert captured[0]["timestamp"] == late
        assert captured[1]["timestamp"] == captured[1]["received_at"]
        async with sf() as s:
            with system_scope("test: no hold", audit=False):
                (ok_at,) = (await s.execute(select(Agent.clock_ok_at)
                                            .where(Agent.id == AGENT_ID))).one()
        assert ok_at is None

        for _ in range(2):
            captured.clear()
            await _heartbeat(client, sf, timedelta(seconds=30))
            ahead = datetime.utcnow() + timedelta(hours=2)
            await _send(client, [ahead - timedelta(seconds=10), ahead])
            assert abs((await _clock(client))["offset_seconds"] - 2 * 3600) <= 5
            assert abs((captured[1]["timestamp"] - captured[1]["received_at"]).total_seconds()) <= 5
