"""
Correlation engine – runs periodically (60s) to detect and group related issues
into Incidents. Supports deduplication and auto-resolve.

Rules:
1. host_down         – A host is offline (every source: core, probe, agent)
   upstream_failure  – Hosts offline behind a parent that is offline itself
2. multi_host_down   – 3+ hosts offline in one /24 (a "network issue" when at
                       least half of it) or across subnets
3. integration_host  – Integration unreachable + associated host offline
4. syslog_spike      – Syslog error rate 5x above baseline
5. log_anomaly       – Per-host log volume > baseline + 3σ
6. port_error        – Host online (ICMP OK) but service check (HTTP/HTTPS/TCP) failed
7. fleet_wide_issue  – Same template on 3+ hosts simultaneously
8. severity_trend    – Error template with rising frequency trend
9. content_anomaly   – New templates on stable host / severity upgrade
"""
import hashlib
import json
import logging
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select

from models.base import AsyncSessionLocal
from models.ping import PingHost
from services import clickhouse_client as _ch
from services import incident_relations as relations
from services import integration_alerts
from services.clickhouse_client import query as ch_query
from services.clickhouse_client import query_scalar as ch_scalar
from services.maintenance import without_maintenance
from models.integration import IntegrationConfig
from models.incident import Incident, IncidentEvent
from models.log_template import HostBaseline, LogTemplate, PrecursorPattern
from services.predictor_config import (
    get_blacklist_regexes,
    get_min_confidence,
    get_min_occurrences,
    is_template_blacklisted,
)
from services.topology import build_topology, filter_upstream_failures

log = logging.getLogger("nodeglow.correlation")

# ── Consecutive-failure state (in-memory, resets on restart) ────────────────
# Key = (tenant_id, rule_name, host_ids_hash), value = consecutive cycle count.
# Per tenant: the end of one tenant's cycle prunes only that tenant's streaks
# (pruning everybody's would reset every other tenant's counters each run).
_rule_hit_counts: dict[tuple[int | None, str, str], int] = {}
# Tracks which keys were seen in the current correlation cycle
_current_cycle_hits: set[tuple[int | None, str, str]] = set()


def _hit_tenant(db=None) -> int | None:
    """Tenant the streak counters are kept for: the current tenant, else the
    session's binding. None (no tenant at all) only outside the scheduler."""
    from services import tenancy

    ctx = tenancy.current()
    if ctx is not None and not ctx.system and ctx.tenant_id is not None:
        return ctx.tenant_id
    if db is not None:
        return db.info.get(tenancy.SESSION_TENANT_KEY)
    return None


def _host_ids_hash(host_ids: list[int]) -> str:
    """Deterministic hash of sorted host IDs for dedup."""
    return hashlib.sha256(",".join(str(i) for i in sorted(host_ids)).encode()).hexdigest()[:16]


def _track_rule_hit(db, rule: str, host_ids: list[int], min_cycles: int,
                    key: str | None = None) -> bool:
    """Track consecutive correlation cycles where a rule matches.

    Returns True if the rule has matched for >= min_cycles consecutive runs.
    Counters for combos not seen in a cycle are reset automatically via
    _prune_stale_hits() at end of each correlation run.

    ``key`` replaces the host-id hash for rules whose host set changes while
    the condition stays the same (an outage that grows), and must then be the
    incident's ``key_hash`` too: auto-resolve looks the incident up by it.
    """
    key = (_hit_tenant(db), rule, key or _host_ids_hash(host_ids))
    _current_cycle_hits.add(key)
    _rule_hit_counts[key] = _rule_hit_counts.get(key, 0) + 1
    return _rule_hit_counts[key] >= min_cycles


def _matched_this_cycle(db, rule: str, key_hash: str | None) -> bool:
    """Did ``rule`` match for this dedup key in the cycle that is running?"""
    return (_hit_tenant(db), rule, key_hash) in _current_cycle_hits


async def _adopt_legacy_incident(db, rule: str, key: str, host_ids) -> None:
    """Give an open incident from before the subnet / parent keys the new key.

    Up to 2.0.0, ``multi_host_down`` and ``upstream_failure`` incidents were
    keyed by the hash of their host ids; now they are keyed by subnet
    (``mhd:``) or failed parent (``uf:``). Without this, the first cycle after
    the upgrade resolved the open incident as "hosts back" and the next one
    opened a new incident for the same, still offline, hosts (#340).

    Adopted is the oldest open incident of ``rule`` with an old-style key that
    has the same host-id hash or shares a host with ``host_ids``. Runs before
    the streak check, so auto-resolve in the same cycle finds it under ``key``.
    """
    prefix = key.split(":", 1)[0] + ":"
    legacy = (await db.execute(
        select(Incident).where(
            Incident.rule == rule,
            Incident.status.in_(["open", "acknowledged"]),
            Incident.host_ids_hash.is_not(None),
            Incident.host_ids_hash.notlike(f"{prefix}%"),
        ).order_by(Incident.id)
    )).scalars().all()
    if not legacy:
        return
    if (await db.execute(
        select(Incident.id).where(
            Incident.rule == rule,
            Incident.host_ids_hash == key,
            Incident.status.in_(["open", "acknowledged"]),
        ).limit(1)
    )).scalar() is not None:
        return
    wanted = {int(h) for h in host_ids}
    old_hash = _host_ids_hash(list(wanted))
    for incident in legacy:
        try:
            recorded = {int(h) for h in json.loads(incident.host_ids or "[]")}
        except (TypeError, ValueError):
            recorded = set()
        if incident.host_ids_hash == old_hash or recorded & wanted:
            incident.host_ids_hash = key
            await db.flush()
            return


def _prune_stale_hits():
    """Remove the current tenant's hit counters for combos that didn't match
    this cycle (without a tenant: everybody's)."""
    tid = _hit_tenant()
    stale = [k for k in _rule_hit_counts
             if (tid is None or k[0] == tid) and k not in _current_cycle_hits]
    for k in stale:
        del _rule_hit_counts[k]
    _clear_cycle_hits(tid)


def _clear_cycle_hits(tid: int | None = None) -> None:
    if tid is None:
        _current_cycle_hits.clear()
    else:
        _current_cycle_hits.difference_update({k for k in _current_cycle_hits if k[0] == tid})


async def cleanup_incident_events(db, retention_days: int) -> int:
    """Delete incident events older than retention_days.

    Open incidents accumulate one event per correlation cycle, so this table
    grows without bound. The newest meaningful (non-ack/resolve) event per
    incident is always kept — it backs the summary shown in the incident list.
    A retention of 0 disables pruning. Returns the number of deleted rows.
    """
    if retention_days <= 0:
        return 0
    cutoff = datetime.utcnow() - timedelta(days=retention_days)
    keep_latest = (
        select(func.max(IncidentEvent.id))
        .where(IncidentEvent.event_type.notin_(["acknowledged", "resolved"]))
        .group_by(IncidentEvent.incident_id)
        .scalar_subquery()
    )
    result = await db.execute(
        delete(IncidentEvent).where(
            IncidentEvent.timestamp < cutoff,
            IncidentEvent.id.notin_(keep_latest),
        )
    )
    return result.rowcount or 0


def affected_host_ids_json(host_ids) -> str | None:
    """Incident.host_ids for the given ids: sorted JSON list, 0/None dropped.

    ``None`` in → ``None`` out (not recorded). Callers pass ``[0]`` as a
    "no specific host" marker for the dedup hash; that becomes ``"[]"``:
    recorded, and known to name no host.
    """
    if host_ids is None:
        return None
    clean = sorted({int(h) for h in host_ids if h and not isinstance(h, bool) and int(h) > 0})
    return json.dumps(clean, separators=(",", ":"))


