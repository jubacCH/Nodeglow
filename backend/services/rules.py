"""
Rule evaluation engine – evaluates user-defined alert rules against live data.

Supports dot-notation field paths into JSON snapshot data and multiple operators.
"""
import json
import logging
from dataclasses import dataclass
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

# Channels a rule can be limited to (``AlertRule.notify_channels``).
NOTIFY_CHANNEL_KEYS = ("telegram", "discord", "webhook", "email", "teams", "slack", "ntfy",
                       "pagerduty", "opsgenie", "jsm")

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
    Supports array indexing: 'raids.0.healthy'. With a wildcard
    ('disks.*.temp') this returns the first item that has the field; rules
    use extract_matches, which looks at every item.
    """
    found = extract_matches(data, path)
    return found[0][1] if found else None


def extract_matches(data, path: str) -> list[tuple[str, object]]:
    """Every (concrete path, value) a field path points to.

    Without a wildcard that is at most one pair. Each '*' stands for every
    item of the list at that point, so 'disks.*.temp' yields
    ('disks.0.temp', 41), ('disks.1.temp', 63), ... Items without the field
    (or that are not objects) are left out, as are None values.
    """
    out: list[tuple[str, object]] = []

    def walk(current, parts: list[str], done: list[str]):
        for i, part in enumerate(parts):
            if current is None:
                return
            if isinstance(current, dict):
                current = current.get(part)
            elif isinstance(current, list):
                if part == "*":
                    for n, item in enumerate(current):
                        if isinstance(item, dict):
                            walk(item, parts[i + 1:], done + parts[:i] + [str(n)])
                    return
                try:
                    current = current[int(part)]
                except (ValueError, IndexError):
                    return
            else:
                return
        if current is not None:
            out.append((".".join(done + parts), current))

    walk(data, path.split("."), [])
    return out


# A wildcard reads as "any item" for these operators' positive forms. For the
# negated ones it reads as "no item": 'vms.*.name not contains x' fires only
# when none of the names contains x, not as soon as one of them does not.
NEGATED_OPERATORS = {"ne": "eq", "not_contains": "contains", "not_regex": "regex"}


@dataclass
class Condition:
    """Outcome of a rule condition against one data snapshot."""
    triggered: bool
    # (concrete path, value) of the items the operator holds for, in list
    # order. When it did not trigger: the items that kept it from triggering
    # with a negated operator, else empty.
    hits: list[tuple[str, object]]
    # Every (concrete path, value) the field path points to.
    candidates: list[tuple[str, object]]

    @property
    def path(self) -> str:
        return (self.hits or self.candidates)[0][0]

    @property
    def value(self):
        return (self.hits or self.candidates)[0][1]

    def describe(self, operator: str, threshold) -> str:
        """One line for the dry run and the alert text, e.g.
        'preview.2.value = 5200000000.0 (greater than 1), 1 more item'."""
        def cond(op: str) -> str:
            label = OPERATORS[op][0] if op in OPERATORS else op
            return f"{label} {threshold}" if threshold not in (None, "") else label

        if not self.triggered and self.hits:
            # A negated operator over '*' blocked by these items.
            op = NEGATED_OPERATORS.get(operator, operator)
            text = f"{self.path} = {self.value} ({cond(op)})"
            more = len(self.hits) - 1
        elif not self.hits and len(self.candidates) > 1:
            # Labels are verbs ("contains x") or adjectives ("greater
            # than 1"); only a neutral frame reads right for all of them.
            return f"no item of {len(self.candidates)} meets the condition ({cond(operator)})"
        else:
            text = f"{self.path} = {self.value} ({cond(operator)})"
            more = len(self.hits) - 1
        if more > 0:
            text += f", {more} more item{'s' if more > 1 else ''}"
        return text


def evaluate_condition(data, path: str, operator: str, threshold) -> Condition | None:
    """Apply a rule's operator to the field. None if the field is not there
    or the operator is unknown.

    With '*' in the path the condition holds when any item meets it, and for
    the negated operators (ne, not_contains, not_regex) when no item meets
    the positive form.
    """
    if operator not in OPERATORS:
        return None
    candidates = extract_matches(data, path)
    if not candidates:
        return None
    if "*" in path.split(".") and operator in NEGATED_OPERATORS:
        positive = OPERATORS[NEGATED_OPERATORS[operator]][1]
        blockers = [c for c in candidates if positive(c[1], threshold)]
        if blockers:
            return Condition(False, blockers, candidates)
        return Condition(True, candidates, candidates)
    op = OPERATORS[operator][1]
    hits = [c for c in candidates if op(c[1], threshold)]
    return Condition(bool(hits), hits, candidates)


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

            # Apply the operator to the field ('*' = any list item)
            cond = evaluate_condition(data, rule.field_path, rule.operator, rule.threshold)
            if cond is None:
                _consecutive_matches.pop(rule.id, None)
                continue

            if cond.triggered:
                seen_rule_ids.add(rule.id)
                _consecutive_matches[rule.id] = _consecutive_matches.get(rule.id, 0) + 1
                if is_open or _consecutive_matches[rule.id] >= min_consecutive:
                    if await _fire_rule(db, rule, cond, now):
                        triggered += 1
                    _consecutive_matches[rule.id] = 0
            else:
                _consecutive_matches.pop(rule.id, None)

        except Exception as exc:
            logger.warning("Rule %s (%s) evaluation failed: %s", rule.id, rule.name, exc)

    return triggered


SYSLOG_WINDOW_SECONDS = 60


def _syslog_condition(rule) -> tuple[str, dict] | None:
    """The ClickHouse condition of a syslog rule and its parameters, or None
    when the rule can never match (a text operator on the severity)."""
    field_map = {"message": "message", "app_name": "app_name",
                 "hostname": "hostname", "severity": "severity"}
    ch_field = field_map.get(rule.field_path, "message")

    if rule.operator in ("contains", "not_contains"):
        if ch_field in ("severity",):
            # Numeric comparison doesn't use contains
            return None
        negate = "= 0" if rule.operator == "not_contains" else "> 0"
        return (f"positionCaseInsensitive({ch_field}, {{pat:String}}) {negate}",
                {"pat": rule.threshold or ""})
    if rule.operator in ("regex", "not_regex"):
        if ch_field in ("severity",):
            return None
        negate = "NOT " if rule.operator == "not_regex" else ""
        return f"{negate}match({ch_field}, {{pat:String}})", {"pat": rule.threshold or ""}
    if rule.operator in ("gt", "lt", "gte", "lte", "eq", "ne"):
        op_map = {"gt": ">", "lt": "<", "gte": ">=", "lte": "<=", "eq": "=", "ne": "!="}
        sql_op = op_map[rule.operator]
        if ch_field == "severity":
            return f"severity {sql_op} {{thr:Int8}}", {"thr": int(rule.threshold or 0)}
        return (f"lower({ch_field}) {sql_op} lower({{pat:String}})",
                {"pat": rule.threshold or ""})
    return (f"positionCaseInsensitive({ch_field}, {{pat:String}}) > 0",
            {"pat": rule.threshold or ""})


async def _evaluate_syslog_rule(rule: AlertRule, now: datetime) -> int:
    """Evaluate a syslog rule by querying ClickHouse. Returns match count."""
    from services.clickhouse_client import query_scalar as ch_scalar

    cond = _syslog_condition(rule)
    if cond is None:
        return 0
    condition, params = cond
    params["t"] = now - timedelta(seconds=SYSLOG_WINDOW_SECONDS)

    count = int(await ch_scalar(
        f"SELECT count() FROM syslog_messages WHERE tenant_id = {{nodeglow_tenant:UInt32}} AND timestamp >= {{t:DateTime64(3)}} AND {condition}",
        params,
    ) or 0)
    return count


# At most this many hosts are attached to a syslog rule's incident.
MAX_SYSLOG_RULE_HOSTS = 50


async def _syslog_rule_host_ids(rule: AlertRule, now: datetime) -> list[int]:
    """The hosts whose messages matched a syslog rule in its window (#276).

    The ids the syslog ingest attached to the messages; messages of senders
    that are no host in Nodeglow have none and name no host."""
    from services.clickhouse_client import query as ch_query

    cond = _syslog_condition(rule)
    if cond is None:
        return []
    condition, params = cond
    params["t"] = now - timedelta(seconds=SYSLOG_WINDOW_SECONDS)
    rows = await ch_query(
        "SELECT DISTINCT assumeNotNull(host_id) AS host_id FROM syslog_messages "
        "WHERE tenant_id = {nodeglow_tenant:UInt32} AND timestamp >= {t:DateTime64(3)} "
        f"AND host_id IS NOT NULL AND host_id > 0 AND {condition} "
        f"ORDER BY host_id LIMIT {MAX_SYSLOG_RULE_HOSTS}",
        params,
    )
    return [int(r["host_id"]) for r in rows]


def syslog_log_filter(rule) -> dict | None:
    """Filters of the Logs page that show what a syslog rule matches (#276).

    Keys as the page's URL takes them: ``search``, ``app``, ``hostname``,
    ``severity`` (the highest severity shown). An empty dict: the condition
    has no equivalent there, so only the time can be given. None for rules
    that are not about logs.
    """
    if getattr(rule, "source_type", None) != "syslog":
        return None
    thr = str(rule.threshold or "").strip()
    field, op = rule.field_path, rule.operator
    if field in ("message", "app_name") and op == "contains" and thr:
        # The page's search matches the message text and the program name.
        return {"search": thr}
    if field == "app_name" and op == "eq" and thr:
        return {"app": thr}
    if field == "hostname" and op == "eq" and thr:
        return {"hostname": thr}
    if field == "severity" and op in ("lte", "lt"):
        try:
            level = int(thr) - (1 if op == "lt" else 0)
        except ValueError:
            return {}
        if 0 <= level <= 7:
            return {"severity": str(level)}
    return {}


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

    is_new = await _open_rule_incident(
        db, rule, summary, detail, "syslog_error", now,
        affected_host_ids=await _syslog_hosts_so_far(db, rule, now),
    )
    logger.log(logging.INFO if is_new else logging.DEBUG,
               "Syslog rule %s: %s (%d matches)",
               "triggered" if is_new else "still matching", rule.name, match_count)
    return is_new


async def _syslog_hosts_so_far(db: AsyncSession, rule: AlertRule, now: datetime) -> list[int] | None:
    """Hosts to record on a syslog rule's incident: those that sent matching
    messages this cycle, added to the ones the open incident already names,
    so a host whose lines stopped stays on it. Only hosts that exist. None
    (leave the incident as it is) when ClickHouse could not be asked."""
    from database import PingHost
    from models.incident import Incident
    from services import host_state as hs

    try:
        matched = await _syslog_rule_host_ids(rule, now)
    except Exception as exc:  # noqa: BLE001 — the count was read; hosts are extra
        logger.debug("Hosts of syslog rule %s not read: %s", rule.id, exc)
        return None
    open_hosts = (await db.execute(
        select(Incident.host_ids).where(
            Incident.rule == f"alert_rule_{rule.id}",
            Incident.status.in_(["open", "acknowledged"]),
        ).order_by(Incident.id).limit(1)
    )).scalar()
    ids = set(matched) | set(hs.parse_host_ids(open_hosts) or [])
    if not ids:
        return []
    existing = (await db.execute(
        select(PingHost.id).where(PingHost.id.in_(sorted(ids)))
    )).scalars().all()
    return sorted(existing)[:MAX_SYSLOG_RULE_HOSTS]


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


async def _fire_rule(db: AsyncSession, rule: AlertRule, cond: Condition, now: datetime) -> bool:
    """Fire a ping or integration rule — opens or refreshes its incident.
    True if it opened one."""
    value = cond.value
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

    detail = f"{cond.describe(rule.operator, rule.threshold or '')} on {source_label}"
    if rule.message_template:
        message = rule.message_template.format(
            value=value, field=rule.field_path, path=cond.path, source=source_label,
            name=rule.name, threshold=rule.threshold,
        )
    else:
        message = f"Rule '{rule.name}' triggered: {detail}"

    is_new = await _open_rule_incident(
        db, rule, message, detail, "rule_triggered", now,
        affected_host_ids=[host_id] if host_id else [],
    )
    logger.log(logging.INFO if is_new else logging.DEBUG, "Rule %s: %s (%s=%s)",
               "triggered" if is_new else "still matching", rule.name, cond.path, value)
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


async def source_display(db: AsyncSession, rules: list[AlertRule]) -> dict[int, dict]:
    """Per rule id: ``source_label`` (the source type's display name, as in
    the rule dialog) and ``source_name`` (the watched instance or host; None
    when the rule watches every source of its type, or when the chosen one
    no longer exists)."""
    from integrations import get_registry
    from models.ping import PingHost

    registry = get_registry()
    ping_ids = {r.source_id for r in rules if r.source_type == "ping" and r.source_id is not None}
    int_ids = {r.source_id for r in rules if r.source_type not in ("ping", "syslog") and r.source_id is not None}
    host_names: dict[int, str] = {}
    int_names: dict[int, str] = {}
    if ping_ids:
        rows = (await db.execute(select(PingHost.id, PingHost.name).where(PingHost.id.in_(ping_ids)))).all()
        host_names = {i: n for i, n in rows}
    if int_ids:
        rows = (await db.execute(
            select(IntegrationConfig.id, IntegrationConfig.name).where(IntegrationConfig.id.in_(int_ids))
        )).all()
        int_names = {i: n for i, n in rows}

    out: dict[int, dict] = {}
    for r in rules:
        if r.source_type == "ping":
            label, name = "Ping", host_names.get(r.source_id)
        elif r.source_type == "syslog":
            label, name = "Syslog", None
        else:
            cls = registry.get(r.source_type)
            label, name = (cls.display_name if cls else r.source_type), int_names.get(r.source_id)
        out[r.id] = {"source_label": label, "source_name": name if r.source_id is not None else None}
    return out


async def get_fields_for_source(db: AsyncSession, source_type: str, source_id: int | None = None) -> list[dict]:
    """Discover available fields from the latest snapshot of a source."""
    if source_type == "syslog":
        # A syslog rule counts matching messages; a field has no single
        # current value, so none is shown (no made-up sample values).
        return [
            {"path": "message", "value": None, "type": "string"},
            {"path": "hostname", "value": None, "type": "string"},
            {"path": "app_name", "value": None, "type": "string"},
            {"path": "severity", "value": None, "type": "number"},
        ]
    if source_type == "ping":
        # The same data the rule is evaluated against: one host's latest
        # result, or the aggregate over all hosts when no host is chosen.
        if source_id:
            names = [("host", "string"), ("hostname", "string"),
                     ("success", "boolean"), ("latency_ms", "number")]
        else:
            names = [("total_hosts", "number"), ("online", "number"),
                     ("offline", "number"), ("offline_pct", "number")]
        try:
            data = await _get_ping_data(db, source_id) or {}
        except Exception:
            logger.debug("No ping data for rule fields", exc_info=True)
            data = {}
        return [{"path": n, "value": data.get(n), "type": t} for n, t in names]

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
