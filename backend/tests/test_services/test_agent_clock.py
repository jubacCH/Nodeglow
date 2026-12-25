"""services.agent_clock: measuring an agent's clock on its log batch (#208)."""
from datetime import datetime, timedelta

from models.agent import Agent
from services import agent_clock, syslog

NOW = datetime(2026, 12, 25, 12, 0, 0)


def test_the_newest_line_measures_the_clock():
    times = [NOW - timedelta(hours=4), None, NOW - timedelta(hours=3)]
    assert agent_clock.batch_offset(times, NOW) == -3 * 3600
    assert agent_clock.batch_offset([None], NOW) is None
    assert agent_clock.batch_offset([], NOW) is None


def test_the_tolerance():
    assert not agent_clock.is_off(None)
    assert not agent_clock.is_off(-agent_clock.MAX_BEHIND)
    assert agent_clock.is_off(-agent_clock.MAX_BEHIND - 1)
    assert not agent_clock.is_off(agent_clock.MAX_AHEAD)
    assert agent_clock.is_off(agent_clock.MAX_AHEAD + 1)
    assert agent_clock.stored_offset(-30.0) is None
    assert agent_clock.stored_offset(-10800.4) == -10800
    # Years off still fit the column.
    assert agent_clock.stored_offset(-1e12) == -2**31 + 1


def test_an_offset_is_rewritten_only_when_it_moved():
    assert not agent_clock.needs_write(None, None)
    assert agent_clock.needs_write(None, -10800)
    assert agent_clock.needs_write(-10800, None)
    assert not agent_clock.needs_write(-10800, -10790)
    assert agent_clock.needs_write(-10800, -10700)


def test_the_view():
    assert agent_clock.clock_view(Agent(clock_offset_seconds=None)) is None
    assert agent_clock.clock_view(Agent(clock_offset_seconds=-10800)) == {"offset_seconds": -10800}


def test_agent_time_applies_the_offset_and_still_bounds_it():
    ts = (NOW - timedelta(hours=3)).isoformat() + "Z"
    assert syslog.agent_time(ts, NOW, -3 * 3600) == NOW
    assert syslog.agent_time(ts, NOW) == NOW - timedelta(hours=3)
    # A correction that still lands outside the window falls back to now.
    assert syslog.agent_time(ts, NOW, 3 * 3600) == NOW - timedelta(hours=3) - timedelta(hours=3)
    assert syslog.agent_time(ts, NOW, 30 * 24 * 3600) == NOW
    assert syslog.agent_time(ts, NOW, 1e15) == NOW
    assert syslog.agent_time("garbage", NOW, -3600) == NOW
