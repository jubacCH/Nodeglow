"""System status: ping checks of the last hour come from ClickHouse (#341).

The PostgreSQL table ping_results went in revision 026; the page read it
anyway and showed a working check pipeline as "No checks in the last hour".
A failed read is an error, not an empty result.
"""
from unittest.mock import patch

from tests.test_routers.conftest import PG_TEMPLATE

import pytest

pytestmark = pytest.mark.asyncio


def _fake_query(ping_row: dict | None, fail_ping: bool = False):
    async def fake(sql, params=None):
        if "FROM ping_checks" in sql and "INTERVAL 1 HOUR" in sql:
            if fail_ping:
                raise ConnectionError("clickhouse unreachable")
            assert "tenant_id = {nodeglow_tenant:UInt32}" in sql
            return [ping_row] if ping_row is not None else []
        return []
    return fake


async def _status(fake):
    from tests.test_routers.conftest import make_client

    async with make_client() as (client, _sf):
        with patch("services.clickhouse_client.query", side_effect=fake):
            resp = await client.get("/api/system/status")
    assert resp.status_code == 200
    return resp.json()["operational"]["ping_stats"]


async def test_recent_ping_checks_are_counted():
    stats = await _status(_fake_query(
        {"total": 13, "ok": 12, "avg_lat": 4.256, "max_lat": 9.5},
    ))
    assert stats == {
        "checks_1h": 13,
        "success_rate": 92.3,
        "avg_latency": 4.26,
        "max_latency": 9.5,
    }


async def test_no_checks_in_the_last_hour():
    stats = await _status(_fake_query(
        {"total": 0, "ok": 0, "avg_lat": None, "max_lat": None},
    ))
    assert stats == {"checks_1h": 0}


async def test_only_failed_checks_have_no_latency():
    stats = await _status(_fake_query(
        {"total": 4, "ok": 0, "avg_lat": None, "max_lat": None},
    ))
    assert stats["checks_1h"] == 4
    assert stats["success_rate"] == 0.0
    assert stats["avg_latency"] is None


async def test_clickhouse_failure_is_reported():
    stats = await _status(_fake_query(None, fail_ping=True))
    assert stats == {"error": "Ping results could not be read"}



async def test_clickhouse_down_is_reported_without_waiting_again():
    """An earlier ClickHouse read of the same request failed: the ping stats
    report it at once (each attempt can take seconds to time out)."""
    calls = []

    async def down(sql, params=None):
        calls.append(sql)
        raise ConnectionError("clickhouse unreachable")

    stats = await _status(down)
    assert stats == {"error": "Ping results could not be read"}
    assert not [c for c in calls if "INTERVAL 1 HOUR" in c]


def test_table_rows_before_first_analyze():
    from routers.system import _table_rows

    assert _table_rows(-1, 500) == 500      # never analysed: activity stats
    assert _table_rows(1200, 1180) == 1200  # analysed: planner estimate
    assert _table_rows(0, 0) == 0           # analysed and empty
    assert _table_rows(-1, None) is None    # no estimate yet


@pytest.mark.skipif(not PG_TEMPLATE, reason="PostgreSQL only (test_migrations_tenancy_pg.py)")
async def test_database_figures_and_largest_tables_on_postgres():
    from tests.test_routers.conftest import make_client

    async with make_client() as (client, _sf):
        with patch("services.clickhouse_client.query", side_effect=_fake_query(None)):
            data = (await client.get("/api/system/status")).json()
    assert "error" not in data["database"], data["database"]
    assert data["database"]["db_size"]
    tables = data["top_tables"]
    assert tables and all(t["name"] and t["size"] for t in tables)
    assert all(t["rows"] is None or t["rows"] >= 0 for t in tables)
