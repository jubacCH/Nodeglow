"""Tests for the correlation engine helpers."""

import json
from datetime import datetime
from unittest.mock import AsyncMock, patch

from models.log_template import LogTemplate, PrecursorPattern
from services.correlation import (
    _find_or_create_incident,
    _host_ids_hash,
    _rule_precursor_observed,
)


async def test_host_ids_hash_deterministic():
    h1 = _host_ids_hash([1, 2, 3])
    h2 = _host_ids_hash([3, 1, 2])
    assert h1 == h2


async def test_host_ids_hash_different_for_different_ids():
    h1 = _host_ids_hash([1, 2])
    h2 = _host_ids_hash([1, 3])
    assert h1 != h2


async def test_find_or_create_new_incident(db):
    inc = await _find_or_create_incident(
        db,
        rule="test_rule",
        title="Test incident",
        severity="warning",
        host_ids=[1],
        event_type="created",
        summary="Host 1 is down",
    )
    await db.commit()

    assert inc.id is not None
    assert inc.rule == "test_rule"
    assert inc.status == "open"


async def test_find_or_create_dedup(db):
    inc1 = await _find_or_create_incident(
        db,
        rule="test_rule",
        title="Test incident",
        severity="warning",
        host_ids=[1],
        event_type="created",
        summary="First trigger",
    )
    await db.commit()

    inc2 = await _find_or_create_incident(
        db,
        rule="test_rule",
        title="Test incident",
        severity="warning",
        host_ids=[1],
        event_type="host_down",
        summary="Second trigger",
    )
    await db.commit()

    # Same incident should be returned (dedup by rule + host_ids_hash)
    assert inc1.id == inc2.id


async def test_find_or_create_different_hosts_creates_new(db):
    inc1 = await _find_or_create_incident(
        db, rule="r", title="t", severity="warning",
        host_ids=[1], event_type="created", summary="s1",
    )
    await db.commit()

    inc2 = await _find_or_create_incident(
        db, rule="r", title="t", severity="warning",
        host_ids=[2], event_type="created", summary="s2",
    )
    await db.commit()

    assert inc1.id != inc2.id


# ── Predictive precursor rule (Phase 7c learning loop) ──────────────────────


async def test_precursor_rule_creates_predictive_incident(db):
    """High-confidence precursor pattern observed in syslog → predictive incident."""
    # Seed: a learned template + a high-confidence precursor pointing at host_down
    tpl = LogTemplate(
        template_hash="abc123def456abcd",
        template="Failed password for <*> from <*>",
        example="Failed password for root from 1.2.3.4",
        count=100,
    )
    db.add(tpl)
    await db.flush()

    db.add(PrecursorPattern(
        template_id=tpl.id,
        precedes_event="host_down",
        confidence=0.9,
        avg_lead_time_sec=180,  # 3 min
        occurrence_count=25,
        total_checked=28,
    ))
    await db.commit()

    # Mock the CH query to "observe" this template right now
    fake_ch = AsyncMock(return_value=[
        {"template_hash": "abc123def456abcd", "host_id": 5},
    ])
    # Reset rule-hit tracker so the test isn't affected by other tests
    from services import correlation as _corr
    _corr._current_cycle_hits.clear()
    _corr._rule_hit_counts.clear()

    with patch("services.correlation.ch_query", fake_ch), \
         patch("notifications.notify", new_callable=AsyncMock):
        # First call — gets tracked but doesn't fire (min_cycles=2)
        await _rule_precursor_observed(db, min_cycles=2)
        # Second call — should fire
        await _rule_precursor_observed(db, min_cycles=2)
        await db.commit()

    # An incident should now exist with rule="learned_precursor"
    from models.incident import Incident, IncidentEvent
    from sqlalchemy import select
    incidents = (await db.execute(
        select(Incident).where(Incident.rule == "learned_precursor")
    )).scalars().all()
    assert len(incidents) == 1
    inc = incidents[0]
    assert "Predicted" in inc.title
    assert "90%" in inc.title or "90" in inc.title
    # Summary lives on the IncidentEvent
    events = (await db.execute(
        select(IncidentEvent).where(IncidentEvent.incident_id == inc.id)
    )).scalars().all()
    assert any("Failed password" in (e.summary or "") for e in events)


async def test_precursor_rule_skips_low_confidence(db):
    """Low-confidence patterns should not fire."""
    tpl = LogTemplate(template_hash="lowconf01abcdefa", template="x", count=1)
    db.add(tpl)
    await db.flush()
    db.add(PrecursorPattern(
        template_id=tpl.id,
        precedes_event="host_down",
        confidence=0.3,  # below default 0.7 threshold
        occurrence_count=20,
    ))
    await db.commit()

    fake_ch = AsyncMock(return_value=[
        {"template_hash": "lowconf01abcdefa", "host_id": 1},
    ])
    from services import correlation as _corr
    _corr._current_cycle_hits.clear()
    _corr._rule_hit_counts.clear()

    with patch("services.correlation.ch_query", fake_ch), \
         patch("notifications.notify", new_callable=AsyncMock):
        await _rule_precursor_observed(db, min_cycles=1)
        await db.commit()

    from models.incident import Incident
    from sqlalchemy import select
    incidents = (await db.execute(
        select(Incident).where(Incident.rule == "learned_precursor")
    )).scalars().all()
    assert len(incidents) == 0


