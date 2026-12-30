"""Tests for /api/v1/ endpoints — key routes for external API."""
from datetime import datetime, timedelta

from services import rollups
from services.tenancy import bind_session


# ── System Status ────────────────────────────────────────────────────────────


async def test_api_status(client):
    """GET /api/v1/status returns system overview."""
    resp = await client.get("/api/v1/status")
    assert resp.status_code == 200
    data = resp.json()
    assert "hosts" in data
    assert "agents" in data
    assert "integrations" in data
    assert "incidents" in data
    assert data["hosts"]["total"] >= 0


# ── Hosts ────────────────────────────────────────────────────────────────────


async def test_list_hosts_empty(client):
    """GET /api/v1/hosts returns empty list when no hosts exist."""
    resp = await client.get("/api/v1/hosts")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)
    assert len(resp.json()) == 0


async def test_create_host(client):
    """POST /api/v1/hosts creates a new host."""
    resp = await client.post("/api/v1/hosts", json={
        "name": "test-host",
        "hostname": "192.168.1.100",
        "check_type": "icmp",
    })
    assert resp.status_code == 200
    data = resp.json()
    assert "id" in data
    assert data["name"] == "test-host"


async def test_create_host_missing_hostname(client):
    """POST /api/v1/hosts rejects missing hostname."""
    resp = await client.post("/api/v1/hosts", json={
        "name": "test-host",
    })
    assert resp.status_code == 400


