"""TrueNAS integration: JSON-RPC client (TrueNAS 25.04+), REST fallback, errors, alerts."""
from __future__ import annotations

import asyncio
import json

import pytest

import integrations.truenas as tn
from integrations.truenas import TruenasAPI, TruenasError, TruenasIntegration

INFO = {"hostname": "nas1", "version": "27.0.1", "uptime_seconds": 3600.5,
        "system_product": "Standard PC (Q35 + ICH9, 2009)"}
POOLS = [{"name": "tank", "guid": "123", "status": "ONLINE", "size": 10 * 1024 ** 3,
          "allocated": 2 * 1024 ** 3, "topology": {}}]
DISKS = [{"name": "vdb", "serial": "DATA1", "model": "", "size": 6 * 1024 ** 3, "rotationrate": None},
         {"name": "vdc", "serial": "DATA2", "model": "", "size": 6 * 1024 ** 3, "rotationrate": 7200}]
ALERTS = [{"level": "WARNING", "formatted": "Pool tank is DEGRADED", "last_occurrence": {"$date": 1}}]


class FakeWS:
    """A TrueNAS JSON-RPC endpoint: answers each call from ``handlers``."""

    def __init__(self, handlers: dict):
        self.handlers = handlers
        self.calls: list[tuple[str, list]] = []
        self.out: asyncio.Queue = asyncio.Queue()
        self.closed = False

    async def send(self, text: str) -> None:
        msg = json.loads(text)
        self.calls.append((msg["method"], msg["params"]))
        # A notification first: the client must skip messages without its id.
        await self.out.put(json.dumps({"jsonrpc": "2.0", "method": "collection_update", "params": {}}))
        handler = self.handlers.get(msg["method"])
        if handler is None:
            reply = {"error": {"code": -32601, "message": "Method not found"}}
        elif isinstance(handler, dict) and "__error__" in handler:
            reply = {"error": {"code": -32001, "message": "Method call error",
                               "data": handler["__error__"]}}
        else:
            reply = {"result": handler(msg["params"]) if callable(handler) else handler}
        await self.out.put(json.dumps({"jsonrpc": "2.0", "id": msg["id"], **reply}))

    async def recv(self) -> str:
        return await self.out.get()

    async def close(self) -> None:
        self.closed = True


def handlers(**over):
    h = {
        "auth.login_ex": {"response_type": "SUCCESS", "user_info": None, "reconnect_token": None},
        "system.info": INFO, "pool.query": POOLS, "disk.query": DISKS, "alert.list": ALERTS,
        "disk.temperatures": {"vdb": 31, "vdc": None},
    }
    h.update(over)
    return {k: v for k, v in h.items() if v is not None}


def api_with(ws, host="https://nas.example.com", username="truenas_admin"):
    api = TruenasAPI(host=host, api_key="1-secret", verify_ssl=False, username=username)

    async def fake_connect(url, timeout):
        return ws
    api._connect = fake_connect
    return api


def run(coro):
    return asyncio.run(coro)


def test_jsonrpc_collects_with_user_linked_key():
    ws = FakeWS(handlers())
    data = run(api_with(ws).fetch_all())
    assert ws.calls[0] == ("auth.login_ex", [{
        "mechanism": "API_KEY_PLAIN", "username": "truenas_admin", "api_key": "1-secret",
        "login_options": {"user_info": False}}])
    assert data["api"] == "jsonrpc"
    assert data["system"]["hostname"] == "nas1" and data["system"]["version"] == "27.0.1"
    assert data["storage_pools"][0]["pct"] == 20.0
    assert data["totals"] == {"pools_total": 1, "pools_healthy": 1, "disks_total": 2,
                              "storage_used_gb": 2.0, "storage_total_gb": 10.0, "storage_pct": 20.0}
    temps = {d["name"]: d["temp"] for d in data["disks"]}
    assert temps == {"vdb": 31, "vdc": None}
    assert data["alerts"][0]["message"] == "Pool tank is DEGRADED"
    assert data["alerts_readable"] is True
    assert ws.closed