async def test_precursor_rule_skips_few_occurrences(db):
    """High-confidence patterns with too few historical occurrences shouldn't fire."""
    tpl = LogTemplate(template_hash="rareobs01abcdefa", template="x", count=1)
    db.add(tpl)
    await db.flush()
    db.add(PrecursorPattern(
        template_id=tpl.id,
        precedes_event="host_down",
        confidence=0.95,
        occurrence_count=2,  # below default 5 threshold
    ))
    await db.commit()

    fake_ch = AsyncMock(return_value=[
        {"template_hash": "rareobs01abcdefa", "host_id": 1},
    ])
    from services import correlation as _corr
    _corr._current_cycle_hits.clear()
    _corr._rule_hit_counts.clear()

    with patch("services.correlation.ch_query", fake_ch), \
         patch("notifications.notify", new_callable=AsyncMock):
        await _rule_precursor_observed(db, min_cycles=1)
        await db.commit()

    from models.incident import Incident
    from sqlalchemy import select
    incidents = (await db.execute(
        select(Incident).where(Incident.rule == "learned_precursor")
    )).scalars().all()
    assert len(incidents) == 0


async def test_precursor_rule_skips_blacklisted_template_at_fire_time(db):
    """Even if a stale udhcpc row sits in the DB, the rule must not fire on it."""
    tpl = LogTemplate(
        template_hash="h_udhcpc_stale",
        template="udhcpc[<*>]: sending renew to server <*>",
        example="udhcpc[123]: sending renew to server 10.0.0.1",
    )
    db.add(tpl)
    await db.commit()
    await db.refresh(tpl)

    db.add(PrecursorPattern(
        template_id=tpl.id,
        precedes_event="host_down",
        confidence=0.95,
        occurrence_count=50,
        total_checked=50,
        avg_lead_time_sec=160,
        min_lead_time_sec=120,
        max_lead_time_sec=200,
        updated_at=datetime.utcnow(),
    ))
    await db.commit()

    ch_rows = [{"template_hash": "h_udhcpc_stale", "host_id": 1}]
    with patch("services.correlation.ch_query", new=AsyncMock(return_value=ch_rows)):
        await _rule_precursor_observed(db, min_cycles=1)

    from models.incident import Incident
    from sqlalchemy import select
    incidents = (await db.execute(
        select(Incident).where(Incident.rule == "learned_precursor")
    )).scalars().all()
    assert incidents == []


async def test_cleanup_incident_events_keeps_newest_meaningful(db):
    """Pruning drops old events but never the newest meaningful one per incident."""
    from datetime import timedelta

    from sqlalchemy import select
    from models.incident import Incident, IncidentEvent
    from services.correlation import cleanup_incident_events

    now = datetime.utcnow()
    old = now - timedelta(days=60)
    # inc1: every event is stale — its newest meaningful event must survive
    # anyway, because it backs the summary in the incident list.
    inc1 = Incident(rule="host_down_syslog", title="down", severity="critical", status="resolved")
    # inc2: has a recent meaningful event — its stale rows are free to go.
    inc2 = Incident(rule="syslog_spike", title="spike", severity="warning", status="open")
    db.add_all([inc1, inc2])
    await db.flush()
    db.add_all([
        IncidentEvent(incident_id=inc1.id, event_type="created",
                      summary="inc1 old created", timestamp=old),
        IncidentEvent(incident_id=inc1.id, event_type="host_down",
                      summary="inc1 newest meaningful", timestamp=old + timedelta(minutes=5)),
        IncidentEvent(incident_id=inc1.id, event_type="acknowledged",
                      summary="inc1 old ack marker", timestamp=old + timedelta(minutes=10)),
        IncidentEvent(incident_id=inc2.id, event_type="created",
                      summary="inc2 old created", timestamp=old),
        IncidentEvent(incident_id=inc2.id, event_type="host_up",
                      summary="inc2 recent event", timestamp=now - timedelta(hours=1)),
    ])
    await db.commit()

    deleted = await cleanup_incident_events(db, retention_days=30)
    await db.commit()

    remaining = (await db.execute(select(IncidentEvent.summary))).scalars().all()
    assert deleted == 3
    assert sorted(remaining) == ["inc1 newest meaningful", "inc2 recent event"]


