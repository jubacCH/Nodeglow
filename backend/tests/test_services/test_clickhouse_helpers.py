"""Unit tests for the ClickHouse read-helper API in services.clickhouse_client.

These tests do NOT spin up a real ClickHouse — they monkeypatch the bottom
two primitives (`query` and `query_scalar`) and assert that:

1. The helper functions issue exactly one query each (no N+1).
2. The SQL fragment they produce contains the right table and the right
   ClickHouse-specific functions (argMax, sumIf, groupArray, etc).
3. The parameters dict carries through correctly with the right types.
4. The dict-shape transformations (e.g. {host_id: row_dict}, uptime
   percentage calculation, offline detection) are correct.

This catches the most common refactoring bugs without needing a CH
instance. Real SQL correctness is left to integration tests or a
testcontainers run.
"""
from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from services import clickhouse_client as ch
from services import rollups
from services.tenancy import TenantContextError, system_scope, tenant_scope

# The tenant every helper test runs for (see the autouse fixture below).
TENANT = 7


@pytest.fixture(autouse=True)
def _tenant_context():
    """Helpers need a tenant context; a sync fixture so the context var is
    set before the test's task copies the context."""
    with tenant_scope(TENANT):
        yield


# ── Helpers ─────────────────────────────────────────────────────────────────


class _FakeQuery:
    """Records calls and returns programmed responses.

    Instantiate, push responses with .returns(...), then patch
    `services.clickhouse_client.query` to point at .__call__.
    """

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.tenants: list[int] = []
        self._responses: list = []

    def returns(self, *responses):
        self._responses.extend(responses)
        return self

    async def __call__(self, sql, params=None):
        params = dict(params or {})
        # Every helper's SQL must pass the read guard of the real query() and
        # bind the current tenant; the tenant parameter is checked here and
        # kept out of the recorded params, so the tests below compare only
        # the helper-specific ones.
        ch._check_tenant_predicates(sql)
        if ch.tenant_tables_read(sql):
            assert params.pop(ch.TENANT_PARAM) == TENANT
            assert sql.count(ch.TENANT_FILTER) == len(ch.tenant_tables_read(sql))
        self.tenants.append(TENANT)
        self.calls.append((sql, params))
        if self._responses:
            return self._responses.pop(0)
        return []

    @property
    def last_sql(self) -> str:
        return self.calls[-1][0] if self.calls else ""

    @property
    def last_params(self) -> dict:
        return self.calls[-1][1] if self.calls else {}


@pytest.fixture
def fake_query(monkeypatch):
    q = _FakeQuery()
    monkeypatch.setattr(ch, "query", q)
    return q


# ── ping_checks helpers ─────────────────────────────────────────────────────


async def test_get_latest_ping_per_host_argmax_and_keys(fake_query):
    fake_query.returns([
        {
            "host_id": 1,
            "_ts": datetime(2026, 4, 10, 12, 0, 0),
            "success": 1,
            "latency_ms": 12.5,
            "host_name": "router-01",
        },
        {
            "host_id": 2,
            "_ts": datetime(2026, 4, 10, 12, 0, 0),
            "success": 0,
            "latency_ms": None,
            "host_name": "switch-02",
        },
    ])

    result = await ch.get_latest_ping_per_host([1, 2, 3])

    # First the bounded query; then one unbounded lookup for the single host
    # (3) that had no row inside the window.
    assert len(fake_query.calls) == 2
    sql, params = fake_query.calls[0]
    sql = sql.lower()
    assert "from ping_checks" in sql
    assert "argmax" in sql
    assert "group by host_id" in sql
    assert "timestamp >= now() - tointervalhour" in sql
    assert params == {"hids": [1, 2, 3], "lb": ch.PING_LOOKBACK_HOURS}

    fallback_sql, fallback_params = fake_query.calls[1]
    assert "tointervalhour" not in fallback_sql.lower()
    assert fallback_params == {"hids": [3]}

    assert set(result.keys()) == {1, 2}
    assert result[1]["host_name"] == "router-01"
    assert result[2]["success"] == 0


