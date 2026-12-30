"""Router for custom alert rules – CRUD + field discovery API."""
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from models.alert_rule import AlertRule
from models.api_key import ApiKey
from models.base import get_db
from routers.api_v1 import require_api_key, require_editor
from services import rules as rules_svc
from services.audit import log_action
from services.host_state import iso
from utils import user_regex

logger = logging.getLogger(__name__)
router = APIRouter()

# Every route here needs an identity. The /api/v1/* ones are let through the
# HTTP middleware only with an X-API-Key header or a session, and this router
# must check either itself — require_api_key does both. Mutations need editor.


def _pattern_refused(operator: str, threshold) -> JSONResponse | None:
    """400 for a regex rule whose pattern cannot be used (utils.user_regex)."""
    if operator not in ("regex", "not_regex"):
        return None
    if err := user_regex.problem(str(threshold or "")):
        return JSONResponse({"error": f"Regular expression: {err}", "code": "invalid_regex"},
                            status_code=400)
    return None


# ── Page ─────────────────────────────────────────────────────────────────────

@router.get("/api/v1/rules")
async def rules_list(
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_api_key),
):
    all_rules = await rules_svc.get_all_rules(db)
    shown = await rules_svc.source_display(db, all_rules)
    return JSONResponse([
        {
            "id": r.id, "name": r.name, "source_type": r.source_type,
            "source_id": r.source_id, **shown[r.id], "field_path": r.field_path,
            "operator": r.operator, "threshold": r.threshold,
            "severity": r.severity, "enabled": r.enabled,
            "notify_channels": r.notify_channels,
            "message_template": r.message_template,
            "cooldown_minutes": r.cooldown_minutes,
            "required_consecutive": r.required_consecutive,
            "last_triggered_at": iso(r.last_triggered_at),
            "trigger_count": getattr(r, "trigger_count", 0),
            # Set when a stored regex cannot be used (saved before RE2):
            # the rule is not evaluated until the pattern is changed.
            "pattern_error": rules_svc.pattern_error(r),
        }
        for r in all_rules
    ])


# ── CRUD ─────────────────────────────────────────────────────────────────────


async def _source_id(db: AsyncSession, source_type: str, raw) -> int | None:
    """The rule's source, which must be a host (ping) or an integration of
    this tenant — the lookups are tenant-filtered, so another tenant's id is
    refused instead of stored. None: every source of the type."""
    if raw in (None, ""):
        return None
    try:
        sid = int(raw)
    except (TypeError, ValueError):
        raise ValueError("source_id must be a number") from None
    if source_type == "ping":
        from models.ping import PingHost
        found = await db.get(PingHost, sid)
    else:
        from models.integration import IntegrationConfig
        found = await db.get(IntegrationConfig, sid)
    if found is None:
        raise ValueError("unknown source_id")
    return sid