# ── Cycle structure: offline hosts once, one transaction per rule ───────────


def _session_factory(db):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def factory():
        yield db

    return factory


_RULES = [
    "_rule_host_down", "_rule_multi_host_down", "_rule_integration_host",
    "_rule_port_error", "_rule_syslog_spike", "_rule_log_anomaly",
    "_rule_fleet_wide", "_rule_severity_trend", "_rule_content_anomaly",
    "_rule_precursor_observed",
]


def _patch_rules(stack, overrides=None):
    from services import correlation as corr

    mocks = {}
    for name in _RULES:
        m = (overrides or {}).get(name) or AsyncMock()
        stack.enter_context(patch.object(corr, name, new=m))
        mocks[name] = m
    return mocks


async def test_offline_hosts_are_computed_once_per_cycle(db):
    from contextlib import ExitStack

    from services import correlation as corr

    offline = [object()]
    get_offline = AsyncMock(return_value=offline)
    auto_resolve = AsyncMock(return_value=[])
    with ExitStack() as stack:
        stack.enter_context(patch.object(corr, "AsyncSessionLocal", _session_factory(db)))
        stack.enter_context(patch.object(corr, "_get_offline_hosts", new=get_offline))
        stack.enter_context(patch.object(corr, "_auto_resolve", new=auto_resolve))
        mocks = _patch_rules(stack)
        await corr.run_correlation()

    assert get_offline.await_count == 1
    for name in ("_rule_host_down", "_rule_multi_host_down", "_rule_integration_host"):
        assert mocks[name].await_args.kwargs["offline_hosts"] is offline
    assert auto_resolve.await_args.kwargs["offline_hosts"] is offline


async def test_a_failing_rule_does_not_discard_the_others(db):
    """One bad rule rolls back only its own transaction."""
    from contextlib import ExitStack

    from models.incident import Incident
    from services import correlation as corr
    from sqlalchemy import select

    async def broken(*a, **kw):
        raise RuntimeError("boom")

    async def creates_incident(db_, *a, **kw):
        await corr._find_or_create_incident(
            db_, rule="port_error", title="svc down", severity="warning",
            host_ids=[1], event_type="port_error", summary="s",
        )

    with ExitStack() as stack:
        stack.enter_context(patch.object(corr, "AsyncSessionLocal", _session_factory(db)))
        stack.enter_context(patch.object(corr, "_get_offline_hosts", new=AsyncMock(return_value=[])))
        stack.enter_context(patch.object(corr, "_auto_resolve", new=AsyncMock(return_value=[])))
        stack.enter_context(patch("notifications.notify", new=AsyncMock()))
        mocks = _patch_rules(stack, {
            "_rule_syslog_spike": AsyncMock(side_effect=broken),
            "_rule_port_error": AsyncMock(side_effect=creates_incident),
        })
        await corr.run_correlation()

    # Rules after the broken one still ran ...
    assert mocks["_rule_precursor_observed"].await_count == 1
    # ... and the incident from the healthy rule was committed.
    incidents = (await db.execute(select(Incident).where(Incident.rule == "port_error"))).scalars().all()
    assert len(incidents) == 1


async def test_unknown_offline_state_skips_host_rules_and_auto_resolve(db):
    """Auto-resolving against an unknown offline set would 'recover' every host."""
    from contextlib import ExitStack

    from services import correlation as corr

    auto_resolve = AsyncMock(return_value=[])
    with ExitStack() as stack:
        stack.enter_context(patch.object(corr, "AsyncSessionLocal", _session_factory(db)))
        stack.enter_context(patch.object(
            corr, "_get_offline_hosts", new=AsyncMock(side_effect=RuntimeError("ch down"))))
        stack.enter_context(patch.object(corr, "_auto_resolve", new=auto_resolve))
        mocks = _patch_rules(stack)
        await corr.run_correlation()

    assert mocks["_rule_host_down"].await_count == 0
    assert mocks["_rule_multi_host_down"].await_count == 0
    assert mocks["_rule_port_error"].await_count == 1
    assert auto_resolve.await_count == 0


def _host(i, name=None, hostname=None, **extra):
    from types import SimpleNamespace

    fields = {"ip_address": None, "source": "manual", "check_errors": None, **extra}
    return SimpleNamespace(id=i, name=name or f"h{i}", hostname=hostname or f"10.0.{i}.1", **fields)


def _reset_streaks():
    from services import correlation as corr

    corr._rule_hit_counts.clear()
    corr._current_cycle_hits.clear()


async def _events(db, incident_id):
    from models.incident import IncidentEvent
    from sqlalchemy import select

    return (await db.execute(
        select(IncidentEvent).where(IncidentEvent.incident_id == incident_id)
        .order_by(IncidentEvent.id)
    )).scalars().all()


