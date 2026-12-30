"""The rule dialog's field list: the "Current value" next to a field is the
value the rule is evaluated against, never sample data (#275)."""
from unittest.mock import AsyncMock, patch

from tests.test_routers.conftest import make_client


async def _add_host(sf, **kw):
    from database import PingHost

    async with sf() as db:
        db.add(PingHost(**kw))
        await db.commit()


def _values(resp):
    assert resp.status_code == 200
    return {f["path"]: f["value"] for f in resp.json()}


async def test_ping_fields_show_the_hosts_latest_result():
    async with make_client() as (ac, sf):
        await _add_host(sf, id=5, name="printer", hostname="printer.lan")
        latest = AsyncMock(return_value={5: {"success": 0, "latency_ms": None}})
        with patch("services.clickhouse_client.get_latest_ping_per_host", latest):
            vals = _values(await ac.get("/api/rules/fields", params={"source_type": "ping", "source_id": 5}))
            # The dry run reads the same data, so both agree.
            test = (await ac.post("/api/rules/test", json={
                "source_type": "ping", "source_id": 5, "field_path": "success", "operator": "is_false",
            })).json()
    assert vals == {"host": "printer", "hostname": "printer.lan", "success": False, "latency_ms": None}
    assert test["current_value"] is False


async def test_any_ping_fields_are_the_aggregate_the_rule_sees():
    async with make_client() as (ac, sf):
        await _add_host(sf, id=5, name="a", hostname="a.lan")
        await _add_host(sf, id=6, name="b", hostname="b.lan")
        latest = AsyncMock(return_value={5: {"success": 1, "latency_ms": 3.0}, 6: {"success": 0}})
        with patch("services.clickhouse_client.get_latest_ping_per_host", latest):
            vals = _values(await ac.get("/api/rules/fields", params={"source_type": "ping"}))
    assert vals == {"total_hosts": 2, "online": 1, "offline": 1, "offline_pct": 50.0}


async def test_ping_fields_without_a_result_have_no_value():
    async with make_client() as (ac, sf):
        await _add_host(sf, id=5, name="new", hostname="new.lan")
        with patch("services.clickhouse_client.get_latest_ping_per_host", AsyncMock(return_value={})):
            vals = _values(await ac.get("/api/rules/fields", params={"source_type": "ping", "source_id": 5}))
        with patch("services.clickhouse_client.get_latest_ping_per_host",
                   AsyncMock(side_effect=RuntimeError("clickhouse down"))):
            down = _values(await ac.get("/api/rules/fields", params={"source_type": "ping", "source_id": 5}))
    assert vals == down == {"host": None, "hostname": None, "success": None, "latency_ms": None}


async def test_syslog_fields_carry_no_sample_values():
    async with make_client() as (ac, _):
        vals = _values(await ac.get("/api/rules/fields", params={"source_type": "syslog"}))
    assert set(vals) == {"message", "hostname", "app_name", "severity"}
    assert all(v is None for v in vals.values())
