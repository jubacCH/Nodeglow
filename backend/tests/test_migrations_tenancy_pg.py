"""Tenancy migrations (039–043) against a real PostgreSQL.

The migration chain cannot run on SQLite (revision 022 uses a PostgreSQL
regex), so these tests need a server: set ``NODEGLOW_PG_TEST_URL`` to an
admin DSN, e.g. ``postgresql://postgres@127.0.0.1:5432/postgres``. Each test
creates and drops its own database. Without the variable they are skipped;
the CI migrations job covers ``upgrade head`` + ``alembic check`` regardless.

Covered:
* upgrade from 038 with seeded data: every row lands in tenant 1 / site 1,
  users become members with their role, ids and references survive;
* the schema-level guarantees: a cross-tenant reference is rejected, and
  deleting a probe clears only ``probe_id`` (``SET NULL (probe_id)``);
* downgrade back to 038 restores the old shape with the data intact;
* a fresh install built from the models (``migrate.py``) has the default
  tenant rows and agrees with the migration chain (``alembic check``);
* 042 (settings split): tenant keys move to tenant 1 with their encrypted
  flag, installation keys stay, the dashboard layout becomes every user's;
  the downgrade puts them back;
* 043 (auth binding): memberships for users created after 039, admins
  become operators, audit rows get their tenant's provider, sessions gain
  ``active_tenant_id``; the downgrade refreshes ``users.role``.
* 044 / migrate.py (row-level security, phase 7): a fresh install and an
  upgrade from 043 both end with RLS enabled and forced on every tenant-owned
  table when ``NODEGLOW_RLS=on``; as ``nodeglow_app`` a raw select without
  the tenant setting returns nothing, with it only that tenant, system scope
  everything; composite FKs still reject cross-tenant references; the
  downgrade removes the policies; with the flag off nothing changes; a user
  without CREATEROLE upgrades with a warning; and a subset of the router
  tests runs against PostgreSQL as the app role with RLS on.
* 048 (probe-side integrations P1): existing configs become core-collected
  at rev 1 and keep collecting identically; the collector/probe constraints,
  the composite probe FK and the "needs a probe" state after a probe is
  deleted; the downgrade refuses while a probe collects a config.
* 052 (identity providers): the three tables with the isolation policy and
  RLS, the composite provider references, the installation-wide sign-in
  key, sessions ending with their provider, the widened name columns; the
  downgrade refuses while a long username exists and restores 051's shape.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

ADMIN_URL = os.environ.get("NODEGLOW_PG_TEST_URL", "")
BACKEND = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="NODEGLOW_PG_TEST_URL not set")


def _asyncpg_dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


async def _admin(sql: str) -> None:
    import asyncpg

    conn = await asyncpg.connect(_asyncpg_dsn(ADMIN_URL))
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


@pytest.fixture
def pg_db():
    name = f"ng_tenancy_{uuid.uuid4().hex[:10]}"
    asyncio.run(_admin(f'CREATE DATABASE "{name}"'))
    base = _asyncpg_dsn(ADMIN_URL).rsplit("/", 1)[0]
    yield f"{base}/{name}"
    asyncio.run(_admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def _run(args: list[str], dsn: str, *, timeout: float = 300,
         **env_overrides: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    for key in ("NODEGLOW_RLS", "DATABASE_OWNER_URL",
                "MIGRATION_DATABASE_URL"):
        env.pop(key, None)
    env["DATABASE_URL"] = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    env.setdefault("SECRET_KEY", "test-secret-key-for-pytest")
    env.setdefault("DATA_DIR", str(BACKEND / "tests" / ".test_data"))
    env.update(env_overrides)
    proc = subprocess.run(
        [sys.executable, *args], cwd=BACKEND, env=env,
        capture_output=True, text=True, timeout=timeout,
    )
    assert proc.returncode == 0, f"{args} failed:\n{proc.stdout}\n{proc.stderr}"
    return proc


def _alembic(dsn: str, *args: str, **env_overrides: str) -> subprocess.CompletedProcess:
    return _run(["-m", "alembic", *args], dsn, **env_overrides)


async def _q(dsn: str, sql: str, *params):
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        if sql.lstrip().upper().startswith("SELECT"):
            return await conn.fetch(sql, *params)
        return await conn.execute(sql, *params)
    finally:
        await conn.close()


def q(dsn: str, sql: str, *params):
    return asyncio.run(_q(dsn, sql, *params))


SEED_038 = """
INSERT INTO settings (key, value, encrypted) VALUES ('site_name', 'ACME Monitoring', false);
INSERT INTO settings (key, value, encrypted) VALUES ('notify_enabled', '1', false),
  ('smtp_password', 'gAAAAA-ciphertext', true), ('syslog_port', '5514', false),
  ('dashboard_layout', '[{"id": "hosts", "x": 0, "y": 0, "w": 12, "h": 4}]', false),
  ('_lockout:admin', '[]', false);
INSERT INTO users (id, username, password_hash, role, auth_source, created_at)
  VALUES (1, 'admin', 'x', 'admin', 'local', now()), (2, 'viewer', 'x', 'readonly', 'local', now()),
         (3, 'legacy', 'x', NULL, 'local', now());
INSERT INTO agents (id, name, hostname, token, enabled, is_probe, created_at)
  VALUES (1, 'probe-1', 'Probe01', 'tok-1', true, true, now());
INSERT INTO ping_hosts (id, name, hostname, enabled, check_type, probe_id, created_at)
  VALUES (1, 'router', '10.0.0.1', true, 'icmp', 1, now());
INSERT INTO ping_hosts (id, name, hostname, enabled, check_type, parent_id, created_at)
  VALUES (2, 'switch', '10.0.0.2', true, 'icmp', 1, now());
INSERT INTO incidents (id, rule, title, severity, status, created_at, updated_at)
  VALUES (1, 'host_down', 'router down', 'critical', 'open', now(), now());
INSERT INTO incident_events (incident_id, timestamp, event_type, summary)
  VALUES (1, now(), 'created', 'created');