def test_key_is_never_sent_over_plain_http():
    ws = FakeWS(handlers())
    with pytest.raises(TruenasError, match="plain HTTP"):
        run(api_with(ws, host="http://nas.example.com").fetch_all())
    assert ws.calls == []


def test_wrong_key_is_named():
    ws = FakeWS(handlers(**{"auth.login_ex": {"response_type": "AUTH_ERR"}}))
    with pytest.raises(TruenasError, match='did not accept the API key for user "truenas_admin"'):
        run(api_with(ws).fetch_all())
    assert [c[0] for c in ws.calls] == ["auth.login_ex"]


def test_expired_key_is_named():
    ws = FakeWS(handlers(**{"auth.login_ex": {"response_type": "EXPIRED"}}))
    with pytest.raises(TruenasError, match="expired"):
        run(api_with(ws).fetch_all())


def test_without_user_uses_the_deprecated_key_only_login():
    ws = FakeWS(handlers(**{"auth.login_with_api_key": True}))
    data = run(api_with(ws, username="").fetch_all())
    assert ws.calls[0] == ("auth.login_with_api_key", ["1-secret"])
    assert data["system"]["hostname"] == "nas1"


def test_without_user_on_28_asks_for_the_user():
    ws = FakeWS(handlers())  # no auth.login_with_api_key from 28 on
    with pytest.raises(TruenasError, match="API key user"):
        run(api_with(ws, username="").fetch_all())


def test_missing_role_names_the_method():
    ws = FakeWS(handlers(**{"pool.query": {"__error__": {"errname": "EACCES", "reason": "Not authorized"}}}))
    with pytest.raises(TruenasError, match="may not call pool.query"):
        run(api_with(ws).fetch_all())


def test_unreadable_alert_list_is_a_warning_not_silence():
    ws = FakeWS(handlers(**{"alert.list": {"__error__": {"errname": "EACCES", "reason": "Not authorized"}}}))
    data = run(api_with(ws).fetch_all())
    assert data["alerts_readable"] is False
    titles = [a.title for a in TruenasIntegration({}).parse_alerts(data)]
    assert "TrueNAS alerts not readable" in titles


def test_temperatures_optional():
    ws = FakeWS(handlers(**{"disk.temperatures": {"__error__": {"errname": "EACCES", "reason": "x"}}}))
    data = run(api_with(ws).fetch_all())
    assert [d["temp"] for d in data["disks"]] == [None, None]


def test_falls_back_to_rest_when_no_websocket_api(monkeypatch):
    api = TruenasAPI(host="https://nas.example.com", api_key="k", verify_ssl=False, username="u")

    async def no_ws(url, timeout):
        raise tn._NoJsonRpc()

    async def rest():
        api.api = "rest"
        return {"system": {}, "storage_pools": [], "disks": [], "alerts": [], "totals": {}}
    api._connect = no_ws
    api._fetch_rest = rest
    assert run(api.fetch_all())["api"] == "rest"


def test_connection_refused_is_named():
    api = TruenasAPI(host="https://nas.example.com", api_key="k", verify_ssl=False, username="u")

    async def refused(url, timeout):
        raise ConnectionRefusedError(111, "Connection refused")
    api._connect = refused
    with pytest.raises(TruenasError, match="connection refused"):
        run(api.fetch_all())


def test_collect_returns_named_error(monkeypatch):
    inst = TruenasIntegration({"host": "http://nas.example.com", "api_key": "k"})
    result = run(inst.collect())
    assert not result.success and "plain HTTP" in result.error


def test_truenas_alerts_and_pool_thresholds():
    data = tn.parse_truenas_data(INFO, [dict(POOLS[0], allocated=int(9.6 * 1024 ** 3), status="DEGRADED")],
                                 DISKS, ALERTS)
    alerts = TruenasIntegration({}).parse_alerts(data)
    got = {(a.severity, a.title) for a in alerts}
    assert ("critical", "Storage pool nearly full") in got
    assert ("critical", "Unhealthy storage pool") in got
    assert ("warning", "TrueNAS alert") in got