async def _open(db, rule):
    from models.incident import Incident
    from sqlalchemy import select

    return (await db.execute(
        select(Incident).where(Incident.rule == rule,
                               Incident.status.in_(["open", "acknowledged"]))
    )).scalars().all()


async def test_a_single_host_down_opens_an_incident(db):
    """One host down on its own is an incident, with or without syslog errors.

    It used to be nothing at all for hosts behind a probe and for agent hosts,
    and a notification without an incident for the rest.
    """
    from services import correlation as corr

    _reset_streaks()
    hosts = [_host(1, check_errors='{"icmp": "timeout"}'), _host(2, source="agent")]
    counts = AsyncMock(return_value={2: 4})
    notify = AsyncMock()

    with patch("services.clickhouse_client.count_syslog_by_host", new=counts), \
         patch.object(corr, "_get_topology", new=AsyncMock(return_value={})), \
         patch("notifications.notify", new=notify):
        await corr._rule_host_down(db, min_cycles=1, offline_hosts=hosts)
        await db.commit()

    assert counts.await_count == 1, "syslog errors are counted in one query"
    incidents = {i.title: i for i in await _open(db, "host_down")}
    assert set(incidents) == {"Host down: h1", "Host down: h2"}
    assert all(i.severity == "critical" for i in incidents.values())
    assert notify.await_count == 2
    summaries = [call.args[1] for call in notify.await_args_list]
    assert any("icmp: timeout" in text for text in summaries)
    assert any("agent has stopped reporting" in text and "4 syslog errors" in text
               for text in summaries)


async def test_host_down_waits_for_the_grace_period(db):
    from services import correlation as corr

    _reset_streaks()
    with patch("services.clickhouse_client.count_syslog_by_host", new=AsyncMock(return_value={})), \
         patch.object(corr, "_get_topology", new=AsyncMock(return_value={})), \
         patch("notifications.notify", new=AsyncMock()):
        for cycle in range(1, 5):
            await corr._rule_host_down(db, min_cycles=2, offline_hosts=[_host(1)], grace_cycles=4)
            await db.commit()
            assert len(await _open(db, "host_down")) == (1 if cycle >= 4 else 0), cycle


async def test_hosts_of_a_group_outage_get_no_incident_each(db):
    """Three hosts down in one subnet are one multi_host_down, not three more."""
    from services import correlation as corr

    _reset_streaks()
    hosts = [_host(i, hostname=f"10.0.0.{i}") for i in (1, 2, 3)]
    with patch("services.clickhouse_client.count_syslog_by_host", new=AsyncMock(return_value={})), \
         patch.object(corr, "_get_topology", new=AsyncMock(return_value={})), \
         patch("notifications.notify", new=AsyncMock()):
        await corr._rule_host_down(db, min_cycles=1, offline_hosts=hosts)
        await corr._rule_multi_host_down(db, min_cycles=1, offline_hosts=hosts)
        await db.commit()

    assert await _open(db, "host_down") == []
    assert [i.title for i in await _open(db, "multi_host_down")] == [
        "Network issue: 3 hosts down in 10.0.0.0/24"]


async def test_an_outage_that_grows_stays_one_incident(db):
    """The key is the subnet: a fourth host does not open a second incident."""
    from services import correlation as corr

    _reset_streaks()
    notify = AsyncMock()
    with patch.object(corr, "_get_topology", new=AsyncMock(return_value={})), \
         patch("notifications.notify", new=notify):
        for n in (3, 4, 5):
            hosts = [_host(i, hostname=f"10.0.0.{i}") for i in range(1, n + 1)]
            await corr._rule_multi_host_down(db, min_cycles=1, offline_hosts=hosts)
            await db.commit()

    incidents = await _open(db, "multi_host_down")
    assert [i.title for i in incidents] == ["Network issue: 5 hosts down in 10.0.0.0/24"]
    assert json.loads(incidents[0].host_ids) == [1, 2, 3, 4, 5]
    assert notify.await_count == 1


async def _add_up_hosts(db, addresses):
    """Enabled hosts that are not offline: the healthy rest of the subnet."""
    from models.ping import PingHost

    # Ids far above the offline test hosts', which are not rows in the table.
    rows = [PingHost(id=1000 + n, name=f"up-{n}", hostname=addr, enabled=True, check_type="icmp")
            for n, addr in enumerate(addresses)]
    db.add_all(rows)
    await db.flush()
    return rows


async def _run_group_rules(db, offline):
    from services import correlation as corr

    with patch("services.clickhouse_client.count_syslog_by_host", new=AsyncMock(return_value={})), \
         patch.object(corr, "_get_topology", new=AsyncMock(return_value={})), \
         patch("notifications.notify", new=AsyncMock()) as notify:
        await corr._rule_host_down(db, min_cycles=1, offline_hosts=offline)
        await corr._rule_multi_host_down(db, min_cycles=1, offline_hosts=offline)
        await db.commit()
    return notify


