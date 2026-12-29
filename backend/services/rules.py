"""
Rule evaluation engine – evaluates user-defined alert rules against live data.

Supports dot-notation field paths into JSON snapshot data and multiple operators.
"""
import json
import logging
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.alert_rule import AlertRule
from models.integration import IntegrationConfig, Snapshot
from utils import user_regex

logger = logging.getLogger(__name__)

# ── Consecutive-match state for alert rules (in-memory) ─────────────────────
# Key = rule.id, value = consecutive evaluation cycles the condition was true
_consecutive_matches: dict[int, int] = {}

# ── Operators ────────────────────────────────────────────────────────────────

OPERATORS = {
    "gt":           ("greater than",     lambda v, t: _num(v) > _num(t)),
    "lt":           ("less than",        lambda v, t: _num(v) < _num(t)),
    "gte":          ("greater or equal", lambda v, t: _num(v) >= _num(t)),
    "lte":          ("less or equal",    lambda v, t: _num(v) <= _num(t)),
    "eq":           ("equals",           lambda v, t: str(v).lower() == str(t).lower()),
    "ne":           ("not equals",       lambda v, t: str(v).lower() != str(t).lower()),
    "contains":     ("contains",         lambda v, t: str(t).lower() in str(v).lower()),
    "not_contains": ("not contains",     lambda v, t: str(t).lower() not in str(v).lower()),
    # RE2 (utils.user_regex), not re: a rule's pattern must not be able to
    # stall the process. An unusable pattern matches neither way.
    "regex":        ("matches regex",    lambda v, t: user_regex.search(str(t), str(v)) is True),
    "not_regex":    ("not matches regex",lambda v, t: user_regex.search(str(t), str(v)) is False),
    "is_true":      ("is true",          lambda v, _: _truthy(v)),
    "is_false":     ("is false",         lambda v, _: not _truthy(v)),
}


def _num(val) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def _truthy(val) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.lower() in ("true", "1", "yes", "on")
    return bool(val)


# ── Field extraction ─────────────────────────────────────────────────────────

def extract_field(data: dict, path: str):
    """
    Extract a value from nested dict using dot-notation.
    Supports array indexing: 'raids.0.healthy', 'disks.*.temp' (first match).
    """
    parts = path.split(".")
    current = data
    for part in parts:
        if current is None:
            return None
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list):
            if part == "*":
                # Wildcard: return first non-None match from remaining path
                remaining = ".".join(parts[parts.index(part) + 1:])
                for item in current:
                    val = extract_field(item, remaining) if isinstance(item, dict) else None
                    if val is not None:
                        return val
                return None
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return current


def discover_fields(data: dict, prefix: str = "") -> list[dict]:
    """
    Recursively discover all leaf fields in a JSON data dict.
    Returns list of {path, value, type} for the UI field picker.
    """
    fields = []
    if not isinstance(data, dict):
        return fields
    for key, val in data.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(val, dict):
            fields.extend(discover_fields(val, path))
        elif isinstance(val, list):
            if val and isinstance(val[0], dict):
                # Show fields from first array element with wildcard
                fields.extend(discover_fields(val[0], f"{path}.*"))
            else:
                fields.append({"path": path, "value": str(val)[:100], "type": "list"})
        else:
            field_type = "number" if isinstance(val, (int, float)) else "boolean" if isinstance(val, bool) else "string"
            fields.append({"path": path, "value": val, "type": field_type})
    return fields


# ── Evaluation ───────────────────────────────────────────────────────────────

REGEX_OPERATORS = ("regex", "not_regex")

# (rule id, pattern) pairs already reported as unusable, so the warning is
# logged once per pattern and not on every evaluation cycle.
_reported_patterns: set[tuple[int, str]] = set()


def pattern_error(rule) -> str | None:
    """Why a regex rule's stored pattern cannot be used, or None.

    New patterns are checked when saved; this catches ones stored before
    (e.g. lookaround or backreferences accepted by Python's re up to 2.0.0)."""
    if rule.operator not in REGEX_OPERATORS:
        return None
    return user_regex.problem(str(rule.threshold or ""))


