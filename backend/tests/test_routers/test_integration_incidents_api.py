"""The integration endpoints name the open incidents of each integration."""
from datetime import datetime

from services.tenancy import bind_session


async def test_detail_lists_and_list_counts_open_incidents(client):
    from database import AsyncSessionLocal
    from models.incident import Incident
    from services import integration as int_svc
    from services import integration_alerts as ia

    async with AsyncSessionLocal() as s:
        bind_session(s, 1)
        cfg = await int_svc.create_config(s, "unas", "nas", {"host": "https://192.0.2.10"})
        other = await int_svc.create_config(s, "unas", "other", {"host": "https://192.0.2.11"})
        s.add_all([
            Incident(rule=ia.ALERT_RULE, title="nas: Disk error – Slot 3", severity="critical",
                     status="open", host_ids_hash=f"{ia.alert_prefix(cfg)}abc", created_at=datetime(2026, 10, 29, 12)),
            Incident(rule=ia.FAILED_RULE, title="other: integration cannot collect", severity="warning",
                     status="open", host_ids_hash=ia.failed_key(other)),
            Incident(rule=ia.ALERT_RULE, title="nas: old", severity="warning",
                     status="resolved", host_ids_hash=f"{ia.alert_prefix(cfg)}def"),
        ])
        await s.commit()
        cfg_id, other_id = cfg.id, other.id

    detail = (await client.get(f"/api/v1/integrations/{cfg_id}")).json()
    assert [(i["title"], i["severity"], i["created_at"]) for i in detail["open_incidents"]] == [
        ("nas: Disk error – Slot 3", "critical", "2026-10-29T12:00:00Z")]
    counts = {i["id"]: i["open_incidents"] for i in (await client.get("/api/v1/integrations")).json()}
    assert (counts[cfg_id], counts[other_id]) == (1, 1)


async def test_list_detail_and_overview_explain_the_collection_error(client):
    """The integration list, detail page and overview show the same hint as
    the failure incident, not the raw HTTP client text with its web link."""
    from database import AsyncSessionLocal
    from services import integration as int_svc
    from services import snapshot as snap_svc

    raw = ("Client error '401 Unauthorized' for url 'http://192.0.2.20:3000/api/v1/version'\n"
           "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/401")
    async with AsyncSessionLocal() as s:
        bind_session(s, 1)
        cfg = await int_svc.create_config(s, "gitea", "git", {"url": "http://192.0.2.20:3000"})
        await snap_svc.save(s, "gitea", cfg.id, ok=False, error=raw)
        await s.commit()
        cfg_id = cfg.id

    listed = {i["id"]: i for i in (await client.get("/api/v1/integrations")).json()}[cfg_id]
    detail = (await client.get(f"/api/v1/integrations/{cfg_id}")).json()
    status = (await client.get(f"/api/integration/gitea/{cfg_id}/status")).json()
    for error in (listed["error"], detail["error"], status["error"]):
        assert "mozilla" not in error
        assert "Client error '401 Unauthorized'" in error
        assert "The system rejected the login." in error

    from services import dashboard_v2
    async with AsyncSessionLocal() as s:
        bind_session(s, 1)
        failing = (await dashboard_v2.integration_status(s))["failing"]
    [entry] = [f for f in failing if f["id"] == cfg_id]
    assert "The system rejected the login." in entry["error"]