async def test_a_few_down_hosts_in_a_healthy_subnet_are_no_network_issue(db):
    """#245: 3 down next to 50 up in one /24 are separate failures, not a network issue.

    They are as offline as a single host down, so the incident and its
    notification stay critical: a channel that only takes critical alerts
    must not go quiet because a third host failed.
    """
    _reset_streaks()
    await _add_up_hosts(db, [f"10.0.0.{i}" for i in range(100, 150)])
    offline = [_host(i, hostname=f"10.0.0.{i}") for i in (1, 2, 3)]
    notify = await _run_group_rules(db, offline)

    incidents = await _open(db, "multi_host_down")
    assert [(i.title, i.severity) for i in incidents] == [
        ("Multiple hosts down in 10.0.0.0/24", "critical")]
    assert [(c.args[0], c.kwargs["severity"]) for c in notify.await_args_list] == [
        ("🔴 Incident: Multiple hosts down in 10.0.0.0/24", "critical")]
    events = [e.summary for e in await _events(db, incidents[0].id)]
    assert events == ["3 of 53 hosts offline in 10.0.0.0/24, the others answer: h1, h2, h3"]


async def test_most_of_a_subnet_down_is_still_a_network_issue(db):
    """6 of 8 down in one /24 stays the critical network incident."""
    _reset_streaks()
    await _add_up_hosts(db, ["10.0.0.100", "10.0.0.101"])
    offline = [_host(i, hostname=f"10.0.0.{i}") for i in range(1, 7)]
    await _run_group_rules(db, offline)

    assert [(i.title, i.severity) for i in await _open(db, "multi_host_down")] == [
        ("Network issue: 6 hosts down in 10.0.0.0/24", "critical")]
    assert await _open(db, "host_down") == []


async def test_a_down_host_on_an_address_that_answers_is_not_counted(db):
    """A closed port on a shared, reachable address is not a network failure.

    Neither is a refused port or an HTTP status on an address of its own: the
    host is down by its own checks and gets its own incident.
    """
    _reset_streaks()
    await _add_up_hosts(db, ["10.0.0.50"])
    offline = [
        _host(1, hostname="10.0.0.1"), _host(2, hostname="10.0.0.2"),
        _host(3, name="legacy-crm", hostname="10.0.0.50",
              check_detail='{"tcp:8081": false}',
              check_errors='{"tcp:8081": "connection refused"}'),
        _host(4, name="web", hostname="10.0.0.4", check_detail='{"https": false}',
              check_errors='{"https": "status 503"}'),
    ]
    await _run_group_rules(db, offline)

    assert await _open(db, "multi_host_down") == [], "only two hosts are really gone"
    assert sorted(i.title for i in await _open(db, "host_down")) == [
        "Host down: h1", "Host down: h2", "Host down: legacy-crm", "Host down: web"]


async def test_a_failed_ping_counts_even_when_a_port_answers(db):
    """ICMP failed: the reasons of the other checks do not make it reachable."""
    from services import correlation as corr

    host = _host(1, hostname="10.0.0.1", check_detail='{"icmp": false, "https": false}',
                 check_errors='{"https": "status 503"}')
    assert corr._address_answers(host, set()) is False
    timed_out = _host(2, hostname="10.0.0.2", check_detail='{"tcp:22": false}',
                      check_errors='{"tcp:22": "timeout after 3s"}')
    assert corr._address_answers(timed_out, set()) is False


async def test_old_core_reasons_do_not_exempt_a_probe_host(db):
    """A probe writes no reasons: what is left from the core is out of date."""
    from services import correlation as corr

    host = _host(1, hostname="10.0.0.1", probe_id=7, check_detail='{"https": false}',
                 check_errors='{"https": "status 503"}')
    assert corr._address_answers(host, set()) is False
    core = _host(2, hostname="10.0.0.2", probe_id=None, check_detail='{"https": false}',
                 check_errors='{"https": "status 503"}')
    assert corr._address_answers(core, set()) is True


async def test_a_failed_check_without_a_reason_counts(db):
    """Every failed check needs an answered reason, not only the recorded ones."""
    from services import correlation as corr

    host = _host(1, hostname="10.0.0.1", check_detail='{"https": false, "ping": false}',
                 check_errors='{"https": "status 503"}')
    assert corr._address_answers(host, set()) is False
    no_detail = _host(2, hostname="10.0.0.2", check_errors='{"https": "status 503"}')
    assert corr._address_answers(no_detail, set()) is False