INSERT INTO log_templates (id, template_hash, template, count) VALUES (1, 'abc', 'x <*>', 3);
INSERT INTO precursor_patterns (template_id, precedes_event) VALUES (1, 'host_down');
INSERT INTO snapshots (entity_type, entity_id, timestamp, ok) VALUES ('proxmox', 1, now(), true);
INSERT INTO discovered_ports (host_id, port) VALUES (1, 22);
INSERT INTO credentials (id, name, type, data_json) VALUES (1, 'snmp', 'snmp_v2c', 'x');
INSERT INTO snmp_host_configs (host_id, credential_id) VALUES (1, 1);
INSERT INTO user_preferences (user_id, dashboard_seen_at) VALUES (1, now());
INSERT INTO audit_logs (timestamp, action) VALUES (now(), 'login');
"""


def _seed(dsn: str) -> None:
    for stmt in filter(None, (s.strip() for s in SEED_038.split(";"))):
        q(dsn, stmt)
    for table in ("users", "agents", "ping_hosts", "incidents", "log_templates", "credentials"):
        q(dsn, f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT MAX(id) FROM {table}))")


def test_upgrade_from_038_with_data(pg_db):
    _alembic(pg_db, "upgrade", "038")
    _seed(pg_db)
    _alembic(pg_db, "upgrade", "head")

    tenant = q(pg_db, "SELECT id, provider_id, name, slug, status FROM tenants")
    assert [tuple(r) for r in tenant] == [(1, 1, "ACME Monitoring", "default", "active")]
    assert [tuple(r) for r in q(pg_db, "SELECT id, tenant_id FROM sites")] == [(1, 1)]
    members = q(pg_db, "SELECT user_id, tenant_id, role FROM tenant_memberships ORDER BY user_id")
    assert [tuple(r) for r in members] == [(1, 1, "admin"), (2, 1, "readonly"), (3, 1, "admin")]

    for table in ("ping_hosts", "agents", "incidents", "incident_events", "log_templates",
                  "precursor_patterns", "snapshots", "discovered_ports", "credentials",
                  "snmp_host_configs", "user_preferences", "audit_logs"):
        assert q(pg_db, f"SELECT DISTINCT tenant_id FROM {table}")[0][0] == 1, table
    hosts = q(pg_db, "SELECT id, parent_id, probe_id, site_id FROM ping_hosts ORDER BY id")
    assert [tuple(r) for r in hosts] == [(1, None, 1, 1), (2, 1, None, 1)]

    # tenant_id has no server default: a row without one is refused.
    with pytest.raises(Exception, match="null value"):
        q(pg_db, "INSERT INTO syslog_views (name, filters_json) VALUES ('v', '{}')")

    # The serial sequences moved past the seeded ids.
    q(pg_db, "INSERT INTO providers (name, slug, created_at) VALUES ('MSP', 'msp', now())")
    q(pg_db, "INSERT INTO tenants (provider_id, name, slug, status, created_at) "
             "VALUES (2, 'Other', 'other', 'active', now())")
    assert q(pg_db, "SELECT id FROM tenants WHERE slug = 'other'")[0][0] == 2

    # Cross-tenant references are impossible at the schema level.
    with pytest.raises(Exception, match="fk_ping_hosts_probe_id"):
        q(pg_db, "INSERT INTO ping_hosts (name, hostname, tenant_id, probe_id) "
                 "VALUES ('b', 'b', 2, 1)")
    with pytest.raises(Exception, match="fk_discovered_ports_host"):
        q(pg_db, "INSERT INTO discovered_ports (tenant_id, host_id, port) VALUES (2, 1, 80)")
    # Hostnames are unique per tenant, not per installation.
    q(pg_db, "INSERT INTO agents (name, hostname, token, tenant_id, is_probe) "
             "VALUES ('p', 'probe01', 'tok-2', 2, false)")
    with pytest.raises(Exception, match="ix_agents_hostname_lower"):
        q(pg_db, "INSERT INTO agents (name, hostname, token, tenant_id, is_probe) "
                 "VALUES ('p', 'PROBE01', 'tok-3', 1, false)")

    # Deleting a probe clears only probe_id; the host stays in its tenant.
    q(pg_db, "DELETE FROM agents WHERE id = 1")
    assert tuple(q(pg_db, "SELECT tenant_id, probe_id FROM ping_hosts WHERE id = 1")[0]) == (1, None)
    # Deleting a host cascades to its tenant-scoped children.
    q(pg_db, "DELETE FROM ping_hosts WHERE id = 2")
    q(pg_db, "DELETE FROM ping_hosts WHERE id = 1")
    assert q(pg_db, "SELECT count(*) FROM discovered_ports")[0][0] == 0
    assert q(pg_db, "SELECT count(*) FROM snmp_host_configs")[0][0] == 0

    _alembic(pg_db, "check")


def test_settings_split_and_auth_binding(pg_db):
    _alembic(pg_db, "upgrade", "038")
    _seed(pg_db)
    _alembic(pg_db, "upgrade", "041")
    # A user created between 039 and 043 (setup wizard, users API, LDAP) got
    # no membership; neither did a session row know its tenant.
    q(pg_db, "INSERT INTO users (id, username, password_hash, role, auth_source, created_at) "
             "VALUES (4, 'late', 'x', 'editor', 'ldap', now())")
    q(pg_db, "INSERT INTO sessions (token, user_id, expires_at) VALUES ('t1', 1, now() + interval '1 day')")
    # ...and a role changed through the users API wrote only users.role.
    q(pg_db, "UPDATE users SET role = 'editor' WHERE id = 3")
    assert q(pg_db, "SELECT role FROM tenant_memberships WHERE user_id = 3")[0][0] == "admin"
    _alembic(pg_db, "upgrade", "head")

    # 042: tenant keys moved (encrypted flag kept), installation keys stayed.
    ts = {r[0]: (r[1], r[2]) for r in q(pg_db, "SELECT key, value, encrypted FROM tenant_settings "
                                             "WHERE tenant_id = 1")}
    assert ts["site_name"] == ("ACME Monitoring", False)
    assert ts["notify_enabled"] == ("1", False)
    assert ts["smtp_password"] == ("gAAAAA-ciphertext", True)
    remaining = {r[0] for r in q(pg_db, "SELECT key FROM settings")}
    assert {"syslog_port", "_lockout:admin"} <= remaining
    assert not remaining & {"site_name", "notify_enabled", "smtp_password", "dashboard_layout"}
    # The layout is now every user's (user 1 already had a preferences row).
    layouts = q(pg_db, "SELECT user_id, dashboard_layout FROM user_preferences ORDER BY user_id")
    assert [r[0] for r in layouts] == [1, 2, 3, 4]
    assert all('"hosts"' in (r[1] or "") for r in layouts)

    # 043: memberships for everybody, admins are operators, audit provider.
    members = q(pg_db, "SELECT user_id, role FROM tenant_memberships ORDER BY user_id")
    # users.role won over the stale 039 copy of user 3.
    assert [tuple(r) for r in members] == [(1, "admin"), (2, "readonly"), (3, "editor"), (4, "editor")]
    ops = q(pg_db, "SELECT id FROM users WHERE is_operator ORDER BY id")
    assert [r[0] for r in ops] == [1]
    assert q(pg_db, "SELECT active_tenant_id FROM sessions")[0][0] is None
    assert [tuple(r) for r in q(pg_db, "SELECT tenant_id, provider_id, acting_via FROM audit_logs")] \
        == [(1, 1, None)]
    # A session pointing at a tenant that goes away loses only the pointer.
    q(pg_db, "INSERT INTO tenants (provider_id, name, slug, status, created_at) "
             "VALUES (1, 'B', 'b', 'active', now())")
    q(pg_db, "UPDATE sessions SET active_tenant_id = 2")
    q(pg_db, "DELETE FROM tenants WHERE id = 2")
    assert q(pg_db, "SELECT active_tenant_id FROM sessions")[0][0] is None
    _alembic(pg_db, "check")

    # Downgrade: the settings come back, users.role reflects the memberships.
    q(pg_db, "UPDATE tenant_memberships SET role = 'readonly' WHERE user_id = 3")
    q(pg_db, "UPDATE users SET role = 'admin' WHERE id = 3")
    _alembic(pg_db, "downgrade", "041")
    back = {r[0]: (r[1], r[2]) for r in q(pg_db, "SELECT key, value, encrypted FROM settings")}
    assert back["site_name"] == ("ACME Monitoring", False)
    assert back["smtp_password"] == ("gAAAAA-ciphertext", True)
    assert '"hosts"' in back["dashboard_layout"][0]
    assert q(pg_db, "SELECT count(*) FROM tenant_settings")[0][0] == 0
    assert q(pg_db, "SELECT role FROM users WHERE id = 3")[0][0] == "readonly"
    cols = {r[0] for r in q(pg_db, "SELECT column_name FROM information_schema.columns "
                                   "WHERE table_name IN ('users', 'sessions', 'audit_logs', 'user_preferences')")}
    assert not cols & {"is_operator", "active_tenant_id", "provider_id", "acting_via", "dashboard_layout"}
    _alembic(pg_db, "upgrade", "head")
    _alembic(pg_db, "check")


RESTORE_SCRIPT = r"""
import asyncio, json, sys
from models.base import AsyncSessionLocal, engine
from services import backup
from services.tenancy import tenant_scope

async def main():
    data = json.loads(sys.argv[1])
    with tenant_scope(1):
        async with AsyncSessionLocal() as db:
            print(json.dumps(await backup.import_backup(db, data)))
    await engine.dispose()

