"""One write path for integration results.

Every collection result — today the core scheduler's, with probe-side
integrations also a probe's (``docs/specs/2026-10-11-probe-side-integrations.md``)
— is stored through :func:`ingest`: the snapshot, the cluster-group
primary/standby decision, the bandwidth series and the ``on_snapshot`` hook.

Rule 6 of the spec: a result is accepted only if the ``config_rev`` and the
collector it was **started** with are still the config's current ones. The
caller captures a :class:`CollectStamp` when it starts a collect; ingest
re-reads the config (the caller holds :func:`snapshot_write_lock`) and drops
the result — no snapshot, neither ok nor failed — when the config was edited,
moved to another collector or deleted meanwhile.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from models.integration import COLLECTOR_CORE, COLLECTOR_PROBE, IntegrationConfig
from services import integration_alerts
from services import snapshot as snap_svc

logger = logging.getLogger(__name__)

# Placed in the snapshot row's ``error`` field of a cluster-group standby.
# Visible in the API/UI ("standby for cluster X"); not a real error.
STANDBY_MARKER = "[standby:duplicate-of-primary]"


@dataclass(frozen=True)
class CollectStamp:
    """What a collect was started with: the config's revision and collector."""

    config_rev: int
    collector: str = COLLECTOR_CORE
    probe_id: int | None = None

    @classmethod
    def of(cls, cfg: IntegrationConfig) -> "CollectStamp":
        return cls(
            config_rev=cfg.config_rev if cfg.config_rev is not None else 1,
            collector=cfg.collector or COLLECTOR_CORE,
            probe_id=cfg.probe_id,
        )


class Outcome(str, Enum):
    STORED = "stored"            # ok snapshot (primary), bandwidth, hook
    FAILED = "failed"            # failed snapshot with the collector's error
    STANDBY = "standby"          # health-only snapshot of a cluster-group standby
    DELETED = "deleted"          # config gone meanwhile; nothing written
    STALE_CONFIG_REV = "stale_config_rev"   # config edited meanwhile; nothing written
    NOT_ASSIGNED = "not_assigned"           # collector / probe changed; nothing written

    @property
    def written(self) -> bool:
        return self in (Outcome.STORED, Outcome.FAILED, Outcome.STANDBY)


def check_stamp(cfg: IntegrationConfig | None, stamp: CollectStamp) -> Outcome | None:
    """Why a result started with ``stamp`` must be dropped, or None.

    The revision must match **exactly**: older means the result was collected
    with an old address or old credentials, newer is a rev never issued."""
    if cfg is None:
        return Outcome.DELETED
    current = CollectStamp.of(cfg)
    if current.config_rev != stamp.config_rev:
        return Outcome.STALE_CONFIG_REV
    if current.collector != stamp.collector or current.probe_id != stamp.probe_id:
        return Outcome.NOT_ASSIGNED
    if stamp.collector == COLLECTOR_PROBE and stamp.probe_id is None:
        return Outcome.NOT_ASSIGNED  # "needs a probe": nobody may deliver for it
    return None


# Created per event loop: asyncio primitives bind to the loop they first wait
# on, and the test suite runs every test on a fresh loop.
_loop_locks: dict[int, asyncio.Lock] = {}


def snapshot_write_lock() -> asyncio.Lock:
    """Serialises result writes: they are cheap, some (on_snapshot
    auto-import) touch shared host rows, cluster-group ownership is decided
    in order, and the stamp check must see the config as it is when writing."""
    key = id(asyncio.get_running_loop())
    lock = _loop_locks.get(key)
    if lock is None:
        _loop_locks.clear()  # at most one live loop in production
        lock = _loop_locks[key] = asyncio.Lock()
    return lock


async def _extract_bandwidth(integration_type: str, cfg: IntegrationConfig, data: Any,
                             timestamp: datetime | None) -> None:
    from services.bandwidth import extract_proxmox_bandwidth, extract_unifi_bandwidth

    if integration_type == "proxmox":
        await extract_proxmox_bandwidth(
            cfg.id, data, tenant_id=cfg.tenant_id, source_name=cfg.name, timestamp=timestamp,
        )
    elif integration_type == "unifi":
        await extract_unifi_bandwidth(
            cfg.id, data, tenant_id=cfg.tenant_id, source_name=cfg.name, timestamp=timestamp,
        )


def _proxmox_cluster_group(cfg, data: dict) -> None:
    """Group Proxmox configs of one real cluster, never standalone nodes.

    Members of one cluster report the same cluster name, so one of them
    collects and the others stand by. Every standalone node reports the same
    default name: grouping by it put unrelated nodes on standby, and their
    data and alerts were dropped. A group that earlier versions set that way
    is cleared again.
    """
    from integrations.proxmox import DEFAULT_CLUSTER_NAME

    name = data.get("cluster_name")
    # Data without the flag (an older probe): only a real cluster has a name of its own.
    clustered = data.get("clustered", bool(name) and name != DEFAULT_CLUSTER_NAME)
    if not clustered:
        if cfg.cluster_group == DEFAULT_CLUSTER_NAME:
            cfg.cluster_group = None
            logger.info("Ungrouped %s: a standalone Proxmox node, not a cluster", cfg.name)
        return
    if not cfg.cluster_group and name:
        cfg.cluster_group = str(name)
        logger.info("Auto-grouped proxmox/%s under cluster_group=%s", cfg.name, cfg.cluster_group)