async def test_probe_hosts_with_old_reasons_still_make_a_network_issue(db):
    """A remote site behind a probe goes dark: its hosts form the network issue."""
    _reset_streaks()
    offline = [_host(i, hostname=f"10.0.0.{i}", probe_id=7, check_detail='{"https": false}',
                     check_errors='{"https": "status 503"}') for i in (1, 2, 3)]
    await _run_group_rules(db, offline)

    assert [(i.title, i.severity) for i in await _open(db, "multi_host_down")] == [
        ("Network issue: 3 hosts down in 10.0.0.0/24", "critical")]


async def test_an_outage_near_half_the_subnet_notifies_once(db):
    """Crossing the 50 % line back and forth changes the title, not the severity.

    3 of 9 down, then 6 of 9, then 3 of 9, then 6 of 9 again: one incident,
    critical throughout, one notification (when it opened), and each change
    of the count in the timeline.
    """
    _reset_streaks()
    up = await _add_up_hosts(db, [f"10.0.0.{i}" for i in range(10, 16)])
    await db.commit()
    few = [_host(i, hostname=f"10.0.0.{i}") for i in (1, 2, 3)]
    many = few + [_host(i, hostname=f"10.0.0.{i}") for i in (10, 11, 12)]

    notifications = []
    for offline, title in (
        (few, "Multiple hosts down in 10.0.0.0/24"),
        (many, "Network issue: 6 hosts down in 10.0.0.0/24"),
        (few, "Multiple hosts down in 10.0.0.0/24"),
        (many, "Network issue: 6 hosts down in 10.0.0.0/24"),
    ):
        # The hosts of `many` beyond `few` are down: not up in the table.
        for row in up[:3]:
            row.enabled = offline is few
        await db.commit()
        notify = await _run_group_rules(db, offline)
        notifications += [c.args[0] for c in notify.await_args_list]
        incidents = await _open(db, "multi_host_down")
        assert [(i.title, i.severity) for i in incidents] == [(title, "critical")]

    assert notifications == ["🔴 Incident: Multiple hosts down in 10.0.0.0/24"]
    events = [e.summary for e in await _events(db, incidents[0].id)]
    assert len(events) == 4, events
    assert events[1].startswith("Also down: h10, h11, h12 · 6 hosts offline in 10.0.0.0/24")


async def test_a_partial_recovery_names_the_hosts_that_came_back(db):
    """#265: a shrinking outage logs who recovered, not another "Host down".

    The entry for a growing one names the hosts that joined; a host that
    left the group while still offline (now explained by its parent, say)
    is not called recovered.
    """
    from models.ping import PingHost

    _reset_streaks()
    names = {1: "pve-03", 2: "backup-01", 3: "printer-2og", 4: "ap-garage", 5: "smb-share", 6: "nas"}
    db.add_all([PingHost(id=i, name=n, hostname=f"10.0.0.{i}", enabled=True, check_type="icmp")
                for i, n in names.items()])
    await db.commit()
    hosts = {i: _host(i, name=n, hostname=f"10.0.0.{i}") for i, n in names.items()}

    await _run_group_rules(db, [hosts[i] for i in (1, 2, 3, 4, 5)])
    await _run_group_rules(db, [hosts[i] for i in (3, 4, 5)])
    await _run_group_rules(db, [hosts[i] for i in (3, 4, 5)])
    await _run_group_rules(db, [hosts[i] for i in (3, 4, 5, 6)])

    incidents = await _open(db, "multi_host_down")
    assert len(incidents) == 1
    events = [(e.event_type, e.summary) for e in await _events(db, incidents[0].id)]
    assert events == [
        ("created", "5 hosts offline in 10.0.0.0/24: pve-03, backup-01, printer-2og, ap-garage, smb-share"),
        ("host_recovered", "Recovered: pve-03, backup-01 · "
                           "3 hosts offline in 10.0.0.0/24: printer-2og, ap-garage, smb-share"),
        ("host_down", "Also down: nas · "
                      "4 hosts offline in 10.0.0.0/24: printer-2og, ap-garage, smb-share, nas"),
    ]


async def test_a_host_leaving_a_group_while_still_offline_is_not_recovered(db):
    from services import correlation as corr

    _reset_streaks()
    hosts = [_host(i, hostname=f"10.0.0.{i}") for i in (1, 2, 3, 4)]
    with patch("notifications.notify", new=AsyncMock()):
        for ids in ([1, 2, 3, 4], [1, 2, 3]):
            incident = await corr._find_or_create_incident(
                db, rule="multi_host_down", title="t", severity="critical", host_ids=ids,
                event_type="host_down", summary=f"{len(ids)} hosts offline", key_hash="mhd:x",
                affected_host_ids=ids, offline_hosts=hosts)
            await db.commit()
    last = (await _events(db, incident.id))[-1]
    assert (last.event_type, last.summary) == ("update", "No longer counted: h4 · 3 hosts offline")