async def test_get_latest_ping_per_host_no_fallback_when_all_found(fake_query):
    fake_query.returns([
        {"host_id": 1, "_ts": datetime(2026, 4, 10, 12, 0), "success": 1,
         "latency_ms": 1.0, "host_name": "a"},
    ])
    await ch.get_latest_ping_per_host([1])
    assert len(fake_query.calls) == 1


async def test_get_latest_ping_per_host_no_filter(fake_query):
    fake_query.returns([])
    await ch.get_latest_ping_per_host()
    sql = fake_query.last_sql.lower()
    assert "host_id in" not in sql  # global query, no host_id filter
    # ...but still bounded in time, so it never scans the 30-day table.
    assert "timestamp >= now() - tointervalhour" in sql
    assert len(fake_query.calls) == 1


async def test_get_latest_ping_per_host_unbounded_on_request(fake_query):
    fake_query.returns([])
    await ch.get_latest_ping_per_host([4], lookback_hours=None)
    assert "where tenant_id = {nodeglow_tenant:uint32} and host_id in" in " ".join(fake_query.last_sql.lower().split())
    assert "tointervalhour" not in fake_query.last_sql.lower()
    assert len(fake_query.calls) == 1


async def test_get_ping_uptime_aggregation(fake_query):
    fake_query.returns([
        {"host_id": 1, "total": 100, "ok": 99, "avg_latency": 12.3},
        {"host_id": 2, "total": 60, "ok": 60, "avg_latency": 4.5},
        {"host_id": 3, "total": 0,  "ok": 0,  "avg_latency": None},
    ])

    result = await ch.get_ping_uptime([1, 2, 3], hours=24)

    sql = fake_query.last_sql.lower()
    assert "from ping_checks" in sql
    assert "sumif" in sql
    assert "tointervalhour" in sql
    assert fake_query.last_params == {"h": 24, "hids": [1, 2, 3]}

    assert result[1]["uptime_pct"] == 99.0
    assert result[2]["uptime_pct"] == 100.0
    assert result[3]["uptime_pct"] is None  # zero-total → no percentage
    assert result[1]["avg_latency"] == 12.3


async def test_get_ping_history(fake_query):
    fake_query.returns([
        {"timestamp": datetime(2026, 4, 10, 12, 0), "success": 1, "latency_ms": 11.0},
        {"timestamp": datetime(2026, 4, 10, 12, 1), "success": 0, "latency_ms": None},
    ])
    rows = await ch.get_ping_history(host_id=42, hours=6)

    assert fake_query.last_params == {"hid": 42, "h": 6}
    sql = fake_query.last_sql.lower()
    assert "and host_id = {hid:uint32}" in sql
    assert "order by timestamp asc" in sql
    assert len(rows) == 2


async def test_get_offline_hosts_since_returns_only_all_failed(fake_query):
    # Simulated CH response: only host 5 has all-zero recent results
    fake_query.returns([{"host_id": 5}])
    result = await ch.get_offline_hosts_since([1, 5, 9], min_failures=3)

    assert result == [5]
    sql = fake_query.last_sql.lower()
    assert "grouparray" in sql
    assert "arraysum" in sql
    # Newest checks are chosen by sorting, not by an ORDER BY subquery whose
    # order aggregation does not have to preserve.
    assert "arrayreversesort" in sql
    assert "order by" not in sql
    # Bounded read: the last N checks are always inside the window.
    assert "timestamp >= now() - tointervalhour" in sql
    assert fake_query.last_params == {
        "hids": [1, 5, 9], "n": 3, "lb": ch.PING_LOOKBACK_HOURS,
    }


