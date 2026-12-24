"""System status: installation-level figures are the operator's.

The server's host name, platform, resources, process, connection pool,
scheduler jobs, table sizes and the last dashboard timing describe the whole
installation, not the request's tenant. Everyone else sees the tenant's own
counts and the state of each component.
"""
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.asyncio

INSTALLATION_KEYS = ("system", "process", "pool", "disk_forecast", "dashboard_perf")


class _ReadonlyUser:
    id = 7
    username = "viewer"
    role = "readonly"


def _assert_no_installation_details(data: dict) -> None:
    assert data["installation_details"] is False
    for key in INSTALLATION_KEYS:
        assert data[key] is None, key
    assert data["top_tables"] == []
    assert data["scheduler_jobs"] == []
    assert set(data["application"]) == {"version"}
    assert "db_size" not in data["database"]
    assert "snapshot_count" not in data["database"]
    assert "buffer_size" not in data["operational"]["syslog_status"]
    # The tenant's own figures stay (the test database is SQLite, where the
    # PostgreSQL size functions fail: then only a plain error is shown).
    db = data["database"]
    assert "host_count" in db or db == {"error": "Database figures could not be read"}
    assert "scheduler" in data


async def test_readonly_user_gets_no_installation_details():
    from tests.test_routers.conftest import make_client

    async with make_client(fake_user=_ReadonlyUser()) as (client, _sf):
        resp = await client.get("/api/system/status")
    assert resp.status_code == 200
    _assert_no_installation_details(resp.json())


async def test_admin_who_is_not_the_operator_gets_no_installation_details():
    """A tenant's own admin (multi-tenant) is not the installation operator."""
    from tests.test_routers.conftest import make_client

    async with make_client() as (client, _sf):
        with patch("services.tenancy.request_is_operator", return_value=False):
            resp = await client.get("/api/system/status")
    assert resp.status_code == 200
    _assert_no_installation_details(resp.json())


async def test_operator_gets_installation_details():
    from tests.test_routers.conftest import make_client

    async with make_client() as (client, _sf):
        data = (await client.get("/api/system/status")).json()
    assert data["installation_details"] is True
    assert data["application"]["hostname"]
    assert data["system"]["cpu_count"] >= 1
    assert data["process"]["threads"] >= 1
    assert isinstance(data["pool"], dict)
    assert isinstance(data["scheduler_jobs"], list)
