"""Per-integration polling intervals.

Every integration shared one setting (proxmox_interval, default 60 s). That is
right for a Proxmox poll and wrong for a speedtest, which saturates the line for
30-60 s: runs overlapped continuously, producing readings between 1.29 and
176 Mbps on the same connection within five minutes, and keeping the uplink busy
around the clock.
"""
from datetime import datetime, timedelta

from services.integration_schedule import (
    DEFAULT_INTERVAL_SECONDS,
    effective_interval,
    is_due,
)

NOW = datetime(2026, 8, 28, 12, 0, 0)


class FastIntegration:
    default_interval_seconds = 60


class SlowIntegration:
    default_interval_seconds = 3600


class UnspecifiedIntegration:
    pass


def test_falls_back_to_the_global_default():
    assert effective_interval(UnspecifiedIntegration, {}, 60) == 60


def test_class_default_wins_over_the_global_one():
    """A speedtest must not inherit the poll cadence meant for a hypervisor."""
    assert effective_interval(SlowIntegration, {}, 60) == 3600


def test_explicit_config_wins_over_the_class_default():
    assert effective_interval(SlowIntegration, {"poll_interval_seconds": 900}, 60) == 900


def test_config_value_may_be_a_string_from_a_form():
    assert effective_interval(FastIntegration, {"poll_interval_seconds": "300"}, 60) == 300


def test_nonsense_config_is_ignored_rather_than_crashing():
    for bad in ("", "abc", None, -5, 0):
        assert effective_interval(SlowIntegration, {"poll_interval_seconds": bad}, 60) == 3600


def test_never_returns_something_absurdly_small():
    """A one-second poll would hammer the target regardless of who configured it."""
    assert effective_interval(FastIntegration, {"poll_interval_seconds": 1}, 60) >= 10


def test_first_run_is_always_due():
    assert is_due(None, NOW, 3600) is True


def test_not_due_before_the_interval_elapses():
    assert is_due(NOW - timedelta(seconds=59), NOW, 3600) is False


def test_due_once_the_interval_has_elapsed():
    assert is_due(NOW - timedelta(seconds=3601), NOW, 3600) is True


def test_a_future_timestamp_does_not_block_forever():
    """A clock change or restored backup must not freeze collection."""
    assert is_due(NOW + timedelta(hours=2), NOW, 3600) is True


def test_default_matches_the_documented_fallback():
    assert DEFAULT_INTERVAL_SECONDS == 60


def _runs_per_hour(interval: int, tick: int, collect_seconds: float) -> int:
    """Simulate the scheduler: it ticks every ``tick`` seconds, and a snapshot
    is stored ``collect_seconds`` after the tick that started the collection."""
    last = None
    runs = 0
    for k in range(3600 // tick):
        now = NOW + timedelta(seconds=k * tick)
        if is_due(last, now, interval, tick_seconds=tick):
            runs += 1
            last = now + timedelta(seconds=collect_seconds)
    return runs


def test_the_collection_time_does_not_cost_a_whole_tick():
    """The snapshot is stored after the collection, so one tick later slightly
    less than the interval has passed. Without slack a 60 s integration ran
    every 120 s and a 300 s one every 360 s."""
    for collect in (0.5, 5, 25):
        assert _runs_per_hour(60, 60, collect) == 60
        assert _runs_per_hour(300, 60, collect) == 12
        assert _runs_per_hour(3600, 60, collect) == 1


def test_never_a_tick_early():
    assert is_due(NOW - timedelta(seconds=239.5), NOW, 300, tick_seconds=60) is False
    assert is_due(NOW - timedelta(seconds=299.5), NOW, 300, tick_seconds=60) is True


def test_an_interval_between_ticks_rounds_up():
    """80 s at a 60 s tick runs every 120 s, never every 60 s."""
    assert _runs_per_hour(80, 60, 0.5) == 30
    assert _runs_per_hour(90, 60, 5) == 30
