"""phpIPAM host import: the button on the detail page and the interval set in
the integration's own config ("Import into Hosts every N hours").

The interval is applied after a successful collection (``on_snapshot``) from
the snapshot data, so it needs no job of its own and survives a restart: the
time and result of the last import are stored per config in the tenant
setting ``phpipam_import:<config id>``. Both the button and the interval
write that record, and the detail page shows it, so a failing import is
visible and not only in the log.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from models.integration import COLLECTOR_CORE, IntegrationConfig

logger = logging.getLogger(__name__)

IMPORT_KEY = "phpipam_import:"
# The interval field accepts 0 (off) to one week.
MAX_IMPORT_HOURS = 168
# Errors kept in the stored result (a large phpIPAM can fail per address).
KEPT_ERRORS = 10


def import_hours(config: dict | None) -> int:
    """The configured import interval in hours; 0 = only by the button."""
    try:
        hours = int(float((config or {}).get("import_hours") or 0))
    except (TypeError, ValueError):
        return 0
    return max(0, min(MAX_IMPORT_HOURS, hours))


async def import_now(db: AsyncSession, cfg: IntegrationConfig) -> dict:
    """The "Import now" button for one phpIPAM config row: import, store the
    record and commit. Returns the record.

    A config the core collects is fetched live. A probe-collected one is
    applied from its latest successful snapshot: the backend neither reaches
    the probe's network nor needs the config's secrets (probe-side
    integrations, rule 2).

    The fetch runs outside the lock; applying the hosts, the record and the
    commit run under ``snapshot_write_lock()``, like the interval import in
    ``on_snapshot``. Overlapping imports (the button during a collection,
    two admins, scripted API calls) would otherwise add the same address
    twice and race on inserting the record."""
    from integrations.phpipam import apply_phpipam_hosts, fetch_phpipam_hosts
    from services import integration as int_svc
    from services import snapshot as snap_svc
    from services.integration_ingest import snapshot_write_lock

    data: dict | None = None
    error: str | None = None
    if (cfg.collector or COLLECTOR_CORE) == COLLECTOR_CORE:
        config = await int_svc.decrypt_config(db, cfg)
        data, error = await fetch_phpipam_hosts(config)
        source = config.get("host") or cfg.name
    else:
        snap = await snap_svc.get_latest_data(db, "phpipam", cfg.id)
        if snap is None:
            error = "No phpIPAM data from the probe yet"
        else:
            data = json.loads(snap.data_json)
            source = data.get("source_url") or cfg.name
    # End the read transaction before waiting for the lock: the import
    # must see the hosts and the record another import committed meanwhile.
    await db.commit()

    async with snapshot_write_lock():
        if data is None:
            out = {"added": 0, "merged": 0, "skipped": 0, "errors": [error]}
        else:
            out = await apply_phpipam_hosts(db, data, str(source))
        rec = await record_import(db, cfg, out, trigger="manual")
        await db.commit()
    return rec


async def last_import(db: AsyncSession, cfg: IntegrationConfig) -> dict | None:
    """The stored record of the config's last import, or None."""
    from database import get_setting

    raw = await get_setting(db, f"{IMPORT_KEY}{cfg.id}", "", tenant_id=cfg.tenant_id)
    if not raw:
        return None
    try:
        rec = json.loads(raw)
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


async def record_import(db: AsyncSession, cfg: IntegrationConfig, out: dict, *,
                        trigger: str, now: datetime | None = None) -> dict:
    """Store the result of an import (flushed, committed by the caller)."""
    from database import set_setting

    errors = [str(e) for e in (out.get("errors") or [])]
    rec = {
        "at": (now or datetime.utcnow()).replace(microsecond=0).isoformat() + "Z",
        "trigger": trigger,
        "added": int(out.get("added") or 0),
        "merged": int(out.get("merged") or 0),
        "skipped": int(out.get("skipped") or 0),
        "errors": errors[:KEPT_ERRORS],
        "error_count": len(errors),
    }
    await set_setting(db, f"{IMPORT_KEY}{cfg.id}", json.dumps(rec),
                      tenant_id=cfg.tenant_id, commit=False)
    return rec


def _parse_at(rec: dict | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str((rec or {}).get("at") or "").rstrip("Z"))
    except ValueError:
        return None


def import_due(rec: dict | None, hours: int, now: datetime) -> bool:
    """Whether the interval import is due: never imported, or the last import
    (button or interval) is ``hours`` old. A collection runs at most a few
    minutes after that moment, so a minute of slack keeps the cadence from
    slipping by one collection every time."""
    if hours <= 0:
        return False
    at = _parse_at(rec)
    if at is None:
        return True
    return now - at >= timedelta(hours=hours) - timedelta(minutes=1)


async def scheduled_import(db: AsyncSession, cfg_id: int, data: dict, config: dict,
                           now: datetime | None = None) -> dict | None:
    """The interval import after a successful collection; None if not due."""
    from integrations.phpipam import apply_phpipam_hosts

    hours = import_hours(config)
    if hours <= 0:
        return None
    cfg = await db.get(IntegrationConfig, cfg_id)
    if cfg is None:
        return None
    now = now or datetime.utcnow()
    if not import_due(await last_import(db, cfg), hours, now):
        return None
    source = data.get("source_url") or config.get("host") or cfg.name
    try:
        # A savepoint: a DB error while adding hosts must leave the session
        # usable, so the record (and the snapshot) are still written.
        async with db.begin_nested():
            out = await apply_phpipam_hosts(db, data, str(source), commit=False)
    except Exception as exc:  # recorded and shown, never silent
        out = {"added": 0, "merged": 0, "skipped": 0, "errors": [f"Import failed: {exc}"]}
    if out["errors"]:
        logger.warning("phpIPAM host import [%s]: %s", cfg.name, "; ".join(out["errors"][:5]))
    return await record_import(db, cfg, out, trigger="scheduled", now=now)