asyncio.run(main())
"""


def test_restoring_a_pre_042_backup_takes_its_settings_and_roles(pg_db):
    """A backup from before the settings split / auth binding: its tenant
    settings land in tenant 1 and replace the current ones; users.role wins
    over memberships (none in the backup) and decides is_operator."""
    import json

    _run(["migrate.py"], pg_db)  # a current installation
    q(pg_db, "INSERT INTO tenant_settings (tenant_id, key, value, encrypted) VALUES "
             "(1, 'site_name', 'Current', false), (1, 'notify_enabled', '1', false)")
    old = {
        "_meta": {"format": "nodeglow-backup", "version": "1.0"},
        "tables": {
            "settings": [{"key": "site_name", "value": "Restored", "encrypted": False},
                         {"key": "syslog_port", "value": "5514", "encrypted": False}],
            "users": [{"id": 1, "username": "root", "password_hash": "x", "role": "admin",
                       "auth_source": "local"},
                      {"id": 2, "username": "eve", "password_hash": "x", "role": "readonly",
                       "auth_source": "local"}],
        },
    }
    _run(["-c", RESTORE_SCRIPT, json.dumps(old)], pg_db)
    ts = {r[0]: r[1] for r in q(pg_db, "SELECT key, value FROM tenant_settings WHERE tenant_id = 1")}
    assert ts == {"site_name": "Restored"}
    assert {r[0] for r in q(pg_db, "SELECT key FROM settings")} >= {"syslog_port"}
    assert q(pg_db, "SELECT count(*) FROM settings WHERE key = 'site_name'")[0][0] == 0
    members = q(pg_db, "SELECT user_id, role FROM tenant_memberships ORDER BY user_id")
    assert [tuple(r) for r in members] == [(1, "admin"), (2, "readonly")]
    assert [r[0] for r in q(pg_db, "SELECT id FROM users WHERE is_operator ORDER BY id")] == [1]


def test_restoring_a_current_backup_keeps_its_memberships(pg_db):
    """TRUNCATE users CASCADE wipes memberships and preferences; a current
    backup brings them back as they were (the membership role wins over
    users.role), and a user without one gets one."""
    import json

    _run(["migrate.py"], pg_db)
    backup = {
        "_meta": {"format": "nodeglow-backup", "version": "1.0"},
        "tables": {
            "settings": [{"key": "syslog_port", "value": "1514", "encrypted": False}],
            "users": [{"id": 1, "username": "root", "password_hash": "x", "role": "admin",
                       "auth_source": "local", "is_operator": True},
                      {"id": 2, "username": "ed", "password_hash": "x", "role": "admin",
                       "auth_source": "local", "is_operator": False},
                      {"id": 3, "username": "new", "password_hash": "x", "role": "readonly",
                       "auth_source": "local", "is_operator": False}],
            "tenant_memberships": [
                {"user_id": 1, "tenant_id": 1, "role": "admin", "created_at": None},
                {"user_id": 2, "tenant_id": 1, "role": "editor", "created_at": None}],
            "tenant_settings": [{"tenant_id": 1, "key": "site_name", "value": "Backup", "encrypted": False}],
            "user_preferences": [{"user_id": 2, "tenant_id": 1, "dashboard_layout": "[]"}],
        },
    }
    # As an export writes them: timestamps are ISO strings.
    for m in backup["tables"]["tenant_memberships"]:
        m["created_at"] = "2026-10-01T12:00:00"
    for u in backup["tables"]["users"]:
        u["created_at"] = "2026-01-01T00:00:00.123456"
    _run(["-c", RESTORE_SCRIPT, json.dumps(backup)], pg_db)
    members = q(pg_db, "SELECT user_id, role FROM tenant_memberships ORDER BY user_id")
    assert [tuple(r) for r in members] == [(1, "admin"), (2, "editor"), (3, "readonly")]
    assert q(pg_db, "SELECT count(*) FROM user_preferences")[0][0] == 1
    assert q(pg_db, "SELECT value FROM tenant_settings WHERE key = 'site_name'")[0][0] == "Backup"


def test_downgrade_to_038_keeps_data(pg_db):
    _alembic(pg_db, "upgrade", "038")
    _seed(pg_db)
    _alembic(pg_db, "upgrade", "head")
    _alembic(pg_db, "downgrade", "038")

    cols = {r[0] for r in q(pg_db, "SELECT column_name FROM information_schema.columns "
                                   "WHERE table_name = 'ping_hosts'")}
    assert "tenant_id" not in cols and "site_id" not in cols
    assert q(pg_db, "SELECT to_regclass('public.tenants')")[0][0] is None
    assert q(pg_db, "SELECT count(*) FROM ping_hosts")[0][0] == 2
    assert q(pg_db, "SELECT count(*) FROM user_preferences")[0][0] == 1
    # ...and back up again.
    _alembic(pg_db, "upgrade", "head")
    _alembic(pg_db, "check")


def test_fresh_install_from_models_matches_chain(pg_db):
    _run(["migrate.py"], pg_db)
    assert [tuple(r) for r in q(pg_db, "SELECT id, provider_id FROM tenants")] == [(1, 1)]
    assert [tuple(r) for r in q(pg_db, "SELECT id, tenant_id FROM sites")] == [(1, 1)]
    q(pg_db, "INSERT INTO providers (name, slug, created_at) VALUES ('MSP', 'msp', now())")
    assert q(pg_db, "SELECT max(id) FROM providers")[0][0] == 2
    _alembic(pg_db, "check")
    # Running it again (the existing-install path) is a no-op.
    _run(["migrate.py"], pg_db)


# ── Row-level security (044, migrate.py) ─────────────────────────────────────

APP_ROLE = "nodeglow_app"
APP_PASSWORD = "app-role-test-password"


def _app_dsn(dsn: str) -> str:
    from sqlalchemy.engine import make_url

    url = make_url(dsn).set(username=APP_ROLE, password=APP_PASSWORD)
    return url.render_as_string(hide_password=False)


def _rls_env(dsn: str, flag: str = "on") -> dict:
    """The split configuration of a new install: migrations as the owner,
    the app as nodeglow_app, RLS on."""
    asyncpg_url = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    return {
        "DATABASE_OWNER_URL": asyncpg_url,
        "DATABASE_URL": _app_dsn(asyncpg_url),
        "NODEGLOW_RLS": flag,
    }


def _live_tenant_tables() -> list[str]:
    from services.tenancy import tenant_tables

    return sorted(t.name for t in tenant_tables())


def _rls_flags(dsn: str) -> dict[str, tuple[bool, bool]]:
    rows = q(dsn, "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c "
                  "JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public' "
                  "WHERE c.relname = ANY($1::text[])", _live_tenant_tables())
    return {r[0]: (r[1], r[2]) for r in rows}


def _policies(dsn: str) -> set[str]:
    return {r[0] for r in q(dsn, "SELECT tablename FROM pg_policies "
                                 "WHERE schemaname = 'public' AND policyname = 'tenant_isolation'")}


def _assert_rls_everywhere(dsn: str) -> None:
    live = _live_tenant_tables()
    flags = _rls_flags(dsn)
    assert sorted(flags) == live
    assert [t for t, f in flags.items() if f != (True, True)] == []
    assert _policies(dsn) == set(live)
    role = q(dsn, "SELECT rolsuper, rolbypassrls, rolcanlogin FROM pg_roles WHERE rolname = $1", APP_ROLE)
    assert tuple(role[0]) == (False, False, True)
    owned = q(dsn, "SELECT count(*) FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
                   "WHERE r.rolname = $1", APP_ROLE)
    assert owned[0][0] == 0


async def _aq_app(dsn: str, sql: str, *params, tenant=None, system=False):
    import asyncpg

    conn = await asyncpg.connect(_app_dsn(dsn))
    try:
        async with conn.transaction():
            if tenant is not None:
                await conn.execute("SELECT set_config('nodeglow.tenant_id', $1, true)", str(tenant))
            if system:
                await conn.execute("SELECT set_config('nodeglow.system', 'on', true)")
            if sql.lstrip().upper().startswith("SELECT"):
                return await conn.fetch(sql, *params)
            return await conn.execute(sql, *params)
    finally:
        await conn.close()


def q_app(dsn: str, sql: str, *params, tenant=None, system=False):
    return asyncio.run(_aq_app(dsn, sql, *params, tenant=tenant, system=system))


SEED_TWO_TENANTS = """
INSERT INTO tenants (id, provider_id, name, slug, status, created_at) VALUES (2, 1, 'B', 'b', 'active', now());
INSERT INTO sites (id, tenant_id, name, created_at) VALUES (2, 2, 'B', now());
INSERT INTO agents (id, tenant_id, name, hostname, token, enabled, is_probe, created_at)
  VALUES (21, 1, 'probe-a', 'probe-a', 'tok-a', true, true, now());
