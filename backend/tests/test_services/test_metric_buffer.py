"""Agent and bandwidth metrics go to ClickHouse in batches, not per report."""
import asyncio
from datetime import datetime, timedelta

import pytest

from services import bandwidth
from services import clickhouse_client as ch
from services import metric_buffer as mb
from services.tenancy import TenantContextError, system_scope, tenant_scope

A, B = 3, 4
NOW = datetime(2026, 12, 29, 12, 0)


class FakeClient:
    def __init__(self):
        self.inserts: list[tuple] = []
        self.fail: Exception | None = None
        self.stored: list[dict] = []
        self.queries = 0

    async def insert(self, table, data, column_names=None):
        await asyncio.sleep(0)
        if self.fail:
            raise self.fail
        if any("bad" in row for row in data):  # like the client's serialiser
            raise TypeError("must be real number, not str")
        self.inserts.append((table, [dict(zip(column_names, row)) for row in data]))

    def rows(self, table):
        return [r for t, rows in self.inserts if t == table for r in rows]


@pytest.fixture
async def client(monkeypatch):
    fake = FakeClient()

    async def _get():
        return fake

    async def _query(sql, params=None):
        fake.queries += 1
        return [dict(r) for r in fake.stored]

    monkeypatch.setattr(ch, "get_client", _get)
    monkeypatch.setattr(ch, "query", _query)
    monkeypatch.setattr(mb, "_tables", mb._new_tables())
    monkeypatch.setattr(mb, "_flush_lock", asyncio.Lock())
    monkeypatch.setattr(mb, "FLUSH_INTERVAL", 3600)
    yield fake
    fake.fail = None
    await mb.stop()


def _agent(agent_id=1, tenant=A, seconds=0, **fields):
    return {"tenant_id": tenant, "timestamp": NOW + timedelta(seconds=seconds),
            "agent_id": agent_id, "cpu_pct": 1.0, **fields}


async def test_many_reports_become_one_insert(client):
    await mb.start()
    for i in range(50):
        await ch.insert_agent_metrics([_agent(i + 1)])
    assert client.inserts == []
    await mb.flush()
    assert [(t, len(rows)) for t, rows in client.inserts] == [("agent_metrics", 50)]
    await mb.flush()
    assert len(client.inserts) == 1


async def test_without_the_running_buffer_rows_are_written_directly(client):
    await ch.insert_agent_metrics([_agent()])
    assert len(client.rows("agent_metrics")) == 1


async def test_interval_zero_switches_it_off(client, monkeypatch):
    monkeypatch.setattr(mb, "FLUSH_INTERVAL", 0)
    await mb.start()
    await ch.insert_agent_metrics([_agent()])
    assert len(client.rows("agent_metrics")) == 1


async def test_flushes_by_itself_after_the_interval_and_when_full(client, monkeypatch):
    monkeypatch.setattr(mb, "FLUSH_INTERVAL", 0.02)
    await mb.start()
    await ch.insert_agent_metrics([_agent()])
    await asyncio.sleep(0.2)
    assert len(client.rows("agent_metrics")) == 1
    await mb.stop()

    monkeypatch.setattr(mb, "FLUSH_INTERVAL", 3600)
    monkeypatch.setattr(mb, "_BATCH_ROWS", 3)
    await mb.start()
    await ch.insert_agent_metrics([_agent(i) for i in (1, 2, 3)])
    await asyncio.sleep(0.05)
    assert len(client.rows("agent_metrics")) == 4


async def test_stop_writes_what_is_left(client):
    await mb.start()
    await ch.insert_agent_metrics([_agent()])
    await mb.stop()
    assert len(client.rows("agent_metrics")) == 1
    await ch.insert_agent_metrics([_agent(2)])  # late report: direct
    assert len(client.rows("agent_metrics")) == 2


async def test_a_row_without_tenant_is_refused_right_away(client):
    await mb.start()
    with pytest.raises(TenantContextError):
        await ch.insert_agent_metrics([{"timestamp": NOW, "agent_id": 1}])
    await mb.flush()
    assert client.inserts == []


async def test_failed_insert_is_retried_in_order(client):
    await mb.start()
    await ch.insert_agent_metrics([_agent(1)])
    client.fail = OSError("connection refused")
    await mb.flush()
    await ch.insert_agent_metrics([_agent(2)])
    client.fail = None
    await mb.flush()
    assert [r["agent_id"] for r in client.rows("agent_metrics")] == [1, 2]