def _report_unusable_pattern(rule, reason: str) -> None:
    key = (rule.id, str(rule.threshold or ""))
    if key in _reported_patterns:
        return
    _reported_patterns.add(key)
    logger.warning(
        "Rule %s (%s) is not evaluated: its regular expression cannot be used (%s). "
        "Edit the rule and change the pattern.", rule.id, rule.name, reason)


async def evaluate_rules(db: AsyncSession) -> int:
    """
    Evaluate all enabled rules. Returns the number of rules that opened a new
    incident; refreshing an open one is not counted.
    """
    rules = (await db.execute(
        select(AlertRule).where(AlertRule.enabled == True)
    )).scalars().all()

    if not rules:
        return 0

    triggered = 0
    now = datetime.utcnow()
    seen_rule_ids: set[int] = set()
    open_ids = await _rules_with_open_incident(db)

    for rule in rules:
        try:
            # A rule whose incident is open keeps it open while the condition
            # holds: every match refreshes it, cooldown and the required
            # consecutive matches only apply to opening a new one. Otherwise
            # a cooldown longer than the resolve timeout closed the incident
            # while the condition still held.
            is_open = rule.id in open_ids
            # Cooldown check
            if rule.last_triggered_at and not is_open:
                cooldown_end = rule.last_triggered_at + timedelta(minutes=rule.cooldown_minutes)
                if now < cooldown_end:
                    continue

            min_consecutive = max(1, rule.required_consecutive or 2)
            matched = False

            if reason := pattern_error(rule):
                _report_unusable_pattern(rule, reason)
                _consecutive_matches.pop(rule.id, None)
                continue

            # Syslog rules use a special evaluation path
            if rule.source_type == "syslog":
                match_count = await _evaluate_syslog_rule(rule, now)
                if match_count > 0:
                    matched = True
                    seen_rule_ids.add(rule.id)
                    _consecutive_matches[rule.id] = _consecutive_matches.get(rule.id, 0) + 1
                    if is_open or _consecutive_matches[rule.id] >= min_consecutive:
                        if await _fire_syslog_rule(db, rule, match_count, now):
                            triggered += 1
                        _consecutive_matches[rule.id] = 0
                if not matched:
                    _consecutive_matches.pop(rule.id, None)
                continue

            # Get data based on source type
            data = await _get_source_data(db, rule)
            if data is None:
                _consecutive_matches.pop(rule.id, None)
                continue

            # Extract field value
            value = extract_field(data, rule.field_path)
            if value is None:
                _consecutive_matches.pop(rule.id, None)
                continue

            # Apply operator
            op_fn = OPERATORS.get(rule.operator)
            if not op_fn:
                continue

            if op_fn[1](value, rule.threshold):
                seen_rule_ids.add(rule.id)
                _consecutive_matches[rule.id] = _consecutive_matches.get(rule.id, 0) + 1
                if is_open or _consecutive_matches[rule.id] >= min_consecutive:
                    if await _fire_rule(db, rule, value, now):
                        triggered += 1
                    _consecutive_matches[rule.id] = 0
            else:
                _consecutive_matches.pop(rule.id, None)

        except Exception as exc:
            logger.warning("Rule %s (%s) evaluation failed: %s", rule.id, rule.name, exc)

    return triggered


