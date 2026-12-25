"""phpIPAM host import (#194): the button on the detail page and the interval
in the integration's config.

The import could only be reached through two settings routes no page called,
and its interval was a scheduler job that only the save route created, so it
was gone after every restart. Now the interval is part of each phpIPAM
integration and applied after a collection; the last import is stored per
config, so neither depends on process state.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from integrations._base import CollectorResult
from models.ping import PingHost
from services import integration as int_svc
from services import integration_ingest as ingest_mod
from services import phpipam_import
from services.integration_ingest import CollectStamp

_ADDRESSES = [
    {"ip": "192.0.2.1", "hostname": "gw.example.com", "subnetId": "1"},
    {"ip": "192.0.2.2", "hostname": "printer", "subnetId": "1"},
    {"ip": "192.0.2.3", "hostname": "old", "subnetId": "1", "tag": "1"},
]


def _data(addresses=None):
    from integrations.phpipam import TAG_OFFLINE
    addrs = [a for a in (addresses or _ADDRESSES) if a.get("tag") != TAG_OFFLINE]
    return {
        "addresses_total": len(addresses or _ADDRESSES), "addresses_active": len(addrs),
        "addresses_inactive": 0, "subnets_count": 0, "subnets": [],
        "addresses": [{"ip": a["ip"], "hostname": a["hostname"]} for a in addrs],
        "source_url": "https://ipam.example.com",
    }


async def _cfg(db, **extra):
    cfg = await int_svc.create_config(db, "phpipam", "ipam", {
        "host": "https://ipam.example.com", "app_id": "ng", "app_secret": "tok", **extra})
    await db.commit()
    return cfg


async def _collect(db, cfg, data=None):
    """One successful core collection through the shared ingest path."""
    from integrations.phpipam import PhpIpamIntegration

    config = await int_svc.decrypt_config(db, cfg)
    async with ingest_mod.snapshot_write_lock():
        await ingest_mod.ingest(
            db, integration_type="phpipam", cfg_id=cfg.id, stamp=CollectStamp.of(cfg),
            result=CollectorResult(success=True, data=data or _data()),
            integration_cls=PhpIpamIntegration, config=config)
        await db.commit()


async def _hosts(db):
    return sorted(h.hostname for h in (await db.execute(select(PingHost))).scalars())


def test_the_config_has_an_import_interval_field():
    from integrations.phpipam import PhpIpamIntegration

    field = {f.key: f for f in PhpIpamIntegration.config_fields}["import_hours"]
    assert field.field_type == "number" and field.required is False and field.default is None


@pytest.mark.parametrize("raw,hours", [
    (None, 0), ("", 0), (0, 0), ("0", 0), (6, 6), ("12", 12), ("2.0", 2),
    (-3, 0), (10_000, phpipam_import.MAX_IMPORT_HOURS), ("abc", 0),
])
def test_import_hours(raw, hours):
    assert phpipam_import.import_hours({"import_hours": raw}) == hours


async def test_without_an_interval_a_collection_imports_nothing(db):
    cfg = await _cfg(db)
    await _collect(db, cfg)
    assert await _hosts(db) == []
    assert await phpipam_import.last_import(db, cfg) is None


async def test_with_an_interval_a_collection_imports_and_records_it(db):
    cfg = await _cfg(db, import_hours=6)
    await _collect(db, cfg)
    assert await _hosts(db) == ["192.0.2.1", "192.0.2.2"]
    rec = await phpipam_import.last_import(db, cfg)
    assert rec["trigger"] == "scheduled"
    assert (rec["added"], rec["merged"], rec["skipped"], rec["errors"]) == (2, 0, 1, [])


async def test_the_interval_import_waits_for_its_interval(db):
    cfg = await _cfg(db, import_hours=6)
    await _collect(db, cfg)
    first = (await phpipam_import.last_import(db, cfg))["at"]

    more = _ADDRESSES + [{"ip": "192.0.2.9", "hostname": "new", "subnetId": "1"}]
    await _collect(db, cfg, _data(more))
    assert "192.0.2.9" not in await _hosts(db)
    assert (await phpipam_import.last_import(db, cfg))["at"] == first

    # Six hours later (the stored time, not process state: a restart in
    # between changes nothing) the next collection imports again.
    late = datetime.utcnow() + timedelta(hours=6)
    with patch("services.phpipam_import.datetime") as dt:
        dt.utcnow.return_value = late
        dt.fromisoformat = datetime.fromisoformat
        await _collect(db, cfg, _data(more))
    assert "192.0.2.9" in await _hosts(db)
    assert (await phpipam_import.last_import(db, cfg))["added"] == 1


def test_import_due():
    now = datetime(2026, 12, 25, 12, 0, 0)
    rec = {"at": "2026-12-25T06:00:30Z"}
    assert phpipam_import.import_due(None, 6, now)
    assert phpipam_import.import_due(rec, 6, now)            # within the minute of slack
    assert not phpipam_import.import_due(rec, 7, now)
    assert not phpipam_import.import_due(rec, 0, now)
    assert phpipam_import.import_due({"at": "garbage"}, 6, now)


async def test_the_last_import_is_per_config_and_tenant_scoped(db):
    from services.settings_registry import lookup

    assert lookup(f"{phpipam_import.IMPORT_KEY}7").is_tenant
    a = await _cfg(db, import_hours=1)
    b = await _cfg(db)
    await _collect(db, a)
    assert await phpipam_import.last_import(db, a) is not None
    assert await phpipam_import.last_import(db, b) is None


async def test_a_failing_interval_import_is_recorded_not_lost(db):
    cfg = await _cfg(db, import_hours=1)
    with patch("integrations.phpipam.apply_phpipam_hosts", AsyncMock(side_effect=RuntimeError("boom"))):
        await _collect(db, cfg)
    rec = await phpipam_import.last_import(db, cfg)
    assert rec["errors"] == ["Import failed: boom"] and rec["error_count"] == 1
    # The collection itself is stored.
    from services import snapshot as snap_svc
    snap = await snap_svc.get_latest(db, "phpipam", cfg.id)
    assert snap.ok and json.loads(snap.data_json)["addresses_active"] == 2


async def test_a_database_error_in_the_interval_import_keeps_record_and_snapshot(db):
    """apply_phpipam_hosts runs in a savepoint: a failing flush there leaves
    the session usable, so the error is recorded and the snapshot kept."""
    from integrations import phpipam

    async def bad_apply(db_, data, source, **kw):
        db_.add(PingHost(name=None, hostname="192.0.2.9"))  # NOT NULL violated
        await db_.flush()

    cfg = await _cfg(db, import_hours=1)
    with patch.object(phpipam, "apply_phpipam_hosts", bad_apply):
        await _collect(db, cfg)
    rec = await phpipam_import.last_import(db, cfg)
    assert rec["error_count"] == 1 and rec["errors"][0].startswith("Import failed:")
    from services import snapshot as snap_svc
    snap = await snap_svc.get_latest(db, "phpipam", cfg.id)
    assert snap.ok and json.loads(snap.data_json)["addresses_active"] == 2
    assert (await db.execute(select(PingHost))).scalars().all() == []


async def test_the_old_settings_routes_and_job_are_gone():
    from main import app

    paths = {getattr(r, "path", "") for r in app.routes}
    assert not {"/settings/phpipam/save", "/settings/phpipam/sync"} & paths
    import routers.settings.general as general
    assert not hasattr(general, "run_phpipam_sync")