INSERT INTO ping_hosts (id, tenant_id, name, hostname, enabled, check_type, created_at)
  VALUES (21, 1, 'host-a', '10.0.0.1', true, 'icmp', now()),
         (22, 2, 'CANARY-B', '10.0.0.1', true, 'icmp', now());
"""


def _seed_two_tenants(dsn: str) -> None:
    for stmt in filter(None, (s.strip() for s in SEED_TWO_TENANTS.split(";"))):
        q(dsn, stmt)  # as the superuser, who bypasses RLS


def _assert_isolation(dsn: str) -> None:
    """Raw SQL as nodeglow_app: the policies decide, whatever the SQL says."""
    _seed_two_tenants(dsn)

    # No setting: nothing to read, nothing to change.
    assert q_app(dsn, "SELECT count(*) FROM ping_hosts")[0][0] == 0
    assert q_app(dsn, "UPDATE ping_hosts SET name = 'x'") == "UPDATE 0"
    assert q_app(dsn, "DELETE FROM ping_hosts") == "DELETE 0"
    # Global tables are not affected.
    assert q_app(dsn, "SELECT count(*) FROM tenants")[0][0] == 2
    # One tenant: only its rows, even when the SQL asks for the other's.
    names = {r[0] for r in q_app(dsn, "SELECT name FROM ping_hosts", tenant=1)}
    assert "host-a" in names and "CANARY-B" not in names
    assert q_app(dsn, "SELECT count(*) FROM ping_hosts WHERE tenant_id = 2", tenant=1)[0][0] == 0
    assert q_app(dsn, "UPDATE ping_hosts SET name = 'x' WHERE id = 22", tenant=1) == "UPDATE 0"
    # System scope: everything.
    total = q(dsn, "SELECT count(*) FROM ping_hosts")[0][0]
    assert q_app(dsn, "SELECT count(*) FROM ping_hosts", system=True)[0][0] == total
    # WITH CHECK: a row for another tenant cannot be written, nor moved there.
    with pytest.raises(Exception, match="row-level security"):
        q_app(dsn, "INSERT INTO ping_hosts (tenant_id, name, hostname, enabled, check_type, created_at) "
                   "VALUES (2, 'sneaky', 'x', true, 'icmp', now())", tenant=1)
    with pytest.raises(Exception, match="row-level security"):
        q_app(dsn, "UPDATE ping_hosts SET tenant_id = 2 WHERE id = 21", tenant=1)
    with pytest.raises(Exception, match="row-level security"):
        q_app(dsn, "INSERT INTO ping_hosts (tenant_id, name, hostname, enabled, check_type, created_at) "
                   "VALUES (1, 'nobody', 'x', true, 'icmp', now())")
    # Composite FKs still reject a cross-tenant reference, even in system scope.
    with pytest.raises(Exception, match="fk_ping_hosts_probe_id"):
        q_app(dsn, "INSERT INTO ping_hosts (tenant_id, name, hostname, enabled, check_type, probe_id, "
                   "created_at) VALUES (2, 'b', 'b', true, 'icmp', 21, now())", system=True)
    # The app role owns nothing: no TRUNCATE (it bypasses RLS), no switching RLS off.
    with pytest.raises(Exception, match="permission denied"):
        q_app(dsn, "TRUNCATE ping_hosts", system=True)
    with pytest.raises(Exception, match="must be owner"):
        q_app(dsn, "ALTER TABLE ping_hosts DISABLE ROW LEVEL SECURITY", system=True)
    # Nor write the schema revision.
    with pytest.raises(Exception, match="permission denied"):
        q_app(dsn, "UPDATE alembic_version SET version_num = '001'", system=True)


def test_fresh_install_with_rls(pg_db):
    env = _rls_env(pg_db)
    proc = _run(["migrate.py"], pg_db, **env)
    assert "row-level security enabled and forced" in proc.stdout + proc.stderr
    _assert_rls_everywhere(pg_db)
    _assert_isolation(pg_db)
    _alembic(pg_db, "check", **env)

    # Again (every start): nothing to change, still everywhere.
    _run(["migrate.py"], pg_db, **env)
    _assert_rls_everywhere(pg_db)

    # Switching the flag off at the next start turns RLS off again (the
    # policies stay); the app then reads without settings, as before.
    _run(["migrate.py"], pg_db, **_rls_env(pg_db, flag="off"))
    assert set(_rls_flags(pg_db).values()) == {(False, False)}
    assert _policies(pg_db) == set(_live_tenant_tables())
    assert q_app(pg_db, "SELECT count(*) FROM ping_hosts")[0][0] == 2


def test_upgrade_from_043_with_rls_and_downgrade(pg_db):
    _alembic(pg_db, "upgrade", "038")
    _seed(pg_db)
    _alembic(pg_db, "upgrade", "043")
    env = _rls_env(pg_db)
    _alembic(pg_db, "upgrade", "head", **env)
    _assert_rls_everywhere(pg_db)
    # The seeded rows are tenant 1's.
    assert q_app(pg_db, "SELECT count(*) FROM ping_hosts", tenant=1)[0][0] == 2
    assert q_app(pg_db, "SELECT count(*) FROM incident_events", tenant=1)[0][0] == 1
    assert q_app(pg_db, "SELECT count(*) FROM incident_events")[0][0] == 0
    _alembic(pg_db, "check", **env)

    # Downgrade: policies gone, RLS off; roles and grants stay, so an app
    # already running as nodeglow_app keeps working (without RLS).
    _alembic(pg_db, "downgrade", "043", **env)
    assert _policies(pg_db) == set()
    assert set(_rls_flags(pg_db).values()) == {(False, False)}
    assert q_app(pg_db, "SELECT count(*) FROM ping_hosts")[0][0] == 2

    _alembic(pg_db, "upgrade", "head", **env)
    _assert_rls_everywhere(pg_db)
    _assert_isolation(pg_db)


def test_existing_single_user_install_is_unchanged(pg_db):
    """Every install before phase 7: one DATABASE_URL (the owner, here a
    superuser like the Compose stack's POSTGRES_USER), no NODEGLOW_RLS."""
    _alembic(pg_db, "upgrade", "038")
    _seed(pg_db)
    _alembic(pg_db, "upgrade", "head")
    _run(["migrate.py"], pg_db)
    # Prepared, not switched on.
    assert set(_rls_flags(pg_db).values()) == {(False, False)}
    assert _policies(pg_db) == set(_live_tenant_tables())
    privileged = q(pg_db, "SELECT has_table_privilege($1, 'ping_hosts', 'SELECT')", APP_ROLE)
    assert privileged[0][0] is True
    # The single user reads everything without any setting, as before.
    assert q(pg_db, "SELECT count(*) FROM ping_hosts")[0][0] == 2
    _alembic(pg_db, "check")


LIMITED_SCRIPT = r"""
import asyncio, json
from models.base import create_owner_engine
from services import pg_rls

# A role name that cannot exist yet: CREATE ROLE is what must fail here.
pg_rls.APP_ROLE = "nodeglow_app_never_created"

async def main():
    engine = create_owner_engine()
    async with engine.begin() as conn:
        report = await conn.run_sync(lambda c: pg_rls.apply(
            c, ["ping_hosts", "incidents"], enabled=True, login=None))
    await engine.dispose()
    print(json.dumps({"app_role": report.app_role, "warnings": report.warnings,
                      "tables": report.tables}))

asyncio.run(main())
"""


def test_without_createrole_the_upgrade_warns_instead_of_failing(pg_db):
    """Managed PostgreSQL: the owner may not create roles. The setup logs
    it and goes on; the policies are created regardless."""
    import json

    from sqlalchemy.engine import make_url

    _run(["migrate.py"], pg_db)
    owner = f"ng_limited_{uuid.uuid4().hex[:6]}"
    q(pg_db, f"CREATE ROLE {owner} LOGIN PASSWORD 'limited' NOCREATEROLE NOSUPERUSER")
    try:
        for table in ("ping_hosts", "incidents"):
            q(pg_db, f"ALTER TABLE {table} OWNER TO {owner}")
        q(pg_db, f"GRANT USAGE ON SCHEMA public TO {owner}")
        limited = make_url(pg_db).set(username=owner, password="limited") \
            .render_as_string(hide_password=False)
        proc = _run(["-c", LIMITED_SCRIPT], limited)
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        assert report["app_role"] is False
        assert any("cannot create role" in w for w in report["warnings"]), report
        assert report["tables"] == ["ping_hosts", "incidents"]
        flags = _rls_flags(pg_db)
        assert flags["ping_hosts"] == (True, True) and flags["incidents"] == (True, True)
        assert {"ping_hosts", "incidents"} <= _policies(pg_db)
    finally:
        for table in ("ping_hosts", "incidents"):
            q(pg_db, f"ALTER TABLE {table} OWNER TO CURRENT_USER")
        q(pg_db, f"DROP OWNED BY {owner}")
        q(pg_db, f"DROP ROLE {owner}")


GUC_SCRIPT = r"""
import asyncio, json
from sqlalchemy import select, text
from models import AsyncSessionLocal, PingHost, engine
from services.tenancy import system_scope, tenant_scope

COUNT = text("SELECT count(*) FROM ping_hosts")

async def main():
    out = {}
    async with AsyncSessionLocal() as db:
        out["none"] = (await db.execute(COUNT)).scalar()
        with tenant_scope(1):
            out["t1"] = (await db.execute(COUNT)).scalar()
            # One transaction, several contexts: a lookup in system scope,
            # then on in the tenant.
            with system_scope("test: look across tenants"):
                out["system"] = (await db.execute(COUNT)).scalar()
            out["t1_again"] = (await db.execute(COUNT)).scalar()
            async with db.begin_nested() as sp:
                with tenant_scope(2):
                    out["t2_in_savepoint"] = (await db.execute(COUNT)).scalar()
                await sp.rollback()
            out["t1_after_savepoint"] = (await db.execute(COUNT)).scalar()
            db.add(PingHost(name="via-orm", hostname="10.9.9.9"))
            await db.commit()
            out["t1_orm"] = sorted(h.name for h in (await db.execute(select(PingHost))).scalars())
        out["none_after"] = (await db.execute(COUNT)).scalar()
    # A new transaction on a pooled connection starts clean again.
    async with AsyncSessionLocal() as db:
        out["fresh"] = (await db.execute(COUNT)).scalar()
    await engine.dispose()
    print(json.dumps(out))

asyncio.run(main())
"""


def test_app_sets_the_tenant_per_transaction(pg_db):
    import json

    env = _rls_env(pg_db)
    _run(["migrate.py"], pg_db, **env)
    _seed_two_tenants(pg_db)
    proc = _run(["-c", GUC_SCRIPT], pg_db, **env)
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {
        "none": 0, "t1": 1, "system": 2, "t1_again": 1, "t2_in_savepoint": 1,
        "t1_after_savepoint": 1, "t1_orm": ["host-a", "via-orm"], "none_after": 0, "fresh": 0,
    }


def test_047_probe_syslog_relay_up_and_down(pg_db):
    _alembic(pg_db, "upgrade", "044")
    q(pg_db, "INSERT INTO agents (name, hostname, token, enabled, is_probe, tenant_id, site_id, "
             "created_at) VALUES ('probe', 'probe', 'tok-047', true, true, 1, 1, now())")
    _alembic(pg_db, "upgrade", "047")
    rows = q(pg_db, "SELECT syslog_relay_enabled, syslog_relay_port, syslog_relay_status FROM agents")
    assert [tuple(r) for r in rows] == [(False, None, None)]
    q(pg_db, "UPDATE agents SET syslog_relay_enabled = true, syslog_relay_port = 5514")
    _alembic(pg_db, "downgrade", "044")
    cols = {r["column_name"] for r in q(
        pg_db, "SELECT column_name FROM information_schema.columns WHERE table_name = 'agents'")}
    assert not cols & {"syslog_relay_enabled", "syslog_relay_port", "syslog_relay_status"}
    assert [r["name"] for r in q(pg_db, "SELECT name FROM agents")] == ["probe"]
    _alembic(pg_db, "upgrade", "head")


# Seeds integration configs the way the app stored them at revision 047:
# encrypted with each tenant's key, through the app (as nodeglow_app, RLS on).
SEED_047_CONFIGS = r"""
import asyncio, json
from sqlalchemy import text
from models import AsyncSessionLocal, engine
from services import tenant_keys
from services.tenancy import tenant_scope

INSERT = text("INSERT INTO integration_configs (tenant_id, type, name, config_json, enabled, "
              "created_at) VALUES (:t, 'pgfake', :n, :c, true, now() - interval '1 day')")

async def main():
    for tid, host in ((1, "https://192.0.2.10:8006"), (2, "https://198.51.100.10:8006")):
        async with AsyncSessionLocal() as db:
            with tenant_scope(tid):
                ct = await tenant_keys.encrypt_secret(
                    db, json.dumps({"host": host, "token_secret": f"secret-{tid}"}), tenant_id=tid)
                await db.execute(INSERT, {"t": tid, "n": f"cfg-{tid}", "c": ct})
                await db.commit()
    await engine.dispose()

asyncio.run(main())
"""

# One core integration pass of the real scheduler over both tenants, with a
# fake integration type standing in for the network.
COLLECT_048 = r"""
import asyncio, json
from unittest.mock import AsyncMock, patch
from integrations._base import BaseIntegration, CollectorResult
from models import engine
from services import tenancy
import scheduler

seen = []

class PgFake(BaseIntegration):
    name = "pgfake"
    display_name = "pg"
    description = "pg"

    async def collect(self):
        seen.append(self.config["host"])
        return CollectorResult(success=True, data={"host": self.config["host"],
                                                   "secret": self.config["token_secret"]})

async def main():
    backend_cls = type(tenancy.backend())
    with patch("integrations.get_registry", return_value={"pgfake": PgFake}), \
            patch.object(backend_cls, "active_tenant_ids", new=AsyncMock(return_value=[1, 2])):
        await scheduler.run_integration_checks()
    await engine.dispose()
    print(json.dumps(sorted(seen)))

asyncio.run(main())
"""


def test_048_probe_integrations_existing_configs_keep_collecting(pg_db):
    """048 on a populated 047 database with RLS on: existing configs become
    collector 'core', rev 1, no probe; the constraints hold (a probe only for
    a probe collector, never another tenant's probe); deleting a probe
    leaves its configs at 'probe' with probe_id NULL; and the core keeps
    collecting exactly the existing configs — same decrypted config, same
    snapshot shape (no collected_by / collected_at) — and none of a probe's."""
    import json

    env = _rls_env(pg_db)
    _alembic(pg_db, "upgrade", "047", **env)
    _seed_two_tenants(pg_db)
    _run(["-c", SEED_047_CONFIGS], pg_db, **env)
    q(pg_db, "INSERT INTO snapshots (tenant_id, entity_type, entity_id, timestamp, ok, data_json) "
             "SELECT tenant_id, 'pgfake', id, now() - interval '1 hour', true, '{}' "
             "FROM integration_configs")

    _alembic(pg_db, "upgrade", "048", **env)

    rows = q(pg_db, "SELECT tenant_id, collector, probe_id, config_rev FROM integration_configs "
                    "ORDER BY tenant_id")
    assert [tuple(r) for r in rows] == [(1, "core", None, 1), (2, "core", None, 1)]
    assert [tuple(r) for r in q(pg_db, "SELECT collected_by, collected_at FROM snapshots")] == \
        [(None, None), (None, None)]

    # Constraints.
    with pytest.raises(Exception, match="ck_integration_configs_probe_collector"):
        q(pg_db, "UPDATE integration_configs SET probe_id = 21 WHERE tenant_id = 1")
    with pytest.raises(Exception, match="ck_integration_configs_collector"):
        q(pg_db, "UPDATE integration_configs SET collector = 'edge' WHERE tenant_id = 1")
    with pytest.raises(Exception, match="fk_integration_configs_probe_id"):
        # Probe 21 belongs to tenant 1.
        q(pg_db, "UPDATE integration_configs SET collector = 'probe', probe_id = 21 "
                 "WHERE tenant_id = 2")
    # A probe config (never decryptable: the core must not even try) and one
    # whose probe gets deleted.
    q(pg_db, "INSERT INTO agents (id, tenant_id, name, hostname, token, enabled, is_probe, "
             "created_at) VALUES (22, 1, 'probe-gone', 'probe-gone', 'tok-gone', true, true, now())")
    q(pg_db, "INSERT INTO integration_configs (tenant_id, type, name, config_json, enabled, "
             "collector, probe_id, config_rev) VALUES "
             "(1, 'pgfake', 'on-probe', 'not-a-ciphertext', true, 'probe', 21, 2), "
             "(1, 'pgfake', 'probe-deleted', 'not-a-ciphertext', true, 'probe', 22, 2)")
    q(pg_db, "DELETE FROM agents WHERE id = 22")
    assert [tuple(r) for r in q(
        pg_db, "SELECT collector, probe_id FROM integration_configs WHERE name = 'probe-deleted'")] \
        == [("probe", None)]

    proc = _run(["-c", COLLECT_048], pg_db, **env)
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == [
        "https://192.0.2.10:8006", "https://198.51.100.10:8006"]
    fresh = q(pg_db, "SELECT c.name, s.tenant_id, s.ok, s.error, s.data_json, s.collected_by, "
                     "s.collected_at FROM snapshots s JOIN integration_configs c "
                     "ON c.id = s.entity_id AND c.tenant_id = s.tenant_id "
                     "WHERE s.timestamp > now() - interval '5 minutes' ORDER BY c.name")
    assert [(r[0], r[1], r[2], r[3], json.loads(r[4]), r[5], r[6]) for r in fresh] == [
        ("cfg-1", 1, True, None, {"host": "https://192.0.2.10:8006", "secret": "secret-1"},
         None, None),
        ("cfg-2", 2, True, None, {"host": "https://198.51.100.10:8006", "secret": "secret-2"},
         None, None),
    ]

    # Down: refused while a probe collects a config; fine once all are core.
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "047"], cwd=BACKEND,
        env={**os.environ, "SECRET_KEY": "test-secret-key-for-pytest",
             "DATA_DIR": str(BACKEND / "tests" / ".test_data"), **env},
        capture_output=True, text=True, timeout=300)
    assert proc.returncode != 0 and "collected by a probe" in proc.stderr, proc.stderr[-2000:]
    q(pg_db, "UPDATE integration_configs SET collector = 'core', probe_id = NULL")
    _alembic(pg_db, "downgrade", "047", **env)
    cols = {r[0] for r in q(pg_db, "SELECT column_name FROM information_schema.columns "
                                   "WHERE table_name IN ('integration_configs', 'snapshots')")}
    assert not cols & {"collector", "probe_id", "config_rev", "collected_by", "collected_at"}
    assert q(pg_db, "SELECT count(*) FROM integration_configs")[0][0] == 4
    _alembic(pg_db, "upgrade", "head", **env)
    _alembic(pg_db, "check", **env)