async def test_get_ping_status_transitions(fake_query):
    fake_query.returns([
        {"timestamp": datetime(2026, 4, 10, 12, 0), "success": 0, "latency_ms": None, "prev_success": 1},
        {"timestamp": datetime(2026, 4, 10, 10, 0), "success": 1, "latency_ms": 12.0, "prev_success": None},
    ])

    result = await ch.get_ping_status_transitions(host_id=7, hours=6)

    assert len(fake_query.calls) == 1
    sql = fake_query.last_sql.lower()
    assert "from ping_checks" in sql
    assert "laginframe" in sql
    assert "prev_success" in sql
    assert fake_query.last_params == {"hid": 7, "h": 6}
    assert len(result) == 2
    assert result[0]["success"] == 0
    assert result[1]["prev_success"] is None


async def test_get_syslog_events_for_host_requires_matcher():
    # Without host_id / host_name / host_source_ip the helper short-circuits
    # to avoid returning the entire syslog firehose.
    result = await ch.get_syslog_events_for_host(
        host_id=None, host_name="", host_source_ip="",
        since=datetime(2026, 4, 10, 0, 0),
    )
    assert result == []


async def test_get_syslog_events_for_host_builds_or_matchers(fake_query):
    fake_query.returns([
        {
            "received_at": datetime(2026, 4, 10, 12, 0),
            "severity": 3, "facility": 4,
            "hostname": "router-01", "app_name": "sshd",
            "message": "Failed password",
        },
    ])
    since = datetime(2026, 4, 10, 0, 0)
    rows = await ch.get_syslog_events_for_host(
        host_id=42,
        host_name="router-01",
        host_source_ip="10.0.0.1",
        since=since,
        max_severity=4,
        limit=50,
    )

    sql = fake_query.last_sql.lower()
    assert "from syslog_messages" in sql
    assert "severity <=" in sql
    assert "order by received_at desc" in sql
    p = fake_query.last_params
    assert p["hid"] == 42
    assert p["hname"] == "router-01"
    assert p["hsip"] == "10.0.0.1"
    assert p["max_sev"] == 4
    assert p["lim"] == 50
    assert p["since"] == since
    assert len(rows) == 1
    assert rows[0]["app_name"] == "sshd"


async def test_get_offline_hosts_short_circuits_empty():
    # No CH call should happen with empty inputs.
    result = await ch.get_offline_hosts_since([], min_failures=3)
    assert result == []
    result = await ch.get_offline_hosts_since([1, 2], min_failures=0)
    assert result == []


# ── agent_metrics helpers ───────────────────────────────────────────────────


async def test_get_latest_agent_metrics(fake_query):
    fake_query.returns([
        {
            "agent_id": 7,
            "_ts": datetime(2026, 4, 10, 12, 0),
            "agent_name": "vm-01",
            "cpu_pct": 23.5,
            "mem_pct": 67.0,
            "mem_used_mb": 4096.0,
            "mem_total_mb": 8192.0,
            "disk_pct": 45.0,
            "load_1": 0.5,
            "load_5": 0.4,
            "load_15": 0.3,
            "uptime_s": 86400,
            "rx_bytes": 12345.0,
            "tx_bytes": 6789.0,
            "data_json": "{}",
        },
    ])

    result = await ch.get_latest_agent_metrics([7])

    assert 7 in result
    assert result[7]["agent_name"] == "vm-01"
    assert result[7]["cpu_pct"] == 23.5
    sql = fake_query.last_sql.lower()
    assert "from agent_metrics" in sql
    assert "argmax" in sql
    assert "group by agent_id" in sql
    assert fake_query.last_params == {"aids": [7]}
    assert len(fake_query.calls) == 1


async def test_get_latest_agent_metrics_reads_payload_of_newest_rows_only(fake_query):
    """argMax(data_json) over the whole table read every payload ever stored.

    The newest timestamp per agent is resolved first (agent_id/timestamp only),
    so the payload columns are read for those rows alone.
    """
    await ch.get_latest_agent_metrics([7, 8])
    sql = " ".join(fake_query.last_sql.lower().split())
    assert "(agent_id, timestamp) in (select agent_id, max(timestamp) from agent_metrics" in sql
    # The agent filter applies inside the subquery and outside it.
    assert sql.count("agent_id in ({aids:array(uint32)})") == 2


