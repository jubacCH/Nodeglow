"""Incidents name who acted: the user, not the session's stand-in key (#264)."""
import secrets
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from models.incident import Incident, IncidentEvent
from models.api_key import ApiKey
from services.tenancy import tenant_scope
from tests.test_routers.conftest import make_client


async def _incident(sf) -> int:
    async with sf() as s:
        inc = Incident(rule="host_down", title="SW-ZH-CORE-02 down", severity="critical", status="open")
        s.add(inc)
        await s.commit()
        return inc.id


async def _api_key(sf, name: str) -> str:
    from routers.api_v1 import _hash_key

    raw = f"ng_{secrets.token_hex(12)}"
    async with sf() as s:
        with tenant_scope(1):
            s.add(ApiKey(name=name, key_hash=_hash_key(raw), prefix=raw[:8],
                         role="editor", enabled=True, hash_algo="hmac"))
            await s.commit()
    return raw


async def _summaries(sf, incident_id: int) -> list[str]:
    async with sf() as s:
        rows = await s.execute(select(IncidentEvent.summary).where(IncidentEvent.incident_id == incident_id))
        return list(rows.scalars())


async def test_browser_session_stores_the_user_name():
    async with make_client() as (client, sf):
        iid = await _incident(sf)
        r = await client.post(f"/api/v1/incidents/{iid}/acknowledge", json={})
        assert r.status_code == 200
        detail = (await client.get(f"/api/v1/incidents/{iid}")).json()
        assert detail["acknowledged_by"] == "admin"
        assert "Acknowledged by admin" in await _summaries(sf, iid)

        r = await client.post(f"/api/v1/incidents/{iid}/feedback", json={"verdict": "real"})
        assert r.status_code == 200
        assert r.json()["feedback_by"] == "admin"

        with patch("notifications.notify", new_callable=AsyncMock) as notify:
            r = await client.post(f"/api/v1/incidents/{iid}/resolve", json={})
        assert r.status_code == 200
        summaries = await _summaries(sf, iid)
        assert "Resolved by admin" in summaries and "Labeled 'real' by admin" in summaries
        assert not any("session:" in s for s in summaries)
        assert notify.await_args.args[1] == "Resolved by admin"


async def test_api_key_is_named_as_such():
    async with make_client(fake_user=None) as (client, sf):
        iid = await _incident(sf)
        key = await _api_key(sf, "pager-bridge")
        r = await client.post(f"/api/v1/incidents/{iid}/acknowledge", json={},
                              headers={"X-API-Key": key})
        assert r.status_code == 200
        async with sf() as s:
            assert (await s.get(Incident, iid)).acknowledged_by == "API key pager-bridge"


async def test_an_explicit_name_still_wins():
    async with make_client() as (client, sf):
        iid = await _incident(sf)
        await client.post(f"/api/v1/incidents/{iid}/acknowledge", json={"by": "Ana (phone)"})
        async with sf() as s:
            assert (await s.get(Incident, iid)).acknowledged_by == "Ana (phone)"