# Rules whose incidents are shown, never sent: no notification when they open,
# when they time out, or when someone resolves them by hand.
#
# log_anomaly: a host sending more log lines than its learned slot is a hint,
# not an alarm. On the author's instance it opened 158 incidents in the 30
# days before 2026-12-09, none of them a fault: 119 on the two Proxmox nodes,
# where every burst of SSH sessions (automation, an admin at work) triples
# the hourly volume, the rest backups and cron runs. No absolute floor helped
# (+100/h over the mean still kept 143 of them), because the bursts are real
# volume, just not a problem. Errors that matter reach the channels through
# their own rules (severity_trend, content_anomaly, the alert rules).
SILENT_RULES: frozenset[str] = frozenset({"log_anomaly"})


def is_silent_rule(rule: str | None) -> bool:
    """True for a rule whose incidents never notify (see SILENT_RULES)."""
    return rule in SILENT_RULES


async def _find_or_create_incident(
    db, rule: str, title: str, severity: str,
    host_ids: list[int], event_type: str, summary: str, detail: str = None,
    key_hash: str | None = None, send_notification: bool = True,
    affected_host_ids: list[int] | None = None,
    confirmed: list[dict] | None = None,
    cause: tuple[str, int] | None = None,
    refresh_timeline: bool = True,
    offline_hosts: list | None = None,
) -> Incident:
    """Find existing open incident for this rule+hosts combo, or create new one.

    ``key_hash`` replaces the host-id hash as dedup key for incidents that are
    not about ping hosts (e.g. a service on an agent). ``send_notification=False``
    leaves notifying to the caller, which can then do it after its commit.

    The affected hosts are stored on the incident (``Incident.host_ids``):
    ``affected_host_ids`` when given, else ``host_ids`` — except for a custom
    ``key_hash``, whose ``host_ids`` are not host ids, so nothing is recorded
    unless the caller names the hosts.

    Evidence (concept F, phase 3): every incident gets a ``rule`` relation from
    the rule and its summary. ``confirmed`` lists structural links the rule
    used (each a dict for ``incident_relations.record``), ``cause`` the object
    the hosts share as ``(kind, id)``. Both are refreshed on every call, so a
    cause that moves is followed.

    ``refresh_timeline=False`` keeps a refresh off the timeline altogether,
    for callers whose summary carries a live value (an alert rule's
    ``targets_down = 6``) that would otherwise add an entry nearly every cycle.

    ``offline_hosts`` (every host offline this cycle) is given by rules whose
    host set changes under one key (an outage that grows or shrinks): a
    change of the affected hosts then gets its own timeline entry naming the
    hosts that came back or went down too (see ``_host_change_note``).
    """
    h = key_hash or _host_ids_hash(host_ids)
    if affected_host_ids is not None:
        recorded = affected_host_ids_json(affected_host_ids)
    elif key_hash is None:
        recorded = affected_host_ids_json(host_ids)
    else:
        recorded = None

    existing = (await db.execute(
        select(Incident).where(
            Incident.rule == rule,
            Incident.host_ids_hash == h,
            Incident.status.in_(["open", "acknowledged"]),
        ).order_by(Incident.id)
    # The oldest one, not scalar_one_or_none(): should two ever exist for one
    # key (two instances racing), raising here would roll the whole rule back
    # on every cycle from then on.
    )).scalars().first()

    if existing:
        # Same dedup key, so normally the same hosts. Record them when the
        # incident predates the column, or when the caller's set changed (a
        # key_hash incident whose host mapping moved).
        previous = existing.host_ids
        if recorded is not None and existing.host_ids != recorded:
            existing.host_ids = recorded
        # The incident is refreshed every cycle (inactivity resolves some
        # rules), but the timeline only gets an entry when something changed:
        # a day-long outage used to collect one identical line per minute.
        existing.updated_at = datetime.utcnow()
        if refresh_timeline:
            last_summary = (await db.execute(
                select(IncidentEvent.summary)
                .where(IncidentEvent.incident_id == existing.id,
                       IncidentEvent.event_type.notin_(["acknowledged", "resolved"]))
                .order_by(IncidentEvent.id.desc()).limit(1)
            )).scalar()
            note = None
            if offline_hosts is not None and recorded is not None and previous not in (None, recorded):
                note = await _host_change_note(db, previous, recorded, offline_hosts)
            if note is not None:
                note_type, note_text = note
                db.add(IncidentEvent(
                    incident_id=existing.id,
                    event_type=note_type,
                    summary=f"{note_text} · {summary}",
                    detail=detail,
                ))
            elif last_summary != summary and not (last_summary or "").endswith(f" · {summary}"):
                db.add(IncidentEvent(
                    incident_id=existing.id,
                    event_type=event_type,
                    summary=summary,
                    detail=detail,
                ))
        await _record_evidence(db, existing, rule, summary, confirmed, cause)
        return existing

    # Create new incident
    incident = Incident(
        rule=rule,
        title=title,
        severity=severity,
        host_ids_hash=h,
        host_ids=recorded,
    )
    db.add(incident)
    await db.flush()

    db.add(IncidentEvent(
        incident_id=incident.id,
        event_type="created",
        summary=summary,
        detail=detail,
    ))
    await _record_evidence(db, incident, rule, summary, confirmed, cause)

    if not send_notification or is_silent_rule(rule):
        return incident

    # Send notification for new incidents
    try:
        from notifications import notify
        await notify(
            f"🔴 Incident: {title}",
            summary,
            severity=severity,
            link_path=f"/incidents/{incident.id}",
        )
    except Exception as exc:
        log.warning("Failed to send incident notification: %s", exc)

    return incident


def _name_list(names: list[str], limit: int = 5) -> str:
    text = ", ".join(names[:limit])
    if len(names) > limit:
        text += f" (+{len(names) - limit} more)"
    return text


async def _host_change_note(db, previous: str, current: str,
                            offline_hosts: list) -> tuple[str, str] | None:
    """Timeline entry for a group incident whose affected hosts changed.

    ``previous`` and ``current`` are ``Incident.host_ids`` values. Returns
    ``(event_type, text)``: "Recovered: a, b" for hosts that answer again,
    "Also down: c" for hosts that joined, "No longer counted: d" for hosts
    that left without being back (still offline but explained elsewhere, in
    maintenance, disabled or deleted). Only hosts that joined make it a
    ``host_down`` entry; only recoveries a ``host_recovered`` one (#265).
    """
    try:
        old_ids = {int(i) for i in json.loads(previous or "[]")}
        new_ids = {int(i) for i in json.loads(current or "[]")}
    except (TypeError, ValueError):
        return None
    added, removed = new_ids - old_ids, old_ids - new_ids
    if not added and not removed:
        return None
    offline = {h.id: h for h in offline_hosts}

    recovered: list[str] = []
    left: list[str] = []
    candidates = []
    for hid in sorted(removed):
        host = offline.get(hid) or await db.get(PingHost, hid)
        if host is None:
            left.append(f"host {hid}")
        elif hid in offline or not host.enabled:
            left.append(host.name)
        else:
            candidates.append(host)
    if candidates:
        watched = {h.id for h in await without_maintenance(db, candidates)}
        for host in candidates:
            (recovered if host.id in watched else left).append(host.name)

    parts = []
    if recovered:
        parts.append(f"Recovered: {_name_list(recovered)}")
    if added:
        parts.append("Also down: " + _name_list(
            [offline[h].name if h in offline else await _host_name(db, h) for h in sorted(added)]))
    if left:
        parts.append(f"No longer counted: {_name_list(left)}")
    event_type = "host_down" if added else "host_recovered" if recovered else "update"
    return event_type, " · ".join(parts)


async def _record_evidence(db, incident: Incident, rule: str, summary: str,
                           confirmed: list[dict] | None, cause: tuple[str, int] | None) -> None:
    """Rule and confirmed relations of an incident, and its cause.

    Evidence is never allowed to cost the incident itself: a failure here is
    logged as an error (the job smoke test fails on it) and the incident stays.
    """
    try:
        await relations.record(db, incident, kind="rule", source="rule",
                               summary=f"Rule {rule}: {summary}", detail={"rule": rule})
        for c in confirmed or []:
            await relations.record(db, incident, kind="confirmed", **c)
        if cause is not None:
            relations.set_cause(incident, *cause)
        # Flush now, inside the tenant that loaded the rows: jobs walk the
        # tenants with one session, and an update left pending until the next
        # tenant's autoflush is filtered by that tenant and matches no row.
        await db.flush()
    except Exception:
        log.error("Could not record the evidence of incident %s", incident.id, exc_info=True)


