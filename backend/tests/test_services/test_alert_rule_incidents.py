"""Ping and integration alert rules open an incident, like syslog rules do,
keep it open while the condition holds and resolve it when it no longer does."""
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from models.alert_rule import AlertRule
from models.incident import Incident, IncidentEvent
from models.integration import Snapshot
from models.ping import PingHost
from services import rules
from services.correlation import _auto_resolve


@pytest.fixture(autouse=True)
def _fresh_match_state():
    rules._consecutive_matches.clear()
    yield
    rules._consecutive_matches.clear()


async def _ping_rule(db, **extra):
    host = PingHost(name="Printer", hostname="printer.test")
    db.add(host)
    await db.flush()
    rule = AlertRule(name="Printer offline", source_type="ping", source_id=host.id,
                     field_path="success", operator="is_false", severity="critical",
                     required_consecutive=1, **extra)
    db.add(rule)
    await db.commit()
    return host, rule


def _ping_down(host_id):
    return patch("services.clickhouse_client.get_latest_ping_per_host", new_callable=AsyncMock,
                 return_value={host_id: {"success": False, "latency_ms": None}})


async def _incidents(db):
    return (await db.execute(select(Incident))).scalars().all()


async def test_ping_rule_opens_one_incident_for_the_host(db):
    host, rule = await _ping_rule(db, notify_channels="webhook")

    with _ping_down(host.id), patch("notifications.notify", new_callable=AsyncMock) as notify:
        assert await rules.evaluate_rules(db) == 1

    [incident] = await _incidents(db)
    assert incident.rule == f"alert_rule_{rule.id}"
    assert incident.title == "Rule: Printer offline"
    assert incident.severity == "critical"
    assert incident.status == "open"
    assert json.loads(incident.host_ids) == [host.id]
    notify.assert_awaited_once()
    assert notify.call_args.args[0] == "🔴 Incident: Rule: Printer offline"
    assert notify.call_args.kwargs["channels"] == ["webhook"]
    assert notify.call_args.kwargs["link_path"] == f"/incidents/{incident.id}"
    assert notify.call_args.args[1] == (
        "Rule 'Printer offline' triggered: success = False (is false) on ping/Printer")
    await db.refresh(rule)
    assert rule.last_triggered_at is not None


async def test_repeat_after_cooldown_updates_the_incident_without_a_message(db):
    host, rule = await _ping_rule(db, cooldown_minutes=5)

    with _ping_down(host.id), patch("notifications.notify", new_callable=AsyncMock) as notify:
        await rules.evaluate_rules(db)
        [incident] = await _incidents(db)
        incident.updated_at = datetime.utcnow() - timedelta(minutes=9)
        rule.last_triggered_at = datetime.utcnow() - timedelta(minutes=6)
        await db.commit()
        notify.reset_mock()

        assert await rules.evaluate_rules(db) == 1

    [again] = await _incidents(db)
    assert again.id == incident.id
    assert again.updated_at > datetime.utcnow() - timedelta(minutes=1)
    notify.assert_not_awaited()


async def test_open_incident_is_refreshed_during_a_long_cooldown(db):
    """A cooldown longer than the resolve timeout (10 minutes) must not let the
    incident resolve while the host is still down, and one match is enough to
    keep an open incident open."""
    host, rule = await _ping_rule(db, cooldown_minutes=60)

    with _ping_down(host.id), patch("notifications.notify", new_callable=AsyncMock) as notify:
        await rules.evaluate_rules(db)
        [incident] = await _incidents(db)
        incident.updated_at = datetime.utcnow() - timedelta(minutes=9)
        rule.required_consecutive = 3
        await db.commit()
        notify.reset_mock()

        await rules.evaluate_rules(db)  # within the cooldown
        notify.assert_not_awaited()

    await db.refresh(incident)
    assert incident.updated_at > datetime.utcnow() - timedelta(minutes=1)
    with patch("services.correlation._get_offline_hosts", new_callable=AsyncMock, return_value=[]), \
         patch("notifications.notify", new_callable=AsyncMock):
        await _auto_resolve(db)
    assert incident.status == "open"


async def test_integration_rule_opens_an_incident_and_resolves_when_no_longer_met(db):
    rule = AlertRule(name="Too many targets down", source_type="prometheus",
                     field_path="targets_down", operator="gt", threshold="2",
                     severity="warning", required_consecutive=1, notify_channels="ntfy")
    db.add(rule)
    db.add(Snapshot(entity_type="prometheus", entity_id=7, ok=True,
                    data_json=json.dumps({"targets_down": 5})))
    await db.commit()

    with patch("notifications.notify", new_callable=AsyncMock) as notify:
        assert await rules.evaluate_rules(db) == 1
        [incident] = await _incidents(db)
        assert incident.rule == f"alert_rule_{rule.id}"
        assert json.loads(incident.host_ids) == []
        assert "targets_down = 5" in notify.call_args.args[1]

        # Condition gone: nothing refreshes it, the timeout resolves it.
        notify.reset_mock()
        incident.updated_at = datetime.utcnow() - timedelta(minutes=11)
        await db.commit()
        with patch("services.correlation._get_offline_hosts", new_callable=AsyncMock, return_value=[]):
            await _auto_resolve(db)
        await db.commit()

    [incident] = await _incidents(db)
    assert incident.status == "resolved"
    notify.assert_awaited_once()
    assert notify.call_args.args[0] == "✅ Resolved: Rule: Too many targets down"
    assert notify.call_args.kwargs["channels"] == ["ntfy"]
    events = (await db.execute(
        select(IncidentEvent.event_type).where(IncidentEvent.incident_id == incident.id)
        .order_by(IncidentEvent.id)
    )).scalars().all()
    assert events[0] == "created" and events[-1] == "resolved"


async def test_rule_opens_a_new_incident_after_the_last_one_resolved(db):
    host, rule = await _ping_rule(db)

    with _ping_down(host.id), patch("notifications.notify", new_callable=AsyncMock) as notify:
        await rules.evaluate_rules(db)
        [first] = await _incidents(db)
        first.status = "resolved"
        first.resolved_at = datetime.utcnow()
        rule.last_triggered_at = datetime.utcnow() - timedelta(minutes=30)
        await db.commit()

        await rules.evaluate_rules(db)

    incidents = await _incidents(db)
    assert len(incidents) == 2
    assert notify.await_count == 2


async def test_syslog_rule_notifies_only_its_channels(db):
    rule = AlertRule(name="Disk errors", source_type="syslog", field_path="message",
                     operator="contains", threshold="I/O error", severity="warning",
                     required_consecutive=1, notify_channels="email")
    db.add(rule)
    await db.commit()

    with patch("services.rules._evaluate_syslog_rule", new_callable=AsyncMock, return_value=4), \
         patch("notifications.notify", new_callable=AsyncMock) as notify:
        assert await rules.evaluate_rules(db) == 1

    [incident] = await _incidents(db)
    assert incident.rule == f"alert_rule_{rule.id}"
    notify.assert_awaited_once()
    assert notify.call_args.kwargs["channels"] == ["email"]