async def test_outage_keeps_the_newest_rows(client):
    await mb.start()
    mb._tables["agent_metrics"].max_rows = 3
    client.fail = OSError("down")
    await ch.insert_agent_metrics([_agent(i) for i in range(1, 6)])
    await mb.flush()
    client.fail = None
    await mb.flush()
    assert [r["agent_id"] for r in client.rows("agent_metrics")] == [3, 4, 5]
    assert mb._tables["agent_metrics"].newest == {}


async def test_one_unstorable_row_does_not_hold_back_the_others(client):
    await mb.start()
    await ch.insert_agent_metrics(
        [_agent(i, cpu_pct="bad" if i == 4 else 1.0) for i in range(1, 9)])
    await mb.flush()
    assert sorted(r["agent_id"] for r in client.rows("agent_metrics")) == [1, 2, 3, 5, 6, 7, 8]
    assert mb._tables["agent_metrics"].newest == {}


async def test_split_batch_that_fails_halfway_writes_nothing_twice(client):
    await mb.start()
    await ch.insert_agent_metrics([_agent(1), _agent(2), _agent(3), _agent(4, cpu_pct="bad")])
    insert = client.insert

    async def dies_after_first_half(table, data, column_names=None):
        await insert(table, data, column_names)
        client.fail = OSError("gone")

    client.insert = dies_after_first_half
    await mb.flush()
    client.insert, client.fail = insert, None
    await mb.flush()
    assert sorted(r["agent_id"] for r in client.rows("agent_metrics")) == [1, 2, 3]


async def test_rows_reported_during_a_flush_are_kept(client):
    await mb.start()
    await ch.insert_agent_metrics([_agent(1)])
    flushing = asyncio.create_task(mb.flush())
    await asyncio.sleep(0)
    await ch.insert_agent_metrics([_agent(2)])
    await flushing
    await mb.flush()
    assert [r["agent_id"] for r in client.rows("agent_metrics")] == [1, 2]


async def test_bandwidth_rate_uses_the_reading_that_still_waits(client):
    # Stored: a reading from an hour ago. The one a minute ago is only buffered.
    client.stored = [{"timestamp": NOW - timedelta(hours=1), "rx_bytes": 0, "tx_bytes": 0}]
    await mb.start()

    async def report(tenant, at, rx):
        with tenant_scope(tenant):
            await bandwidth.extract_agent_bandwidth(
                1, {"network_interfaces": [{"name": "eth0", "rx_bytes": rx, "tx_bytes": 0}]},
                at, tenant_id=tenant)

    await report(A, NOW, 1_000_000)
    await report(A, NOW + timedelta(seconds=60), 1_000_000 + 7500)
    await report(B, NOW + timedelta(seconds=60), 0)  # same agent id elsewhere: not its baseline
    await mb.flush()
    rates = {(r["tenant_id"], r["timestamp"]): r["rx_rate_bps"]
             for r in client.rows("bandwidth_metrics") if r["interface_name"] == "eth0"}
    assert rates[A, NOW + timedelta(seconds=60)] == 1000
    assert rates[B, NOW + timedelta(seconds=60)] == 0


async def test_latest_metrics_include_waiting_reports_of_the_own_tenant(client):
    client.stored = [{"agent_id": 1, "_ts": NOW, "cpu_pct": 5.0}]
    await mb.start()
    await ch.insert_agent_metrics([
        _agent(1, seconds=60, cpu_pct=90.0), _agent(2, seconds=60), _agent(9, tenant=B)])
    with tenant_scope(A):
        latest = await ch.get_latest_agent_metrics()
        only_two = await ch.get_latest_agent_metrics([2])
    assert latest[1]["cpu_pct"] == 90.0 and latest[1]["timestamp"] == NOW + timedelta(seconds=60)
    assert set(latest) == {1, 2} and "tenant_id" not in latest[1]
    assert 2 in only_two
    with system_scope("test"):
        assert 9 in await ch.get_latest_agent_metrics()
    # An older waiting report never replaces a newer stored one.
    client.stored[0]["_ts"] = NOW + timedelta(hours=1)
    with tenant_scope(A):
        assert (await ch.get_latest_agent_metrics())[1]["cpu_pct"] == 5.0
