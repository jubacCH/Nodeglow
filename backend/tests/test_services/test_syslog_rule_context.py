"""A syslog rule's incident names the hosts whose lines matched, and the
incident detail names the rule and how to find its lines (#276)."""
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from models.alert_rule import AlertRule
from models.incident import Incident
from models.ping import PingHost
from services import rules


@pytest.fixture(autouse=True)
def _fresh_match_state():
    rules._consecutive_matches.clear()
    yield
    rules._consecutive_matches.clear()


async def _syslog_rule(db):
    rule = AlertRule(name="Disk errors on NAS", source_type="syslog", field_path="message",
                     operator="contains", threshold="EXT4-fs error", severity="warning",
                     required_consecutive=1)
    db.add(rule)
    await db.commit()
    return rule


def _matching(count, host_ids):
    return (
        patch("services.rules._evaluate_syslog_rule", new_callable=AsyncMock, return_value=count),
        patch("services.rules._syslog_rule_host_ids", new_callable=AsyncMock, return_value=host_ids),
    )


async def _run(db, count, host_ids):
    a, b = _matching(count, host_ids)
    with a, b, patch("notifications.notify", new_callable=AsyncMock):
        return await rules.evaluate_rules(db)


async def test_incident_names_the_hosts_that_sent_matching_lines(db):
    nas = PingHost(name="nas", hostname="nas.test")
    db.add(nas)
    await db.flush()
    rule = await _syslog_rule(db)

    # 999 is no host (deleted since the line came in): left out.
    assert await _run(db, 68, [nas.id, 999]) == 1

    [incident] = (await db.execute(select(Incident))).scalars().all()
    assert incident.rule == f"alert_rule_{rule.id}"
    assert json.loads(incident.host_ids) == [nas.id]


async def test_hosts_add_up_while_the_incident_is_open(db):
    nas = PingHost(name="nas", hostname="nas.test")
    nas2 = PingHost(name="nas2", hostname="nas2.test")
    db.add_all([nas, nas2])
    await db.flush()
    await _syslog_rule(db)

    await _run(db, 3, [nas.id])
    await _run(db, 2, [nas2.id])
    # A cycle whose matches came from senders that are no host keeps both.
    await _run(db, 1, [])

    [incident] = (await db.execute(select(Incident))).scalars().all()
    assert json.loads(incident.host_ids) == sorted([nas.id, nas2.id])


async def test_unreadable_hosts_do_not_stop_the_incident(db):
    await _syslog_rule(db)
    a = patch("services.rules._evaluate_syslog_rule", new_callable=AsyncMock, return_value=5)
    b = patch("services.rules._syslog_rule_host_ids", new_callable=AsyncMock,
              side_effect=ConnectionError("clickhouse gone"))
    with a, b, patch("notifications.notify", new_callable=AsyncMock):
        assert await rules.evaluate_rules(db) == 1
    [incident] = (await db.execute(select(Incident))).scalars().all()
    assert json.loads(incident.host_ids) == []


async def test_host_query_uses_the_rule_condition():
    rule = SimpleNamespace(source_type="syslog", field_path="message",
                           operator="contains", threshold="EXT4-fs error")
    query = AsyncMock(return_value=[{"host_id": 4}, {"host_id": 9}])
    with patch("services.clickhouse_client.query", new=query):
        assert await rules._syslog_rule_host_ids(rule, datetime(2026, 12, 30, 12, 0)) == [4, 9]
    sql, params = query.await_args.args[:2]
    assert "positionCaseInsensitive(message, {pat:String}) > 0" in sql
    assert "host_id > 0" in sql
    assert params["pat"] == "EXT4-fs error"
    assert params["t"] == datetime(2026, 12, 30, 11, 59)


async def test_host_query_skipped_for_a_rule_that_cannot_match():
    rule = SimpleNamespace(source_type="syslog", field_path="severity",
                           operator="contains", threshold="3")
    query = AsyncMock()
    with patch("services.clickhouse_client.query", new=query):
        assert await rules._syslog_rule_host_ids(rule, datetime.utcnow()) == []
    query.assert_not_awaited()


@pytest.mark.parametrize("field,op,thr,expected", [
    ("message", "contains", "EXT4-fs error", {"search": "EXT4-fs error"}),
    ("app_name", "contains", "smartd", {"search": "smartd"}),
    ("app_name", "eq", "sshd", {"app": "sshd"}),
    ("hostname", "eq", "nas", {"hostname": "nas"}),
    ("severity", "lte", "3", {"severity": "3"}),
    ("severity", "lt", "3", {"severity": "2"}),
    ("severity", "lt", "0", {}),
    ("severity", "gt", "3", {}),
    ("message", "regex", "EXT4.*error", {}),
    ("message", "not_contains", "ok", {}),
    ("message", "contains", "", {}),
])
def test_log_filter_of_a_syslog_rule(field, op, thr, expected):
    rule = SimpleNamespace(source_type="syslog", field_path=field, operator=op, threshold=thr)
    assert rules.syslog_log_filter(rule) == expected


def test_no_log_filter_for_other_rules():
    rule = SimpleNamespace(source_type="ping", field_path="success", operator="is_false", threshold=None)
    assert rules.syslog_log_filter(rule) is None
