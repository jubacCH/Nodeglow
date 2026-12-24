"""Agents whose self-update keeps failing.

An agent checks for an update every five minutes. A failure (download error,
hash mismatch, refused signature, a binary that cannot be replaced) used to
end in the agent's local log only: the agent stayed on its old version,
missing every fix, while the server showed it healthy.

Agents that know about it send ``"update": {"error", "failed_since",
"attempts"}`` with every heartbeat while their update checks fail, and
``"update": {"ok": true}`` once one succeeds. Before its first check after a
start an agent leaves the key out: that says nothing, so the server keeps what
it knew and neither a restart nor a host that was off clears a failure or
restarts its clock. The server keeps the last report on the agent
(``agents.update_status``), shows it on the agent pages, and after a day of
failures opens a warning incident (rule ``agent_update_failing``), resolved by
the same job once the agent reports a working update check.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select

from models.agent import Agent
from services.condition_incidents import Condition, Note

RULE = "agent_update_failing"

# A failure now and then is a server restart or a short outage. One that has
# lasted a day is not going away on its own.
FAILING_AFTER = timedelta(days=1)

MAX_ERROR_LEN = 300

# How long a failure is kept while heartbeats come in without a report. An
# agent checks every five minutes and right after its start, and says nothing
# only before that first check (or while a deploy runs): a restart stays well
# inside. Heartbeats without a report for longer mean an agent that cannot
# report (replaced by an older build): its last word is no longer news.
# Measured from the first such heartbeat, not from the last report, so a host
# that was off for hours or days keeps its failure and its start.
KEEP_UNREPORTED = timedelta(hours=1)


def _parse_ts(value: Any) -> Optional[datetime]:
    """An ISO timestamp as naive UTC, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is not None:
        try:
            ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
        except OverflowError:  # "0001-01-01T00:00:00+01:00" lies before year 1 in UTC
            return None
    return ts


def _clean(text: str) -> str:
    """The agent's error text as one printable line of at most MAX_ERROR_LEN.

    It ends up in incident summaries and notifications. A NUL would make
    Postgres refuse the incident row; other control characters (line breaks,
    escapes, bidi overrides) have no place in a one-line summary either.
    """
    printable = "".join(ch if ch.isprintable() else " " for ch in text)
    return " ".join(printable.split())[:MAX_ERROR_LEN]


def _load(raw: Optional[str]) -> Optional[dict]:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("error"), str):
        return None
    data["error"] = _clean(data["error"])
    return data if data["error"] else None


def merge_status(stored: Optional[str], reported: Any, now: datetime,
                 version_changed: bool = False) -> Optional[str]:
    """The ``update_status`` to keep after a heartbeat.

    ``reported`` is the heartbeat's ``update`` value. An explicit
    ``{"ok": true}`` or a new agent version (the update went through, or the
    agent was reinstalled) clears a failure. Anything else without an error
    text (the key missing before the agent's first check, an old agent, a
    malformed value) keeps what is stored; an old agent never reported a
    failure, so nothing is stored for it. The start of the failures is the
    server's time of the first failing report, never the agent's
    ``failed_since``: a host clock that is behind (a board without a battery
    backed clock after a weekend off, a VM restored from a snapshot) would
    otherwise turn one failed check into "failing for days". The stored start
    survives an agent restart and any downtime. Once
    heartbeats have come in without a report for ``KEEP_UNREPORTED`` (counted
    from the first of them, in ``unreported_since``), the failure is dropped.
    """
    keep = None if version_changed else stored
    previous = _load(keep)
    if isinstance(reported, dict) and reported.get("ok") is True:
        return None
    error = reported.get("error") if isinstance(reported, dict) else None
    error = _clean(error) if isinstance(error, str) else ""
    if not error:
        if previous is None:
            return None
        unreported_since = _parse_ts(previous.get("unreported_since"))
        if unreported_since is None:
            previous["unreported_since"] = now.replace(microsecond=0).isoformat()
            return json.dumps(previous, sort_keys=True)
        if now - unreported_since > KEEP_UNREPORTED:
            return None
        return keep
    since = now
    if previous is not None:
        before = _parse_ts(previous.get("failed_since"))
        if before is not None and before < since:
            since = before
    attempts = reported.get("attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1:
        attempts = 1
    return json.dumps({
        "error": error,
        "failed_since": since.replace(microsecond=0).isoformat(),
        "attempts": min(attempts, 2**31 - 1),
        "reported_at": now.replace(microsecond=0).isoformat(),
    }, sort_keys=True)


def update_view(agent: Agent) -> Optional[dict]:
    """What the API shows: None while updates work."""
    data = _load(agent.update_status)
    if data is None:
        return None
    since = _parse_ts(data.get("failed_since"))
    return {
        "error": data["error"],
        "failed_since": since.isoformat() + "Z" if since else None,
        "attempts": data.get("attempts"),
    }


def _ago(delta: timedelta) -> str:
    hours = int(delta.total_seconds() // 3600)
    if hours < 48:
        return f"{hours} hours"
    return f"{hours // 24} days"


def failing_condition(agent: Agent, now: datetime,
                      host_ids: list[int] | None = None) -> Condition | None:
    """The condition for an agent whose updates failed for too long, else None."""
    if not agent.enabled:
        return None
    data = _load(agent.update_status)
    if data is None:
        return None
    since = _parse_ts(data.get("failed_since"))
    if since is None or now - since < FAILING_AFTER:
        return None
    kind = "Probe" if agent.is_probe else "Agent"
    version = f" and stays on version {agent.agent_version}" if agent.agent_version else ""
    return Condition(
        f"Self-update failing: {agent.name}", "warning",
        f"{kind} {agent.name} cannot update itself for {_ago(now - since)} "
        f"(since {since:%Y-%m-%d %H:%M} UTC){version}, missing the fixes of newer versions. "
        f"Last error: {data['error']}. "
        "Check the agent's log on the host and that it can download from this server, "
        "or reinstall it from the agent's page.",
        host_ids=host_ids or [],
    )


async def failing_conditions(db, now: datetime) -> dict[str, Condition]:
    """Dedup key -> condition for every agent whose self-update keeps failing."""
    from services.agent_silence import _hosts_by_agent

    agents = (await db.execute(
        select(Agent).where(Agent.enabled == True, Agent.update_status.is_not(None))  # noqa: E712
        .order_by(Agent.id)
    )).scalars().all()
    due = [a for a in agents if failing_condition(a, now) is not None]
    if not due:
        return {}
    hosts = await _hosts_by_agent(db, due)
    wanted: dict[str, Condition] = {}
    for agent in due:
        cond = failing_condition(agent, now, [h.id for h in hosts.get(agent.id, [])])
        if cond is not None:
            wanted[f"au:{agent.id}"] = cond
    return wanted


def bundle(notes: list[Note]) -> list[Note]:
    """The notifications of one run, many of a kind combined into one.

    The likeliest cause of a failing self-update is on the server (a broken
    or missing agent binary after an upgrade, a stale hash, a signature the
    agents refuse), and it fails every agent within one check interval. They
    then cross ``FAILING_AFTER`` together and recover together once it is
    fixed. Each keeps its own incident; the channels get one message.
    """
    from services.agent_silence import bundle as _bundle

    return _bundle(notes, opened="cannot update themselves",
                   resolved="update themselves again")
