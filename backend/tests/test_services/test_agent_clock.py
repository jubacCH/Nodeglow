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


def test_the_oldest_and_the_newest_line():
    times = [NOW - timedelta(hours=4), None, NOW + timedelta(hours=1)]
    assert agent_clock.batch_offsets(times, NOW) == (-4 * 3600, 3600)
    assert agent_clock.batch_offsets([None], NOW) == (None, None)


def _judge(measured, previous_ago=30, stored=None, suspect=None, oldest=None):
    previous = None if previous_ago is None else NOW - timedelta(seconds=previous_ago)
    return agent_clock.judge(measured, NOW, previous, stored, suspect, oldest=oldest)


def test_ahead_needs_the_oldest_line_ahead_too():
    # One future line (a forwarded event, a bogus time) among lines in time.
    assert _judge(3600.0, oldest=-10.0) == agent_clock.Verdict(None, None, 0.0)


def test_a_batch_with_only_its_newest_line_ahead_says_nothing():
    # Its oldest line may be a late forwarded event among lines of a clock
    # ahead, or its newest a future forwarded event among lines in time
    # (third review of #229): it neither clears what is known nor counts as
    # a batch in time, which would start the hold.
    for stored, suspect in ((None, None), (3600, None), (None, 3600), (-3600, None)):
        v = _judge(3600.0, oldest=-600.0, stored=stored, suspect=suspect)
        assert v == agent_clock.Verdict(stored, suspect, 0.0)
        assert not v.in_time
    # The newest line within the tolerance: in time, as before.
    assert _judge(agent_clock.MAX_AHEAD, oldest=-600.0, stored=3600).in_time


def test_a_confirmed_clock_ahead_survives_a_mixed_batch():
    # The reviewer's sequence: confirmed +2 h, one batch with a late line,
    # then batches of only its own lines, still 2 h ahead.
    previous = NOW - timedelta(seconds=30)
    v = agent_clock.judge(7200.0, NOW, previous, 7200, None, oldest=-600.0, ok_at=None)
    assert (v.offset, v.in_time) == (7200, False)
    assert not agent_clock.needs_ok_write(None, v, NOW)
    t = NOW + timedelta(seconds=30)
    v = agent_clock.judge(7200.0, t, t - timedelta(seconds=30), v.offset, v.suspect,
                          oldest=7170.0, ok_at=None)
    assert (v.offset, v.shift) == (7200, 7200.0)
    assert _judge(3600.0, oldest=3570.0, stored=3600).shift == 3600.0


def test_ahead_shifts_no_further_than_the_previous_heartbeat_allows():
    # Lines of a clock an hour ahead plus one far in the future: the oldest
    # line cannot have been written before the previous heartbeat.
    v = _judge(1e9, previous_ago=30, oldest=3570.0, suspect=3600)
    assert (v.offset, v.shift) == (3600, 3600.0)
    # As a first suspicion too.
    assert _judge(1e9, previous_ago=30, oldest=3570.0).suspect == 3600
    # interval = 900: the full span of the batch is allowed.
    assert _judge(3600.0, previous_ago=900, oldest=2700.0, stored=3600).shift == 3600.0
    # No previous heartbeat known: the newest line.
    assert _judge(3600.0, previous_ago=None, oldest=3000.0, stored=3600).shift == 3600.0


def test_ahead_needs_a_second_batch_that_agrees():
    # A batch of only events forwarded from a machine that is ahead looks
    # like a clock ahead (review of #229): only a suspicion, lines clamped.
    assert _judge(agent_clock.MAX_AHEAD) == agent_clock.Verdict(None, None, 0.0)
    first = _judge(agent_clock.MAX_AHEAD + 1.4)
    assert first == agent_clock.Verdict(None, agent_clock.MAX_AHEAD + 1, 0.0)
    second = _judge(agent_clock.MAX_AHEAD + 10.0, suspect=first.suspect)
    assert second == agent_clock.Verdict(agent_clock.MAX_AHEAD + 10, None,
                                         agent_clock.MAX_AHEAD + 10.0)
    # Already known: shifted at once.
    assert _judge(3700.0, stored=3600).shift == 3700.0
    # Not agreeing: a new suspicion, the stored offset stays until confirmed.
    assert _judge(86400.0, stored=3600) == agent_clock.Verdict(3600, 86400, 0.0)
    # An offset or suspicion behind does not confirm one ahead.
    assert _judge(3600.0, stored=-3600, suspect=-3600).shift == 0.0
    # Years off still fit the column.
    assert _judge(1e12).suspect == 2**31 - 1
    assert _judge(1e12, suspect=2**31 - 1).offset == 2**31 - 1


def test_a_suspicion_ahead_is_cleared_by_a_batch_in_time():
    assert _judge(-10.0, suspect=3600) == agent_clock.Verdict(None, None, 0.0)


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
    # An offset or suspicion ahead does not confirm one behind.
    assert _judge(-10800.0, stored=10800, suspect=10800).shift == 0.0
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


def test_no_batch_counts_as_off_for_a_while_after_one_in_time():
    recent = NOW - timedelta(seconds=agent_clock.HOLD - 60)
    past = NOW - timedelta(seconds=agent_clock.HOLD + 60)
    # Ahead and behind, suspicion and confirmation: all held off.
    assert agent_clock.judge(3600.0, NOW, NOW, None, 3600, ok_at=recent) == \
        agent_clock.Verdict(None, None, 0.0)
    assert agent_clock.judge(3600.0, NOW, NOW, None, None, ok_at=recent) == \
        agent_clock.Verdict(None, None, 0.0)
    assert agent_clock.judge(-10800.0, NOW, NOW, None, -10800, ok_at=recent) == \
        agent_clock.Verdict(None, None, 0.0)
    # Once the hold has passed, a clock that is off is found again.
    assert agent_clock.judge(3600.0, NOW, NOW, None, 3600, ok_at=past).offset == 3600
    assert agent_clock.judge(-10800.0, NOW, NOW, None, -10800, ok_at=past).offset == -10800
    # A time ahead of the server's (its clock was set back) holds nothing.
    assert agent_clock.judge(3600.0, NOW, NOW, None, 3600,
                             ok_at=NOW + timedelta(hours=1)).offset == 3600


def test_a_batch_in_time_is_remembered_without_a_write_per_batch():
    in_time = _judge(-10.0)
    assert in_time.in_time
    assert not _judge(3600.0).in_time
    # Written after the previous collection with a long interval: in time too.
    assert _judge(-3590.0, previous_ago=3600).in_time
    assert agent_clock.needs_ok_write(None, in_time, NOW)
    assert not agent_clock.needs_ok_write(NOW - timedelta(seconds=60), in_time, NOW)
    assert agent_clock.needs_ok_write(
        NOW - timedelta(seconds=agent_clock.OK_REFRESH), in_time, NOW)
    assert agent_clock.needs_ok_write(NOW + timedelta(hours=1), in_time, NOW)
    assert not agent_clock.needs_ok_write(None, _judge(3600.0), NOW)
