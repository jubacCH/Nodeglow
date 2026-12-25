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


def _judge(measured, previous_ago=30, stored=None, suspect=None):
    previous = None if previous_ago is None else NOW - timedelta(seconds=previous_ago)
    return agent_clock.judge(measured, NOW, previous, stored, suspect)


def test_ahead_counts_at_once():
    assert _judge(agent_clock.MAX_AHEAD) == agent_clock.Verdict(None, None, 0.0)
    v = _judge(agent_clock.MAX_AHEAD + 1.4)
    assert (v.offset, v.suspect, v.shift) == (agent_clock.MAX_AHEAD + 1, None,
                                              agent_clock.MAX_AHEAD + 1.4)
    # Years off still fit the column.
    assert _judge(1e12).offset == 2**31 - 1


def test_within_the_tolerance_clears_everything():
    assert _judge(-agent_clock.MAX_BEHIND, stored=-10800, suspect=-10800) == \
        agent_clock.Verdict(None, None, 0.0)


def test_behind_needs_a_second_batch_that_agrees():
    first = _judge(-10800.4)
    assert first == agent_clock.Verdict(None, -10800, 0.0)
    second = _judge(-10790.0, suspect=first.suspect)
    assert second == agent_clock.Verdict(-10790, None, -10790.0)
    # Already known (e.g. after a restart of the server): shifted at once.
    assert _judge(-10700.0, stored=-10790).shift == -10700.0
    # Not agreeing: a new suspicion, the stored offset stays until confirmed.
    assert _judge(-3 * 86400.0, stored=-10790) == \
        agent_clock.Verdict(-10790, -3 * 86400, 0.0)
    # An offset ahead does not confirm one behind.
    assert _judge(-10800.0, stored=10800).shift == 0.0
    assert _judge(-1e12).suspect == -2**31 + 1


def test_lines_written_after_the_previous_heartbeat_are_not_behind():
    # interval = 3600: lines up to an hour old with a correct clock.
    assert _judge(-3590.0, previous_ago=3600, stored=-3600) == \
        agent_clock.Verdict(None, None, 0.0)
    # No previous heartbeat known: only the tolerance.
    assert _judge(-3590.0, previous_ago=None).suspect == -3590


def test_a_batch_without_times_changes_nothing():
    assert _judge(None, stored=-10800, suspect=-50) == agent_clock.Verdict(-10800, -50, 0.0)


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