async def _evaluate_syslog_rule(rule: AlertRule, now: datetime) -> int:
    """Evaluate a syslog rule by querying ClickHouse. Returns match count."""
    from services.clickhouse_client import query_scalar as ch_scalar

    window = now - timedelta(seconds=60)

    field_map = {"message": "message", "app_name": "app_name",
                 "hostname": "hostname", "severity": "severity"}
    ch_field = field_map.get(rule.field_path, "message")

    # Build condition based on operator
    if rule.operator in ("contains", "not_contains"):
        if ch_field in ("severity",):
            # Numeric comparison doesn't use contains
            return 0
        negate = "= 0" if rule.operator == "not_contains" else "> 0"
        condition = f"positionCaseInsensitive({ch_field}, {{pat:String}}) {negate}"
        params = {"t": window, "pat": rule.threshold or ""}
    elif rule.operator in ("regex", "not_regex"):
        if ch_field in ("severity",):
            return 0
        negate = "NOT " if rule.operator == "not_regex" else ""
        condition = f"{negate}match({ch_field}, {{pat:String}})"
        params = {"t": window, "pat": rule.threshold or ""}
    elif rule.operator in ("gt", "lt", "gte", "lte", "eq", "ne"):
        op_map = {"gt": ">", "lt": "<", "gte": ">=", "lte": "<=", "eq": "=", "ne": "!="}
        sql_op = op_map[rule.operator]
        if ch_field == "severity":
            condition = f"severity {sql_op} {{thr:Int8}}"
            params = {"t": window, "thr": int(rule.threshold or 0)}
        else:
            condition = f"lower({ch_field}) {sql_op} lower({{pat:String}})"
            params = {"t": window, "pat": rule.threshold or ""}
    else:
        condition = f"positionCaseInsensitive({ch_field}, {{pat:String}}) > 0"
        params = {"t": window, "pat": rule.threshold or ""}

    count = int(await ch_scalar(
        f"SELECT count() FROM syslog_messages WHERE tenant_id = {{nodeglow_tenant:UInt32}} AND timestamp >= {{t:DateTime64(3)}} AND {condition}",
        params,
    ) or 0)
    return count


async def _fire_syslog_rule(db: AsyncSession, rule: AlertRule, match_count: int,
                            now: datetime) -> bool:
    """Fire a syslog rule — opens or refreshes its incident. True if it opened one."""
    op_label = OPERATORS.get(rule.operator, ("?",))[0]
    detail = f"{rule.field_path} {op_label} '{rule.threshold}' — {match_count} matches in 60s"

    if rule.message_template:
        summary = rule.message_template.format(
            value=match_count, field=rule.field_path,
            source="syslog", name=rule.name, threshold=rule.threshold,
        )
    else:
        summary = f"Rule '{rule.name}': {match_count} log messages matching {rule.field_path} {op_label} '{rule.threshold}'"

    is_new = await _open_rule_incident(db, rule, summary, detail, "syslog_error", now)
    logger.log(logging.INFO if is_new else logging.DEBUG,
               "Syslog rule %s: %s (%d matches)",
               "triggered" if is_new else "still matching", rule.name, match_count)
    return is_new


async def _get_source_data(db: AsyncSession, rule: AlertRule) -> dict | None:
    """Fetch latest snapshot data for the rule's source."""
    if rule.source_type == "ping":
        return await _get_ping_data(db, rule.source_id)

    # Integration snapshot
    query = (
        select(Snapshot)
        .where(Snapshot.entity_type == rule.source_type)
        .order_by(Snapshot.timestamp.desc())
    )
    if rule.source_id:
        query = query.where(Snapshot.entity_id == rule.source_id)
    query = query.limit(1)

    snap = (await db.execute(query)).scalar_one_or_none()
    if not snap or not snap.data_json:
        return None

    try:
        return json.loads(snap.data_json)
    except (json.JSONDecodeError, TypeError):
        return None