async def _host_name(db, host_id: int) -> str:
    host = await db.get(PingHost, host_id)
    return host.name if host else f"host {host_id}"


async def _get_offline_hosts(db, min_failures: int = 3) -> list[PingHost]:
    """Get hosts that are offline: last *min_failures* consecutive pings all failed.

    Single ClickHouse query — no per-host N+1.
    """
    from services.clickhouse_client import get_offline_hosts_since

    hosts_q = await db.execute(
        select(PingHost).where(PingHost.enabled == True)
    )
    hosts = await without_maintenance(db, list(hosts_q.scalars().all()))
    if not hosts:
        return []

    offline_ids = set(await get_offline_hosts_since(
        [h.id for h in hosts], min_failures=min_failures,
    ))
    return [h for h in hosts if h.id in offline_ids]


# ── Topology cache (refreshed once per correlation run) ────────────────────

# Per tenant: one tenant's topology must never stand in for another's within
# the cache window (tenants' correlation runs follow each other closely).
_topo_cache: dict[int | None, tuple[datetime, dict[int, int | None]]] = {}


async def _get_topology(db) -> dict[int, int | None]:
    """Get the tenant's topology with 60s cache."""
    tid = _hit_tenant(db)
    now = datetime.utcnow()
    hit = _topo_cache.get(tid)
    if hit and (now - hit[0]).total_seconds() < 60:
        return hit[1]
    try:
        topo = await build_topology(db)
        _topo_cache[tid] = (now, topo)
        return topo
    except Exception:
        log.debug("Failed to build topology", exc_info=True)
    return hit[1] if hit else {}


# ── Rule 1: Host Down ───────────────────────────────────────────────────────

def _subnet_of(host) -> str | None:
    """The /24 of a host's IPv4 address, None when it has none on record."""
    for value in (getattr(host, "ip_address", None), getattr(host, "hostname", None)):
        parts = (value or "").strip().split(".")
        if len(parts) == 4 and all(part.isdigit() for part in parts):
            return ".".join(parts[:3]) + ".0/24"
    return None


# Failure reasons that mean the address answered: the host is on the network,
# one of its services is not. Such a host says nothing about the subnet.
_ANSWERED_REASONS = (
    "connection refused", "status ", "keyword ", "tls certificate",
    "more than ", "redirect to ",
)


def _addresses(host) -> set[str]:
    return {str(v).strip().lower() for v in (getattr(host, "ip_address", None),
                                             getattr(host, "hostname", None)) if v and str(v).strip()}