async def test_host_down_stays_open_while_the_host_is_down(db):
    """No "back online" while the host is still offline, however quiet it is."""
    from models.incident import Incident
    from services import correlation as corr

    _reset_streaks()
    host = _host(7)
    for rule in ("host_down", "host_down_syslog"):
        db.add(Incident(rule=rule, title=f"{rule} h7", severity="critical", status="open",
                        host_ids_hash=corr._host_ids_hash([7]), host_ids="[7]"))
    await db.commit()

    notify = AsyncMock()
    with patch("notifications.notify", new=notify):
        await corr._auto_resolve(db, offline_hosts=[host])
        await db.commit()
        assert len(await _open(db, "host_down")) == 1
        assert len(await _open(db, "host_down_syslog")) == 1
        assert notify.await_count == 0

        await corr._auto_resolve(db, offline_hosts=[])
        await db.commit()
    assert await _open(db, "host_down") == []
    assert await _open(db, "host_down_syslog") == []
    assert notify.await_count == 2


async def test_group_incidents_resolve_when_the_rule_stops_reporting_them(db):
    from services import correlation as corr

    _reset_streaks()
    hosts = [_host(i, hostname=f"10.0.0.{i}") for i in (1, 2, 3)]
    with patch.object(corr, "_get_topology", new=AsyncMock(return_value={})), \
         patch("notifications.notify", new=AsyncMock()):
        await corr._rule_multi_host_down(db, min_cycles=1, offline_hosts=hosts)
        await db.commit()
        await corr._auto_resolve(db, offline_hosts=hosts)
        await db.commit()
        assert len(await _open(db, "multi_host_down")) == 1, "still reported this cycle"

        # A cycle in which the rule failed says nothing about the outage.
        _reset_streaks()
        await corr._auto_resolve(db, offline_hosts=hosts, failed_rules={"multi_host_down"})
        await db.commit()
        assert len(await _open(db, "multi_host_down")) == 1

        await corr._auto_resolve(db, offline_hosts=hosts[:2])
        await db.commit()
    assert await _open(db, "multi_host_down") == []


async def test_auto_resolve_leaves_self_resolving_and_unknown_rules_alone(db):
    """disk_space resolves itself; a rule nobody wrote a test for stays open.

    Both used to fall through to "affected hosts are back online" a minute
    after they were raised, and were raised again on the next run.
    """
    from models.incident import Incident
    from services import correlation as corr

    for rule in ("disk_space", "some_future_rule"):
        db.add(Incident(rule=rule, title=rule, severity="warning", status="open",
                        host_ids_hash="abc", host_ids="[]"))
    await db.commit()
    with patch("notifications.notify", new=AsyncMock()):
        await corr._auto_resolve(db, offline_hosts=[])
        await db.commit()
    assert len(await _open(db, "disk_space")) == 1
    assert len(await _open(db, "some_future_rule")) == 1


async def test_an_unchanged_incident_does_not_grow_its_timeline(db):
    """One event per change, not one per minute of an outage."""
    from models.incident import IncidentEvent
    from services import correlation as corr
    from sqlalchemy import func, select

    with patch("notifications.notify", new=AsyncMock()):
        for summary in ("3 hosts offline", "3 hosts offline", "3 hosts offline", "4 hosts offline"):
            incident = await corr._find_or_create_incident(
                db, rule="multi_host_down", title="t", severity="critical", host_ids=[1],
                event_type="host_down", summary=summary, key_hash="mhd:10.0.0.0/24",
                affected_host_ids=[1])
            await db.commit()

    count = (await db.execute(
        select(func.count()).select_from(IncidentEvent)
        .where(IncidentEvent.incident_id == incident.id))).scalar()
    assert count == 2


async def test_cleanup_incident_events_disabled_with_zero(db):
    """retention_days=0 disables pruning entirely."""
    from datetime import timedelta

    from sqlalchemy import select
    from models.incident import Incident, IncidentEvent
    from services.correlation import cleanup_incident_events

    inc = Incident(rule="syslog_spike", title="spike", severity="warning", status="open")
    db.add(inc)
    await db.flush()
    db.add(IncidentEvent(incident_id=inc.id, event_type="created",
                         summary="ancient", timestamp=datetime.utcnow() - timedelta(days=400)))
    await db.commit()

    deleted = await cleanup_incident_events(db, retention_days=0)
    await db.commit()

    count = len((await db.execute(
        select(IncidentEvent).where(IncidentEvent.incident_id == inc.id)
    )).scalars().all())
    assert deleted == 0
    assert count == 1


