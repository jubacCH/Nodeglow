"""An agent whose clock is wrong (issue #208).

Agent metrics are stamped with the server's time, but agent log lines keep the
time the agent logged them. With a clock hours behind, its lines were stored
hours in the past: missing from "last 15 minutes" views and from log alert
rules over a recent window, and nothing told the operator why.

Each log batch measures the agent's clock on its newest line against the
receive time. The agent reads its journal or event log from a cursor right
before each heartbeat, so with a correct clock the lines of a batch were
written after the previous collection, which came with the previous heartbeat.

- More than ``MAX_AHEAD`` ahead: the clock is off. No delay explains a line
  from the future.
- Behind: the server does not know the report interval (``interval`` has no
  upper bound), and lines can legitimately arrive late, e.g. forwarded Windows
  events (``ForwardedEvents``) keep the source machine's time and Windows Event
  Forwarding batches them for up to 15 minutes. So a batch is judged against
  the agent's previous heartbeat (``agents.previous_seen``), not against a
  fixed interval: only a newest line more than ``MAX_BEHIND`` older than that
  heartbeat is suspicious. One such batch is only a suspicion
  (``agents.clock_suspect_seconds``); the clock counts as behind when the next
  suspicious batch agrees with it, or with the offset already stored. Until
  then the lines keep their own times, as before this check.

An off clock is stored on the agent and shown, and its batches are shifted by
the offset, which keeps the order and the spacing of their lines. A batch
within the tolerance clears both.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Optional

from models.agent import Agent

MAX_AHEAD = 300     # seconds; like services.syslog._RELAY_MAX_FUTURE
# Seconds the newest line may be older than the previous heartbeat; above the
# 15 minutes Windows Event Forwarding may hold events back. Two suspicious
# batches agree when they are this close.
MAX_BEHIND = 1800
# A stored offset is rewritten only when it moved by more than this, so a
# skewed agent does not cause a write per batch.
REWRITE_STEP = 30


def batch_offset(times: Iterable[Optional[datetime]], now: datetime) -> Optional[float]:
    """Seconds the newest of ``times`` is ahead of ``now`` (negative: behind);
    None when the batch carries no usable time."""
    newest = max((t for t in times if t is not None), default=None)
    if newest is None:
        return None
    try:
        return (newest - now).total_seconds()
    except OverflowError:
        return None


def _bounded(seconds: float) -> int:
    # An absurd timestamp must not overflow the integer column.
    return int(max(-2**31 + 1, min(2**31 - 1, round(seconds))))


@dataclass(frozen=True)
class Verdict:
    offset: Optional[int]    # agents.clock_offset_seconds after the batch
    suspect: Optional[int]   # agents.clock_suspect_seconds after the batch
    shift: float             # seconds to take off the batch's times


def judge(measured: Optional[float], now: datetime, previous_seen: Optional[datetime],
          stored: Optional[int], suspect: Optional[int]) -> Verdict:
    """What a log batch whose newest line is ``measured`` seconds off ``now``
    says about the agent's clock, given its previous heartbeat and what the
    earlier batches said."""
    if measured is None:  # no usable time: nothing learnt
        return Verdict(stored, suspect, 0.0)
    if measured > MAX_AHEAD:
        return Verdict(_bounded(measured), None, measured)
    if measured >= -MAX_BEHIND:
        return Verdict(None, None, 0.0)
    if previous_seen is not None:
        try:
            newest = now + timedelta(seconds=measured)
        except OverflowError:
            newest = None
        # Written after the previous collection: a long report interval or
        # a pause of the agent, not its clock.
        if newest is not None and newest >= previous_seen - timedelta(seconds=MAX_BEHIND):
            return Verdict(None, None, 0.0)
    for earlier in (stored, suspect):
        if earlier is not None and earlier < 0 and abs(measured - earlier) <= MAX_BEHIND:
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
