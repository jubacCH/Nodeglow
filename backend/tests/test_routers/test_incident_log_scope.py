"""The error analysis of an incident only covers what belongs to it (#262).

Incidents with hosts read the syslog errors of those hosts only; log
incidents without hosts read the whole period, labelled as such; other
incidents without hosts (self check, integration) read nothing.
"""
from datetime import datetime
from unittest.mock import AsyncMock, patch

from tests.test_routers.conftest import make_client


def _syslog_only(rows):
    """A ClickHouse stand-in that answers the syslog read; other reads get nothing."""
    async def fake(sql, params=None, *args, **kwargs):
        return list(rows) if "FROM syslog_messages" in sql else []
    return AsyncMock(side_effect=fake)


def _syslog_call(query):
    calls = [c for c in query.await_args_list if "FROM syslog_messages" in c.args[0]]
    return calls[0].args[:2] if calls else None


def _row(hostname, message):
    return {"timestamp": datetime.utcnow(), "hostname": hostname, "severity": 3,
            "app_name": "nginx", "message": message, "template_hash": ""}


async def test_host_incident_reads_only_its_hosts():
    async with make_client() as (client, sf):
        from models.incident import Incident
        from models.ping import PingHost

        async with sf() as db:
            a = PingHost(name="core-sw-a", hostname="192.0.2.11")
            b = PingHost(name="core-sw-b", hostname="Core-SW-B.example.net")
            db.add_all([a, b])
            await db.flush()
            inc = Incident(rule="multi_host_down", title="Network issue: 2 hosts down",
                           severity="critical", status="open",
                           host_ids_hash=f"h:{a.id},{b.id}", host_ids=f"[{a.id},{b.id}]")
            db.add(inc)
            await db.commit()
            ids, inc_id = sorted([a.id, b.id]), inc.id

        query = _syslog_only([_row("core-sw-a", "link down on uplink")])
        with patch("services.clickhouse_client.query", new=query):
            r = await client.get(f"/api/v1/incidents/{inc_id}")
        assert r.status_code == 200, r.text
        body = r.json()

        sql, params = _syslog_call(query)
        assert "host_id IN {log_hids:Array(Int32)}" in sql
        assert "source_ip IN {log_srcs:Array(String)}" in sql
        assert "lower(hostname) IN {log_names:Array(String)}" in sql
        assert params["log_hids"] == ids
        assert params["log_srcs"] == ["192.0.2.11", "Core-SW-B.example.net"]
        assert params["log_names"] == ["192.0.2.11", "core-sw-a", "core-sw-b", "core-sw-b.example.net"]
        assert body["log_scope"] == "hosts"
        assert body["log_analysis"]["summary"].startswith("1 error messages from the affected hosts")


async def test_log_incident_without_hosts_reads_the_period_labelled():
    async with make_client() as (client, sf):
        from models.incident import Incident

        async with sf() as db:
            inc = Incident(rule="syslog_spike", title="Syslog error spike: 80 errors in 5 min",
                           severity="warning", status="open", host_ids_hash="h:0", host_ids="[0]")
            db.add(inc)
            await db.commit()
            inc_id = inc.id

        query = _syslog_only([_row("shop", "upstream timed out"), _row("db1", "disk full")])
        with patch("services.clickhouse_client.query", new=query):
            r = await client.get(f"/api/v1/incidents/{inc_id}")
        assert r.status_code == 200, r.text
        body = r.json()

        sql, params = _syslog_call(query)
        assert "host_id" not in sql and "log_hids" not in params
        assert body["log_scope"] == "tenant"
        assert "across all hosts" in body["log_analysis"]["summary"]
        assert len(body["related_logs"]) == 2


async def test_incident_without_hosts_reads_no_logs():
    async with make_client() as (client, sf):
        from models.incident import Incident

        async with sf() as db:
            inc = Incident(rule="self_check", title="Nobody is told when Nodeglow itself stops",
                           severity="warning", status="open", host_ids_hash="heartbeat:unset")
            db.add(inc)
            await db.commit()
            inc_id = inc.id

        query = _syslog_only([_row("shop", "upstream timed out")])
        with patch("services.clickhouse_client.query", new=query):
            r = await client.get(f"/api/v1/incidents/{inc_id}")
        assert r.status_code == 200, r.text
        body = r.json()

        assert _syslog_call(query) is None
        assert body["log_scope"] is None
        assert body["log_analysis"] is None
        assert body["related_logs"] == []


async def test_rule_incident_names_its_rule_and_log_filter():
    """#276: the detail names the rule (not "Alert rule 2") and, for a
    syslog rule, the Logs filter that shows its matching lines."""
    async with make_client() as (client, sf):
        from models.alert_rule import AlertRule
        from models.incident import Incident

        async with sf() as db:
            rule = AlertRule(name="Disk errors on NAS", source_type="syslog", field_path="message",
                             operator="contains", threshold="EXT4-fs error", severity="warning")
            db.add(rule)
            await db.flush()
            inc = Incident(rule=f"alert_rule_{rule.id}", title="Rule: Disk errors on NAS",
                           severity="warning", status="open", host_ids_hash="h:0", host_ids="[]")
            gone = Incident(rule="alert_rule_999999", title="Rule: deleted", severity="warning",
                            status="open", host_ids_hash="h:0", host_ids="[]")
            db.add_all([inc, gone])
            await db.commit()
            rule_id, inc_id, gone_id = rule.id, inc.id, gone.id

        with patch("services.clickhouse_client.query", new=_syslog_only([])):
            body = (await client.get(f"/api/v1/incidents/{inc_id}")).json()
            gone_body = (await client.get(f"/api/v1/incidents/{gone_id}")).json()

        assert body["alert_rule"] == {
            "id": rule_id, "name": "Disk errors on NAS", "source_type": "syslog",
            "log_filter": {"search": "EXT4-fs error"},
        }
        assert gone_body["alert_rule"] is None