@router.post("/rules/add")
async def add_rule(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    form = await request.form()
    # Collect notify_channels from checkboxes (multi-value form field)
    channels = form.getlist("notify_channels") if hasattr(form, "getlist") else []
    if not channels:
        # Fallback: try comma-separated single value
        ch_val = str(form.get("notify_channels", ""))
        channels = [c.strip() for c in ch_val.split(",") if c.strip()] if ch_val else []
    notify_channels = ",".join(channels) if channels else None
    try:
        source_id = await _source_id(db, str(form.get("source_type", "")), form.get("source_id"))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if refused := _pattern_refused(str(form.get("operator", "gt")),
                                   str(form.get("threshold", "")) or None):
        return refused

    rule = AlertRule(
        name=str(form.get("name", "")).strip() or "Unnamed Rule",
        source_type=str(form.get("source_type", "")),
        source_id=source_id,
        field_path=str(form.get("field_path", "")),
        operator=str(form.get("operator", "gt")),
        threshold=str(form.get("threshold", "")) or None,
        severity=str(form.get("severity", "warning")),
        notify_channels=notify_channels,
        message_template=str(form.get("message_template", "")).strip() or None,
        cooldown_minutes=int(form.get("cooldown_minutes", 5)),
        required_consecutive=int(form.get("required_consecutive", 2)),
        enabled=True,
    )
    db.add(rule)
    await db.flush()
    await log_action(db, request, "rule.create", "rule", rule.id, rule.name)
    await db.commit()
    return RedirectResponse(url="/rules?saved=1", status_code=303)


@router.post("/api/v1/rules/{rule_id}/toggle")
async def toggle_rule(
    request: Request,
    rule_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    rule = await rules_svc.get_rule(db, rule_id)
    if not rule:
        return JSONResponse({"error": "Not found"}, status_code=404)
    rule.enabled = not rule.enabled
    await log_action(db, request, "rule.toggle", "rule", rule.id, rule.name,
                     details={"enabled": rule.enabled})
    await db.commit()
    return JSONResponse({"ok": True, "enabled": rule.enabled})


@router.post("/api/v1/rules/{rule_id}/delete")
async def delete_rule(
    request: Request,
    rule_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    if not await rules_svc.delete_rule(db, rule_id):
        return JSONResponse({"error": "Rule not found"}, status_code=404)
    await log_action(db, request, "rule.delete", "rule", rule_id)
    await db.commit()
    return JSONResponse({"ok": True})


@router.post("/rules/{rule_id}/edit")
async def edit_rule(
    request: Request,
    rule_id: int,
    db: AsyncSession = Depends(get_db),
    _key: ApiKey = Depends(require_editor),
):
    rule = await rules_svc.get_rule(db, rule_id)
    if not rule:
        return JSONResponse({"error": "Rule not found"}, status_code=404)

    form = await request.form()
    source_type = str(form.get("source_type", "")) or rule.source_type
    try:
        source_id = await _source_id(db, source_type, form.get("source_id"))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if refused := _pattern_refused(str(form.get("operator", "")) or rule.operator,
                                   str(form.get("threshold", "")) or None):
        return refused
    rule.name = str(form.get("name", "")).strip() or rule.name
    rule.source_type = source_type
    rule.source_id = source_id
    rule.field_path = str(form.get("field_path", "")) or rule.field_path
    rule.operator = str(form.get("operator", "")) or rule.operator
    rule.threshold = str(form.get("threshold", "")) or None
    rule.severity = str(form.get("severity", "")) or rule.severity
    # Collect notify_channels from checkboxes
    channels = form.getlist("notify_channels") if hasattr(form, "getlist") else []
    if not channels:
        ch_val = str(form.get("notify_channels", ""))
        channels = [c.strip() for c in ch_val.split(",") if c.strip()] if ch_val else []
    rule.notify_channels = ",".join(channels) if channels else None
    rule.message_template = str(form.get("message_template", "")).strip() or None
    rule.cooldown_minutes = int(form.get("cooldown_minutes", 5))
    rule.required_consecutive = int(form.get("required_consecutive", 2))
    await log_action(db, request, "rule.update", "rule", rule.id, rule.name)
    await db.commit()
    return RedirectResponse(url="/rules?saved=1", status_code=303)


# ── Field Discovery API ─────────────────────────────────────────────────────

@router.get("/api/rules/fields")
async def get_fields(
    source_type: str,
    source_id: int | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Return available fields for a given source type/instance."""
    fields = await rules_svc.get_fields_for_source(db, source_type, source_id)
    return JSONResponse(fields)


@router.post("/api/rules/test")
async def test_rule(request: Request, db: AsyncSession = Depends(get_db)):
    """Dry-run a rule config against live data without creating incidents."""
    body = await request.json()
    source_type = body.get("source_type", "")
    source_id = int(body["source_id"]) if body.get("source_id") else None
    field_path = body.get("field_path", "")
    operator = body.get("operator", "gt")
    threshold = body.get("threshold", "")

    if not source_type or not field_path:
        return JSONResponse({"error": "source_type and field_path required"}, status_code=400)
    if refused := _pattern_refused(operator, threshold):
        return refused

    # Build a temporary rule-like object to reuse existing logic
    class _FakeRule:
        pass

    fake = _FakeRule()
    fake.source_type = source_type
    fake.source_id = source_id
    fake.field_path = field_path
    fake.operator = operator
    fake.threshold = threshold

    if source_type == "syslog":
        from services.rules import _evaluate_syslog_rule
        from datetime import datetime
        count = await _evaluate_syslog_rule(fake, datetime.utcnow())
        op_fn = rules_svc.OPERATORS.get(operator)
        would_trigger = count > 0
        return JSONResponse({
            "current_value": count,
            "would_trigger": would_trigger,
            "field_path": field_path,
            "detail": f"{count} matching messages in last 60s",
        })

    from services.rules import _get_source_data, evaluate_condition, extract_matches
    data = await _get_source_data(db, fake)
    if data is None:
        return JSONResponse({
            "current_value": None,
            "would_trigger": False,
            "field_path": field_path,
            "detail": "No data available for this source",
        })

    if not extract_matches(data, field_path):
        return JSONResponse({
            "current_value": None,
            "would_trigger": False,
            "field_path": field_path,
            "detail": f"Field '{field_path}' not found in source data",
        })

    try:
        cond = evaluate_condition(data, field_path, operator, threshold)
    except Exception:
        cond = None
    if cond is None:
        return JSONResponse({
            "current_value": None,
            "would_trigger": False,
            "field_path": field_path,
            "detail": f"Unknown condition '{operator}'",
        })

    def _plain(v):
        return v if not isinstance(v, (dict, list)) else str(v)

    return JSONResponse({
        "current_value": _plain(cond.value),
        "would_trigger": cond.triggered,
        "field_path": field_path,
        "matched_path": cond.path,
        # Items the condition holds for ('*' paths), at most 20.
        "matches": [{"path": p, "value": _plain(v)} for p, v in cond.hits[:20]] if cond.triggered else [],
        "items_checked": len(cond.candidates),
        "detail": cond.describe(operator, threshold),
    })


@router.get("/api/rules/channels")
async def get_channels(db: AsyncSession = Depends(get_db)):
    """The notification channels a rule can pick, and which of them are set
    up (Settings → Notifications), so the dialog can warn about a rule whose
    channels would alert nobody."""
    from database import get_setting
    from notifications import set_up_channels

    ready = set(await set_up_channels(db))
    return JSONResponse({
        "notifications_enabled": await get_setting(db, "notify_enabled", "0") == "1",
        "channels": [{"key": k, "set_up": k in ready} for k in rules_svc.NOTIFY_CHANNEL_KEYS],
    })


@router.get("/api/rules/sources")
async def get_sources(db: AsyncSession = Depends(get_db)):
    """Return available source types and instances."""
    sources = await rules_svc.get_source_options(db)
    return JSONResponse(sources)
