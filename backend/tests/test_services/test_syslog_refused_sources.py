"""Syslog refused by the host allowlist is counted, logged and listed (#193)."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from services import syslog
from services.metrics import SYSLOG_MESSAGES_DROPPED

T = syslog.LISTENER_TENANT_ID


def _dropped(reason: str) -> float:
    return SYSLOG_MESSAGES_DROPPED.labels(reason=reason)._value.get()


@pytest.fixture
def allowlist_on():
    syslog._listener_mode = "on"
    syslog._allowlist_only[T] = True
    syslog._allowlist_ips[T] = {"10.0.0.1"}
    queue = syslog._udp_queue = asyncio.Queue(maxsize=100)
    yield queue
    syslog._udp_queue = None


def _send(ip: str, data: bytes = b"<14>Dec 25 10:00:00 sw1 app: hello") -> None:
    syslog.SyslogUDPProtocol().datagram_received(data, (ip, 514))


async def test_unknown_udp_source_is_counted_and_listed(allowlist_on):
    before = _dropped("unknown_source")
    _send("10.0.0.7")
    _send("10.0.0.7")
    _send("10.0.0.1")
    assert allowlist_on.qsize() == 1
    assert _dropped("unknown_source") == before + 2
    out = syslog.refused_sources(T)
    assert out["allowlist_only"] is True
    assert out["total"] == 1
    [row] = out["sources"]
    assert row["source_ip"] == "10.0.0.7"
    assert row["count"] == 2
    assert row["via"] == "listener"
    assert row["last_seen"].endswith("+00:00")


async def test_known_source_and_allowlist_off_are_not_listed(allowlist_on):
    _send("10.0.0.1")
    syslog._allowlist_only[T] = False
    _send("10.0.0.8")
    assert allowlist_on.qsize() == 2
    assert syslog.refused_sources(T)["total"] == 0


async def test_refused_tcp_connection_is_counted_and_listed(allowlist_on):
    class Writer:
        closed = False

        def get_extra_info(self, name):
            return ("10.0.0.9", 40000) if name == "peername" else None

        def close(self):
            self.closed = True

    before = _dropped("unknown_source")
    writer = Writer()
    await syslog.SyslogTCPHandler(asyncio.StreamReader(), writer).handle()
    assert writer.closed
    assert _dropped("unknown_source") == before + 1
    assert syslog.refused_sources(T)["sources"][0]["source_ip"] == "10.0.0.9"


async def test_warning_names_the_source_once_per_interval(allowlist_on, caplog):
    with caplog.at_level("WARNING", logger="nodeglow.syslog"):
        for _ in range(50):
            _send("10.0.0.7")
    msgs = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert len(msgs) == 1
    assert "10.0.0.7" in msgs[0] and "Add it as a host" in msgs[0]


async def test_many_sources_do_not_flood_the_log(allowlist_on, caplog):
    with caplog.at_level("WARNING", logger="nodeglow.syslog"):
        for i in range(200):
            _send(f"10.1.{i // 250}.{i % 250}")
    msgs = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert len(msgs) == syslog._REFUSED_WARN_BURST
    # The list stays bounded and keeps the most recent sources.
    out = syslog.refused_sources(T, limit=500)
    assert out["total"] == syslog._REFUSED_MAX
    assert out["sources"][0]["source_ip"] == "10.1.0.199"
    # The next warning after the burst window says how many were not logged.
    syslog._refused_warn_window[0] -= 61
    caplog.clear()
    with caplog.at_level("WARNING", logger="nodeglow.syslog"):
        _send("10.2.0.1")
    [msg] = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert f"{200 - syslog._REFUSED_WARN_BURST} refusals of other sources not logged" in msg


async def test_relay_refusal_is_listed_for_the_probes_tenant():
    syslog._allowlist_only[2] = True
    parsed, reason = syslog.parse_relayed_entry(
        {"raw": "<13>hi", "source_ip": "192.168.5.5"}, tenant_id=2, site_id=7)
    assert parsed is None and reason == "relay_not_allowed"
    assert syslog.refused_sources(2)["sources"][0]["via"] == "probe"
    # Tenant isolation: the default tenant does not see it.
    assert syslog.refused_sources(T)["total"] == 0


async def test_prune_forgets_accepted_and_old_sources(allowlist_on):
    _send("10.0.0.7")
    _send("10.0.0.8")
    syslog._refused[T]["10.0.0.8"]["last_seen"] = datetime.utcnow() - timedelta(days=2)
    syslog._prune_refused()
    assert [r["source_ip"] for r in syslog.refused_sources(T)["sources"]] == ["10.0.0.7"]
    syslog._allowlist_ips[T].add("10.0.0.7")   # added as a host
    syslog._prune_refused()
    assert syslog.refused_sources(T)["total"] == 0


# ── allowlist state in the log ────────────────────────────────────────────────

async def _refresh(db, allowlist: str):
    from database import set_setting

    await set_setting(db, "syslog_allowlist_only", allowlist)
    await db.commit()

    @asynccontextmanager
    async def factory():
        yield db

    syslog._host_cache_ts = 0.0
    with patch.object(syslog, "AsyncSessionLocal", factory), \
         patch.object(syslog, "_resolve_many", new=AsyncMock(return_value={})), \
         patch("services.tenancy.SingleTenancy.active_tenant_ids",
               new=AsyncMock(return_value=[T])):
        await syslog._refresh_host_cache()


async def test_allowlist_state_is_logged_when_setup_turns_it_on(db, caplog):
    syslog._listener_mode = "auto"
    syslog._listener_ports = (1514, 1514)
    with caplog.at_level("INFO", logger="nodeglow.syslog"):
        await _refresh(db, "0")
        await _refresh(db, "0")
        await _refresh(db, "1")
        await _refresh(db, "1")
    off = [r for r in caplog.records if "allowlist is off" in r.getMessage()]
    on = [r for r in caplog.records if "allowlist is on" in r.getMessage()]
    assert len(off) == 1 and off[0].levelname == "WARNING"
    assert len(on) == 1 and on[0].levelname == "INFO"


async def test_allowlist_state_is_not_logged_without_a_listener(db, caplog):
    syslog._listener_mode = "auto"
    assert syslog._listener_ports is None
    with caplog.at_level("INFO", logger="nodeglow.syslog"):
        await _refresh(db, "0")
    assert not any("allowlist is" in r.getMessage() for r in caplog.records)


async def test_refused_sources_endpoint(allowlist_on):
    from tests.test_routers.conftest import make_client

    _send("10.0.0.7")
    async with make_client() as (ac, _sf):
        r = await ac.get("/syslog/api/refused-sources")
    assert r.status_code == 200
    body = r.json()
    assert body["allowlist_only"] is True
    assert [s["source_ip"] for s in body["sources"]] == ["10.0.0.7"]