# Router tests that run unchanged against PostgreSQL as nodeglow_app with RLS
# on (tests/test_routers/conftest.py, "PostgreSQL mode").
ROUTER_TESTS_ON_PG = [
    "tests/test_routers/test_tenant_isolation_smoke.py",
    "tests/test_routers/test_tenant_auth_binding.py",
    "tests/test_routers/test_smoke.py",
    "tests/test_routers/test_tenancy_review_fixes.py",
    "tests/test_routers/test_api_v1.py",
    "tests/test_routers/test_dashboard_v2.py",
    # Agent reinstall (055): a bound token spends itself with a conditional
    # update and never reaches another tenant's agent, under RLS too.
    "tests/test_routers/test_agent_reinstall.py",
    # Agent deploy over SSH (056): host keys and deploy jobs per tenant, the
    # background task writing its results under the tenant scope, with RLS.
    "tests/test_routers/test_agent_ssh_deploy.py",
    # Agent deploy through a probe (057): commands and probe host keys per
    # tenant, the heartbeat delivering and answering them, under RLS.
    "tests/test_routers/test_probe_commands.py",
    "tests/test_routers/test_probe_deploy.py",
    # The phase-8 isolation walk (every route, session / API key / header,
    # reference check, walk with AI on) as nodeglow_app with RLS on.
    "tests/test_routers/test_tenant_isolation.py",
    # System status (#341): the database figures and largest tables are
    # PostgreSQL-only SQL that the SQLite suite cannot run.
    "tests/test_routers/test_system_status_ping_stats.py",
    # Phase 9: lifecycle incl. the RLS check for the second tenant,
    # support access, and the purge of every tenant-owned table under RLS.
    "tests/test_features/test_tenancy_lifecycle.py",
    "tests/test_features/test_tenancy_support.py",
    "tests/test_features/test_tenancy_purge.py",
    # Phase 9 hardening: shared identities, installation AI keys, support
    # access without IAM, default tenant plan, fail-closed retention cap.
    "tests/test_features/test_tenancy_hardening.py",
    # Single sign-on administration (052): providers of another tenant are
    # invisible under RLS too, secrets under the tenant key, delete cascade.
    "tests/test_features/test_sso_admin.py",
    # Single sign-on test sign-in (053): flow rows of another tenant are
    # invisible, the callback finds its flow before any tenant is known.
    "tests/test_features/test_sso_flow.py",
    # Phase 10: probe syslog relay (a probe of A never writes into B, site
    # scoping) with the composite site FKs and RLS of a real database.
    "tests/test_routers/test_probe_syslog_relay_api.py",
]


