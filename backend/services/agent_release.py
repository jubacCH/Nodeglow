"""Release signatures of the agent binaries (spec 2026-10-11 rule 4, P2a).

CI (``.github/workflows/agent-build.yml``) signs every agent binary it builds
with the **release key** and commits ``<binary>.sig`` next to the binary in
``backend/static``. The private release key never reaches a Nodeglow server:
the server only *relays* the signature to agents, which verify it against the
release public keys compiled into them (``agent/src/release_keys.rs``). A
server therefore cannot make an agent that requires a release signature run
code CI did not sign.

``<binary>.sig`` (one line of JSON, written by tools/agent-release-key/sign.sh)::

    {"format": "nodeglow-agent-signature-v1", "alg": "ed25519",
     "platform": "linux", "key_id": "<16 hex>", "sha256": "<64 hex>",
     "signature": "<128 hex>"}

The signature is pure Ed25519 over :func:`release_message` — must match
``release_message`` in ``agent/src/updater.rs``.

The server-held key of :mod:`services.agent_signing` stays as the pre-P2a path
for single-tenant installs (agents with a local ``update_public_key``); in
multi-tenant mode agents ignore it and the installers no longer hand it out.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path

log = logging.getLogger(__name__)

SIGNATURE_FORMAT = "nodeglow-agent-signature-v1"
MESSAGE_PREFIX = "nodeglow-agent-binary:v1"

_HEX16 = re.compile(r"^[0-9a-f]{16}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX128 = re.compile(r"^[0-9a-f]{128}$")


def release_message(platform: str, sha256_hex: str) -> bytes:
    """The exact bytes the release key signs for a binary."""
    return f"{MESSAGE_PREFIX}:{platform}:{sha256_hex.lower()}".encode()


def key_id(public_key_raw: bytes) -> str:
    """Key id of a raw 32-byte Ed25519 public key: first 8 bytes of SHA-256, hex."""
    return hashlib.sha256(public_key_raw).hexdigest()[:16]


def signature_path(binary: Path) -> Path:
    return binary.with_name(binary.name + ".sig")


def load_release_signature(binary: Path, platform: str, sha256_hex: str) -> dict | None:
    """``{"key_id", "signature"}`` from ``<binary>.sig``, or None.

    None when there is no signature file (unsigned dev build, the Python
    fallback agent) or when it does not belong to exactly these bytes and this
    platform — a stale or mismatched file is never relayed, so agents fall back
    or refuse instead of failing on a signature that cannot verify.
    """
    path = signature_path(binary)
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("Agent release signature %s is unreadable: %s", path, exc)
        return None
    if not isinstance(doc, dict):
        log.warning("Agent release signature %s is not a JSON object", path)
        return None
    kid = str(doc.get("key_id", "")).lower()
    sig = str(doc.get("signature", "")).lower()
    sha = str(doc.get("sha256", "")).lower()
    if (doc.get("format") != SIGNATURE_FORMAT or doc.get("alg") != "ed25519"
            or not _HEX16.match(kid) or not _HEX128.match(sig) or not _HEX64.match(sha)):
        log.warning("Agent release signature %s has an unknown format", path)
        return None
    if doc.get("platform") != platform:
        log.warning("Agent release signature %s is for platform %r, not %r",
                    path, doc.get("platform"), platform)
        return None
    if sha != sha256_hex.lower():
        log.warning("Agent release signature %s is stale (it signs other bytes)", path)
        return None
    return {"key_id": kid, "signature": sig}


# ── Multi-tenant mode ────────────────────────────────────────────────────────
# Every installation ships the tenancy code (features/tenancy), so its
# presence says nothing. An installation is multi-tenant once it holds a
# second tenant, and stays so: agents latch the flag, and a server that fell
# back would hand new agents a server-held trust anchor again. The latch is
# written to the database (MULTI_TENANT_SETTING) when the second tenant is
# created or first seen, so purging tenants or a restart does not undo it.
MULTI_TENANT_ENV = "NODEGLOW_MULTI_TENANT"
MULTI_TENANT_SETTING = "multi_tenant_since"
# How often every process re-reads the latch (HA peers, a tenant created on
# another node).
MULTI_TENANT_REFRESH_SECONDS = 60

_multi_tenant = False


def multi_tenant_forced() -> bool:
    """``NODEGLOW_MULTI_TENANT=on``: multi-tenant before the second tenant
    exists (a provider setting up). There is no ``off``: the latch only
    tightens."""
    return (os.environ.get(MULTI_TENANT_ENV) or "").strip().lower() in ("on", "1", "true", "yes")


def multi_tenant_mode() -> bool:
    """True when this installation holds, or once held, more than one tenant
    (or ``NODEGLOW_MULTI_TENANT=on``).

    Read from a process-local latch that :func:`refresh_multi_tenant_mode`
    sets from the database (at start, after a tenant is created, and every
    :data:`MULTI_TENANT_REFRESH_SECONDS`). Agents latch this flag, so it is
    deliberately conservative: once true it never turns false in a process.
    """
    return _multi_tenant or multi_tenant_forced()


def latch_multi_tenant_mode() -> None:
    """Set the in-process latch (the caller has stored the setting)."""
    global _multi_tenant
    if not _multi_tenant:
        log.info("Multi-tenant mode is on: agents verify release signatures only, "
                 "SSH deploy (auto) is off")
    _multi_tenant = True


def reset_multi_tenant_mode() -> None:
    """Tests only."""
    global _multi_tenant
    _multi_tenant = False


async def refresh_multi_tenant_mode(db=None) -> bool:
    """Read the latch from the database: the stored setting, or more than one
    tenant (then the setting is written). A failing read keeps the current
    value."""
    if _multi_tenant:
        return True
    if db is None:
        from models import base as _base

        async with _base.AsyncSessionLocal() as session:
            return await refresh_multi_tenant_mode(session)
    from sqlalchemy import func, select

    from models.settings import get_setting
    from models.tenant import Tenant

    try:
        if await get_setting(db, MULTI_TENANT_SETTING, ""):
            latch_multi_tenant_mode()
            return True
        count = int((await db.execute(select(func.count()).select_from(Tenant))).scalar() or 0)
    except Exception as exc:  # noqa: BLE001 — keep the last known value
        log.warning("Could not read the multi-tenant mode from the database: %s", exc)
        return multi_tenant_mode()
    if count > 1:
        # Latch first: a failing write (a peer storing the marker at the
        # same time, a read-only database) must not leave this process
        # single-tenant after it has seen a second tenant.
        latch_multi_tenant_mode()
        try:
            await store_multi_tenant_marker(db)
        except Exception as exc:  # noqa: BLE001 — the latch holds in this process
            log.warning("Could not store the multi-tenant mode in the database: %s", exc)
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
    return multi_tenant_mode()


async def store_multi_tenant_marker(db, *, commit: bool = True) -> None:
    """Store :data:`MULTI_TENANT_SETTING` unless it exists already.

    An ``INSERT … ON CONFLICT DO NOTHING``: two processes (HA peers at
    start, two tenant creations) storing it at the same time do not fail.
    """
    from datetime import datetime, timezone

    from models.settings import Setting

    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:  # pragma: no cover — Nodeglow runs on PostgreSQL
        raise RuntimeError(f"unsupported database dialect {dialect}")
    stmt = insert(Setting).values(
        key=MULTI_TENANT_SETTING,
        value=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        encrypted=False,
    ).on_conflict_do_nothing(index_elements=[Setting.key])
    await db.execute(stmt)
    await (db.commit() if commit else db.flush())


async def run_multi_tenant_refresh() -> None:
    """Background loop of every process (not a scheduler job: HA standbys
    run no jobs but serve agents)."""
    import asyncio

    while not _multi_tenant:
        await asyncio.sleep(MULTI_TENANT_REFRESH_SECONDS)
        await refresh_multi_tenant_mode()
