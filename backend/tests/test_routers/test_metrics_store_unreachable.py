"""The main pages keep working while ClickHouse is unreachable (#203).

The host, incident and agent lists read their rows from Postgres and only the
live values (newest check, newest agent metrics) from ClickHouse. When that
read fails, the rows are served without live values, hosts are "unknown" with
a reason that names the cause, and the summary carries one flag for a banner.
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from tests.test_routers.conftest import make_client


async def _seed(sf):
    from models.agent import Agent
    from models.incident import Incident
    from models.ping import PingHost

    async with sf() as db:
        agent = Agent(name="web01", hostname="web01", token="a" * 64,
                      last_seen=datetime.utcnow() - timedelta(seconds=10))
        db.add(agent)
        host = PingHost(name="fw-zh-01", hostname="192.0.2.1")
        paused = PingHost(name="old-nas", hostname="192.0.2.9", enabled=False)
        db.add_all([host, paused])
        await db.flush()
        inc = Incident(rule="host_down", title="fw-zh-01 down", severity="critical",
                       status="open", host_ids_hash=f"h:{host.id}", host_ids=f"[{host.id}]")
        db.add(inc)
        await db.commit()
        return host.id, paused.id, inc.id, agent.id


@contextmanager
def _clickhouse_down(exc: Exception):
    with patch("services.clickhouse_client.query", new=AsyncMock(side_effect=exc)), \
         patch("services.clickhouse_client.query_scalar", new=AsyncMock(side_effect=exc)):
        yield


def _unreachable():
    from services.clickhouse_client import ClickHouseUnreachable

    return ClickHouseUnreachable("Could not connect to ClickHouse after 5 attempts")


def _operational():
    from clickhouse_connect.driver.exceptions import OperationalError

    return OperationalError("HTTPConnectionPool: Connection refused")


@pytest.mark.parametrize("make_exc", [_unreachable, _operational])
async def test_lists_answer_without_live_values(make_exc):
    async with make_client() as (client, sf):
        host_id, paused_id, inc_id, agent_id = await _seed(sf)
        with _clickhouse_down(make_exc()):
            r = await client.get("/api/v1/hosts")
            assert r.status_code == 200, r.text
            hosts = {h["id"]: h for h in r.json()}
            assert hosts[host_id]["state"] == "unknown"
            assert hosts[host_id]["state_reason"] == "Metrics store unreachable"
            assert hosts[host_id]["latency_ms"] is None
            assert hosts[host_id]["last_check"] is None
            assert hosts[host_id]["uptime"] == {"h24": None, "d7": None, "d30": None}
            # Facts from Postgres stay as they are.
            assert hosts[paused_id]["state"] == "disabled"

            r = await client.get("/api/v1/incidents")
            assert r.status_code == 200, r.text
            body = r.json()
            items = body["items"] if isinstance(body, dict) else body
            inc = next(i for i in items if i["id"] == inc_id)
            assert inc["hosts"][0]["state"] == "unknown"
            assert inc["hosts"][0]["state_reason"] == "Metrics store unreachable"

            r = await client.get(f"/api/v1/incidents/{inc_id}")
            assert r.status_code == 200, r.text

            r = await client.get("/api/v1/agents")
            assert r.status_code == 200, r.text
            agent = next(a for a in r.json() if a["id"] == agent_id)
            assert agent["online"] is True
            assert agent["cpu_pct"] is None

            r = await client.get("/api/v2/summary")
            assert r.status_code == 200, r.text
            summary = r.json()
            assert summary["metrics_unavailable"] is True
            assert summary["incidents"]["open"] == 1
            assert summary["hosts"]["by_state"]["unknown"] == 1

            r = await client.get("/api/dashboard")
            assert r.status_code == 200, r.text

            r = await client.get("/api/v2/dashboard")
            assert r.status_code == 200, r.text
            assert r.json()["summary"]["metrics_unavailable"] is True


async def test_summary_flag_is_false_when_clickhouse_answers():
    async with make_client() as (client, sf):
        await _seed(sf)
        summary = (await client.get("/api/v2/summary")).json()
        assert summary["metrics_unavailable"] is False


async def test_hanging_clickhouse_is_cut_short_and_skipped_for_a_while(monkeypatch):
    """A paused ClickHouse must not hold every page for the 30 s read timeout."""
    from services import live_metrics

    monkeypatch.setattr(live_metrics, "READ_TIMEOUT_SECONDS", 0.2)
    calls = 0

    async def hang(sql, params=None):
        nonlocal calls
        calls += 1
        await asyncio.sleep(30)

    async with make_client() as (client, sf):
        host_id, *_ = await _seed(sf)
        with patch("services.clickhouse_client.query", new=hang):
            loop = asyncio.get_running_loop()
            start = loop.time()
            r = await client.get("/api/v1/hosts")
            first = loop.time() - start
            assert r.status_code == 200
            assert {h["id"]: h for h in r.json()}[host_id]["state_reason"] == "Metrics store unreachable"
            assert first < 5
            calls_after_first = calls

            # Within the back-off the live reads are not even attempted.
            start = loop.time()
            r = await client.get("/api/v1/hosts")
            assert r.status_code == 200
            assert loop.time() - start < 1
            assert calls == calls_after_first


async def test_reads_resume_after_the_backoff(monkeypatch):
    from services import live_metrics

    clock = [1000.0]
    monkeypatch.setattr(live_metrics, "_now", lambda: clock[0])
    now = datetime.utcnow()
    fresh = {}

    async with make_client() as (client, sf):
        host_id, *_ = await _seed(sf)
        fresh[host_id] = {"host_id": host_id, "success": 1, "latency_ms": 2.0,
                          "timestamp": now - timedelta(seconds=10)}
        with _clickhouse_down(_unreachable()):
            hosts = {h["id"]: h for h in (await client.get("/api/v1/hosts")).json()}
        assert hosts[host_id]["state"] == "unknown"

        with patch("services.clickhouse_client.get_latest_ping_per_host",
                   new=AsyncMock(return_value=fresh)):
            clock[0] += 1
            hosts = {h["id"]: h for h in (await client.get("/api/v1/hosts")).json()}
            assert hosts[host_id]["state"] == "unknown"  # still backing off
            clock[0] += live_metrics.BACKOFF_SECONDS
            hosts = {h["id"]: h for h in (await client.get("/api/v1/hosts")).json()}
            assert hosts[host_id]["state"] == "degraded"  # observed again; the open incident names it
            assert (await client.get("/api/v2/summary")).json()["metrics_unavailable"] is False


async def test_dashboard_cards_that_need_clickhouse_fail_visibly_and_fast():
    async with make_client() as (client, sf):
        await _seed(sf)
        with _clickhouse_down(_unreachable()):
            data = (await client.get("/api/v2/dashboard")).json()
        failed = {e["section"] for e in data["errors"]}
        # Shown as failed cards, not as "no syslog" / "no data".
        assert {"syslog", "availability"} <= failed
        assert data["syslog"] is None and data["availability"] is None
        # The Postgres-based cards are still there.
        assert data["incidents"] is not None and data["health"] is not None


async def test_incident_latency_chart_says_why_it_is_missing():
    async with make_client() as (client, sf):
        _host, _paused, inc_id, _agent = await _seed(sf)
        with _clickhouse_down(_unreachable()):
            r = await client.get(f"/api/v2/incidents/{inc_id}/latency")
        assert r.status_code == 503
        assert r.json()["detail"] == "Metrics store unreachable"


async def test_host_charts_answer_503_at_once():
    async with make_client() as (client, sf):
        host_id, _paused, _inc, agent_id = await _seed(sf)
        with _clickhouse_down(_unreachable()):
            for url in (f"/api/v1/hosts/{host_id}/history", f"/api/v1/hosts/{host_id}/series",
                        f"/api/v1/agents/{agent_id}/series"):
                r = await client.get(url)
                assert r.status_code == 503, (url, r.text)
                assert r.json()["detail"] == "Metrics store unreachable"
            r = await client.get(f"/api/v1/hosts/{host_id}/timeline")
            assert r.status_code == 200
            assert r.json()["events"] is not None
            r = await client.get(f"/api/v1/hosts/{host_id}")
            assert r.status_code == 200
            assert r.json()["state_reason"] == "Metrics store unreachable"


async def test_an_error_the_server_answers_with_is_no_outage():
    """A bad query in one card must not blank every page for the back-off."""
    from clickhouse_connect.driver.exceptions import DatabaseError

    from services import live_metrics

    async def bad_query():
        raise DatabaseError("Code: 47. Unknown identifier")

    with pytest.raises(DatabaseError):
        await live_metrics.require("card", bad_query)
    assert not live_metrics.backing_off()


async def test_slow_reads_are_not_cut_short(monkeypatch):
    """Only the small reads get the short timeout; a long series may take longer."""
    from services import live_metrics

    monkeypatch.setattr(live_metrics, "READ_TIMEOUT_SECONDS", 0.05)

    async def slow():
        await asyncio.sleep(0.2)
        return ["rows"]

    assert await live_metrics.require("series", slow) == ["rows"]
    assert not live_metrics.backing_off()
    assert live_metrics.is_unavailable(await live_metrics.read("x", slow, _fast=True))
    assert live_metrics.backing_off()