def test_045_lifecycle_columns_and_support_grants(pg_db):
    """045: tenant lifecycle columns and support_grants (tenant-owned, with
    the isolation policy and RLS like every tenant table); down and up."""
    env = _rls_env(pg_db)
    _alembic(pg_db, "upgrade", "044", **env)
    _alembic(pg_db, "upgrade", "045", **env)
    cols = {r[0] for r in q(pg_db, "SELECT column_name FROM information_schema.columns "
                                   "WHERE table_name = 'tenants'")}
    assert {"suspended_at", "delete_after", "deletion_requested_at", "deletion_requested_by",
            "purge_started_at", "purge_state"} <= cols
    assert "support_grants" in _policies(pg_db)
    assert _rls_flags(pg_db)["support_grants"] == (True, True)
    q(pg_db, "INSERT INTO tenants (id, provider_id, name, slug, status, created_at) "
             "VALUES (2, 1, 'B', 'b', 'active', now())")
    q(pg_db, "INSERT INTO support_grants (tenant_id, role, reason, created_at, expires_at) "
             "VALUES (2, 'readonly', 'ticket', now(), now() + interval '1 hour')")
    assert q_app(pg_db, "SELECT count(*) FROM support_grants", tenant=1)[0][0] == 0
    assert q_app(pg_db, "SELECT count(*) FROM support_grants", tenant=2)[0][0] == 1
    _alembic(pg_db, "downgrade", "044", **env)
    assert "support_grants" not in _policies(pg_db)
    assert not q(pg_db, "SELECT 1 FROM information_schema.tables WHERE table_name = 'support_grants'")
    assert "delete_after" not in {r[0] for r in q(
        pg_db, "SELECT column_name FROM information_schema.columns WHERE table_name = 'tenants'")}
    _alembic(pg_db, "upgrade", "head", **env)
    _alembic(pg_db, "check", **env)


def test_router_tests_against_postgres_with_rls(pg_db):
    _run(["migrate.py"], pg_db, **_rls_env(pg_db))
    template = pg_db.rsplit("/", 1)[1]
    proc = _run(
        ["-m", "pytest", "-q", "-p", "no:cacheprovider", *ROUTER_TESTS_ON_PG], pg_db,
        # Twelve suites incl. the full isolation walk: ~6 min on a laptop.
        timeout=1200,
        NODEGLOW_RLS="on",
        # The app's global engine stays on SQLite: a connection to the
        # template would block copying it.
        DATABASE_URL="sqlite+aiosqlite:///:memory:",
        NODEGLOW_TEST_PG_TEMPLATE=template,
        NODEGLOW_TEST_PG_ADMIN_URL=ADMIN_URL,
        NODEGLOW_TEST_PG_APP_URL=_app_dsn(pg_db),
    )
    assert " passed" in proc.stdout and " failed" not in proc.stdout, proc.stdout[-3000:]