async def test_get_latest_agent_metrics_without_ids_has_no_agent_filter(fake_query):
    await ch.get_latest_agent_metrics(None)
    sql = fake_query.last_sql.lower()
    assert "{aids" not in sql
    assert "max(timestamp) from agent_metrics" in " ".join(sql.split())
    assert fake_query.last_params == {}


async def test_get_agent_history_with_hours(fake_query):
    fake_query.returns([
        {"timestamp": datetime(2026, 4, 10, 12, i), "cpu_pct": 10 + i}
        for i in range(5)
    ])
    rows = await ch.get_agent_history(agent_id=3, limit=20, hours=2)

    assert len(rows) == 5
    sql = fake_query.last_sql.lower()
    assert "from agent_metrics" in sql
    assert "order by timestamp desc" in sql
    assert "tointervalhour" in sql
    assert fake_query.last_params == {"aid": 3, "lim": 20, "h": 2}


async def test_get_agent_history_without_hours(fake_query):
    fake_query.returns([])
    await ch.get_agent_history(agent_id=3, limit=60)
    assert "h" not in fake_query.last_params
    sql = fake_query.last_sql.lower()
    assert "tointervalhour" not in sql


# ── bandwidth_metrics helpers ───────────────────────────────────────────────


async def test_get_latest_bandwidth_per_iface(fake_query):
    fake_query.returns([
        {
            "source_type": "agent",
            "source_id": "1",
            "interface_name": "eth0",
            "_ts": datetime(2026, 4, 10, 12, 0),
            "source_name": "vm-01",
            "rx_bytes": 1000,
            "tx_bytes": 500,
            "rx_rate_bps": 8000,
            "tx_rate_bps": 4000,
        },
    ])

    rows = await ch.get_latest_bandwidth_per_iface(source_type="agent", since_hours=1)

    sql = fake_query.last_sql.lower()
    assert "from bandwidth_metrics" in sql
    assert "argmax" in sql
    assert "group by source_type, source_id, interface_name" in sql
    assert fake_query.last_params == {"h": 1, "st": "agent"}
    assert rows[0]["source_name"] == "vm-01"


async def test_get_bandwidth_history_ch_filters_compose(fake_query):
    fake_query.returns([])
    await ch.get_bandwidth_history_ch(
        source_type="proxmox",
        source_id="42",
        interface_name="vmbr0",
        hours=12,
        limit=500,
    )

    p = fake_query.last_params
    assert p["st"] == "proxmox"
    assert p["sid"] == "42"
    assert p["iface"] == "vmbr0"
    assert p["h"] == 12
    assert p["lim"] == 500
    sql = fake_query.last_sql.lower()
    assert "from bandwidth_metrics" in sql
    assert "order by timestamp asc" in sql


async def test_get_previous_bandwidth_sample_returns_none_when_empty(fake_query):
    fake_query.returns([])
    result = await ch.get_previous_bandwidth_sample("agent", "1", "eth0")
    assert result is None


async def test_get_previous_bandwidth_sample_returns_first(fake_query):
    fake_query.returns([
        {"timestamp": datetime(2026, 4, 10, 11, 59), "rx_bytes": 100, "tx_bytes": 50},
    ])
    result = await ch.get_previous_bandwidth_sample("agent", "1", "eth0")
    assert result is not None
    assert result["rx_bytes"] == 100
    sql = fake_query.last_sql.lower()
    assert "limit 1" in sql
    assert "order by timestamp desc" in sql
    assert fake_query.last_params == {
        "st": "agent",
        "sid": "1",
        "iface": "eth0",
    }


# ── schema migrations ───────────────────────────────────────────────────────