def _address_answers(host, up_addresses: set[str]) -> bool:
    """True when the host is down but its address is evidently reachable.

    Either another host on the same address is up this cycle, or every check
    that failed got an answer (refused port, HTTP status, keyword, TLS).

    The reasons count only for hosts the core checks itself. A probe writes
    ``check_detail`` but never ``check_errors``, so on a probe host they are
    whatever the core recorded before the host moved to the probe. Every
    failed check in ``check_detail`` needs an answered reason of its own: a
    failed check without a reason (a ping, for one) did not get an answer.
    """
    if _addresses(host) & up_addresses:
        return True
    if getattr(host, "source", None) == "agent":
        return False
    if getattr(host, "probe_id", None) is not None:
        return False
    try:
        detail = json.loads(getattr(host, "check_detail", None) or "{}")
        errors = json.loads(getattr(host, "check_errors", None) or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(detail, dict) or not isinstance(errors, dict):
        return False
    failed = [label for label, ok in detail.items() if ok is False]
    if not failed:
        return False
    return all(str(errors.get(label) or "").strip().lower().startswith(_ANSWERED_REASONS)
               for label in failed)


def _down_groups(
    primary_hosts: list[PingHost], up_hosts=(),
) -> list[tuple[str, str | None, list[PingHost], bool]]:
    """Offline hosts that count as one outage: ``(dedup key, subnet, hosts, network)``.

    Three or more in one /24 are a group each. Whatever is left forms one
    group "across subnets" if that is three or more as well. The key names the
    subnet, not the hosts, so an outage that spreads stays one incident.

    Hosts whose address answers (see ``_address_answers``) are left out: they
    are down for a reason of their own. ``network`` is True when the group is
    at least half of the hosts checked in its /24 (``up_hosts`` are the hosts
    that are not offline), which is what a switch or uplink outage looks like.
    A few failures in a mostly healthy /24 are not. "Not offline" includes
    hosts never checked yet, hosts that failed fewer than ``min_failures``
    checks so far and hosts behind a probe that stopped reporting, so in the
    first cycles of a real outage a group can sit just under the line. That
    changes only the title; the severity is critical either way.
    """
    up_addresses: set[str] = set()
    up_per_subnet: dict[str, int] = {}
    for host in up_hosts:
        up_addresses |= _addresses(host)
        subnet = _subnet_of(host)
        if subnet is not None:
            up_per_subnet[subnet] = up_per_subnet.get(subnet, 0) + 1

    subnets: dict[str | None, list[PingHost]] = {}
    for host in primary_hosts:
        if _address_answers(host, up_addresses):
            continue
        subnets.setdefault(_subnet_of(host), []).append(host)
    groups = [(f"mhd:{subnet}", subnet, hosts, len(hosts) >= up_per_subnet.get(subnet, 0))
              for subnet, hosts in subnets.items()
              if subnet is not None and len(hosts) >= 3]
    rest = [h for subnet, hosts in subnets.items()
            if subnet is None or len(hosts) < 3 for h in hosts]
    if len(rest) >= 3:
        groups.append(("mhd:across", None, rest, False))
    return groups


async def _up_hosts(db, offline_hosts: list[PingHost]) -> list[PingHost]:
    """Enabled hosts outside maintenance that are not offline this cycle."""
    offline_ids = {h.id for h in offline_hosts}
    rows = (await db.execute(select(PingHost).where(PingHost.enabled == True))).scalars().all()
    return [h for h in await without_maintenance(db, list(rows)) if h.id not in offline_ids]


def _down_reason(host) -> str:
    """Why the host counts as down, from what its last check recorded."""
    if getattr(host, "source", None) == "agent":
        return "its agent has stopped reporting"
    try:
        errors = json.loads(getattr(host, "check_errors", None) or "{}")
    except (TypeError, ValueError):
        errors = {}
    if isinstance(errors, dict) and errors:
        return "; ".join(f"{label}: {reason}" for label, reason in sorted(errors.items()))[:300]
    return "it does not answer its checks"


async def _rule_host_down(
    db, min_failures: int = 3, min_cycles: int = 2,
    offline_hosts: list[PingHost] | None = None,
    grace_cycles: int | None = None,
):
    """One incident per host that is offline, whoever checks it.

    Covers hosts the core checks, hosts behind a probe and agent-sourced
    hosts alike: all of them write their results to ping_checks. A host down
    on its own used to be an in-memory notification at best (core-checked
    hosts only) and nothing at all behind a probe or for an agent.

    Not raised for hosts whose parent is offline (``upstream_failure`` names
    those) nor for hosts that are part of a multi-host outage this cycle
    (``multi_host_down``). Syslog errors of the host go into the summary.
    """
    if offline_hosts is None:
        offline_hosts = await _get_offline_hosts(db, min_failures)
    if not offline_hosts:
        return

    # Filter out cascaded failures
    topology = await _get_topology(db)
    offline_ids = {h.id for h in offline_hosts}
    primary_ids, cascaded_ids = filter_upstream_failures(offline_ids, topology)

    window = datetime.utcnow() - timedelta(minutes=5)

    candidates = [h for h in offline_hosts if h.id not in cascaded_ids]
    groups = _down_groups(candidates, await _up_hosts(db, offline_hosts))
    grouped_ids = {h.id for _key, _subnet, hosts, _network in groups for h in hosts}
    singles = [h for h in candidates if h.id not in grouped_ids]

    # Error-level syslog counts for every candidate in one grouped query
    # instead of one count() per offline host.
    error_counts = await _ch.count_syslog_by_host(
        [h.id for h in singles], window, max_severity=3,
    ) if singles else {}

    # Incidents of the rule this one replaced stay open until their host is
    # back; a second incident for the same host would only be noise.
    legacy_hashes = set((await db.execute(
        select(Incident.host_ids_hash).where(
            Incident.rule == "host_down_syslog",
            Incident.status.in_(["open", "acknowledged"]),
        )
    )).scalars().all()) if singles else set()

    cycles = max(min_cycles, grace_cycles or 0)
    for host in singles:
        if not _track_rule_hit(db, "host_down", [host.id], cycles):
            continue
        if _host_ids_hash([host.id]) in legacy_hashes:
            continue
        summary = f"{host.name} ({host.hostname}) is down: {_down_reason(host)}"
        syslog_count = error_counts.get(host.id, 0)
        if syslog_count > 0:
            summary += f". {syslog_count} syslog errors from it in the last 5 min"
        await _find_or_create_incident(
            db,
            rule="host_down",
            title=f"Host down: {host.name}",
            severity="critical",
            host_ids=[host.id],
            event_type="host_down",
            summary=summary,
        )

    # Create a single upstream-failure incident if cascaded hosts exist
    if cascaded_ids:
        # Find the upstream root causes
        cascade_hosts = [h for h in offline_hosts if h.id in cascaded_ids]
        parent_names = set()
        parent_ids: set[int] = set()
        behind: dict[int, int] = {}   # failed parent id -> hosts behind it
        parent_name_of: dict[int, str] = {}
        for hid in cascaded_ids:
            from services.topology import get_ancestors
            ancestors = get_ancestors(topology, hid)
            for a in ancestors:
                if a in primary_ids:
                    ph = next((h for h in offline_hosts if h.id == a), None)
                    if ph:
                        parent_names.add(ph.name)
                        parent_ids.add(ph.id)
                        parent_name_of[ph.id] = ph.name
                        behind[ph.id] = behind.get(ph.id, 0) + 1
                    break

        names = ", ".join(h.name for h in cascade_hosts[:5])
        if len(cascade_hosts) > 5:
            names += f" (+{len(cascade_hosts) - 5} more)"
        upstream_label = ", ".join(sorted(parent_names)) if parent_names else "upstream device"

        # Keyed by the failed parents, not by the hosts behind them: the set
        # of affected hosts shifts while the outage is the same one.
        key = f"uf:{_host_ids_hash(sorted(parent_ids) or sorted(cascaded_ids))}"
        await _adopt_legacy_incident(db, "upstream_failure", key, cascaded_ids)
        if not _track_rule_hit(db, "upstream_failure", list(cascaded_ids), min_cycles, key=key):
            return
        title = f"Upstream failure: {len(cascaded_ids)} hosts affected"
        incident = await _find_or_create_incident(
            db,
            rule="upstream_failure",
            title=title,
            severity="warning",
            host_ids=list(cascaded_ids),
            event_type="host_down",
            summary=f"{len(cascaded_ids)} hosts offline due to upstream failure ({upstream_label}): {names}",
            key_hash=key,
            affected_host_ids=list(cascaded_ids),
            confirmed=[
                {"source": "topology", "subject_kind": "host", "subject_id": pid,
                 "summary": f"{n} of the {len(cascaded_ids)} hosts are behind {parent_name_of[pid]} "
                            f"in the topology, and {parent_name_of[pid]} is offline.",
                 "detail": {"parent_id": pid, "behind": n, "affected": len(cascaded_ids)}}
                for pid, n in sorted(behind.items())
            ],
            cause=("host", next(iter(parent_ids))) if len(parent_ids) == 1 else None,
            offline_hosts=offline_hosts,
        )
        incident.title = title


# ── Rule 2: Multi-Host Down ─────────────────────────────────────────────────

async def _rule_multi_host_down(
    db, min_failures: int = 3, min_cycles: int = 2,
    offline_hosts: list[PingHost] | None = None,
):
    """3+ hosts offline at once, per /24 or across subnets.

    Titled "Network issue" only when at least half of the hosts checked in
    the /24 are down, otherwise "Multiple hosts down in <subnet>"; both are
    critical, like a single host down. Excludes hosts already explained by
    upstream failure and hosts whose address answers (see ``_down_groups``)."""
    if offline_hosts is None:
        offline_hosts = await _get_offline_hosts(db, min_failures)
    if len(offline_hosts) < 3:
        return

    # Filter out cascaded failures (already handled by rule 1)
    topology = await _get_topology(db)
    offline_ids = {h.id for h in offline_hosts}
    primary_ids, _ = filter_upstream_failures(offline_ids, topology)
    primary_hosts = [h for h in offline_hosts if h.id in primary_ids]

    up_hosts = await _up_hosts(db, offline_hosts)
    for key, subnet, hosts, network in _down_groups(primary_hosts, up_hosts):
        host_ids = [h.id for h in hosts]
        await _adopt_legacy_incident(db, "multi_host_down", key, host_ids)
        if not _track_rule_hit(db, "multi_host_down", host_ids, min_cycles, key=key):
            continue
        names = ", ".join(h.name for h in hosts[:5])
        if len(hosts) > 5:
            names += f" (+{len(hosts) - 5} more)"
        if subnet and network:
            title = f"Network issue: {len(hosts)} hosts down in {subnet}"
            severity = "critical"
            summary = f"{len(hosts)} hosts offline in {subnet}: {names}"
        elif subnet:
            # Most of the subnet answers: separate failures, not an outage.
            checked = len(hosts) + sum(1 for h in up_hosts if _subnet_of(h) == subnet)
            # Still critical: the hosts are as offline as a single host down,
            # which is critical too. Only the "network" claim would be wrong.
            title = f"Multiple hosts down in {subnet}"
            severity = "critical"
            summary = (f"{len(hosts)} of {checked} hosts offline in {subnet}, "
                       f"the others answer: {names}")
        else:
            title = f"Multiple hosts down ({len(hosts)} across subnets)"
            severity = "warning"
            summary = f"{len(hosts)} hosts offline across multiple subnets: {names}"
        parent = relations.shared_parent(topology, host_ids)
        confirmed, cause = None, None
        if parent is not None:
            parent_name = await _host_name(db, parent)
            confirmed = [{
                "source": "topology", "subject_kind": "host", "subject_id": parent,
                "summary": f"All {len(hosts)} hosts share the parent {parent_name} in the topology.",
                "detail": {"parent_id": parent, "hosts": len(hosts)},
            }]
            cause = ("host", parent)
        incident = await _find_or_create_incident(
            db,
            rule="multi_host_down",
            title=title,
            severity=severity,
            host_ids=host_ids,
            event_type="host_down",
            summary=summary,
            key_hash=key,
            affected_host_ids=host_ids,
            confirmed=confirmed,
            cause=cause,
            offline_hosts=offline_hosts,
        )
        # The same outage with one host more or less: keep the count current.
        # The severity of a group never changes (critical per /24, warning
        # across subnets), so an outage near the 50 % line does not notify
        # again each time it crosses it; the changed summary goes into the
        # timeline.
        incident.title = title


# ── Rule 3: Integration + Host ──────────────────────────────────────────────

async def _rule_integration_host(
    db, min_failures: int = 3, min_cycles: int = 2,
    offline_hosts: list[PingHost] | None = None,
):
    """Integration unreachable AND the host running it is also offline."""
    from services import snapshot as snap_svc

    if offline_hosts is None:
        offline_hosts = await _get_offline_hosts(db, min_failures)
    if not offline_hosts:
        return

    offline_hostnames = {h.hostname.lower().strip() for h in offline_hosts}
    offline_by_hostname: dict[str, PingHost] = {h.hostname.lower().strip(): h for h in offline_hosts}

    # Get all integration configs
    configs = (await db.execute(select(IntegrationConfig).where(IntegrationConfig.enabled == True))).scalars().all()
    all_snaps = await snap_svc.get_latest_batch_all(db)

    for cfg in configs:
        snap = all_snaps.get(cfg.type, {}).get(cfg.id)
        if not snap or snap.ok:
            continue

        # Try to extract host from config
        try:
            from services.integration import decrypt_config
            config_dict = await decrypt_config(db, cfg)
            cfg_host = (config_dict.get("host") or "").lower().strip()
            # Strip protocol and port
            cfg_host = cfg_host.replace("https://", "").replace("http://", "").split(":")[0].split("/")[0]
        except Exception:
            continue

        if cfg_host and cfg_host in offline_hostnames:
            ping_host = offline_by_hostname[cfg_host]
            if not _track_rule_hit(db, "integration_host", [ping_host.id], min_cycles):
                continue
            await _find_or_create_incident(
                db,
                rule="integration_host",
                title=f"{cfg.name} unreachable – host {ping_host.name} offline",
                severity="warning",
                host_ids=[ping_host.id],
                event_type="integration_error",
                summary=f"Integration '{cfg.name}' ({cfg.type}) is unreachable and its host {ping_host.name} ({cfg_host}) is also offline",
                confirmed=[{
                    "source": "integration", "subject_kind": "integration", "subject_id": cfg.id,
                    "summary": f"Integration {cfg.name} ({cfg.type}) is configured for {cfg_host}, "
                               f"the address of {ping_host.name}, which is offline.",
                    "detail": {"integration_id": cfg.id, "host_id": ping_host.id},
                }],
                cause=("integration", cfg.id),
            )


# ── Rule 6: Port Error ─────────────────────────────────────────────────────

async def _rule_port_error(db, min_cycles: int = 2):
    """Host is online (ICMP OK) but a service check (HTTP/HTTPS/TCP) failed."""
    results = await db.execute(
        select(PingHost).where(
            PingHost.enabled == True,
            PingHost.port_error == True,
        )
    )
    hosts = await without_maintenance(db, list(results.scalars().all()))
    if not hosts:
        return

    for host in hosts:
        # Parse check_detail to find which checks failed
        failed_checks = []
        if host.check_detail:
            try:
                detail = json.loads(host.check_detail)
                failed_checks = [k.upper() for k, v in detail.items() if not v]
            except Exception:
                pass

        reasons: dict = {}
        if getattr(host, "check_errors", None):
            try:
                reasons = {k.upper(): v for k, v in json.loads(host.check_errors).items()}
            except Exception:
                reasons = {}
        failed_label = ", ".join(failed_checks) if failed_checks else "service check"
        why = "; ".join(f"{k}: {reasons[k]}" for k in failed_checks if reasons.get(k))
        if not _track_rule_hit(db, "port_error", [host.id], min_cycles):
            continue
        await _find_or_create_incident(
            db,
            rule="port_error",
            title=f"{host.name}: {failed_label} failed",
            severity="warning",
            host_ids=[host.id],
            event_type="port_error",
            summary=(
                f"{host.name} ({host.hostname}) is online but {failed_label} failed ({why})"
                if why else
                f"{host.name} ({host.hostname}) is online but {failed_label} is unreachable"
            ),
        )


# ── Rule 4: Syslog Spike ────────────────────────────────────────────────────

async def _rule_syslog_spike(db, min_cycles: int = 2):
    """Syslog error rate 5x above 1h baseline."""
    now = datetime.utcnow()
    window_5m = now - timedelta(minutes=5)
    window_1h = now - timedelta(hours=1)

    # Count errors (severity <= 3) in last 5min
    recent_errors = int(await ch_scalar(
        "SELECT count() FROM syslog_messages WHERE tenant_id = {nodeglow_tenant:UInt32} AND severity <= 3 AND timestamp >= {t:DateTime64(3)}",
        {"t": window_5m},
    ) or 0)

    if recent_errors < 10:  # minimum threshold
        return

    # Count errors in last hour (baseline)
    hourly_errors = int(await ch_scalar(
        "SELECT count() FROM syslog_messages WHERE tenant_id = {nodeglow_tenant:UInt32} AND severity <= 3 AND timestamp >= {t:DateTime64(3)}",
        {"t": window_1h},
    ) or 0)

    # Expected 5min rate, computed over the prior 55min (the 11 five-minute
    # buckets EXCLUDING the recent 5min). Including the recent window would let
    # the current spike inflate its own baseline and suppress detection.
    prior_errors = max(0, hourly_errors - recent_errors)
    baseline_5m = max(1, prior_errors / 11)

    if recent_errors >= baseline_5m * 5:
        if not _track_rule_hit(db, "syslog_spike", [0], min_cycles):
            return
        title = f"Syslog error spike: {recent_errors} errors in 5 min"
        incident = await _find_or_create_incident(
            db,
            rule="syslog_spike",
            title=title,
            severity="warning",
            host_ids=[0],  # no specific host
            event_type="syslog_error",
            summary=f"{recent_errors} syslog errors in last 5 min (baseline: ~{int(baseline_5m)} per 5 min)",
        )
        # The spike goes on under one incident: keep the count in the title
        # as current as the summary, like the host outage rules do.
        incident.title = title


# ── Rule 5: Log Anomaly ────────────────────────────────────────────────

# Measured over a full hour, like the baselines (see _rule_log_anomaly).
LOG_ANOMALY_WINDOW_MIN = 60


async def _rule_log_anomaly(db, min_cycles: int = 2):
    """Detect per-host log volume anomalies vs. learned baselines.

    Baselines come from load_effective_baselines: the weekday slot once it
    has enough samples, the hour-of-day slot until then. Current volume is
    counted for all candidates in one grouped query per key type, not one
    query per baseline row.

    The volume is the count over the last hour, the same unit the baselines
    are learned in. It used to be ten minutes times six, which turned every
    short burst (cron.daily, apt, a backup, an SSH session) into a sixfold
    hourly rate and compared it with an hourly mean: 25 of 30 incidents on
    the author's instance between 2026-11-15 and 2026-11-18 were that and
    nothing else. A real change in volume still shows within the hour.

    The incident is informational: severity ``info`` (no status colour, no
    glow) and in SILENT_RULES, so it never reaches a channel.
    """
    from services.log_intelligence import load_effective_baselines

    now = datetime.utcnow()
    baselines = [
        b for b in (await load_effective_baselines(db, now)).values()
        if (b.avg_rate or 0) > 0
    ]
    if not baselines:
        return

    window = now - timedelta(minutes=LOG_ANOMALY_WINDOW_MIN)

    counts = await _ch.count_syslog_received_by_key(
        window, [bl.host_key for bl in baselines],
    )

    by_host_id: dict[int, HostBaseline] = {}
    candidates: list[tuple[HostBaseline, int, int | None]] = []
    for bl in baselines:
        host_id = None
        if bl.host_key.startswith("host:"):
            part = bl.host_key.split(":", 1)[1]
            if not part.isdigit():
                continue
            host_id = int(part)
            by_host_id[host_id] = bl
        candidates.append((bl, counts.get(bl.host_key, 0), host_id))

    hosts_by_id: dict[int, PingHost] = {}
    if by_host_id:
        hosts_by_id = {h.id: h for h in (await db.execute(
            select(PingHost).where(PingHost.id.in_(list(by_host_id)))
        )).scalars().all()}

    for bl, count, host_id in candidates:
        current_rate = count * 60 // LOG_ANOMALY_WINDOW_MIN
        # The floor on the spread keeps a slot learned from a few quiet,
        # near-identical hours (std of 3 against a mean of 27) from calling
        # every ordinary busier hour an anomaly: at least 2.5x the mean.
        threshold = bl.avg_rate + 3 * max(bl.std_rate or 0.0, bl.avg_rate * 0.5)
        if not (current_rate > threshold and count >= 20):
            continue

        # Per-source discriminator: every source-keyed baseline maps to host 0,
        # so a shared key let two anomalous sources reach min_cycles within a
        # single cycle.
        if not _track_rule_hit(db, f"log_anomaly_{bl.host_key}", [host_id or 0], min_cycles):
            continue

        host = hosts_by_id.get(host_id) if host_id is not None else None
        host_label = host.name if host else bl.host_key
        host_ids = [host.id] if host else [0]

        await _find_or_create_incident(
            db,
            rule="log_anomaly",
            title=f"Log volume anomaly: {host_label}",
            severity="info",
            host_ids=host_ids,
            event_type="syslog_error",
            summary=f"{host_label}: {current_rate}/hr (baseline: {int(bl.avg_rate)}/hr ± {int(bl.std_rate or 0)})",
            detail=(f"{count} messages in the last {LOG_ANOMALY_WINDOW_MIN} min, "
                    f"expected ~{int(bl.avg_rate * LOG_ANOMALY_WINDOW_MIN / 60)}"),
        )


# ── Rule 7: Fleet-Wide Issue ───────────────────────────────────────────────

async def _rule_fleet_wide(db, min_cycles: int = 2):
    """Detect same template appearing on 3+ hosts simultaneously."""
    from services.log_intelligence import detect_fleet_patterns
    from models.log_template import LogTemplate

    fleet_issues = await detect_fleet_patterns(db)
    if not fleet_issues:
        return

    for issue in fleet_issues:
        th = issue["template_hash"]
        host_count = issue["host_count"]

        # Get template text for the incident title
        tpl = (await db.execute(
            select(LogTemplate.template).where(LogTemplate.template_hash == th)
        )).scalar()
        tpl_text = (tpl or th)[:80]

        severity = "critical" if host_count > 5 else "warning"
        # Per-template discriminator so each template tracks its own consecutive
        # count — sharing one key would let min_cycles be reached within a single
        # cycle when multiple templates match.
        if not _track_rule_hit(db, f"fleet_wide_issue_{th[:8]}", [0], min_cycles):
            continue
        await _find_or_create_incident(
            db,
            rule="fleet_wide_issue",
            title=f"Fleet-wide: {tpl_text} ({host_count} hosts)",
            severity=severity,
            host_ids=[0],
            event_type="fleet_pattern",
            summary=f"Template detected on {host_count} hosts simultaneously: {tpl_text}",
            detail=json.dumps({"hosts": issue.get("hosts", [])[:10]}),
        )


# ── Rule 8: Severity Trend ────────────────────────────────────────────────

async def _rule_severity_trend(db, min_cycles: int = 2):
    """Rising error templates create warning incidents."""
    from models.log_template import LogTemplate

    rising = (await db.execute(
        select(LogTemplate).where(
            LogTemplate.trend_direction == "rising",
            LogTemplate.trend_score > 0.1,
            LogTemplate.severity_mode.isnot(None),
            LogTemplate.severity_mode <= 3,
        )
    )).scalars().all()

    for tpl in rising:
        # Per-template discriminator so each rising template tracks its own
        # consecutive count rather than sharing one key.
        if not _track_rule_hit(db, f"severity_trend_{tpl.template_hash[:8]}", [0], min_cycles):
            continue
        await _find_or_create_incident(
            db,
            rule="severity_trend",
            title=f"Rising error trend: {tpl.template[:60]}",
            severity="warning",
            host_ids=[0],
            event_type="syslog_trend",
            summary=f"Template is trending up (+{round(tpl.trend_score * 100)}%/hr): {tpl.template[:100]}",
        )


# ── Rule 9: Content Anomaly ──────────────────────────────────────────────

async def _rule_content_anomaly(db, min_cycles: int = 2):
    """Detect new templates on stable hosts and severity upgrades."""
    from services.log_intelligence import detect_content_anomalies

    anomalies = await detect_content_anomalies(db)
    spike_host_ids = [
        a["host_id"] for a in anomalies
        if a["type"] == "template_diversity_spike" and a.get("host_id")
    ]
    hosts_by_id: dict[int, PingHost] = {}
    if spike_host_ids:
        hosts_by_id = {h.id: h for h in (await db.execute(
            select(PingHost).where(PingHost.id.in_(spike_host_ids))
        )).scalars().all()}

    for anomaly in anomalies:
        if anomaly["type"] == "template_diversity_spike":
            host_id = anomaly.get("host_id")
            # Per-source discriminator so each source_ip tracks its own
            # consecutive count rather than collapsing into one shared key.
            if not _track_rule_hit(db,
                f"content_anomaly_diversity_{anomaly['source_ip']}", [host_id or 0], min_cycles
            ):
                continue
            host = hosts_by_id.get(host_id) if host_id else None
            host_label = host.name if host else anomaly["source_ip"]
            await _find_or_create_incident(
                db,
                rule="content_anomaly",
                title=f"Template diversity spike: {host_label}",
                severity="warning",
                host_ids=[host.id] if host else [0],
                event_type="content_anomaly",
                summary=f"{host_label}: {anomaly['current']} distinct templates, "
                        f"{anomaly['new']} not seen in the past week "
                        f"(baseline: {anomaly['baseline']})",
            )
        elif anomaly["type"] == "severity_upgrade":
            # Per-template discriminator so each upgraded template tracks its own
            # consecutive count rather than collapsing into one shared key.
            _sev_th = anomaly.get("template_hash", "")[:8]
            if not _track_rule_hit(db, 
                f"content_anomaly_severity_{_sev_th}", [0], min_cycles
            ):
                continue
            await _find_or_create_incident(
                db,
                rule="content_anomaly",
                title=f"Severity upgrade: {anomaly.get('template', '')[:60]}",
                severity="warning",
                host_ids=[0],
                event_type="severity_upgrade",
                summary=f"Template normally at severity {anomaly.get('normal_severity')} "
                        f"now at severity {anomaly.get('current_severity')} "
                        f"({anomaly.get('count')} occurrences)",
            )


# ── Rule 10: Learned Precursor Pattern Observed (predictive) ────────────────

async def _rule_precursor_observed(
    db,
    min_confidence: float | None = None,
    min_occurrences: int | None = None,
    min_cycles: int = 2,
):
    """Predict incidents from learned precursor patterns.

    Thresholds default to the user-configurable settings
    ``predictor_min_confidence`` / ``predictor_min_occurrences`` when the
    caller does not override them.  Templates matching
    ``predictor_template_blacklist`` never fire.
    """
    if min_confidence is None:
        min_confidence = await get_min_confidence(db)
    if min_occurrences is None:
        min_occurrences = await get_min_occurrences(db)
    blacklist = await get_blacklist_regexes(db)

    # Hashes of templates seen in the last 2 minutes with their associated host_id
    window = datetime.utcnow() - timedelta(minutes=2)
    try:
        rows = await ch_query(
            "SELECT DISTINCT template_hash, host_id "
            "FROM syslog_messages "
            "WHERE tenant_id = {nodeglow_tenant:UInt32} AND timestamp >= {since:DateTime64(3)} "
            "  AND template_hash != '' "
            "LIMIT 1000",
            {"since": window},
        )
    except Exception as exc:
        log.debug("Precursor rule: CH query failed: %s", exc)
        return

    if not rows:
        return

    # Pull all high-confidence precursors in one query so we can join in Python
    precursor_q = (
        select(PrecursorPattern, LogTemplate.template_hash, LogTemplate.template)
        .join(LogTemplate, PrecursorPattern.template_id == LogTemplate.id)
        .where(
            PrecursorPattern.confidence >= min_confidence,
            PrecursorPattern.occurrence_count >= min_occurrences,
        )
    )
    precursor_rows = (await db.execute(precursor_q)).all()
    if not precursor_rows:
        return

    # Index by template_hash for fast lookup; skip blacklisted templates here
    by_hash: dict[str, list[tuple]] = {}
    for pp, tpl_hash, tpl_text in precursor_rows:
        if is_template_blacklisted(tpl_text or "", blacklist):
            continue  # defense-in-depth – ignore stale blacklisted rows
        by_hash.setdefault(tpl_hash, []).append((pp, tpl_text))

    # Match observed templates against the index
    for row in rows:
        observed_hash = row.get("template_hash")
        if not observed_hash:
            continue
        host_id = row.get("host_id")

        for pp, tpl_text in by_hash.get(observed_hash, []):
            # De-dup: don't fire repeatedly for the same template+host
            dedup_id = host_id if host_id is not None else 0
            if not _track_rule_hit(db, 
                f"precursor_{pp.precedes_event}_{observed_hash[:8]}",
                [dedup_id],
                min_cycles,
            ):
                continue

            confidence_pct = round(pp.confidence * 100)
            lead_min = round((pp.avg_lead_time_sec or 0) / 60, 1) if pp.avg_lead_time_sec else None
            lead_str = f"~{lead_min}min lead time" if lead_min else "unknown lead time"
            event_label = pp.precedes_event.replace("_", " ").title()
            tpl_preview = (tpl_text or "")[:80]

            # When there is no host, host_ids=[] hashes to a constant value, so
            # distinct predicted-event types would collapse into ONE incident.
            # Make the rule name distinct per precedes_event to keep them apart.
            # _auto_resolve matches rule names with startswith("learned_precursor").
            incident_rule = (
                "learned_precursor"
                if dedup_id
                else f"learned_precursor_{pp.precedes_event}"
            )
            incident = await _find_or_create_incident(
                db,
                rule=incident_rule,
                title=f"Predicted: {event_label} ({confidence_pct}% confidence)",
                severity="warning",
                host_ids=[dedup_id] if dedup_id else [],
                event_type="predicted_incident",
                summary=(
                    f"Learned precursor template fired: \"{tpl_preview}\" — "
                    f"{event_label} typically follows in {lead_str} "
                    f"({pp.occurrence_count} historical observations, "
                    f"{confidence_pct}% confidence)."
                ),
            )
            # Persist the matched template text so 'noise' feedback can map back
            # to it and blacklist the noisy pattern.
            if incident is not None and tpl_text and not incident.precursor_template:
                incident.precursor_template = tpl_text


# ── Auto-Resolve ────────────────────────────────────────────────────────────

# Rules without hosts to watch resolve once they stopped refreshing the incident
# for ten minutes. Each says what that means for it; all of them used to report
# "error rate returned to normal".
_TIMEOUT_RESOLVE_REASONS = {
    "syslog_spike": "Auto-resolved: error rate returned to normal",
    "log_anomaly": "Auto-resolved: log volume back within its baseline",
    "fleet_wide_issue": "Auto-resolved: pattern no longer seen across hosts",
    "severity_trend": "Auto-resolved: severity trend no longer rising",
    "content_anomaly": "Auto-resolved: log content back to normal",
}


async def _alert_rule_channels(db, rule: str) -> list[str] | None:
    """The channels an alert rule's incident goes to (None: all), the same
    as when it opened. Other rules, or a deleted alert rule: None."""
    if not rule.startswith("alert_rule_"):
        return None
    try:
        rule_id = int(rule.removeprefix("alert_rule_"))
    except ValueError:
        return None
    from models.alert_rule import AlertRule
    from services.rules import rule_channels
    return rule_channels(await db.get(AlertRule, rule_id))


def _timeout_resolve_reason(rule: str) -> str | None:
    """Resolve text for a rule that resolves on inactivity, else None."""
    if rule in _TIMEOUT_RESOLVE_REASONS:
        return _TIMEOUT_RESOLVE_REASONS[rule]
    if rule.startswith("learned_precursor"):
        return "Auto-resolved: precursor not seen again for 10 minutes"
    if rule.startswith("alert_rule_"):
        return "Auto-resolved: rule condition no longer met"
    return None


# What an auto-resolved incident says, per rule. Each rule that watches hosts
# has its own test below; nothing resolves just because no branch claimed it.
_HOST_RESOLVE_REASONS = {
    "host_down": "Auto-resolved: the host is no longer down",
    "host_down_syslog": "Auto-resolved: the host is no longer down",
    "integration_host": "Auto-resolved: the host is no longer down",
    "multi_host_down": "Auto-resolved: fewer than three of these hosts are still down",
    "upstream_failure": "Auto-resolved: the upstream device is reachable again",
    "port_error": "Auto-resolved: the service check passes again",
}

# Rules resolved by the code that raises them; auto-resolve leaves them alone.
_SELF_RESOLVING_RULES = frozenset({
    "self_check", "agent_service", "disk_space",
    # services.condition_incidents: the job that raises them resolves them.
    "ssl_expiry", "backup", "agent_silent", "agent_update_failing", "agent_disk",
})

# Which correlation rule (as named in run_correlation) raises which incidents.
_RAISED_BY = {"upstream_failure": "host_down"}


async def _auto_resolve(db, offline_hosts: list[PingHost] | None = None,
                        failed_rules: frozenset[str] | set[str] = frozenset()) -> list[int]:
    """Auto-resolve incidents whose condition no longer holds.

    ``failed_rules``: correlation rules that did not complete this cycle.
    Their incidents are left as they are: "the rule did not report it" then
    means nothing.

    Returns the ids of incidents that were resolved and should get a
    post-mortem. The caller spawns the post-mortem tasks AFTER the surrounding
    transaction commits — spawning them here would let the background task read
    the incident before commit (or after a rollback) from a fresh session.
    """
    postmortem_ids: list[int] = []
    open_incidents = (await db.execute(
        select(Incident).where(Incident.status.in_(["open", "acknowledged"]))
    )).scalars().all()

    if not open_incidents:
        return postmortem_ids

    # Get current offline host IDs (computed once per cycle by the caller)
    if offline_hosts is None:
        offline_hosts = await _get_offline_hosts(db)
    offline_ids = {h.id for h in offline_hosts}

    # Looked up lazily, once per call, and only if an incident needs them —
    # these used to be one query per incident (and per offline host).
    offline_hashes: set[str] | None = None
    port_error_hashes: set[str] | None = None

    for incident in open_incidents:
        # Skip syslog/fleet/trend/content/precursor rules – auto-resolve after timeout
        timeout_reason = _timeout_resolve_reason(incident.rule)
        if timeout_reason is not None:
            # Resolve if last update was > 10min ago (no new activity)
            if incident.updated_at < datetime.utcnow() - timedelta(minutes=10):
                incident.status = "resolved"
                incident.resolved_at = datetime.utcnow()
                db.add(IncidentEvent(
                    incident_id=incident.id,
                    event_type="resolved",
                    summary=timeout_reason,
                ))
                # A silent rule never announced the incident, so it does not
                # announce the end either.
                if not is_silent_rule(incident.rule):
                    try:
                        from notifications import notify
                        await notify(
                            f"✅ Resolved: {incident.title}",
                            timeout_reason,
                            severity="info",
                            channels=await _alert_rule_channels(db, incident.rule),
                            link_path=f"/incidents/{incident.id}",
                        )
                    except Exception as exc:
                        log.warning("Failed to send resolve notification: %s", exc)
                postmortem_ids.append(incident.id)
            continue

        # Self-check incidents describe Nodeglow itself and carry no hosts, so
        # the "are the hosts back?" logic below trivially resolves them. Only
        # run_self_check knows whether the condition still holds; it clears them
        # itself. Without this they were recreated every 5 minutes and resolved
        # 60 seconds later, flapping indefinitely.
        # Watched-service incidents are keyed by agent + service, not by ping
        # hosts, so the check below would resolve them on the next cycle while
        # the service is still down. The agent heartbeat resolves them itself
        # (services.agent_services) when the service reports running again.
        # The disk-space job likewise opens and resolves its own incident; here
        # it was resolved a minute after every time it was raised.
        if incident.rule in _SELF_RESOLVING_RULES:
            continue

        # Integration incidents carry no hosts either; the ingest path resolves
        # them from the next snapshot, resolve_orphans when the config is gone.
        if incident.rule in integration_alerts.RULES:
            continue

        # Incidents another system reported (services.external_events) are
        # resolved by that system only: nothing here can check the
        # condition, and the host logic below would close them a minute
        # after they were opened.
        if incident.rule == "external_event":
            continue

        if not incident.host_ids_hash:
            continue

        reason = _HOST_RESOLVE_REASONS.get(incident.rule)
        if reason is None:
            # Not a rule this function knows how to judge (a rule added
            # without a resolve test, an extension's rule). Resolving it by
            # default is how incidents came to flap every cycle.
            continue
        if _RAISED_BY.get(incident.rule, incident.rule) in failed_rules:
            continue

        should_resolve = True

        if incident.rule in ("host_down", "host_down_syslog", "integration_host"):
            # Open for as long as the host is offline. host_down_syslog used
            # to look for fresh syslog errors instead, and a host that is
            # down sends none: "back online" after five minutes of silence.
            if offline_hashes is None:
                offline_hashes = {_host_ids_hash([h.id]) for h in offline_hosts}
            if incident.host_ids_hash in offline_hashes:
                should_resolve = False

        elif incident.rule in ("multi_host_down", "upstream_failure"):
            # Keyed by subnet / failed parent: open while the rule still
            # reports that key in this cycle.
            if _matched_this_cycle(db, incident.rule, incident.host_ids_hash):
                should_resolve = False

        elif incident.rule == "port_error":
            # Check if the host still has port_error
            if port_error_hashes is None:
                port_error_hashes = {
                    _host_ids_hash([hid]) for (hid,) in (await db.execute(
                        select(PingHost.id).where(
                            PingHost.enabled == True,
                            PingHost.port_error == True,
                        )
                    )).all()
                }
            if incident.host_ids_hash in port_error_hashes:
                should_resolve = False

        if should_resolve:
            incident.status = "resolved"
            incident.resolved_at = datetime.utcnow()
            db.add(IncidentEvent(
                incident_id=incident.id,
                event_type="resolved",
                summary=reason,
            ))
            try:
                from notifications import notify
                await notify(
                    f"✅ Resolved: {incident.title}",
                    reason,
                    severity="info",
                    link_path=f"/incidents/{incident.id}",
                )
            except Exception as exc:
                log.warning("Failed to send resolve notification: %s", exc)
            postmortem_ids.append(incident.id)

    return postmortem_ids


# ── Main entry point ────────────────────────────────────────────────────────

async def _load_grace_cycles(db) -> int:
    """Cycles a host must stay down before ``host_down`` opens: the offline
    grace period in minutes (a cycle is a minute; being counted as offline
    already took about one)."""
    from models.settings import get_setting
    try:
        return max(0, int(await get_setting(db, "notify_grace_minutes", "5")) - 1)
    except (ValueError, TypeError):
        return 4


async def _load_correlation_settings(db) -> tuple[int, int]:
    from models.settings import get_setting
    try:
        min_failures = max(1, int(await get_setting(db, "correlation_min_failures", "3")))
    except (ValueError, TypeError):
        min_failures = 3
    try:
        min_cycles = max(1, int(await get_setting(db, "correlation_min_cycles", "2")))
    except (ValueError, TypeError):
        min_cycles = 2
    return min_failures, min_cycles


async def _run_rule(name: str, fn) -> bool:
    """Run one rule in its own session and transaction.

    A failing rule rolls back only its own work; the others still commit.
    Previously all rules shared one transaction, so a single bad query threw
    away every incident the cycle had found.
    """
    async with AsyncSessionLocal() as db:
        try:
            await fn(db)
            await db.commit()
            return True
        except Exception as e:
            log.error("Correlation rule %s failed: %s", name, e, exc_info=True)
            try:
                await db.rollback()
            except Exception:
                log.debug("Rollback after failed rule %s also failed", name, exc_info=True)
            return False


async def _suspected_relations(db) -> None:
    """Hints for recent incidents (UI only; see services/suspected_relations.py)."""
    from services import suspected_relations

    await suspected_relations.run(db, await _get_topology(db))


async def run_correlation():
    """Run all correlation rules. Called every 60s by scheduler."""
    try:
        async with AsyncSessionLocal() as db:
            min_failures, min_cycles = await _load_correlation_settings(db)
            grace_cycles = await _load_grace_cycles(db)
    except Exception as e:
        log.error("Correlation engine error: %s", e, exc_info=True)
        _clear_cycle_hits(_hit_tenant())
        return

    # Offline hosts once per cycle, shared by every rule that needs them. They
    # used to be recomputed — a full ClickHouse pass each time — by four
    # separate callers per cycle. The ORM rows are only read afterwards, so
    # they are safe to use across the per-rule sessions.
    offline_hosts: list[PingHost] | None
    try:
        async with AsyncSessionLocal() as db:
            offline_hosts = await _get_offline_hosts(db, min_failures)
    except Exception as e:
        log.error("Correlation engine: offline-host lookup failed: %s", e, exc_info=True)
        offline_hosts = None

    rules = [
        # (name, callable, needs offline hosts)
        ("host_down", lambda db: _rule_host_down(
            db, min_failures, min_cycles, offline_hosts=offline_hosts,
            grace_cycles=grace_cycles), True),
        ("multi_host_down", lambda db: _rule_multi_host_down(
            db, min_failures, min_cycles, offline_hosts=offline_hosts), True),
        ("integration_host", lambda db: _rule_integration_host(
            db, min_failures, min_cycles, offline_hosts=offline_hosts), True),
        ("port_error", lambda db: _rule_port_error(db, min_cycles), False),
        ("syslog_spike", lambda db: _rule_syslog_spike(db, min_cycles), False),
        ("log_anomaly", lambda db: _rule_log_anomaly(db, min_cycles), False),
        ("fleet_wide", lambda db: _rule_fleet_wide(db, min_cycles), False),
        ("severity_trend", lambda db: _rule_severity_trend(db, min_cycles), False),
        ("content_anomaly", lambda db: _rule_content_anomaly(db, min_cycles), False),
        ("precursor_observed", lambda db: _rule_precursor_observed(
            db, min_cycles=min_cycles), False),
        # Last: looks at the incidents the rules above just opened.
        ("suspected_relations", _suspected_relations, False),
    ]

    all_ok = offline_hosts is not None
    failed_rules: set[str] = set()
    for name, fn, needs_offline in rules:
        if needs_offline and offline_hosts is None:
            continue
        if not await _run_rule(name, fn):
            all_ok = False
            failed_rules.add(name)

    # Auto-resolve with an unknown offline set would resolve every host-down
    # incident as "back online"; skip it rather than guess.
    postmortem_ids: list[int] = []
    async with AsyncSessionLocal() as db:
        try:
            await integration_alerts.resolve_orphans(db)
            await db.commit()
            await integration_alerts.send_notifications(integration_alerts.take_notifications(db))
        except Exception as e:
            log.error("Resolving orphaned integration incidents failed: %s", e, exc_info=True)
            await db.rollback()
            all_ok = False
    if offline_hosts is not None:
        async with AsyncSessionLocal() as db:
            try:
                postmortem_ids = await _auto_resolve(
                    db, offline_hosts=offline_hosts, failed_rules=failed_rules)
                await db.commit()
            except Exception as e:
                log.error("Correlation auto-resolve failed: %s", e, exc_info=True)
                await db.rollback()
                postmortem_ids = []
                all_ok = False

    if all_ok:
        _prune_stale_hits()
    else:
        # A partial cycle cannot tell "stopped matching" from "did not run";
        # keep the streak counters and let the next complete cycle prune.
        _clear_cycle_hits(_hit_tenant())

    # Run incident-resolved hooks (e.g. the AI postmortem) only after
    # the transaction has committed, so the background task (fresh session)
    # reads incidents that are durably persisted.
    if postmortem_ids:
        from extensions import fire_incident_resolved
        fire_incident_resolved(postmortem_ids)
