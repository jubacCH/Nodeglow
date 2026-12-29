"""The live tail stream (/syslog/stream): headers and event format."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from services import syslog as syslog_svc
from services import tenancy


async def test_stream_is_not_transformed_and_sends_utc_iso_timestamps(monkeypatch):
    from tests.test_routers.conftest import make_client

    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait({
        "timestamp": datetime(2026, 12, 28, 16, 57, 45, 123000),
        "severity": 4, "hostname": "edge-1", "source_ip": "192.0.2.7",
        "app_name": "sshd", "message": "session opened",
    })
    monkeypatch.setattr(syslog_svc, "subscribe", lambda tenant_id: q)
    monkeypatch.setattr(tenancy, "STREAM_REVALIDATE_SECONDS", 0.0)
    monkeypatch.setattr(tenancy, "request_role", lambda request: "admin")
    # First check keeps the stream open (one event goes out), the second ends it.
    rv = AsyncMock(side_effect=[SimpleNamespace(role="admin"), None])
    async with make_client() as (client, _sf):
        with patch.object(tenancy, "revalidate_access", new=rv):
            r = await client.get("/syslog/stream", headers={"Accept-Encoding": "gzip"})

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    # Compressing proxies (Next.js in front of the backend) must pass it through.
    assert "no-transform" in r.headers["cache-control"]
    assert "content-encoding" not in r.headers
    events = [json.loads(line[len("data: "):]) for line in r.text.splitlines()
              if line.startswith("data: ")]
    assert len(events) == 1
    assert events[0]["timestamp"] == "2026-12-28T16:57:45.123000Z"
    assert events[0]["message"] == "session opened"