async def ingest(
    db,
    *,
    integration_type: str,
    cfg_id: int,
    stamp: CollectStamp,
    result=None,
    exc: BaseException | None = None,
    instance=None,
    integration_cls=None,
    config: dict | None = None,
    cluster_owners: set[tuple[str, str]] | None = None,
    collected_at: datetime | None = None,
) -> Outcome:
    """Store one collection result. The caller holds :func:`snapshot_write_lock`
    and commits ``db``.

    ``result`` is the collector's ``CollectorResult`` (or ``exc`` the exception
    the collect raised). ``instance`` / ``integration_cls`` + ``config`` give
    the hook its integration object. ``cluster_owners`` carries the
    cluster-group primaries already decided in this pass. ``collected_at`` is
    when the result was collected (a probe's clock, corrected); None = now.
    """
    cfg = await db.get(IntegrationConfig, cfg_id, populate_existing=True)
    rejected = check_stamp(cfg, stamp)
    if rejected is not None:
        logger.info(
            "Integration result dropped [%s/%s]: %s (started with rev %s, %s%s)",
            integration_type, cfg.name if cfg is not None else cfg_id, rejected.value,
            stamp.config_rev, stamp.collector,
            f" {stamp.probe_id}" if stamp.probe_id is not None else "",
        )
        return rejected

    if cluster_owners is None:
        cluster_owners = set()
    collected_by = stamp.probe_id if stamp.collector == COLLECTOR_PROBE else None
    stamp_kw = {"timestamp": collected_at, "collected_by": collected_by,
                "collected_at": collected_at}

    try:
        if exc is not None:
            raise exc
        if not result.success:
            await snap_svc.save(db, integration_type, cfg.id, ok=False, error=result.error,
                                **stamp_kw)
            await _alerting(db, cfg, lambda: integration_alerts.record_failure(db, cfg, result.error, config))
            return Outcome.FAILED

        # Auto-populate cluster_group from cluster_name for Proxmox
        # integrations on the first successful poll.
        if integration_type == "proxmox" and isinstance(result.data, dict):
            _proxmox_cluster_group(cfg, result.data)

        # Primary vs standby for this cluster_group.
        group_key = (integration_type, cfg.cluster_group) if cfg.cluster_group else None
        if group_key is not None and group_key in cluster_owners:
            # Standby: a health-only snapshot, so the health check passes;
            # no data, bandwidth, hooks or alerts.
            await snap_svc.save(db, integration_type, cfg.id, ok=True, error=STANDBY_MARKER,
                                **stamp_kw)
            logger.debug(
                "Standby skip [%s/%s] — primary already wrote group=%s",
                integration_type, cfg.name, cfg.cluster_group,
            )
            await _alerting(db, cfg, lambda: integration_alerts.record_success(db, cfg))
            return Outcome.STANDBY
        if group_key is not None:
            cluster_owners.add(group_key)

        await snap_svc.save(db, integration_type, cfg.id, ok=True, data=result.data, **stamp_kw)
        try:
            await _extract_bandwidth(integration_type, cfg, result.data, collected_at)
        except Exception as bw_exc:
            logger.warning(
                "Bandwidth extraction failed [%s/%s]: %s", integration_type, cfg.name, bw_exc,
            )
        if instance is None and integration_cls is not None:
            try:
                instance = integration_cls(config=config or {})
            except Exception as init_exc:
                logger.error(
                    "Integration init failed [%s/%s]: %s", integration_type, cfg.name, init_exc,
                )
        await _alerting(db, cfg, lambda: integration_alerts.record_success(db, cfg))
        await _alerting(db, cfg, lambda: integration_alerts.evaluate_alerts(db, cfg, instance, result.data))
        # Post-snapshot hook (e.g. auto-import hosts).
        try:
            if instance is not None:
                instance.config_id = cfg.id
                await instance.on_snapshot(result.data, config or {}, db)
        except Exception as hook_exc:
            logger.warning(
                "on_snapshot hook failed [%s/%s]: %s", integration_type, cfg.name, hook_exc,
            )
        return Outcome.STORED
    except Exception as exc2:
        logger.error("Integration collect [%s/%s]: %s", integration_type, cfg.name, exc2)
        error = str(exc2)
        await snap_svc.save(db, integration_type, cfg.id, ok=False, error=error, **stamp_kw)
        await _alerting(db, cfg, lambda: integration_alerts.record_failure(db, cfg, error, config))
        return Outcome.FAILED


async def _alerting(db, cfg: IntegrationConfig, step) -> None:
    """Run one incident step in a savepoint. A failure there must not cost the
    snapshot, but it is an error: alerting that silently stops is the worst
    failure mode. Notifications the step queued go with its savepoint."""
    queued = integration_alerts.pending_count(db)
    try:
        async with db.begin_nested():
            await step()
    except Exception:
        integration_alerts.drop_since(db, queued)
        logger.error("Integration alerting failed [%s/%s]", cfg.type, cfg.name, exc_info=True)