async def _get_ping_data(db: AsyncSession, source_id: int | None) -> dict | None:
    """Build a dict from latest ping results for rule evaluation."""
    from database import PingHost
    from services.clickhouse_client import get_latest_ping_per_host

    query = select(PingHost)
    if source_id:
        query = query.where(PingHost.id == source_id)
    hosts = (await db.execute(query)).scalars().all()
    # Hosts in maintenance (manual flag or a scheduled window) must not fire
    # ping rules, the same as they don't open incidents.
    from services.maintenance import without_maintenance
    hosts = await without_maintenance(db, list(hosts))
    if not hosts:
        return None

    result_map = await get_latest_ping_per_host([h.id for h in hosts])

    if source_id:
        r = result_map.get(source_id)
        h = hosts[0] if hosts else None
        if not r or not h:
            return None
        return {
            "host": h.name, "hostname": h.hostname,
            "success": bool(r.get("success")),
            "latency_ms": r.get("latency_ms"),
        }

    # Aggregate for "any ping"
    total = len(hosts)
    online = sum(1 for h in hosts if result_map.get(h.id) and bool(result_map[h.id].get("success")))
    return {
        "total_hosts": total, "online": online, "offline": total - online,
        "offline_pct": round((total - online) / total * 100, 1) if total else 0,
    }


async def _fire_rule(db: AsyncSession, rule: AlertRule, value, now: datetime) -> bool:
    """Fire a ping or integration rule — opens or refreshes its incident.
    True if it opened one."""
    source_label = rule.source_type
    host_id = None
    if rule.source_id:
        if rule.source_type == "ping":
            from database import PingHost
            host = await db.get(PingHost, rule.source_id)
            if host:
                source_label = f"ping/{host.name}"
                host_id = host.id
        else:
            cfg = (await db.execute(
                select(IntegrationConfig.name).where(IntegrationConfig.id == rule.source_id)
            )).scalar_one_or_none()
            if cfg:
                source_label = f"{rule.source_type}/{cfg}"

    op_label = OPERATORS.get(rule.operator, ("?",))[0]
    condition = f"{op_label} {rule.threshold}" if rule.threshold else op_label
    detail = f"{rule.field_path} = {value} ({condition}) on {source_label}"
    if rule.message_template:
        message = rule.message_template.format(
            value=value, field=rule.field_path, source=source_label,
            name=rule.name, threshold=rule.threshold,
        )
    else:
        message = f"Rule '{rule.name}' triggered: {detail}"

    is_new = await _open_rule_incident(
        db, rule, message, detail, "rule_triggered", now,
        affected_host_ids=[host_id] if host_id else [],
    )
    logger.log(logging.INFO if is_new else logging.DEBUG, "Rule %s: %s (value=%s)",
               "triggered" if is_new else "still matching", rule.name, value)
    return is_new


def rule_channels(rule: AlertRule | None) -> list[str] | None:
    """The channels a rule notifies, None for all."""
    if rule is None or not rule.notify_channels:
        return None
    return [c.strip() for c in rule.notify_channels.split(",") if c.strip()] or None


async def _rules_with_open_incident(db: AsyncSession) -> set[int]:
    """Ids of the rules whose incident is open or acknowledged."""
    from models.incident import Incident

    names = (await db.execute(
        select(Incident.rule).where(
            Incident.rule.like("alert\\_rule\\_%", escape="\\"),
            Incident.status.in_(["open", "acknowledged"]),
        )
    )).scalars().all()
    ids = set()
    for name in names:
        try:
            ids.add(int(name.removeprefix("alert_rule_")))
        except ValueError:
            pass
    return ids


async def _open_rule_incident(db: AsyncSession, rule: AlertRule, summary: str, detail: str,
                              event_type: str, now: datetime,
                              affected_host_ids: list[int] | None = None) -> bool:
    """Open the rule's incident, or refresh the open one. True if it opened one.

    One incident per rule (key ``alert_rule_<id>``): a repeat while it is open
    updates it and sends nothing. A refresh adds no timeline entry: the
    summary carries the live value, which may change every cycle; the value
    that opened the incident stays in its ``created`` entry. A new incident is announced to the rule's
    channels. It resolves once the rule stopped refreshing it
    (services.correlation, "rule condition no longer met").
    """
    from services.correlation import _find_or_create_incident

    key = f"alert_rule_{rule.id}"
    is_new = rule.id not in await _rules_with_open_incident(db)
    incident = await _find_or_create_incident(
        db,
        rule=key,
        title=f"Rule: {rule.name}",
        severity=rule.severity,
        host_ids=[0],
        event_type=event_type,
        summary=summary,
        detail=detail,
        send_notification=False,
        affected_host_ids=affected_host_ids,
        refresh_timeline=False,
    )
    if is_new:
        await db.execute(
            update(AlertRule).where(AlertRule.id == rule.id).values(last_triggered_at=now)
        )
    incident_id = incident.id
    await db.commit()

    if is_new:
        try:
            from notifications import notify
            await notify(f"🔴 Incident: Rule: {rule.name}", summary, rule.severity,
                         channels=rule_channels(rule), link_path=f"/incidents/{incident_id}")
        except Exception as exc:
            logger.warning("Failed to send the notification of rule %s: %s", rule.id, exc)
    return is_new


