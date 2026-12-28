"""An agent whose clock is wrong (issue #208).

Agent metrics are stamped with the server's time, but agent log lines keep the
time the agent logged them. With a clock hours behind, its lines were stored
hours in the past: missing from "last 15 minutes" views and from log alert
rules over a recent window, and nothing told the operator why.

Each log batch measures the agent's clock on its own lines against the
receive time. The agent reads its journal or event log from a cursor right
before each heartbeat, so with a correct clock the lines of a batch were
written after the previous collection, which came with the previous heartbeat.

- Ahead: judged on the *oldest* line. With a clock ahead every line of the
  batch is in the future, the oldest too, and no delay explains that. A
  single future line is not enough: forwarded Windows events keep the source
  machine's time, and one bogus time must not shift the agent's correct lines
  (review of #229). Such lines are clamped one by one, as before this check.
  The shift is the newest line's offset, but no more than puts the oldest line
  at the previous heartbeat, so one far-future line among lines of a clock
  ahead cannot push them into the past. A batch made only of events forwarded
  from a machine that is ahead looks the same, so, as for behind, one such
  batch is only a suspicion: the clock counts as ahead when the next batch
  ahead agrees with it, or with the offset already stored. A collector whose
  batches alternate between such events and its own lines in time is never
  reported. A batch whose newest line is ahead but whose oldest is not says
  nothing about the clock: it keeps a stored offset and does not start the
  hold below.
- Behind: the server does not know the report interval (``interval`` has no
  upper bound), and lines can legitimately arrive late, e.g. forwarded Windows
  events (``ForwardedEvents``) keep the source machine's time and Windows Event
  Forwarding batches them for up to 15 minutes. So a batch is judged against
  the agent's previous heartbeat (``agents.previous_seen``), not against a
  fixed interval: only a newest line more than ``MAX_BEHIND`` older than that
  heartbeat is suspicious. One such batch is only a suspicion
  (``agents.clock_suspect_seconds``, signed like the offset); the clock counts
  as behind when the next suspicious batch agrees with it, or with the offset
  already stored. Until then the lines keep their own times, as before this
  check.

- Hold: two suspicious batches in a row are not enough for a collector. The
  agent only sends a batch when it has lines, its own lines at the configured
  levels are rare on a server, and Windows Event Forwarding delivers in
  bursts, so two batches of only forwarded events in a row are normal (second
  review of #229). The agent's own lines carry no channel, so the server
  cannot tell them apart. Instead a batch within the tolerance is remembered
  (``agents.clock_ok_at``), and for ``HOLD`` after it no batch counts as a
  clock that is off, not even as a suspicion. A clock that is off never sends
  a batch within the tolerance, so it is still found by two batches once the
  hold has passed.

An off clock is stored on the agent and shown, and its batches are shifted by
the offset, which keeps the order and the spacing of their lines. A batch
within the tolerance clears both.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, Optional

from models.agent import Agent

MAX_AHEAD = 300     # seconds; like services.syslog._RELAY_MAX_FUTURE
# Seconds the newest line may be older than the previous heartbeat; above the
# 15 minutes Windows Event Forwarding may hold events back.
MAX_BEHIND = 1800
# Two suspicious batches (both ahead or both behind) agree when they are this
# close.
AGREE = MAX_BEHIND
# A stored offset is rewritten only when it moved by more than this, so a
# skewed agent does not cause a write per batch.
REWRITE_STEP = 30
# After a batch within the tolerance, no batch counts as a clock that is off
# for this long: a collector sends its own lines in time now and then.
HOLD = 6 * 3600
# ``agents.clock_ok_at`` is rewritten only when it is older than this, so an
# agent whose clock is right does not cause a write per batch.
OK_REFRESH = 600


def _seconds_from(ts: Optional[datetime], now: datetime) -> Optional[float]:
    if ts is None:
        return None
    try:
        return (ts - now).total_seconds()
    except OverflowError:
        return None


def batch_offset(times: Iterable[Optional[datetime]], now: datetime) -> Optional[float]:
    """Seconds the newest of ``times`` is ahead of ``now`` (negative: behind);
    None when the batch carries no usable time."""
    return batch_offsets(times, now)[1]


def batch_offsets(times: Iterable[Optional[datetime]],
                  now: datetime) -> tuple[Optional[float], Optional[float]]:
    """Seconds the oldest and the newest of ``times`` are ahead of ``now``;
    (None, None) when the batch carries no usable time."""
    usable = [t for t in times if t is not None]
    if not usable:
        return None, None
    return _seconds_from(min(usable), now), _seconds_from(max(usable), now)


def _bounded(seconds: float) -> int:
    # An absurd timestamp must not overflow the integer column.
    return int(max(-2**31 + 1, min(2**31 - 1, round(seconds))))


@dataclass(frozen=True)
class Verdict:
    offset: Optional[int]    # agents.clock_offset_seconds after the batch
    suspect: Optional[int]   # agents.clock_suspect_seconds after the batch
    shift: float             # seconds to take off the batch's times
    # The batch was within the tolerance (sets agents.clock_ok_at).
    in_time: bool = field(default=False, compare=False)


def _held(ok_at: Optional[datetime], now: datetime) -> bool:
    """A batch within the tolerance came less than ``HOLD`` ago."""
    if ok_at is None:
        return False
    try:
        # A time ahead of now (the server's clock was set back) holds nothing.
        return timedelta(0) <= now - ok_at < timedelta(seconds=HOLD)
    except OverflowError:
        return False


def judge(measured: Optional[float], now: datetime, previous_seen: Optional[datetime],
          stored: Optional[int], suspect: Optional[int],
          oldest: Optional[float] = None,
          ok_at: Optional[datetime] = None) -> Verdict:
    """What a log batch whose newest line is ``measured`` seconds off ``now``
    (and its oldest ``oldest``; the newest when not given) says about the
    agent's clock, given its previous heartbeat, what the earlier batches
    said and when the last batch within the tolerance came (``ok_at``)."""
    if measured is None:  # no usable time: nothing learnt
        return Verdict(stored, suspect, 0.0)
    if oldest is None:
        oldest = measured
    verdict = _judge_off(measured, now, previous_seen, stored, suspect, oldest)
    if not verdict.in_time and _held(ok_at, now):
        # Off so soon after a batch in time: lines forwarded from another
        # machine, not this agent's clock. Kept as they came (future lines
        # are still clamped one by one).
        return Verdict(None, None, 0.0)
    return verdict


def needs_ok_write(ok_at: Optional[datetime], verdict: Verdict, now: datetime) -> bool:
    """Whether ``agents.clock_ok_at`` should be set to ``now``."""
    if not verdict.in_time:
        return False
    if ok_at is None:
        return True
    try:
        age = now - ok_at
        return age < timedelta(0) or age >= timedelta(seconds=OK_REFRESH)
    except OverflowError:
        return True


def _judge_off(measured: float, now: datetime, previous_seen: Optional[datetime],
               stored: Optional[int], suspect: Optional[int], oldest: float) -> Verdict:
    if oldest > MAX_AHEAD:
        shift = measured
        if previous_seen is not None:
            # The oldest line was written after the previous collection, so
            # the clock is at most this far ahead.
            try:
                shift = min(shift, oldest + (now - previous_seen).total_seconds())
            except OverflowError:
                pass
        for earlier in (stored, suspect):
            if earlier is not None and earlier > 0 and abs(_bounded(shift) - earlier) <= AGREE:
                return Verdict(_bounded(shift), None, shift)
        # A first batch ahead: a clock ahead, or only events forwarded from a
        # machine that is. Its future lines are clamped one by one.
        return Verdict(stored, _bounded(shift), 0.0)
    if measured > MAX_AHEAD:
        # The newest line is ahead but the oldest is not: a late forwarded
        # event among lines of a clock ahead, or a future forwarded event
        # among lines in time. Neither is known, so the batch says nothing
        # about the clock: it neither clears a stored offset nor starts the
        # hold (third review of #229). Its future lines are clamped one by one.
        return Verdict(stored, suspect, 0.0)
    if measured >= -MAX_BEHIND:
        return Verdict(None, None, 0.0, in_time=True)
    if previous_seen is not None:
        try:
            newest = now + timedelta(seconds=measured)
        except OverflowError:
            newest = None
        # Written after the previous collection: a long report interval or
        # a pause of the agent, not its clock.
        if newest is not None and newest >= previous_seen - timedelta(seconds=MAX_BEHIND):
            return Verdict(None, None, 0.0, in_time=True)
    for earlier in (stored, suspect):
        if earlier is not None and earlier < 0 and abs(_bounded(measured) - earlier) <= AGREE:
            return Verdict(_bounded(measured), None, measured)
    # A first suspicious batch: late lines, or a clock behind. Kept as it came.
    return Verdict(stored, _bounded(measured), 0.0)


def needs_write(stored: Optional[int], new: Optional[int]) -> bool:
    if stored is None or new is None:
        return stored != new
    return abs(stored - new) > REWRITE_STEP


def clock_view(agent: Agent) -> Optional[dict]:
    """What the API shows: ``{"offset_seconds": n}`` (positive: ahead) while
    the agent's clock is off, else None."""
    offset = agent.clock_offset_seconds
    if offset is None:
        return None
    return {"offset_seconds": offset}