async def test_migrations_drop_unused_aggregate_and_fix_syslog_ttl(monkeypatch):
    issued: list[str] = []

    class FakeClient:
        async def command(self, ddl):
            issued.append(" ".join(ddl.split()))

    monkeypatch.setattr(ch, "_schemas_applied", False)
    await ch._ensure_schemas(FakeClient())

    drop_mv = issued.index("DROP VIEW IF EXISTS syslog_aggregated_mv")
    drop_tbl = issued.index("DROP TABLE IF EXISTS syslog_aggregated")
    # The view must go before its target table, or inserts would fail in between.
    assert drop_mv < drop_tbl
    assert "ALTER TABLE syslog_messages MODIFY SETTING ttl_only_drop_parts = 0" in issued


def test_init_sql_has_no_aggregate_view_and_row_level_ttl_setting():
    from pathlib import Path

    sql = (Path(__file__).resolve().parents[3] / "clickhouse" / "init.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS syslog_aggregated" not in sql
    assert "CREATE MATERIALIZED VIEW" not in sql
    syslog_ddl = sql.split("CREATE TABLE IF NOT EXISTS syslog_messages")[1].split(";")[0]
    assert "ttl_only_drop_parts = 0" in syslog_ddl


def test_clickhouse_compression_defaults_to_lz4():
    assert ch.CLICKHOUSE_COMPRESSION == "lz4"


# ── syslog time windows ─────────────────────────────────────────────────────


def test_received_since_clause_keeps_received_at_and_adds_prune_bound():
    from datetime import timedelta

    since = datetime(2026, 4, 10, 12, 0)
    sql, params = ch.received_since_clause(since, skew_hours=6)

    assert "received_at >= {since:DateTime64(3)}" in sql
    # The pruning predicate is on the partition / sort-key column.
    assert "timestamp >= {since_prune:DateTime64(3)}" in sql
    assert params == {"since": since, "since_prune": since - timedelta(hours=6)}


def test_where_clauses_prunes_on_timestamp():
    since = datetime(2026, 4, 10, 12, 0)
    where, params = ch._where_clauses(since, q="error")

    assert "received_at >= {since:DateTime64(3)}" in where
    assert "timestamp >= {since_prune:DateTime64(3)}" in where
    assert params["since"] == since
    assert params["since_prune"] < since
    # Free-text search keeps substring semantics.
    assert "positionCaseInsensitive(message, {q0:String}) > 0" in where


def test_where_clauses_search_covers_the_program_name():
    """A search for "sshd" finds sshd's messages, whose text rarely names it (#270)."""
    where, params = ch._where_clauses(datetime(2026, 4, 10, 12, 0), q="sshd")

    assert ("(positionCaseInsensitive(message, {q0:String}) > 0 "
            "OR positionCaseInsensitive(app_name, {q0:String}) > 0)") in where
    assert params["q0"] == "sshd"


async def test_query_syslog_messages_filters_app_exactly(fake_query):
    await ch.query_syslog_messages(datetime(2026, 4, 10, 12, 0), app="sshd")

    assert "app_name = {exact_app:String}" in fake_query.last_sql
    assert fake_query.last_params["exact_app"] == "sshd"


async def test_syslog_apps_leaves_out_messages_without_a_program(fake_query):
    await ch.syslog_apps(datetime(2026, 4, 10, 12, 0), limit=3)

    assert "app_name != ''" in fake_query.last_sql
    assert "GROUP BY app_name" in fake_query.last_sql
    assert "LIMIT 4" in fake_query.last_sql


async def test_get_syslog_events_for_host_prunes_on_timestamp(fake_query):
    since = datetime(2026, 4, 10, 0, 0)
    await ch.get_syslog_events_for_host(
        host_id=1, host_name="", host_source_ip="", since=since,
    )
    sql = fake_query.last_sql
    assert "received_at >= {since:DateTime64(3)}" in sql
    assert "timestamp >= {since_prune:DateTime64(3)}" in sql
    assert fake_query.last_params["since_prune"] < since


async def test_count_syslog_by_host_is_one_grouped_query(fake_query):
    fake_query.returns([{"host_id": 3, "cnt": 7}, {"host_id": None, "cnt": 1}])
    since = datetime(2026, 4, 10, 12, 0)
    result = await ch.count_syslog_by_host([3, 4], since, max_severity=3)

    assert len(fake_query.calls) == 1
    sql = fake_query.last_sql.lower()
    assert "group by host_id" in sql
    assert "severity <= {max_sev:int8}" in sql
    assert fake_query.last_params == {"hids": [3, 4], "t": since, "max_sev": 3}
    assert result == {3: 7}


async def test_count_syslog_by_host_short_circuits(fake_query):
    assert await ch.count_syslog_by_host([], datetime(2026, 4, 10)) == {}
    assert fake_query.calls == []


async def test_count_syslog_received_by_key(fake_query):
    fake_query.returns([{"host_key": "10.0.0.1", "cnt": 42}, {"host_key": "host:9", "cnt": 5}])
    since = datetime(2026, 4, 10, 12, 0)
    result = await ch.count_syslog_received_by_key(since, ["10.0.0.1", "host:9"])

    sql = fake_query.last_sql
    assert "received_at >= {since:DateTime64(3)}" in sql
    assert "timestamp >= {since_prune:DateTime64(3)}" in sql
    assert f"{ch.HOST_KEY_SQL} IN ({{keys:Array(String)}})" in sql
    assert "GROUP BY host_key" in sql
    assert fake_query.last_params["keys"] == ["10.0.0.1", "host:9"]
    assert result == {"10.0.0.1": 42, "host:9": 5}
    # An explicitly empty filter means "nobody", not "everybody".
    assert await ch.count_syslog_received_by_key(since, []) == {}
    assert len(fake_query.calls) == 1


def test_guard_rejects_rollup_read_without_tenant():
    with pytest.raises(TenantContextError):
        ch._check_tenant_predicates("SELECT * FROM ping_checks_5m WHERE host_id = 1")


def test_guard_accepts_rollup_read_with_tenant():
    ch._check_tenant_predicates(f"SELECT * FROM agent_metrics_1d WHERE {ch.TENANT_FILTER}")


def test_row_policies_cover_rollup_tables():
    stmts = " ".join(ch.row_policy_statements("u", None, "db", tables=ch.TENANT_READ_TABLES))
    for t in rollups.ROLLUP_TABLES:
        assert f"ON `db`.`{t}` FOR SELECT" in stmts


def test_rebuild_still_iterates_raw_tables_only():
    assert ch.TENANT_TABLES == ("syslog_messages", "ping_checks", "agent_metrics", "bandwidth_metrics")


async def test_provisioning_skips_missing_rollups(monkeypatch):
    async def only_5m(client):
        return ("ping_checks_5m",)

    monkeypatch.setattr(rollups, "existing_rollup_tables", only_5m)

    class Result:
        result_rows: list = []

    class Client:
        def __init__(self):
            self.commands: list[str] = []

        async def query(self, sql, parameters=None, **kw):
            return Result()

        async def command(self, sql, parameters=None, **kw):
            self.commands.append(sql)

    client = Client()
    await ch.provision_tenant_user(client, "http://u:pw@h:8123/db")
    joined = " ".join(client.commands)
    assert "`ping_checks_5m`" in joined
    assert "agent_metrics_5m" not in joined
    assert "`ping_checks`" in joined


async def test_existing_rollup_tables_filters_system_tables():
    class Result:
        result_rows = [("agent_metrics_1h",), ("ping_checks_5m",)]

    client = AsyncMock()
    client.query.return_value = Result()
    got = await rollups.existing_rollup_tables(client)
    assert got == tuple(t for t in rollups.ROLLUP_TABLES if t in {"agent_metrics_1h", "ping_checks_5m"})


def test_table_filters_name_every_rollup_table():
    f = ch._table_filters(7)
    for t in rollups.ROLLUP_TABLES:
        assert f"'{t}': 'tenant_id = 7'" in f


def test_revoke_statements_default_covers_rollups():
    stmts = " ".join(ch.revoke_statements("u", "db"))
    for t in rollups.ROLLUP_TABLES:
        assert f"`db`.`{t}`" in stmts