# ── CRUD helpers ─────────────────────────────────────────────────────────────

async def get_all_rules(db: AsyncSession) -> list[AlertRule]:
    return list((await db.execute(
        select(AlertRule).order_by(AlertRule.created_at.desc())
    )).scalars().all())


async def get_rule(db: AsyncSession, rule_id: int) -> AlertRule | None:
    return (await db.execute(
        select(AlertRule).where(AlertRule.id == rule_id)
    )).scalar_one_or_none()


async def delete_rule(db: AsyncSession, rule_id: int) -> bool:
    from sqlalchemy import delete as sa_delete
    result = await db.execute(
        sa_delete(AlertRule).where(AlertRule.id == rule_id)
    )
    await db.commit()
    return result.rowcount > 0


async def get_source_options(db: AsyncSession) -> list[dict]:
    """Return available source types and instances for the rule builder UI."""
    from integrations import get_registry

    sources = []

    # Integration sources
    registry = get_registry()
    configs = (await db.execute(
        select(IntegrationConfig).where(IntegrationConfig.enabled == True)
    )).scalars().all()

    type_groups: dict[str, list] = {}
    for cfg in configs:
        type_groups.setdefault(cfg.type, []).append({"id": cfg.id, "name": cfg.name})

    for int_type, instances in type_groups.items():
        cls = registry.get(int_type)
        label = cls.display_name if cls else int_type
        sources.append({
            "type": int_type,
            "label": label,
            "instances": instances,
        })

    # Syslog source
    sources.append({
        "type": "syslog",
        "label": "Syslog",
        "instances": [],
    })

    # Ping source
    from database import PingHost
    hosts = (await db.execute(
        select(PingHost).where(PingHost.enabled == True).order_by(PingHost.name)
    )).scalars().all()
    if hosts:
        sources.append({
            "type": "ping",
            "label": "Ping",
            "instances": [{"id": h.id, "name": h.name} for h in hosts],
        })

    return sources


async def get_fields_for_source(db: AsyncSession, source_type: str, source_id: int | None = None) -> list[dict]:
    """Discover available fields from the latest snapshot of a source."""
    if source_type == "syslog":
        return [
            {"path": "message", "value": "log message text", "type": "string"},
            {"path": "hostname", "value": "source hostname", "type": "string"},
            {"path": "app_name", "value": "application name", "type": "string"},
            {"path": "severity", "value": 6, "type": "number"},
        ]
    if source_type == "ping":
        # Return static ping fields
        return [
            {"path": "success", "value": True, "type": "boolean"},
            {"path": "latency_ms", "value": 12.5, "type": "number"},
            {"path": "host", "value": "example", "type": "string"},
        ]

    query = (
        select(Snapshot)
        .where(Snapshot.entity_type == source_type, Snapshot.ok == True)
        .order_by(Snapshot.timestamp.desc())
    )
    if source_id:
        query = query.where(Snapshot.entity_id == source_id)
    query = query.limit(1)

    snap = (await db.execute(query)).scalar_one_or_none()
    if not snap or not snap.data_json:
        return []

    try:
        data = json.loads(snap.data_json)
    except (json.JSONDecodeError, TypeError):
        return []

    return discover_fields(data)
