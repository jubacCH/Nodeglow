"""Shared test fixtures – in-memory SQLite async database."""
import os
import sys

# Ensure backend/ is on the path so imports work
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Set env vars BEFORE importing any app modules
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-pytest")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("DATA_DIR", os.path.join(os.path.dirname(__file__), ".test_data"))
# The test installation runs without an external monitor on purpose; the
# tests of the heartbeat set the variable themselves.
os.environ.setdefault("NODEGLOW_HEARTBEAT_URL", "off")

from datetime import datetime

import pytest
from sqlalchemy import DateTime, String, TypeDecorator
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from models.base import Base


def _skip_pg_only(ddl, target, bind, **kw):
    """Skip PostgreSQL-specific DDL (GIN indexes, TSVECTOR columns) on SQLite."""
    return bind.dialect.name != "sqlite"


class StrictNaiveDateTime(TypeDecorator):
    """DateTime column type that rejects tz-aware bind values.

    Every time column in the application schema is TIMESTAMP WITHOUT TIME ZONE
    holding naive UTC, because the models default to ``datetime.utcnow``.
    SQLite happily compares such a column against a tz-aware value; asyncpg
    refuses it with a DataError. That divergence is invisible in this suite —
    the host timeline endpoint shipped four green tests while every production
    request returned 500. Making the mismatch fail here is the only way this
    class of bug gets caught before deploy.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if isinstance(value, datetime) and value.tzinfo is not None:
            raise AssertionError(
                f"tz-aware datetime bound to a naive TIMESTAMP column: {value!r}\n"
                "Postgres columns hold naive UTC — use datetime.utcnow() or "
                "strip tzinfo at the query boundary."
            )
        return value


def install_naive_datetime_guard(*bases):
    """Swap every DateTime column in the given declarative bases for the
    strict variant, so tz-aware comparisons fail loudly under SQLite."""
    for base in bases:
        for table in base.metadata.tables.values():
            for col in table.columns:
                if type(col.type) is DateTime:
                    col.type = StrictNaiveDateTime()


def pytest_sessionfinish(session, exitstatus):
    """Dispose the module-global async engine at session end.

    aiosqlite runs every connection in a *non-daemon* worker thread. Any code
    path that opens the global ``AsyncSessionLocal`` during a test (e.g. the
    real ``notifications.notify`` reading settings) connects this engine, and
    because it is never disposed the lingering worker thread blocks the
    interpreter's shutdown join — pytest hangs after the tests pass.
    """
    import asyncio

    from models.base import engine

    try:
        asyncio.run(engine.dispose())
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _reset_tenant_job_state():
    """Per-tenant scheduling state (rotation, cadence, stats, fair-share
    limiters) is process-global; each test starts from none."""
    from services import tenant_jobs

    tenant_jobs.reset_state()
    yield
    tenant_jobs.reset_state()


@pytest.fixture(autouse=True)
def _no_background_notification_retries(monkeypatch):
    """A failed delivery is retried by a background task minutes later. Tests
    end before that; the ones about retrying set their own delays."""
    import notifications

    monkeypatch.setattr(notifications, "RETRY_DELAYS", ())


@pytest.fixture(autouse=True)
def _reset_live_metrics_backoff():
    """A failed live read backs off process-wide (services.live_metrics);
    one test's simulated outage must not blank the next test's values."""
    from services import live_metrics

    live_metrics.reset()
    yield
    live_metrics.reset()


@pytest.fixture(autouse=True)
def _reset_syslog_host_cache():
    """The syslog host cache (hosts per tenant and site, allowlists, the
    tenant count the direct listener's "auto" mode reads) is process-global."""
    from services import syslog

    syslog.reset_host_cache()
    syslog._listener_mode = "auto"
    yield
    syslog.reset_host_cache()
    syslog._listener_mode = "auto"


@pytest.fixture(autouse=True)
def _reset_multi_tenant_mode(monkeypatch):
    """The multi-tenant latch (services.agent_release) is process-global."""
    from services import agent_release

    monkeypatch.delenv(agent_release.MULTI_TENANT_ENV, raising=False)
    agent_release.reset_multi_tenant_mode()
    yield
    agent_release.reset_multi_tenant_mode()


@pytest.fixture(autouse=True)
def _core_tenancy_backend(request, monkeypatch):
    """The core suite specifies the core's tenancy (``SingleTenancy``, no
    retention policy) — although ``features.tenancy`` has registered its own
    backend. That backend is covered by ``tests/test_features`` and by
    core tests marked ``ee_tenancy`` (the isolation walk), which keep
    whatever the plugin registered."""
    if request.node.get_closest_marker("ee_tenancy"):
        yield
        return
    import extensions
    from services import tenancy, tenant_jobs

    # Not by resetting the registry: the plugin registers when main is first
    # imported — possibly during this test — and must not be lost afterwards.
    # A backend a test installs itself (monkeypatching the registry) is kept.
    def _plugin(obj) -> bool:
        return getattr(type(obj), "__module__", "").startswith("features") or             getattr(obj, "__module__", "").startswith("features")

    def core_backend():
        b = extensions.registry.tenancy_backend
        return tenancy._SINGLE if b is None or _plugin(b) else b

    def core_retention_policy():
        p = extensions.registry.retention_policy
        return None if p is None or _plugin(p) else p

    monkeypatch.setattr(tenancy, "backend", core_backend)
    monkeypatch.setattr(tenant_jobs, "_retention_policy", core_retention_policy)
    yield


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "ee_tenancy: run with the tenancy backend features.tenancy registered",
    )