def test_no_api_at_all_is_named(monkeypatch):
    import httpx

    api = TruenasAPI(host="https://nas.example.com", api_key="k", verify_ssl=False, username="u")

    async def no_ws(url, timeout):
        raise tn._NoJsonRpc()
    api._connect = no_ws

    def answer(request):
        return httpx.Response(404, text="not found")

    def client(**kw):
        kw.pop("follow_redirects", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(answer), **kw)
    monkeypatch.setattr(tn, "safe_async_client", client)
    with pytest.raises(TruenasError, match="neither the WebSocket API"):
        run(api.fetch_all())


def test_rest_fallback_reads_old_systems(monkeypatch):
    import httpx

    api = TruenasAPI(host="https://nas.example.com", api_key="k", verify_ssl=False)

    async def no_ws(url, timeout):
        raise tn._NoJsonRpc()
    api._connect = no_ws
    answers = {"/api/v2.0/system/info": INFO, "/api/v2.0/pool": POOLS,
               "/api/v2.0/disk": DISKS, "/api/v2.0/alert/list": ALERTS}

    def answer(request):
        assert request.headers["authorization"] == "Bearer k"
        return httpx.Response(200, json=answers[request.url.path])

    def client(**kw):
        kw.pop("follow_redirects", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(answer), **kw)
    monkeypatch.setattr(tn, "safe_async_client", client)
    data = run(api.fetch_all())
    assert data["api"] == "rest" and data["system"]["hostname"] == "nas1"
    assert data["alerts_readable"] is True


# ── The WebSocket client against a real server (the ``websockets`` package) ──

def _ws_roundtrip(monkeypatch, handler, path="/api/current", process_request=None):
    import ipaddress

    from websockets.asyncio.server import serve

    async def checked(host, port, public_only=False):
        return [ipaddress.ip_address("127.0.0.1")]
    monkeypatch.setattr(tn, "checked_addresses", checked)

    async def main():
        async with serve(handler, "127.0.0.1", 0, process_request=process_request,
                         compression=None) as server:
            port = server.sockets[0].getsockname()[1]
            ws = await tn._WebSocket.open("nas.example.com", port, path, None, 5)
            try:
                await ws.send(json.dumps({"n": 1, "pad": "x" * 70000}))
                return [await ws.recv() for _ in range(3)]
            finally:
                await ws.close()
    return asyncio.run(main())


def test_websocket_client_talks_to_a_real_server(monkeypatch):
    async def handler(conn):
        msg = json.loads(await conn.recv())  # 70 kB: 64-bit length, masked
        await conn.ping()
        await conn.send("small")
        await conn.send("y" * 200)            # 16-bit length
        await conn.send(["a" * 10, "b" * 70000])  # fragmented, 64-bit length
        assert msg["n"] == 1 and len(msg["pad"]) == 70000
        await conn.wait_closed()

    got = _ws_roundtrip(monkeypatch, handler)
    assert got == ["small", "y" * 200, "a" * 10 + "b" * 70000]


def test_websocket_404_means_no_jsonrpc(monkeypatch):
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    def no_api(conn, request):
        return Response(404, "Not Found", Headers(), b"")

    async def handler(conn):
        pass
    with pytest.raises(tn._HandshakeStatus) as err:
        _ws_roundtrip(monkeypatch, handler, process_request=no_api)
    assert err.value.status == 404


def test_websocket_close_is_reported(monkeypatch):
    async def handler(conn):
        await conn.recv()
        await conn.close(1008, "policy")

    with pytest.raises(tn._WsClosed, match="1008 policy"):
        _ws_roundtrip(monkeypatch, handler)


@pytest.mark.parametrize("host", ["https://127.0.0.1", "https://169.254.169.254", "https://localhost:8443"])
def test_websocket_client_applies_the_outbound_checks(host):
    result = run(TruenasIntegration({"host": host, "api_key": "k", "username": "u"}).collect())
    assert not result.success and "Blocked outbound connection" in result.error
