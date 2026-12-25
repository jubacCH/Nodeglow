"""An agent whose clock is wrong (issue #208).

Agent metrics are stamped with the server's time, but agent log lines keep the
time the agent logged them. With a clock hours behind, its lines were stored
hours in the past: missing from "last 15 minutes" views and from log alert
rules over a recent window, and nothing told the operator why.

Each log batch measures the agent's clock against the receive time. The agent
reads its journal or event log from a cursor and sends right after each
heartbeat, so with a correct clock the newest line of a batch is at most one
report interval old (30 s by default). That newest line, not the median, is
the measure: a burst at the start of a long interval or one late writer does
not move it. A batch whose newest line is more than ``MAX_BEHIND`` behind or
``MAX_AHEAD`` ahead of the receive time means the clock is off: the offset is
stored on the agent and shown, and the batch's times are shifted by it, which
keeps the order and the spacing of its lines. The next batch within the
tolerance clears it.
"""
from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional

from models.agent import Agent

MAX_AHEAD = 300    # seconds; like services.syslog._RELAY_MAX_FUTURE
MAX_BEHIND = 600   # seconds; one report interval plus collection and network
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


def is_off(offset: Optional[float]) -> bool:
    return offset is not None and (offset > MAX_AHEAD or -offset > MAX_BEHIND)


def stored_offset(measured: Optional[float]) -> Optional[int]:
    """What ``agents.clock_offset_seconds`` holds after a batch: the offset
    when the clock is off, None when it is within the tolerance."""
    if not is_off(measured):
        return None
    # Bounded: an absurd timestamp must not overflow the integer column.
    return int(max(-2**31 + 1, min(2**31 - 1, round(measured))))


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