@pytest.fixture(autouse=True)
def _reset_tenant_key_cache():
    """Unwrapped tenant data keys are cached per process; each test's
    database has its own keys."""
    from services import tenant_keys

    tenant_keys.clear_cache()
    yield
    tenant_keys.clear_cache()


@pytest.fixture
def keyless_tenant_cipher(monkeypatch):
    """For tests that mock the database session (``AsyncMock``): the tenant
    cipher is one without tenant keys, so values under the installation key
    and plaintext still read as before, and a tenant-key value fails."""
    from services import tenant_keys

    async def fake(db, tenant_id=None, *, write=False):
        return tenant_keys.TenantCipher(tenant_keys._KeySet(tenant_id=int(tenant_id or 1)))

    monkeypatch.setattr(tenant_keys, "tenant_cipher", fake)
    return fake


@pytest.fixture
async def db():
    """Provide a fresh in-memory SQLite database session per test."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)

    # Replace TSVECTOR columns with String for SQLite compatibility
    from sqlalchemy.dialects.postgresql import TSVECTOR
    for table in Base.metadata.tables.values():
        for col in table.columns:
            if isinstance(col.type, TSVECTOR):
                col.type = String()
        # Remove GIN indexes that SQLite can't handle
        table.indexes = {
            idx for idx in table.indexes
            if not getattr(idx, 'dialect_options', {}).get('postgresql', {}).get('using')
            and 'gin' not in str(getattr(idx, 'kwargs', {}))
        }

    install_naive_datetime_guard(Base)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Settings, users and sessions live in a second declarative Base in
        # database.py. Without it, anything reading a setting fails with
        # "no such table: settings" — and which tests hit that depended on
        # import order, so it surfaced only in certain run combinations.
        try:
            from database import Base as DbBase

            await conn.run_sync(DbBase.metadata.create_all)
        except ImportError:
            pass

    await seed_default_tenant(engine)
    # The test's own session acts for tenant 1, like a logged-in request does
    # (services.tenancy.bind_session). Code under test that opens its own
    # sessions gets no such binding and must set a tenant or system scope.
    session_factory = tenant_bound_sessionmaker(engine)
    async with session_factory() as session:
        yield session

    await engine.dispose()


def tenant_bound_sessionmaker(engine, tenant_id: int = 1):
    """A session factory whose sessions act for ``tenant_id`` when no tenant
    context is set — for seeding and asserting in tests."""
    from services.tenancy import SESSION_TENANT_KEY

    return async_sessionmaker(
        engine, expire_on_commit=False, info={SESSION_TENANT_KEY: tenant_id},
    )


def _setting_model(key: str, tenant_id: int):
    """(model, primary key) of a settings key's row, as the registry routes it."""
    from models.settings import Setting
    from models.tenant import TenantSetting
    from services.settings_registry import lookup

    if lookup(key).is_tenant:
        return TenantSetting, (tenant_id, key)
    return Setting, key


async def setting_row(db, key: str, tenant_id: int = 1):
    """The stored row of a settings key (installation or tenant table), or None."""
    from services.tenancy import system_scope

    model, pk = _setting_model(key, tenant_id)
    with system_scope("test: read a raw settings row", audit=False):
        return await db.get(model, pk)


async def put_settings(db, tenant_id: int = 1, **values) -> None:
    """Store raw values (no encryption) where the registry puts each key; commits."""
    from services.tenancy import system_scope

    with system_scope("test: seed settings", audit=False):
        for key, value in values.items():
            model, pk = _setting_model(key, tenant_id)
            row = await db.get(model, pk)
            if row is None:
                kw = {"tenant_id": tenant_id} if isinstance(pk, tuple) else {}
                db.add(model(key=key, value=value, encrypted=False, **kw))
            else:
                row.value = value
        await db.commit()


async def seed_default_tenant(engine) -> None:
    """Provider 1, tenant 1 and site 1, as migration 039 / init_db create them."""
    from models.tenant import ensure_default_tenant

    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        await ensure_default_tenant(s, name="NODEGLOW")