RESTORE_TWO_USERS_SCRIPT = r"""
import asyncio, json, secrets
from datetime import datetime
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient

from models import AsyncSessionLocal, engine
from models.api_key import ApiKey
from routers.api_v1 import _hash_key
from services.tenancy import tenant_scope

async def main():
    raw = "ng_" + secrets.token_hex(16)
    with tenant_scope(1):
        async with AsyncSessionLocal() as db:
            # last_used now: the auth path writes nothing and does not commit,
            # so its transaction (locks on api_keys/tenants) stays open.
            db.add(ApiKey(name="ops", key_hash=_hash_key(raw), prefix=raw[:8], role="admin",
                          enabled=True, hash_algo="hmac", last_used=datetime.utcnow()))
            await db.commit()
    with patch("main.start_scheduler", new_callable=AsyncMock), patch("main.stop_scheduler"):
        from main import app
        headers = {"X-API-Key": raw}
        out = []
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/api/v1/backup", json={"passphrase": "p" * 16}, headers=headers)
            assert r.status_code == 200, r.text
            envelope = r.json()
            for _ in range(2):
                r = await asyncio.wait_for(c.post(
                    "/api/v1/backup/restore", json={"backup": envelope, "passphrase": "p" * 16},
                    headers=headers), timeout=90)
                out.append([r.status_code, r.json().get("total_rows")])
    await engine.dispose()
    print(json.dumps(out))

asyncio.run(main())
"""


def test_api_key_restore_twice_with_two_users_and_rls(pg_db):
    """The restore's raw part runs on the owner connection. The request's
    own transaction (API-key lookup) must not block it: it hung forever on
    TRUNCATE api_keys before the request session was committed first."""
    import json

    env = _rls_env(pg_db)
    _run(["migrate.py"], pg_db, **env)
    _seed_two_tenants(pg_db)
    q(pg_db, "INSERT INTO settings (key, value, encrypted) VALUES ('setup_complete', 'true', false)")
    proc = _run(["-c", RESTORE_TWO_USERS_SCRIPT], pg_db, **env)
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert [status for status, _ in out] == [200, 200], out
    assert all(rows and rows > 0 for _, rows in out)
    # The key and tenant B's host survived both restores (whole database).
    assert q(pg_db, "SELECT count(*) FROM api_keys")[0][0] == 1
    assert q(pg_db, "SELECT count(*) FROM ping_hosts WHERE name = 'CANARY-B'")[0][0] == 1


def test_update_step_never_switches_rls_on(pg_db):
    """The updater migrates while the old backend (maybe still NODEGLOW_RLS
    off) keeps serving: its migrate step must not enable RLS — the new
    backend's own start does. Keeping it on where it already is, is fine."""
    env = _rls_env(pg_db)
    _run(["migrate.py"], pg_db, **_rls_env(pg_db, flag="off"))
    _run(["migrate.py"], pg_db, NODEGLOW_RLS_DEFER_ENABLE="1", **env)
    assert set(_rls_flags(pg_db).values()) == {(False, False)}
    _run(["migrate.py"], pg_db, **env)  # the new backend's entrypoint
    _assert_rls_everywhere(pg_db)
    _run(["migrate.py"], pg_db, NODEGLOW_RLS_DEFER_ENABLE="1", **env)
    _assert_rls_everywhere(pg_db)


def test_app_role_cannot_create_objects_in_public(pg_db):
    """PostgreSQL < 15 (or upgraded clusters) grant CREATE on public to
    PUBLIC; the setup takes it away so the app role cannot plant objects
    the owner would resolve."""
    q(pg_db, "GRANT CREATE ON SCHEMA public TO PUBLIC")
    _run(["migrate.py"], pg_db, **_rls_env(pg_db))
    assert q(pg_db, "SELECT has_schema_privilege($1, 'public', 'CREATE')", APP_ROLE)[0][0] is False
    with pytest.raises(Exception, match="permission denied"):
        q_app(pg_db, "CREATE TABLE public.planted (x int)")
    # The owner still can (later migrations create tables).
    q(pg_db, "CREATE TABLE public.owner_made (x int)")


def test_app_role_cannot_change_the_audit_log(pg_db):
    """The app adds audit entries and reads them; it cannot rewrite history.

    A compromised backend (or an admin with SQL through it) could otherwise
    delete the trace of what it did. The owner still can: the tenant purge
    and a backup restore go over the owner connection.
    """
    _run(["migrate.py"], pg_db, **_rls_env(pg_db))
    q_app(pg_db, "INSERT INTO audit_logs (tenant_id, timestamp, action) VALUES (1, now(), 'test.entry')",
          tenant=1)
    assert q_app(pg_db, "SELECT count(*) FROM audit_logs WHERE action = 'test.entry'", tenant=1)[0][0] == 1
    for statement in ("UPDATE audit_logs SET action = 'rewritten'",
                      "DELETE FROM audit_logs",
                      "TRUNCATE audit_logs"):
        with pytest.raises(Exception, match="permission denied"):
            q_app(pg_db, statement, system=True)
    # A second start repeats the blanket grant and takes it back again.
    _run(["migrate.py"], pg_db, **_rls_env(pg_db))
    with pytest.raises(Exception, match="permission denied"):
        q_app(pg_db, "DELETE FROM audit_logs", system=True)
    q(pg_db, "DELETE FROM audit_logs WHERE action = 'test.entry'")
    assert q(pg_db, "SELECT count(*) FROM audit_logs WHERE action = 'test.entry'")[0][0] == 0



WIDENED_052 = (("users", "username"), ("audit_logs", "username"), ("api_keys", "created_by"),
               ("agent_install_tokens", "created_by"), ("support_grants", "granted_by_name"),
               ("support_grants", "revoked_by_name"), ("incidents", "acknowledged_by"),
               ("incidents", "feedback_by"))


def _widths(dsn: str) -> dict[tuple[str, str], int]:
    rows = q(dsn, "SELECT table_name, column_name, character_maximum_length "
                  "FROM information_schema.columns WHERE table_schema = 'public'")
    return {(r[0], r[1]): r[2] for r in rows if (r[0], r[1]) in WIDENED_052}