async def test_host_crud_lifecycle(client):
    """Create, read, update, delete a host via API."""
    # Create
    create_resp = await client.post("/api/v1/hosts", json={
        "name": "lifecycle-host",
        "hostname": "10.0.0.1",
        "check_type": "icmp",
    })
    assert create_resp.status_code == 200
    host_id = create_resp.json()["id"]

    # Read
    get_resp = await client.get(f"/api/v1/hosts/{host_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["name"] == "lifecycle-host"

    # Update
    patch_resp = await client.patch(f"/api/v1/hosts/{host_id}", json={
        "name": "updated-host",
    })
    assert patch_resp.status_code == 200

    # Verify update
    get_resp2 = await client.get(f"/api/v1/hosts/{host_id}")
    assert get_resp2.json()["name"] == "updated-host"

    # Delete
    del_resp = await client.delete(f"/api/v1/hosts/{host_id}")
    assert del_resp.status_code == 200

    # Verify deleted
    get_resp3 = await client.get(f"/api/v1/hosts/{host_id}")
    assert get_resp3.status_code == 404


async def test_host_not_found(client):
    """GET /api/v1/hosts/99999 returns 404."""
    resp = await client.get("/api/v1/hosts/99999")
    assert resp.status_code == 404


async def test_host_timeline_not_found(client):
    """GET /api/v1/hosts/99999/timeline returns 404 for missing host."""
    resp = await client.get("/api/v1/hosts/99999/timeline")
    assert resp.status_code == 404


async def test_host_timeline_empty_sources(client):
    """Timeline returns empty event list when CH mocks return nothing."""
    create = await client.post("/api/v1/hosts", json={
        "name": "timeline-host",
        "hostname": "10.0.0.42",
        "check_type": "icmp",
    })
    host_id = create.json()["id"]

    # The ClickHouse-backed sources only — "change" is excluded on purpose,
    # since a freshly created host always has its creation event.
    resp = await client.get(
        f"/api/v1/hosts/{host_id}/timeline?hours=24&sources=status,incident,syslog"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["host_id"] == host_id
    assert body["host_name"] == "timeline-host"
    assert body["hours"] == 24
    assert body["events"] == []
    assert set(body["sources"]) == {"status", "incident", "syslog"}

    # The default source set includes change, which carries the creation.
    default = await client.get(f"/api/v1/hosts/{host_id}/timeline?hours=24")
    assert set(default.json()["sources"]) == {"status", "incident", "syslog", "change"}
    assert [e["details"]["kind"] for e in default.json()["events"]] == ["host.create"]


async def test_host_timeline_source_filter(client):
    """sources=status only disables incident + syslog queries."""
    create = await client.post("/api/v1/hosts", json={
        "name": "filter-host",
        "hostname": "10.0.0.43",
        "check_type": "icmp",
    })
    host_id = create.json()["id"]

    resp = await client.get(f"/api/v1/hosts/{host_id}/timeline?sources=status")
    assert resp.status_code == 200
    assert resp.json()["sources"] == ["status"]


async def test_host_timeline_includes_matching_incident(client):
    """An incident naming the host shows up in its timeline.

    Regression: the lookback bound was built with datetime.now(timezone.utc)
    while incidents.created_at is TIMESTAMP WITHOUT TIME ZONE. SQLite accepted
    the comparison, asyncpg rejected it, and every production request for this
    endpoint returned 500 while the suite stayed green.
    """
    from datetime import datetime, timedelta

    from database import AsyncSessionLocal
    from models.incident import Incident, IncidentEvent

    create = await client.post("/api/v1/hosts", json={
        "name": "incident-host",
        "hostname": "10.0.0.45",
        "check_type": "icmp",
    })
    host_id = create.json()["id"]

    now = datetime.utcnow()
    async with AsyncSessionLocal() as s:
        bind_session(s, 1)  # seed/assert as tenant 1
        inc = Incident(
            rule="host_down_syslog",
            title="incident-host unreachable",
            severity="critical",
            status="open",
            created_at=now - timedelta(minutes=5),
        )
        s.add(inc)
        await s.flush()
        s.add(IncidentEvent(
            incident_id=inc.id,
            event_type="host_down",
            summary="incident-host stopped responding",
            timestamp=now - timedelta(minutes=5),
        ))
        await s.commit()
        incident_id = inc.id

    resp = await client.get(f"/api/v1/hosts/{host_id}/timeline?hours=24&sources=incident")
    assert resp.status_code == 200
    events = resp.json()["events"]
    assert [e["details"]["incident_id"] for e in events] == [incident_id]
    assert events[0]["type"] == "incident"
    assert events[0]["severity"] == "critical"


async def test_host_timeline_hours_validation(client):
    """Lookback window is clamped to 1..720 hours."""
    create = await client.post("/api/v1/hosts", json={
        "name": "clamp-host",
        "hostname": "10.0.0.44",
        "check_type": "icmp",
    })
    host_id = create.json()["id"]

    resp = await client.get(f"/api/v1/hosts/{host_id}/timeline?hours=0")
    assert resp.status_code == 422
    resp = await client.get(f"/api/v1/hosts/{host_id}/timeline?hours=99999")
    assert resp.status_code == 422

    # A full year is allowed: incidents and changes are kept indefinitely, so
    # the window is worth opening even though ping data ages out at 30 days.
    resp = await client.get(f"/api/v1/hosts/{host_id}/timeline?hours=8760")
    assert resp.status_code == 200
    assert resp.json()["hours"] == 8760


async def test_list_hosts_filter_enabled(client):
    """GET /api/v1/hosts?enabled=true filters correctly."""
    resp = await client.get("/api/v1/hosts?enabled=true")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


# ── Agents ───────────────────────────────────────────────────────────────────


async def test_list_agents_empty(client):
    """GET /api/v1/agents returns empty list."""
    resp = await client.get("/api/v1/agents")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


async def test_agent_not_found(client):
    """GET /api/v1/agents/99999 returns 404."""
    resp = await client.get("/api/v1/agents/99999")
    assert resp.status_code == 404


# ── Integrations ─────────────────────────────────────────────────────────────


async def test_list_integrations_empty(client):
    """GET /api/v1/integrations returns empty list."""
    resp = await client.get("/api/v1/integrations")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


async def test_integration_not_found(client):
    """GET /api/v1/integrations/99999 returns 404."""
    resp = await client.get("/api/v1/integrations/99999")
    assert resp.status_code == 404


async def test_integration_timestamps_are_utc(client):
    """Snapshot times carry a Z: the UI reads a bare ISO string as local time,
    which made every fresh integration look an hour old and "Stale"."""
    from datetime import datetime, timedelta
    from database import AsyncSessionLocal
    from models.integration import IntegrationConfig, Snapshot

    ts = datetime(2026, 10, 29, 11, 14, 5)
    async with AsyncSessionLocal() as s:
        bind_session(s, 1)  # seed/assert as tenant 1
        cfg = IntegrationConfig(type="speedtest", name="tz", config_json="{}", enabled=True,
                                created_at=ts - timedelta(days=1))
        s.add(cfg)
        await s.flush()
        s.add(Snapshot(entity_type="speedtest", entity_id=cfg.id, ok=True, data_json="{}", timestamp=ts))
        await s.commit()
        cfg_id = cfg.id

    listed = next(i for i in (await client.get("/api/v1/integrations")).json() if i["id"] == cfg_id)
    assert listed["last_check"] == "2026-10-29T11:14:05Z"
    assert listed["created_at"] == "2026-10-28T11:14:05Z"
    detail = (await client.get(f"/api/v1/integrations/{cfg_id}")).json()
    assert detail["timestamp"] == "2026-10-29T11:14:05Z"


async def test_integration_detail_keeps_last_data_after_a_failure(client):
    """A failed collection carries no data. The detail page said "No data
    collected yet" although earlier runs had measured: it now gets the last
    good data together with the time it was collected."""
    from datetime import datetime, timedelta
    from database import AsyncSessionLocal
    from models.integration import IntegrationConfig, Snapshot

    ts = datetime(2026, 12, 25, 0, 4, 49)
    async with AsyncSessionLocal() as s:
        bind_session(s, 1)
        cfg = IntegrationConfig(type="speedtest", name="uplink", config_json="{}", enabled=True)
        never = IntegrationConfig(type="speedtest", name="never", config_json="{}", enabled=True)
        s.add_all([cfg, never])
        await s.flush()
        s.add_all([
            Snapshot(entity_type="speedtest", entity_id=cfg.id, ok=True,
                     data_json='{"download_mbps": 500.0}', timestamp=ts - timedelta(hours=1)),
            Snapshot(entity_type="speedtest", entity_id=cfg.id, ok=True,
                     data_json='{"download_mbps": 595.19}', timestamp=ts),
            Snapshot(entity_type="speedtest", entity_id=cfg.id, ok=False,
                     error="speedtest-cli failed: ERROR: No matched servers: 1",
                     timestamp=ts + timedelta(minutes=1)),
            Snapshot(entity_type="speedtest", entity_id=never.id, ok=False,
                     error="boom", timestamp=ts),
        ])
        await s.commit()
        cfg_id, never_id = cfg.id, never.id

    detail = (await client.get(f"/api/v1/integrations/{cfg_id}")).json()
    assert detail["ok"] is False
    assert detail["timestamp"] == "2026-12-25T00:05:49Z"
    assert "No matched servers" in detail["error"]
    assert detail["data_json"] == {"download_mbps": 595.19}
    assert detail["data_timestamp"] == "2026-12-25T00:04:49Z"

    empty = (await client.get(f"/api/v1/integrations/{never_id}")).json()
    assert empty["data_json"] is None
    assert empty["data_timestamp"] is None


# ── Incidents ────────────────────────────────────────────────────────────────


async def test_list_incidents_empty(client):
    """GET /api/v1/incidents returns empty list."""
    resp = await client.get("/api/v1/incidents")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    assert len(data) == 0


async def test_list_incidents_filter_status(client):
    """GET /api/v1/incidents?status=open filters correctly."""
    resp = await client.get("/api/v1/incidents?status=open")
    assert resp.status_code == 200


async def test_incident_not_found(client):
    """GET /api/v1/incidents/99999 returns 404."""
    resp = await client.get("/api/v1/incidents/99999")
    assert resp.status_code == 404


async def test_list_incidents_summary_is_latest_meaningful_event(client):
    """The list summary is the newest event, excluding ack/resolve markers.

    Characterization for the greatest-per-group lookup: incidents with many
    events must surface exactly the most recent non-system event summary.
    """
    from datetime import datetime, timedelta

    from database import AsyncSessionLocal
    from models.incident import Incident, IncidentEvent

    now = datetime.utcnow()
    async with AsyncSessionLocal() as s:
        bind_session(s, 1)  # seed/assert as tenant 1
        inc = Incident(rule="host_down_syslog", title="host down", severity="critical", status="open")
        other = Incident(rule="syslog_spike", title="spike", severity="warning", status="open")
        s.add_all([inc, other])
        await s.flush()
        s.add_all([
            IncidentEvent(incident_id=inc.id, event_type="created",
                          summary="first event", timestamp=now - timedelta(minutes=10)),
            IncidentEvent(incident_id=inc.id, event_type="host_down",
                          summary="newest meaningful event", timestamp=now - timedelta(minutes=2)),
            # System markers must never win, even when they are newest.
            IncidentEvent(incident_id=inc.id, event_type="acknowledged",
                          summary="acked by julian", timestamp=now - timedelta(minutes=1)),
            IncidentEvent(incident_id=other.id, event_type="created",
                          summary="other incident event", timestamp=now - timedelta(minutes=5)),
        ])
        await s.commit()
        inc_id, other_id = inc.id, other.id

    resp = await client.get("/api/v1/incidents")
    assert resp.status_code == 200
    by_id = {i["id"]: i for i in resp.json()}
    assert by_id[inc_id]["summary"] == "newest meaningful event"
    assert by_id[other_id]["summary"] == "other incident event"


# ── Syslog ───────────────────────────────────────────────────────────────────


async def test_syslog_query(client):
    """GET /api/v1/syslog returns results (mocked ClickHouse)."""
    resp = await client.get("/api/v1/syslog")
    assert resp.status_code == 200
    data = resp.json()
    assert "messages" in data or isinstance(data, list)


async def test_syslog_query_passes_filters_to_the_server(client):
    """Search, sender, severity, time range and the paging cursor reach the
    ClickHouse query instead of being left to the browser (#268)."""
    from unittest.mock import AsyncMock, patch

    with patch("routers.api_v1.query_syslog_messages", new_callable=AsyncMock,
               return_value=[]) as q:
        resp = await client.get(
            "/api/v1/syslog",
            params={"search": "SIGSEGV", "hostname": "web-1", "severity": 3,
                    "minutes": 15, "before": "2026-12-29T10:00:00.250Z", "skip": 3,
                    "limit": 200},
        )
    assert resp.status_code == 200
    since = q.await_args.args[0]
    kwargs = q.await_args.kwargs
    assert timedelta(minutes=14) < datetime.utcnow() - since < timedelta(minutes=16)
    assert kwargs["q"] == "SIGSEGV"
    assert kwargs["hostname"] == "web-1"
    assert kwargs["max_severity"] == 3
    assert kwargs["limit"] == 200
    assert kwargs["before"] == datetime(2026, 12, 29, 10, 0, 0, 250000)
    assert kwargs["before"].tzinfo is None
    assert kwargs["skip"] == 3
    assert kwargs["app"] == ""


async def test_syslog_query_filters_by_app(client):
    """The app filter of the Logs page (#270) reaches the query as an exact name."""
    from unittest.mock import AsyncMock, patch

    with patch("routers.api_v1.query_syslog_messages", new_callable=AsyncMock,
               return_value=[]) as q:
        resp = await client.get("/api/v1/syslog", params={"app": "sshd"})
    assert resp.status_code == 200
    assert q.await_args.kwargs["app"] == "sshd"


async def test_syslog_query_rejects_a_range_over_30_days(client):
    resp = await client.get("/api/v1/syslog", params={"minutes": 43201})
    assert resp.status_code == 422


async def test_syslog_sources_lists_senders(client):
    from unittest.mock import AsyncMock, patch

    rows = [{"hostname": "quiet-switch", "host_id": 0, "messages": 3},
            {"hostname": "web-1", "host_id": 7, "messages": 900}]
    apps = [{"app_name": "smartd", "messages": 2}, {"app_name": "sshd", "messages": 24}]
    with patch("routers.api_v1.syslog_sources", new_callable=AsyncMock,
               return_value=(rows, True)) as q, \
         patch("routers.api_v1.syslog_apps", new_callable=AsyncMock,
               return_value=(apps, False)) as qa:
        resp = await client.get("/api/v1/syslog/sources", params={"hours": 168})
    assert resp.status_code == 200
    assert resp.json() == {
        "sources": [
            {"hostname": "quiet-switch", "host_id": None, "messages": 3},
            {"hostname": "web-1", "host_id": 7, "messages": 900},
        ],
        "truncated": True,
        "apps": [
            {"app_name": "smartd", "messages": 2},
            {"app_name": "sshd", "messages": 24},
        ],
        "apps_truncated": False,
    }
    assert timedelta(hours=167) < datetime.utcnow() - q.await_args.args[0] < timedelta(hours=169)
    assert qa.await_args.args[0] == q.await_args.args[0]


# ── API Keys ─────────────────────────────────────────────────────────────────


async def test_list_api_keys(client):
    """GET /api/v1/keys returns list."""
    resp = await client.get("/api/v1/keys")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


async def test_create_and_delete_api_key(client):
    """POST + DELETE /api/v1/keys lifecycle."""
    # Create
    resp = await client.post("/api/v1/keys", json={
        "name": "test-key",
        "role": "readonly",
    })
    assert resp.status_code == 200
    data = resp.json()
    assert "key" in data
    assert data["key"].startswith("ng_")
    key_id = data["id"]

    # List and verify
    list_resp = await client.get("/api/v1/keys")
    assert any(k["id"] == key_id for k in list_resp.json())

    # Delete
    del_resp = await client.delete(f"/api/v1/keys/{key_id}")
    assert del_resp.status_code == 200


async def test_create_api_key_invalid_role(client):
    """POST /api/v1/keys rejects invalid role."""
    resp = await client.post("/api/v1/keys", json={
        "name": "bad-key",
        "role": "superadmin",
    })
    assert resp.status_code == 400


async def test_create_api_key_missing_name(client):
    """POST /api/v1/keys rejects empty name."""
    resp = await client.post("/api/v1/keys", json={
        "name": "",
        "role": "readonly",
    })
    assert resp.status_code == 400


# ── Audit Log ────────────────────────────────────────────────────────────────


async def test_audit_log(client):
    """GET /api/v1/audit returns paginated results."""
    resp = await client.get("/api/v1/audit")
    assert resp.status_code == 200
    data = resp.json()
    assert "logs" in data or "items" in data or isinstance(data, list)


# ── Backup ───────────────────────────────────────────────────────────────────


async def test_backup_info(client):
    """GET /api/v1/backup/info returns table stats."""
    resp = await client.get("/api/v1/backup/info")
    assert resp.status_code == 200
    data = resp.json()
    assert "total_rows" in data or "tables" in data


async def test_host_update_is_audited_with_field_diff(client):
    """Editing a host records which fields changed, and from what to what.

    Without this the timeline can show that a host changed but not what about
    it changed, which is the part that makes the entry worth reading.
    """
    import json

    from database import AsyncSessionLocal
    from models.audit import AuditLog
    from sqlalchemy import select

    create = await client.post("/api/v1/hosts", json={
        "name": "audit-host",
        "hostname": "10.0.0.50",
        "check_type": "icmp",
    })
    host_id = create.json()["id"]

    resp = await client.patch(f"/api/v1/hosts/{host_id}", json={
        "name": "audit-host-renamed",
        "check_type": "icmp,tcp",
        "hostname": "10.0.0.50",          # unchanged — must not appear in the diff
    })
    assert resp.status_code == 200

    async with AsyncSessionLocal() as s:
        bind_session(s, 1)  # seed/assert as tenant 1
        rows = (await s.execute(
            select(AuditLog).where(AuditLog.action == "host.update")
        )).scalars().all()

    assert len(rows) == 1, "the edit was not audited"
    entry = rows[0]
    assert entry.target_type == "host"
    assert entry.target_id == host_id

    changes = json.loads(entry.details)["changes"]
    assert changes["name"] == {"from": "audit-host", "to": "audit-host-renamed"}
    assert changes["check_type"] == {"from": "icmp", "to": "icmp,tcp"}
    assert "hostname" not in changes, "unchanged fields must stay out of the diff"


async def test_host_timeline_shows_creation_and_changes(client):
    """The change source carries host creation plus audited edits."""
    create = await client.post("/api/v1/hosts", json={
        "name": "change-host",
        "hostname": "10.0.0.51",
        "check_type": "icmp",
    })
    host_id = create.json()["id"]

    await client.patch(f"/api/v1/hosts/{host_id}", json={"name": "change-host-v2"})

    resp = await client.get(
        f"/api/v1/hosts/{host_id}/timeline?hours=24&sources=change"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["sources"] == ["change"]

    kinds = [e["details"].get("kind") for e in body["events"]]
    assert "host.create" in kinds, "host creation must appear"
    assert "host.update" in kinds, "the audited edit must appear"
    assert kinds.count("host.create") == 1, "creation must not be listed twice"

    edit = next(e for e in body["events"] if e["details"].get("kind") == "host.update")
    assert edit["type"] == "change"
    assert edit["details"]["changes"]["name"]["to"] == "change-host-v2"


async def test_host_timeline_falls_back_to_created_at(client):
    """A host with no audit trail still shows when it appeared.

    Every host in production predates audit logging, so without this fallback
    the change source would be empty for all of them.
    """
    from database import AsyncSessionLocal
    from models.ping import PingHost

    # Written straight to the table, as a host from before audit logging: no
    # "host.create" entry exists for it. (It used to be created through the
    # API and its audit rows deleted; the app role can no longer delete them.)
    async with AsyncSessionLocal() as s:
        bind_session(s, 1)  # seed/assert as tenant 1
        host = PingHost(name="legacy-host", hostname="10.0.0.52", check_type="icmp", enabled=True)
        s.add(host)
        await s.commit()
        host_id = host.id

    resp = await client.get(f"/api/v1/hosts/{host_id}/timeline?hours=24&sources=change")
    assert resp.status_code == 200
    events = resp.json()["events"]
    assert [e["details"]["kind"] for e in events] == ["created"]
    assert events[0]["title"] == "Host created"


# ── Rollup series ────────────────────────────────────────────────────────────


async def test_host_series_returns_level_and_iso_points(client, monkeypatch):
    seen = {}

    async def fake(host_id, hours):
        seen["args"] = (host_id, hours)
        return rollups.SeriesResult("1h", 3600, [
            {"timestamp": datetime(2026, 11, 1, 12), "checks": 60, "ok": 59, "latency_avg": 4.2,
             "latency_min": 1.0, "latency_max": 9.0, "latency_p95": 8.0}])

    monkeypatch.setattr(rollups, "ping_series", fake)
    host_id = (await client.post("/api/v1/hosts", json={
        "name": "series-host", "hostname": "10.0.0.51", "check_type": "icmp"})).json()["id"]

    resp = await client.get(f"/api/v1/hosts/{host_id}/series?hours=2160")
    assert resp.status_code == 200
    data = resp.json()
    assert (data["host_id"], data["level"], data["bucket_seconds"]) == (host_id, "1h", 3600)
    assert data["points"][0]["timestamp"].startswith("2026-11-01T12:00:00")
    assert data["points"][0]["checks"] == 60
    assert seen["args"] == (host_id, 2160)


async def test_agent_series_returns_level(monkeypatch):
    from models.agent import Agent
    from tests.test_routers.conftest import make_client

    async def fake(agent_id, hours):
        return rollups.SeriesResult("1h", 3600, [{"timestamp": datetime(2026, 11, 1), "cpu_pct_avg": 3.0}])

    monkeypatch.setattr(rollups, "agent_series", fake)
    async with make_client() as (ac, sf):
        async with sf() as s:
            s.add(Agent(id=77, name="series-agent", hostname="srv", token="series-token"))
            await s.commit()
        resp = await ac.get("/api/v1/agents/77/series?hours=2160")
    assert resp.status_code == 200
    data = resp.json()
    assert (data["agent_id"], data["level"], data["bucket_seconds"]) == (77, "1h", 3600)
    assert data["points"][0]["cpu_pct_avg"] == 3.0


async def test_series_unknown_entity_is_404(client):
    assert (await client.get("/api/v1/hosts/99999/series")).status_code == 404
    assert (await client.get("/api/v1/agents/99999/series")).status_code == 404


async def test_series_hours_bounds(client):
    host_id = (await client.post("/api/v1/hosts", json={
        "name": "bounds-host", "hostname": "10.0.0.52", "check_type": "icmp"})).json()["id"]
    for hours in (0, 43801):
        assert (await client.get(f"/api/v1/hosts/{host_id}/series?hours={hours}")).status_code == 422
        assert (await client.get(f"/api/v1/agents/1/series?hours={hours}")).status_code == 422


async def test_bandwidth_history_accepts_long_ranges(client, monkeypatch):
    from services import bandwidth as bw

    async def fake(hours):
        return {"basis": None, "samples": []}

    monkeypatch.setattr(bw, "get_bandwidth_total_history", fake)
    assert (await client.get("/api/bandwidth/history?hours=2160")).status_code == 200
    assert (await client.get("/api/bandwidth/history?hours=43800")).status_code == 200
    assert (await client.get("/api/bandwidth/history?hours=43801")).status_code == 422


async def test_filtered_bandwidth_history_is_limited_to_raw_retention(client, monkeypatch):
    from services import bandwidth as bw

    seen = []

    async def fake_history(**kw):
        seen.append(kw)
        return []

    monkeypatch.setattr(bw, "get_bandwidth_history", fake_history)
    for q in ("source_type=proxmox", "source_id=x", "interface=eth0"):
        assert (await client.get(f"/api/bandwidth/history?{q}&hours=169")).status_code == 422
        assert (await client.get(f"/api/bandwidth/history?{q}&hours=168")).status_code == 200
    resp = await client.get("/api/bandwidth/history?source_type=agent&hours=2160")
    assert resp.status_code == 422 and "168" in resp.json()["detail"]
    assert len(seen) == 3  # only the 168 h calls got through