async def test_a_syslog_spike_title_follows_the_current_error_count(db):
    """The title keeps up with the spike like the summary does (#266)."""
    from services import correlation as corr

    _reset_streaks()
    notify = AsyncMock()
    # (errors in the last 5 min, errors in the last hour) per cycle
    cycles = [(17, 17), (31, 31), (24, 31)]
    with patch("notifications.notify", new=notify):
        for recent, hourly in cycles:
            with patch.object(corr, "ch_scalar", new=AsyncMock(side_effect=[recent, hourly])):
                await corr._rule_syslog_spike(db, min_cycles=1)
            await db.commit()
            incidents = await _open(db, "syslog_spike")
            assert len(incidents) == 1
            assert incidents[0].title == f"Syslog error spike: {recent} errors in 5 min"
            latest = (await _events(db, incidents[0].id))[-1]
            assert latest.summary.startswith(f"{recent} syslog errors in last 5 min")

    assert notify.await_count == 1, "a growing spike notifies once"


async def _legacy_incident(db, rule, title, host_ids):
    """An open incident as 2.0.0 wrote it: keyed by the hash of its host ids."""
    from models.incident import Incident

    incident = Incident(rule=rule, title=title, severity="critical", status="open",
                        host_ids_hash=_host_ids_hash(host_ids),
                        host_ids=json.dumps(sorted(host_ids)))
    db.add(incident)
    await db.commit()
    return incident


async def test_a_network_incident_from_2_0_stays_open_after_the_upgrade(db):
    """#340: 2.0.0 keyed multi_host_down by its host ids, 2.1 by the subnet.

    The first cycle after the upgrade did not find the old incident under the
    new key, resolved it ("fewer than three ... still down") and a cycle
    later opened a new one for the same hosts.
    """
    from services import correlation as corr

    _reset_streaks()
    hosts = [_host(i, hostname=f"192.0.2.{i}") for i in range(1, 7)]
    old = await _legacy_incident(db, "multi_host_down",
                                 "Network issue: 6 hosts down in 192.0.2.0/24", [1, 2, 3, 4, 5, 6])
    notify = AsyncMock()
    with patch.object(corr, "_get_topology", new=AsyncMock(return_value={})), \
         patch("notifications.notify", new=notify):
        for _cycle in range(3):
            await corr._rule_multi_host_down(db, min_cycles=2, offline_hosts=hosts)
            await db.commit()
            await corr._auto_resolve(db, offline_hosts=hosts)
            await db.commit()
            corr._prune_stale_hits()

    incidents = await _open(db, "multi_host_down")
    assert [i.id for i in incidents] == [old.id]
    assert incidents[0].host_ids_hash == "mhd:192.0.2.0/24"
    assert notify.await_count == 0, "no resolve and no new incident"

    # Once the hosts are back it resolves as any other.
    with patch.object(corr, "_get_topology", new=AsyncMock(return_value={})), \
         patch("notifications.notify", new=AsyncMock()):
        await corr._rule_multi_host_down(db, min_cycles=2, offline_hosts=[])
        await db.commit()
        await corr._auto_resolve(db, offline_hosts=[])
        await db.commit()
    assert await _open(db, "multi_host_down") == []


async def test_a_2_0_network_incident_whose_hosts_are_back_still_resolves(db):
    from services import correlation as corr

    _reset_streaks()
    await _legacy_incident(db, "multi_host_down", "Network issue", [1, 2, 3])
    other = [_host(i, hostname=f"10.9.9.{i}") for i in (7, 8, 9)]
    with patch.object(corr, "_get_topology", new=AsyncMock(return_value={})), \
         patch("notifications.notify", new=AsyncMock()):
        await corr._rule_multi_host_down(db, min_cycles=2, offline_hosts=other)
        await db.commit()
        await corr._auto_resolve(db, offline_hosts=other)
        await db.commit()
    assert await _open(db, "multi_host_down") == []


async def test_an_upstream_incident_from_2_0_stays_open_after_the_upgrade(db):
    """The same for upstream_failure, which 2.0.0 keyed by the hosts behind the parent."""
    from services import correlation as corr

    _reset_streaks()
    parent = _host(1, hostname="10.1.0.1")
    behind = [_host(i, hostname=f"10.{i}.0.1") for i in (2, 3)]
    offline = [parent, *behind]
    topology = {1: None, 2: 1, 3: 1}
    old = await _legacy_incident(db, "upstream_failure", "Upstream failure: 2 hosts affected", [2, 3])
    notify = AsyncMock()
    with patch("services.clickhouse_client.count_syslog_by_host", new=AsyncMock(return_value={})), \
         patch.object(corr, "_get_topology", new=AsyncMock(return_value=topology)), \
         patch("notifications.notify", new=notify):
        for _cycle in range(3):
            await corr._rule_host_down(db, min_cycles=2, offline_hosts=offline)
            await db.commit()
            await corr._auto_resolve(db, offline_hosts=offline)
            await db.commit()
            corr._prune_stale_hits()

    incidents = await _open(db, "upstream_failure")
    assert [i.id for i in incidents] == [old.id]
    assert incidents[0].host_ids_hash.startswith("uf:")
    assert not any("Upstream" in c.args[0] for c in notify.await_args_list)