def test_052_identity_providers_up_and_down(pg_db):
    import asyncpg

    env = _rls_env(pg_db)
    _alembic(pg_db, "upgrade", "051", **env)
    q(pg_db, "INSERT INTO tenants (id, provider_id, name, slug, status, created_at) "
             "VALUES (2, 1, 'B', 'b', 'active', now())")
    q(pg_db, "INSERT INTO users (id, username, password_hash, role, auth_source, created_at, "
             "is_operator) VALUES (1, 'admin', 'x', 'admin', 'local', now(), false), "
             "(3, 'legacy#3', 'x', 'readonly', 'local', now(), false)")
    proc = _alembic(pg_db, "upgrade", "052", **env)
    # A local name of the shape now reserved for single sign-on is reported.
    assert "legacy#3" in proc.stdout + proc.stderr
    q(pg_db, "DELETE FROM users WHERE id = 3")

    tables = ("identity_providers", "user_identities", "sso_flows")
    assert set(tables) <= _policies(pg_db)
    assert all(_rls_flags(pg_db)[t] == (True, True) for t in tables)
    assert set(_widths(pg_db).values()) == {255}

    provider = ("INSERT INTO identity_providers (id, tenant_id, type, name, login_key, enabled, "
                "issuer, client_id, scopes, groups_claim, jit_enabled, allowed_domains, "
                "required_groups, role_rules, default_role, issuer_is_own_organisation, "
                "session_hours, sso_required, created_at, updated_at) VALUES ($1, $2, 'oidc', 'p', "
                "$3, false, 'https://idp.example', 'c', 'openid', 'groups', true, '[]', '[]', '[]', "
                "'readonly', false, 12, false, now(), now())")
    q(pg_db, provider, 11, 1, "key-a")
    q(pg_db, provider, 21, 2, "key-b")
    # The sign-in key is unique across the installation.
    with pytest.raises(asyncpg.UniqueViolationError):
        q(pg_db, provider, 22, 2, "key-a")
    # As the app: each tenant sees its own provider only, no tenant nothing.
    assert q_app(pg_db, "SELECT count(*) FROM identity_providers", tenant=1)[0][0] == 1
    assert q_app(pg_db, "SELECT id FROM identity_providers", tenant=2)[0][0] == 21
    assert q_app(pg_db, "SELECT count(*) FROM identity_providers")[0][0] == 0
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        q_app(pg_db, provider.replace("$1", "23").replace("$2", "2").replace("$3", "'key-x'"),
              tenant=1)
    # An identity of tenant 1 cannot point at tenant 2's provider.
    identity = ("INSERT INTO user_identities (tenant_id, identity_provider_id, user_id, "
                "external_subject, created_via, created_at) VALUES ($1, $2, 1, 'sub', 'link', now())")
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        q(pg_db, identity, 1, 21)
    q(pg_db, identity, 1, 11)
    # A session ends with the provider it was opened through.
    q(pg_db, "INSERT INTO sessions (token, user_id, expires_at, identity_provider_id) "
             "VALUES ('t-sso', 1, now() + interval '1 hour', 11)")
    q(pg_db, "DELETE FROM identity_providers WHERE id = 11")
    assert not q(pg_db, "SELECT 1 FROM sessions WHERE token = 't-sso'")
    assert not q(pg_db, "SELECT 1 FROM user_identities")

    # Down: refused while a username does not fit the old width.
    q(pg_db, "INSERT INTO users (id, username, password_hash, role, auth_source, created_at, "
             "is_operator) VALUES (2, $1, 'x', 'readonly', 'oidc', now(), false)",
      "a-rather-long-address-of-somebody@a-long-company-domain.example.ch#21")
    with pytest.raises(AssertionError, match="052 downgrade refused"):
        _alembic(pg_db, "downgrade", "051", **env)
    q(pg_db, "DELETE FROM users WHERE id = 2")
    q(pg_db, "INSERT INTO audit_logs (timestamp, action, username) VALUES (now(), 'x', $1)", "u" * 100)
    _alembic(pg_db, "downgrade", "051", **env)
    assert not set(tables) & {r[0] for r in q(
        pg_db, "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
    assert "identity_provider_id" not in {r[0] for r in q(
        pg_db, "SELECT column_name FROM information_schema.columns WHERE table_name = 'sessions'")}
    widths = _widths(pg_db)
    assert widths[("users", "username")] == 64 and widths[("incidents", "feedback_by")] == 128
    assert q(pg_db, "SELECT length(username) FROM audit_logs WHERE action = 'x'")[0][0] == 64
    _alembic(pg_db, "upgrade", "head", **env)
    _alembic(pg_db, "check", **env)


def test_053_flow_result_columns_up_and_down(pg_db):
    env = _rls_env(pg_db)
    _alembic(pg_db, "upgrade", "052", **env)
    _alembic(pg_db, "upgrade", "053", **env)
    cols = {r[0] for r in q(pg_db, "SELECT column_name FROM information_schema.columns "
                                   "WHERE table_name = 'sso_flows'")}
    assert {"redirect_uri", "config_hash", "result_json"} <= cols
    assert _rls_flags(pg_db)["sso_flows"] == (True, True)
    _alembic(pg_db, "downgrade", "052", **env)
    cols = {r[0] for r in q(pg_db, "SELECT column_name FROM information_schema.columns "
                                   "WHERE table_name = 'sso_flows'")}
    assert not {"redirect_uri", "config_hash", "result_json"} & cols
    _alembic(pg_db, "upgrade", "head", **env)
    _alembic(pg_db, "check", **env)


def test_055_install_token_agent_cascade(pg_db):
    """055 binds an install token to an agent: the column and the tenant FK
    exist, deleting the agent deletes its bound tokens (an unbound token
    stays), and the downgrade removes the column again."""
    env = _rls_env(pg_db)
    _alembic(pg_db, "upgrade", "054", **env)
    q(pg_db, "INSERT INTO agents (id, tenant_id, name, hostname, token, enabled) "
             "VALUES (31, 1, 'web01', 'web01', 'h', true)")
    q(pg_db, "INSERT INTO agent_install_tokens (tenant_id, token_hash, prefix, expires_at, "
             "revoked, used_count, created_at) VALUES (1, 'unbound', 'nt_u', now() + interval '1 hour', "
             "false, 0, now())")
    _alembic(pg_db, "upgrade", "055", **env)
    cols = {r[0] for r in q(pg_db, "SELECT column_name FROM information_schema.columns "
                                   "WHERE table_name = 'agent_install_tokens'")}
    assert "agent_id" in cols
    fks = {r[0] for r in q(pg_db, "SELECT conname FROM pg_constraint WHERE contype = 'f' "
                                  "AND conrelid = 'agent_install_tokens'::regclass")}
    assert "fk_agent_install_tokens_agent" in fks

    q(pg_db, "INSERT INTO agent_install_tokens (tenant_id, token_hash, prefix, expires_at, "
             "revoked, used_count, created_at, agent_id) VALUES (1, 'bound', 'nt_b', "
             "now() + interval '1 hour', false, 0, now(), 31)")
    q(pg_db, "DELETE FROM agents WHERE id = 31")
    assert sorted(r[0] for r in q(pg_db, "SELECT token_hash FROM agent_install_tokens")) == ["unbound"]

    _alembic(pg_db, "downgrade", "054", **env)
    cols = {r[0] for r in q(pg_db, "SELECT column_name FROM information_schema.columns "
                                   "WHERE table_name = 'agent_install_tokens'")}
    assert "agent_id" not in cols
    _alembic(pg_db, "upgrade", "head", **env)
    _alembic(pg_db, "check", **env)


def test_063_strips_session_prefix_under_forced_rls(pg_db):
    """063 rewrites old "session:<user>" actors on an installation with
    forced RLS whose schema owner is no superuser (a managed database): the
    owner is bound by FORCE ROW LEVEL SECURITY too, so the data migration
    must run in the system scope or it silently changes nothing."""
    from sqlalchemy.engine import make_url

    env = _rls_env(pg_db)
    _alembic(pg_db, "upgrade", "062", **env)
    assert _rls_flags(pg_db)["incidents"] == (True, True)
    assert _rls_flags(pg_db)["incident_events"] == (True, True)
    q(pg_db, "INSERT INTO incidents (id, tenant_id, rule, title, severity, status, acknowledged_by, "
             "feedback_by, created_at, updated_at) VALUES "
             "(61, 1, 'host_down', 'a down', 'critical', 'acknowledged', 'session:admin', 'session:ops', "
             "now(), now()), "
             "(62, 1, 'host_down', 'b down', 'critical', 'acknowledged', 'pager-bridge', NULL, now(), now())")
    q(pg_db, "INSERT INTO incident_events (tenant_id, incident_id, timestamp, event_type, summary) VALUES "
             "(1, 61, now(), 'acknowledged', 'Acknowledged by session:admin'), "
             "(1, 61, now(), 'syslog_error', 'sshd: closed by session:x')")

    owner = f"ng_owner_{uuid.uuid4().hex[:6]}"
    tables = ("incidents", "incident_events", "alembic_version")
    q(pg_db, f"CREATE ROLE {owner} LOGIN PASSWORD 'owner' NOSUPERUSER NOBYPASSRLS")
    try:
        for table in tables:
            q(pg_db, f"ALTER TABLE {table} OWNER TO {owner}")
        q(pg_db, f"GRANT USAGE ON SCHEMA public TO {owner}")
        limited = make_url(pg_db).set(username=owner, password="owner").render_as_string(hide_password=False)
        _alembic(limited, "upgrade", "063")
    finally:
        for table in tables:
            q(pg_db, f"ALTER TABLE {table} OWNER TO CURRENT_USER")
        q(pg_db, f"DROP OWNED BY {owner}")
        q(pg_db, f"DROP ROLE {owner}")

    rows = q(pg_db, "SELECT id, acknowledged_by, feedback_by FROM incidents WHERE id IN (61, 62) ORDER BY id")
    assert [tuple(r) for r in rows] == [(61, "admin", "ops"), (62, "pager-bridge", None)]
    events = {r[0] for r in q(pg_db, "SELECT summary FROM incident_events WHERE incident_id = 61")}
    assert events == {"Acknowledged by admin", "sshd: closed by session:x"}
    _alembic(pg_db, "upgrade", "head", **env)
