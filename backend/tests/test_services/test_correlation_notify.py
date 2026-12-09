"""Tests for correlation engine notification integration."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from models.incident import Incident, IncidentEvent
from services.correlation import (
    _find_or_create_incident,
    _auto_resolve,
)


async def test_new_incident_sends_notification(db):
    """Creating a new incident should trigger a notification."""
    with patch("notifications.notify", new_callable=AsyncMock) as mock_notify:
        incident = await _find_or_create_incident(
            db,
            rule="test_rule",
            title="Test Host Offline",
            severity="critical",
            host_ids=[1],
            event_type="host_down",
            summary="Test host is down",
        )
        await db.commit()

        assert incident is not None
        assert incident.rule == "test_rule"
        mock_notify.assert_called_once()
        call_args = mock_notify.call_args
        assert "Test Host Offline" in call_args[0][0]
        assert call_args[1]["severity"] == "critical"


async def test_existing_incident_no_duplicate_notification(db):
    """Appending to existing incident should NOT send notification."""
    with patch("notifications.notify", new_callable=AsyncMock) as mock_notify:
        # Create initial incident
        inc1 = await _find_or_create_incident(
            db, rule="test_rule", title="Host Down",
            severity="critical", host_ids=[1],
            event_type="host_down", summary="Down",
        )
        await db.flush()
        mock_notify.assert_called_once()
        mock_notify.reset_mock()

        # Same rule + host → should append, not create new
        inc2 = await _find_or_create_incident(
            db, rule="test_rule", title="Host Down",
            severity="critical", host_ids=[1],
            event_type="host_down", summary="Still down",
        )
        await db.commit()

        assert inc1.id == inc2.id
        mock_notify.assert_not_called()


async def test_auto_resolve_sends_notification(db):
    """Auto-resolving an incident should send a resolve notification."""
    # Create an open incident with no matching offline hosts
    incident = Incident(
        rule="integration_host",
        title="Server offline",
        severity="warning",
        host_ids_hash="abc123",
        status="open",
        created_at=datetime.utcnow() - timedelta(minutes=30),
        updated_at=datetime.utcnow() - timedelta(minutes=5),
    )
    db.add(incident)
    await db.flush()

    with patch("notifications.notify", new_callable=AsyncMock) as mock_notify, \
         patch("services.correlation._get_offline_hosts", new_callable=AsyncMock, return_value=[]):
        await _auto_resolve(db)
        await db.commit()

        # Should have sent resolve notification
        mock_notify.assert_called_once()
        assert "Resolved" in mock_notify.call_args[0][0]


async def test_syslog_spike_auto_resolve(db):
    """Syslog spike incident auto-resolves after 10min of silence."""
    incident = Incident(
        rule="syslog_spike",
        title="Syslog spike: 50 errors",
        severity="warning",
        host_ids_hash="000",
        status="open",
        created_at=datetime.utcnow() - timedelta(minutes=20),
        updated_at=datetime.utcnow() - timedelta(minutes=15),  # >10min ago
    )
    db.add(incident)
    await db.flush()

    with patch("notifications.notify", new_callable=AsyncMock) as mock_notify, \
         patch("services.correlation._get_offline_hosts", new_callable=AsyncMock, return_value=[]):
        await _auto_resolve(db)
        await db.commit()

        assert incident.status == "resolved"
        mock_notify.assert_called_once()


async def test_timeout_resolve_says_what_ended(db):
    """Each inactivity-resolved rule names its own reason, not the syslog one."""
    stale = datetime.utcnow() - timedelta(minutes=15)
    incidents = {}
    for rule, title in (("log_anomaly", "Log volume anomaly: paperless"),
                        ("learned_precursor_integration_fail", "Predicted: Integration Fail")):
        inc = Incident(rule=rule, title=title, severity="warning",
                       host_ids_hash=rule, status="open",
                       created_at=stale, updated_at=stale)
        db.add(inc)
        incidents[rule] = inc
    await db.flush()

    with patch("notifications.notify", new_callable=AsyncMock) as mock_notify, \
         patch("services.correlation._get_offline_hosts", new_callable=AsyncMock, return_value=[]):
        await _auto_resolve(db)
        await db.commit()

    reasons = {
        rule: (await db.execute(
            select(IncidentEvent.summary).where(
                IncidentEvent.incident_id == inc.id, IncidentEvent.event_type == "resolved")
        )).scalar_one()
        for rule, inc in incidents.items()
    }
    assert reasons["log_anomaly"] == "Auto-resolved: log volume back within its baseline"
    assert reasons["learned_precursor_integration_fail"] == \
        "Auto-resolved: precursor not seen again for 10 minutes"

    bodies = {c.args[0]: c.args[1] for c in mock_notify.call_args_list}
    assert bodies["✅ Resolved: Predicted: Integration Fail"] == \
        "Auto-resolved: precursor not seen again for 10 minutes"
    assert not any("error rate" in b for b in bodies.values())
    # log_anomaly is silent: resolved, but nobody is told.
    assert "✅ Resolved: Log volume anomaly: paperless" not in bodies


async def test_silent_rule_opens_without_notification(db):
    """A log volume anomaly is shown, never sent."""
    with patch("notifications.notify", new_callable=AsyncMock) as mock_notify:
        incident = await _find_or_create_incident(
            db, rule="log_anomaly", title="Log volume anomaly: prxmx02",
            severity="info", host_ids=[1],
            event_type="syslog_error", summary="prxmx02: 1559/hr (baseline: 586/hr ± 14)",
        )
        await db.commit()

    assert incident.id is not None
    assert incident.status == "open"
    mock_notify.assert_not_called()
