"""Agent volumes that are nearly full (issue #246).

Every heartbeat carries ``disks: [{"mount", "device", "fs_type", "total_gb",
"used_gb", "pct"}]`` (the Python agents call the type ``fs``). Before this,
only the 14-day trend forecast ("full within 30 days") looked at it, so a
volume that already was at 95 % and did not grow showed up nowhere.

Data flow
---------
1. :func:`merge_report` folds each heartbeat into ``agents.disk_states`` (JSON,
   one entry per mount): the latest use, its level against the tenant's limits
   and how many reports in a row it has been over them.
2. The overview lists every mount over a limit for ``agent_service_fail_reports``
   reports in a row (the damping all agent rules share, default 3) under "Needs
   a look" (:func:`full_disks`), unless an incident already covers it.
3. A mount at or over the critical limit for that many reports opens an
   incident (rule ``agent_disk``, severity critical). The agent silence job
   syncs them (:func:`disk_conditions`, ``services.condition_incidents``); the
   incident is resolved once the mount was below the critical limit for that
   many reports in a row, once the agent did not report the mount for that
   many reports in a row, or once the agent is disabled or removed.

Rules
-----
* Limits: ``agent_disk_warning_pct`` (default 85) and ``agent_disk_critical_pct``
  (default 95); 0 turns a level off.
* Read-only media and pseudo filesystems (CD/DVD images, squashfs, tmpfs) are
  always full by design and are left out.
* A heartbeat without a disk list (an old agent, a failed read) says nothing
  and keeps what is stored. A mount missing from a list goes, but an alerting
  one only after that many reports in a row without it.
* At most ``MAX_MOUNTS`` volumes per agent are kept: those already alerting,
  then the fullest. How many were left out is stored and logged.
* While the agent's host is in maintenance no new incident is opened; one that
  is already open stays open. An agent whose hosts are all disabled opens none,
  and its open ones resolve, as for silence.
* At most ``MAX_INCIDENTS_PER_AGENT`` incidents per agent: open ones first,
  then the fullest. The notifications of one run are combined (:func:`bundle`).
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import datetime

from sqlalchemy import select

from models.agent import Agent
from services.condition_incidents import Condition, Note

log = logging.getLogger("nodeglow.agent_disks")

RULE = "agent_disk"
WARNING_SETTING = "agent_disk_warning_pct"
CRITICAL_SETTING = "agent_disk_critical_pct"
DEFAULT_WARNING = 85
DEFAULT_CRITICAL = 95

LEVEL_OK = "ok"
LEVEL_WARNING = "warning"
LEVEL_CRITICAL = "critical"

# Mounts kept per agent (what one agent token can make us store), and the
# entries of one report looked at at all (what it can make us parse).
MAX_MOUNTS = 64
MAX_SCANNED = 4096
MAX_MOUNT_LEN = 256
# At most this many disk incidents per agent. A storage backend that fills up
# can put dozens of mounts of one host over the limit at once, and an agent
# token alone must not be able to open incidents without bound; the rest are
# named in the summary of the ones that are open.
MAX_INCIDENTS_PER_AGENT = 5

# Full by design: optical media and images, compressed read-only images
# (snaps), memory-backed filesystems.
IGNORED_FS = frozenset({
    "iso9660", "udf", "cdfs", "squashfs", "tmpfs", "devtmpfs", "ramfs", "overlay",
})


# ── Limits ───────────────────────────────────────────────────────────────────

def _pct_setting(raw, default: int) -> int:
    try:
        value = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(0, min(value, 100))


async def limits(db) -> tuple[int, int, int]:
    """(warning %, critical %, reports in a row) of the current tenant."""
    from models.settings import get_setting
    from services.agent_services import _fail_threshold

    warning = _pct_setting(await get_setting(db, WARNING_SETTING, str(DEFAULT_WARNING)), DEFAULT_WARNING)
    critical = _pct_setting(await get_setting(db, CRITICAL_SETTING, str(DEFAULT_CRITICAL)), DEFAULT_CRITICAL)
    return warning, critical, await _fail_threshold(db)


def level_of(pct: float, warning: int, critical: int) -> str:
    if critical > 0 and pct >= critical:
        return LEVEL_CRITICAL
    if warning > 0 and pct >= warning:
        return LEVEL_WARNING
    return LEVEL_OK


# ── Pure merge ───────────────────────────────────────────────────────────────

def _clean_mount(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = "".join(ch for ch in value if ch.isprintable()).strip()
    return text[:MAX_MOUNT_LEN] or None


def _usable(reported) -> list[dict]:
    """Every reported volume worth judging, one per mount, in report order.

    Not capped here: :func:`merge_report` keeps the fullest ``MAX_MOUNTS``, so
    a host with many bind mounts cannot hide a full volume behind the first 64.
    """
    out: list[dict] = []
    seen: set[str] = set()
    if not isinstance(reported, list):
        return out
    for d in reported[:MAX_SCANNED]:
        if not isinstance(d, dict):
            continue
        mount = _clean_mount(d.get("mount"))
        pct = d.get("pct")
        if mount is None or mount in seen:
            continue
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not math.isfinite(pct):
            continue
        if not 0 <= pct <= 100:
            continue
        # The Rust agent sends "fs_type", the Linux and Windows Python agents "fs".
        fs = d.get("fs_type") or d.get("fs")
        if isinstance(fs, str) and fs.strip().lower() in IGNORED_FS:
            continue
        total = d.get("total_gb")
        if isinstance(total, (int, float)) and not isinstance(total, bool) and total <= 0:
            continue
        seen.add(mount)
        out.append({"mount": mount, "pct": round(float(pct), 1)})
    return out


def load_states(raw) -> dict | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("mounts"), list):
        return None
    data["mounts"] = [m for m in data["mounts"]
                      if isinstance(m, dict) and isinstance(m.get("mount"), str)]
    return data


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def merge_report(stored, reported, now: datetime, warning: int, critical: int,
                 reports: int, agent_name: str = "") -> str | None:
    """The ``disk_states`` to keep after a heartbeat. Pure — no I/O.

    Per mount: ``pct``, ``level``, ``over`` (reports in a row over a limit),
    ``crit`` (reports in a row at the critical limit), ``below`` (reports in a
    row below it while alerting), ``alerting`` (an incident is wanted) and
    ``since`` (when the current level began).

    A report without a disk list (an old agent, a failed read) returns
    ``stored`` unchanged. A mount missing from a report with a disk list (an
    unmounted disk, one reported with size 0, a share whose read failed) goes
    at once unless it is alerting; an alerting one is kept, with ``missing``
    counting the reports in a row without it, and goes (so its incident
    resolves) once that reaches ``reports``.

    Over ``MAX_MOUNTS`` usable volumes, the ones kept are those that alert
    already, then the fullest; ``skipped`` counts the rest, and a warning is
    logged when that count changes.
    """
    if not isinstance(reported, list) or not reported:
        return stored
    volumes = _usable(reported)
    previous = load_states(stored) or {"mounts": []}
    prev_by_mount = {m["mount"]: m for m in previous["mounts"]}
    # An alerting mount missing from this report (a busy network share whose
    # statvfs failed, a volume briefly unusable) keeps its incident until it
    # was missing for ``reports`` reports in a row, so one gap does not
    # resolve the incident and reopen it a few reports later.
    present = {v["mount"] for v in volumes}
    carried = []
    for m in previous["mounts"]:
        if m["mount"] in present or not m.get("alerting"):
            continue
        missing = _count(m.get("missing")) + 1
        if missing < reports:
            carried.append({**m, "missing": missing})
    carried = carried[:MAX_MOUNTS]
    # Every stored mount that alerts is either present or carried, and at most
    # MAX_MOUNTS were stored, so the present ones that alert always fit.
    room = MAX_MOUNTS - len(carried)
    skipped = 0
    if len(volumes) > room:
        volumes.sort(key=lambda v: (not prev_by_mount.get(v["mount"], {}).get("alerting"),
                                    -v["pct"], v["mount"]))
        skipped = len(volumes) - room
        volumes = volumes[:room]
    if skipped != _count(previous.get("skipped")):
        if skipped:
            log.warning("Agent %s reported %d usable volumes; only the %d fullest are judged",
                        agent_name or "?", len(volumes) + skipped, MAX_MOUNTS)
        else:
            log.info("Agent %s: volumes fit the limit of %d again; all are judged",
                     agent_name or "?", MAX_MOUNTS)
    now_iso = now.replace(microsecond=0).isoformat()
    merged = []
    for v in volumes:
        prev = prev_by_mount.get(v["mount"], {})
        level = level_of(v["pct"], warning, critical)
        over = _count(prev.get("over")) + 1 if level != LEVEL_OK else 0
        crit = _count(prev.get("crit")) + 1 if level == LEVEL_CRITICAL else 0
        alerting = bool(prev.get("alerting"))
        below = 0
        if alerting:
            below = _count(prev.get("below")) + 1 if level != LEVEL_CRITICAL else 0
            if below >= reports:
                alerting, below = False, 0
        elif crit >= reports:
            alerting = True
        merged.append({
            "mount": v["mount"],
            "pct": v["pct"],
            "level": level,
            "since": prev.get("since") if prev.get("level") == level and prev.get("since") else now_iso,
            "over": over,
            "crit": crit,
            "below": below,
            "alerting": alerting,
        })
    merged.extend(carried)
    state = {"reported_at": now_iso, "mounts": merged}
    if skipped:
        state["skipped"] = skipped
    return json.dumps(state, sort_keys=True)


# ── Incidents ────────────────────────────────────────────────────────────────

def incident_key(agent_id: int, mount: str) -> str:
    digest = hashlib.sha256(mount.encode("utf-8", "replace")).hexdigest()[:16]
    return f"ad:{agent_id}:{digest}"


def _condition(agent: Agent, m: dict, critical: int, host_ids: list[int],
               others: list[str] | None = None) -> Condition:
    kind = "Probe" if agent.is_probe else "Agent"
    where = f" ({agent.hostname})" if agent.hostname and agent.hostname != agent.name else ""
    more = ""
    if others:
        shown = ", ".join(others[:8]) + (f" and {len(others) - 8} more" if len(others) > 8 else "")
        one = len(others) == 1
        more = (f" {len(others)} more volume{'' if one else 's'} of this "
                f"{kind.lower()} {'is' if one else 'are'} at the critical limit too: {shown}.")
    return Condition(
        f"Disk almost full: {agent.name} {m['mount']}", "critical",
        f"{m['mount']} on {kind.lower()} {agent.name}{where} is {m['pct']:g} % full, "
        f"at or above the critical limit of {critical} %. "
        f"Free up space or grow the volume before writes start to fail.{more}",
        host_ids=host_ids,
        # The fill level changes nearly every run while a volume fills up.
        refresh_timeline=False,
    )


async def disk_conditions(db, now: datetime) -> dict[str, Condition]:
    """Dedup key -> condition for every alerting mount of an enabled agent."""
    from models.incident import Incident
    from services.agent_silence import _hosts_by_agent
    from services.maintenance import maintenance_ids

    agents = (await db.execute(
        select(Agent).where(Agent.enabled == True, Agent.disk_states.is_not(None))  # noqa: E712
        .order_by(Agent.id)
    )).scalars().all()
    due: list[tuple[Agent, list[dict]]] = []
    for agent in agents:
        states = load_states(agent.disk_states)
        alerting = [m for m in (states or {}).get("mounts", []) if m.get("alerting")]
        if alerting:
            due.append((agent, alerting))
    if not due:
        return {}
    _, critical, _ = await limits(db)
    hosts = await _hosts_by_agent(db, [a for a, _ in due])
    in_maintenance = await maintenance_ids(db, [h for hs in hosts.values() for h in hs], now)
    open_keys = set((await db.execute(
        select(Incident.host_ids_hash).where(Incident.rule == RULE,
                                             Incident.status.in_(["open", "acknowledged"]))
    )).scalars().all())

    wanted: dict[str, Condition] = {}
    for agent, mounts in due:
        own = hosts.get(agent.id, [])
        # Hosts all disabled: nobody wants the machine watched any more, the
        # same as for silence, so its disk incidents resolve. In maintenance
        # (or disabled): no new incident, an open one stays.
        if own and all(not h.enabled for h in own):
            continue
        paused = bool(own) and all(h.id in in_maintenance or not h.enabled for h in own)
        keyed = [(incident_key(agent.id, m["mount"]), m) for m in mounts]
        # Open incidents keep their place, so renaming mounts cannot push
        # them out; then the fullest.
        keyed.sort(key=lambda km: (km[0] not in open_keys, -(km[1].get("pct") or 0), km[1]["mount"]))
        eligible = [(k, m) for k, m in keyed if not paused or k in open_keys]
        chosen = eligible[:MAX_INCIDENTS_PER_AGENT]
        chosen_keys = {k for k, _ in chosen}
        others = [m["mount"] for k, m in keyed if k not in chosen_keys]
        for key, m in chosen:
            wanted[key] = _condition(agent, m, critical, [h.id for h in own], others)
    return wanted


def bundle(notes: list[Note]) -> list[Note]:
    """The notifications of one run, many of a kind combined into one.

    One storage backend that fills up puts the volumes of many agents over
    the limit within one run. Each keeps its own incident; the channels get
    one message.
    """
    from services.agent_silence import bundle as _bundle

    return _bundle(notes, opened="nearly full", resolved="below the critical limit again",
                   noun="volumes", opened_severity="critical")


# ── Overview ─────────────────────────────────────────────────────────────────

async def full_disks(db, limit: int = 20) -> list[dict]:
    """Mounts over a limit for enough reports in a row and without an incident,
    fullest first, for "Needs a look"."""
    _, _, reports = await limits(db)
    rows = (await db.execute(
        select(Agent).where(Agent.enabled == True, Agent.disk_states.is_not(None))  # noqa: E712
    )).scalars().all()
    out = []
    for agent in rows:
        for m in (load_states(agent.disk_states) or {}).get("mounts", []):
            if m.get("alerting") or m.get("level") not in (LEVEL_WARNING, LEVEL_CRITICAL):
                continue
            if _count(m.get("over")) < reports:
                continue
            out.append({
                "agent_id": agent.id,
                "agent_name": agent.name,
                "mount": m["mount"],
                "pct": m.get("pct"),
                "level": m["level"],
            })
    out.sort(key=lambda x: (-(x["pct"] or 0), x["agent_name"].lower(), x["mount"]))
    return out[:limit]
