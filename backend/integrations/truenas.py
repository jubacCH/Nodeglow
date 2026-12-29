"""TrueNAS integration – pool, disk and system stats."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import ssl
import struct
from urllib.parse import urlsplit

from utils.net_safety import checked_addresses, connection_reason, safe_async_client

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField, Threshold


# ── API Client ────────────────────────────────────────────────────────────────
#
# TrueNAS 25.04 and later speak a versioned JSON-RPC 2.0 API over a WebSocket
# (``/api/current``); the REST API (``/api/v2.0``) was deprecated in 25.04 and
# is gone in 27. Older systems (CORE 13, SCALE 24.04 and before) only have
# REST, so the client falls back to it when the WebSocket endpoint is missing.
#
# TrueNAS revokes a user-linked API key that is sent over plain HTTP, so the
# key is only ever sent over TLS.


class TruenasError(Exception):
    """A collection failure with a message an operator can act on."""


class _NoJsonRpc(Exception):
    """The system has no JSON-RPC WebSocket endpoint (older TrueNAS)."""


class _RpcError(Exception):
    def __init__(self, method: str, error: dict):
        self.method = method
        self.error = error or {}
        data = self.error.get("data") or {}
        self.errname = str(data.get("errname") or "")
        self.reason = str(data.get("reason") or self.error.get("message") or "error")
        super().__init__(f"{method}: {self.reason}")


_RPC_METHODS = ("system.info", "pool.query", "disk.query", "alert.list")
_INSECURE = ("TrueNAS revokes an API key that is sent over plain HTTP. Use the https:// "
             "address of the system (switch off \"Verify SSL\" for its own certificate)")
_AUTH_ERR = ("TrueNAS did not accept the API key for user \"{user}\". Check the key, that it "
             "belongs to this user, and that it is not revoked or expired (Credentials → "
             "Users → API keys)")
_NEEDS_USER = ("This TrueNAS needs the user the API key belongs to: enter it under "
               "\"API key user\" (e.g. truenas_admin)")


_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_WS_MAX_MESSAGE = 32 * 1024 * 1024


class _WsClosed(Exception):
    """The server closed the WebSocket."""


class _WebSocket:
    """A minimal RFC 6455 client: text messages, ping/pong, close.

    The collector pack the probe runs ships only the standard library and
    httpx, so no WebSocket package; TrueNAS needs no more than this (no
    extensions are offered, so frames are never compressed).
    """

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._reader = reader
        self._writer = writer

    @classmethod
    async def open(cls, host: str, port: int, path: str, ssl_ctx: ssl.SSLContext | None,
                   timeout: float) -> "_WebSocket":
        """Connect to a checked address of ``host`` (the same outbound checks
        as the HTTP client: no loopback, link-local or metadata addresses),
        start TLS for ``host`` and do the opening handshake."""
        last: BaseException | None = None
        for addr in await checked_addresses(host, port):
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(
                    str(addr), port, ssl=ssl_ctx,
                    server_hostname=host if ssl_ctx else None), timeout)
                break
            except (OSError, asyncio.TimeoutError) as exc:
                last = exc
        else:
            if isinstance(last, asyncio.TimeoutError):
                raise TimeoutError(f"connection to {host}:{port} timed out") from last
            raise last or OSError(f"no address for {host}")
        ws = cls(reader, writer)
        try:
            await asyncio.wait_for(ws._handshake(host, port, path), timeout)
        except BaseException:
            writer.close()
            raise
        return ws

    async def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        netloc = f"[{host}]" if ":" in host else host
        if port != 443:
            netloc += f":{port}"
        self._writer.write((
            f"GET {path} HTTP/1.1\r\nHost: {netloc}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\nUser-Agent: Nodeglow\r\n\r\n").encode())
        await self._writer.drain()
        head = await self._reader.readuntil(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ", 2)
        status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        if status != 101:
            raise _HandshakeStatus(status)
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
        if headers.get("sec-websocket-accept") != expected:
            raise TruenasError("TrueNAS WebSocket handshake failed (bad Sec-WebSocket-Accept)")

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
        elif n < 1 << 16:
            head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._writer.write(head + mask + masked)
        await self._writer.drain()

    async def send(self, text: str) -> None:
        await self._send_frame(0x1, text.encode())

    async def recv(self) -> str:
        parts: list[bytes] = []
        size = 0
        while True:
            b1, b2 = await self._reader.readexactly(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", await self._reader.readexactly(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", await self._reader.readexactly(8))[0]
            mask = await self._reader.readexactly(4) if b2 & 0x80 else None
            if size + n > _WS_MAX_MESSAGE:
                raise TruenasError("TrueNAS sent a message larger than 32 MB")
            payload = await self._reader.readexactly(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:  # close
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005
                raise _WsClosed(f"TrueNAS closed the connection ({code} "
                                f"{payload[2:].decode(errors='replace')})".strip())
            if opcode == 0x9:  # ping
                await self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            parts.append(payload)
            size += n
            if fin:
                return b"".join(parts).decode()

    async def close(self) -> None:
        try:
            await self._send_frame(0x8, struct.pack("!H", 1000))
        except Exception:
            pass
        self._writer.close()
        try:
            await asyncio.wait_for(self._writer.wait_closed(), 2)
        except Exception:
            pass


class _HandshakeStatus(Exception):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"HTTP {status}")


class _RpcSession:
    """One authenticated JSON-RPC connection; calls run one after another."""

    def __init__(self, ws):
        self._ws = ws
        self._id = 0

    async def call(self, method: str, params: list | None = None, timeout: float = 30.0):
        self._id += 1
        call_id = self._id
        await self._ws.send(json.dumps(
            {"jsonrpc": "2.0", "id": call_id, "method": method, "params": params or []}))
        while True:
            msg = json.loads(await asyncio.wait_for(self._ws.recv(), timeout))
            if msg.get("id") != call_id:
                continue  # notifications (collection_update, …) have no id
            if "error" in msg and msg["error"] is not None:
                raise _RpcError(method, msg["error"])
            return msg.get("result")


class TruenasAPI:
    def __init__(self, host: str, api_key: str, verify_ssl: bool = True, username: str = ""):
        self.base = host.rstrip("/")
        self.api_key = api_key
        self.verify_ssl = verify_ssl
        self.username = (username or "").strip()
        self.api = ""  # "jsonrpc" or "rest" after a successful fetch

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _check_secure(self):
        url = urlsplit(self.base if "://" in self.base else f"https://{self.base}")
        if url.scheme != "https":
            raise TruenasError(_INSECURE)
        return url

    async def _connect(self, url, timeout: float):
        """Open the WebSocket to /api/current (separate so tests can fake it)."""
        ctx = ssl.create_default_context()
        if not self.verify_ssl:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        try:
            return await _WebSocket.open(url.hostname or "", url.port or 443,
                                         f"{url.path.rstrip('/')}/api/current", ctx, timeout)
        except _HandshakeStatus as exc:
            if exc.status == 404:
                raise _NoJsonRpc() from exc
            raise TruenasError(f"TrueNAS WebSocket API answered HTTP {exc.status}") from exc

    async def _login(self, rpc: _RpcSession) -> None:
        if self.username:
            result = await rpc.call("auth.login_ex", [{
                "mechanism": "API_KEY_PLAIN", "username": self.username,
                "api_key": self.api_key, "login_options": {"user_info": False},
            }])
            kind = (result or {}).get("response_type") if isinstance(result, dict) else None
            if kind == "SUCCESS":
                return
            if kind == "EXPIRED":
                raise TruenasError(f"The API key of user \"{self.username}\" has expired. "
                                   "Create a new one in TrueNAS")
            if kind == "OTP_REQUIRED":
                raise TruenasError("TrueNAS asks for a one-time password, which an API key "
                                   "login cannot give. Check the user's two-factor settings")
            if kind == "REDIRECT":
                raise TruenasError("TrueNAS asks to log in on another node (HA standby). "
                                   "Use the address of the active controller")
            raise TruenasError(_AUTH_ERR.format(user=self.username))
        # No user given: the key-only login (deprecated, removed in TrueNAS 28).
        try:
            ok = await rpc.call("auth.login_with_api_key", [self.api_key])
        except _RpcError as exc:
            if exc.errname == "ENOMETHOD" or "not found" in exc.reason.lower() \
                    or "method" in exc.reason.lower():
                raise TruenasError(_NEEDS_USER) from exc
            raise
        if not ok:
            raise TruenasError("TrueNAS did not accept the API key. Check that it is not "
                               "revoked or expired; on TrueNAS 25.04 and later also enter "
                               "the user it belongs to under \"API key user\"")

    async def _fetch_jsonrpc(self, url, timeout: float) -> dict:
        ws = await self._connect(url, timeout)
        try:
            rpc = _RpcSession(ws)
            await self._login(rpc)
            results = {}
            for method in _RPC_METHODS:
                try:
                    results[method] = await rpc.call(method, timeout=timeout)
                except _RpcError as exc:
                    if method == "alert.list":
                        results[method] = None
                        continue
                    if exc.errname == "EACCES" or "not authorized" in exc.reason.lower():
                        raise TruenasError(
                            f"The API key's user may not call {method}. Give it a role "
                            "with read access, e.g. Read-Only Administrator") from exc
                    raise TruenasError(f"TrueNAS {method} failed: {exc.reason}") from exc
            temps = {}
            disks = results["disk.query"] or []
            names = [d.get("name") for d in disks if d.get("name")]
            if names:
                try:
                    temps = await rpc.call("disk.temperatures", [names], timeout=timeout) or {}
                except _RpcError:
                    temps = {}
            for d in disks:
                t = temps.get(d.get("name")) if isinstance(temps, dict) else None
                if isinstance(t, dict):  # include_thresholds form
                    t = t.get("temperature")
                if t is not None and d.get("temperature") is None:
                    d["temperature"] = t
            data = parse_truenas_data(
                info=results["system.info"] or {}, pools=results["pool.query"] or [],
                disks=disks, alerts=results["alert.list"] or [])
            data["alerts_readable"] = results["alert.list"] is not None
            self.api = "jsonrpc"
            return data
        finally:
            await ws.close()

    async def _fetch_rest(self) -> dict:
        async with safe_async_client(verify=self.verify_ssl, timeout=30.0, follow_redirects=True) as client:
            info_task = client.get(f"{self.base}/api/v2.0/system/info", headers=self._headers())
            pools_task = client.get(f"{self.base}/api/v2.0/pool", headers=self._headers())
            disks_task = client.get(f"{self.base}/api/v2.0/disk", headers=self._headers())
            alerts_task = client.get(f"{self.base}/api/v2.0/alert/list", headers=self._headers())

            info_resp, pools_resp, disks_resp, alerts_resp = await asyncio.gather(
                info_task, pools_task, disks_task, alerts_task)

            if info_resp.status_code in (401, 403):
                raise TruenasError(f"TrueNAS did not accept the API key (HTTP {info_resp.status_code})")
            if info_resp.status_code == 404:
                raise TruenasError(
                    f"No TrueNAS API at {self.base}: neither the WebSocket API (/api/current) "
                    "nor the REST API (/api/v2.0) answers. Check the address in the settings")
            info_resp.raise_for_status()
            pools_resp.raise_for_status()
            disks_resp.raise_for_status()
            alerts = alerts_resp.json() if alerts_resp.status_code == 200 else None

            data = parse_truenas_data(
                info=info_resp.json(), pools=pools_resp.json(),
                disks=disks_resp.json(), alerts=alerts or [])
            data["alerts_readable"] = alerts is not None
            self.api = "rest"
            return data

    async def fetch_all(self, timeout: float = 30.0) -> dict:
        url = self._check_secure()
        try:
            data = await self._fetch_jsonrpc(url, timeout)
        except _NoJsonRpc:
            data = await self._fetch_rest()
        except TruenasError:
            raise
        except _RpcError as exc:
            raise TruenasError(f"TrueNAS {exc.method} failed: {exc.reason}") from exc
        except (_WsClosed, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            raise TruenasError(f"TrueNAS WebSocket API failed: "
                               f"{exc or 'connection closed'}") from exc
        except Exception as exc:
            reason = connection_reason(exc)
            if reason is None and isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                reason = "timed out"
            if reason is None:
                raise
            raise TruenasError(f"TrueNAS at {self.base}: {reason}") from exc
        data["api"] = self.api
        return data

    async def health_check(self) -> bool:
        try:
            await self.fetch_all(timeout=10.0)
            return True
        except Exception:
            return False


# ── Parser ────────────────────────────────────────────────────────────────────


def _bytes_to_gb(value) -> float:
    try:
        return round(int(value) / (1024 ** 3), 2)
    except (TypeError, ValueError):
        return 0.0


def parse_truenas_data(info: dict, pools: list, disks: list, alerts: list) -> dict:
    system = {
        "hostname": info.get("hostname", ""),
        "version": info.get("version", ""),
        "uptime_s": info.get("uptime_seconds", 0),
        "platform": info.get("system_product", info.get("platform", "")),
        "model": info.get("system_product", ""),
    }

    parsed_pools = []
    total_size_bytes = 0
    total_used_bytes = 0
    pools_healthy = 0

    for p in pools:
        size_bytes = p.get("size", 0) or 0
        allocated_bytes = p.get("allocated", 0) or 0
        free_bytes = max(size_bytes - allocated_bytes, 0)
        pct = round(allocated_bytes / size_bytes * 100, 1) if size_bytes > 0 else 0.0
        status = p.get("status", "UNKNOWN")
        healthy = status == "ONLINE"
        if healthy:
            pools_healthy += 1
        total_size_bytes += size_bytes
        total_used_bytes += allocated_bytes
        parsed_pools.append({
            "name": p.get("name", ""), "guid": str(p.get("guid", "")),
            "status": status, "healthy": healthy,
            "size_gb": _bytes_to_gb(size_bytes), "used_gb": _bytes_to_gb(allocated_bytes),
            "free_gb": _bytes_to_gb(free_bytes), "pct": pct,
            "topology": p.get("topology", {}),
        })

    parsed_disks = []
    for d in disks:
        rotation = d.get("rotationrate")
        disk_type = "SSD" if rotation is None or rotation == 0 else "HDD"
        parsed_disks.append({
            "name": d.get("name", ""), "serial": d.get("serial", ""),
            "model": d.get("model", ""), "size_gb": _bytes_to_gb(d.get("size", 0)),
            "temp": d.get("temperature"), "type": disk_type,
        })
    parsed_disks.sort(key=lambda x: x["name"])

    parsed_alerts = []
    for a in alerts:
        parsed_alerts.append({
            "level": a.get("level", "INFO"),
            "message": a.get("formatted", a.get("args", {}).get("text", str(a))),
            "date": a.get("last_occurrence", ""),
        })
    level_order = {"CRITICAL": 0, "WARNING": 1, "ALERT": 1, "ERROR": 2, "INFO": 3, "NOTICE": 3}
    parsed_alerts.sort(key=lambda x: level_order.get(x["level"].upper(), 9))

    storage_total_gb = _bytes_to_gb(total_size_bytes)
    storage_used_gb = _bytes_to_gb(total_used_bytes)
    storage_pct = round(total_used_bytes / total_size_bytes * 100, 1) if total_size_bytes > 0 else 0.0

    return {
        "system": system, "storage_pools": parsed_pools, "disks": parsed_disks,
        "alerts": parsed_alerts,
        "totals": {
            "pools_total": len(parsed_pools), "pools_healthy": pools_healthy,
            "disks_total": len(parsed_disks),
            "storage_used_gb": storage_used_gb, "storage_total_gb": storage_total_gb,
            "storage_pct": storage_pct,
        },
    }


# ── Integration Plugin ────────────────────────────────────────────────────────


class TruenasIntegration(BaseIntegration):
    name = "truenas"
    display_name = "TrueNAS"
    icon = "truenas"
    color = "slate"
    description = "Monitor TrueNAS pools, disks and system stats."

    config_fields = [
        ConfigField(key="host", label="Host URL", field_type="url",
                    placeholder="https://truenas.local"),
        ConfigField(key="api_key", label="API Key", field_type="password", encrypted=True),
        ConfigField(key="username", label="API key user (TrueNAS 25.04 and later)",
                    placeholder="truenas_admin", required=False, default=""),
        ConfigField(key="verify_ssl", label="Verify SSL", field_type="checkbox",
                    required=False, default=True),
    ]

    def _api(self) -> TruenasAPI:
        return TruenasAPI(
            host=self.config["host"],
            api_key=self.config["api_key"],
            verify_ssl=self.config.get("verify_ssl", True),
            username=self.config.get("username") or "",
        )

    async def collect(self) -> CollectorResult:
        try:
            data = await self._api().fetch_all()
            return CollectorResult(success=True, data=data)
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc) or type(exc).__name__)

    alert_thresholds = (
        Threshold("pool_warn_pct", "Pool usage warning", 90, "%", 1, 100),
        Threshold("pool_crit_pct", "Pool usage critical", 95, "%", 1, 100),
    )

    def parse_alerts(self, data: dict) -> list[Alert]:
        alerts: list[Alert] = []
        for pool in data.get("storage_pools", []):
            pct = pool.get("pct") or 0
            if pct >= self.threshold("pool_crit_pct"):
                alerts.append(Alert(severity="critical", title="Storage pool nearly full",
                                    detail=f"{pool.get('name', '?')}: {pct}%", entity=pool.get("name", "")))
            elif pct >= self.threshold("pool_warn_pct"):
                alerts.append(Alert(severity="warning", title="Storage pool filling up",
                                    detail=f"{pool.get('name', '?')}: {pct}%", entity=pool.get("name", "")))
            if pool.get("healthy") is False:
                alerts.append(Alert(severity="critical", title="Unhealthy storage pool",
                                    detail=f"{pool.get('name', '?')}: {pool.get('status', 'unknown')}",
                                    entity=pool.get("name", "")))
        if data.get("alerts_readable") is False:
            alerts.append(Alert(severity="warning", title="TrueNAS alerts not readable",
                                detail="TrueNAS did not return its alert list, so its own "
                                       "alerts are not watched. Check the API key's role",
                                entity="alert.list"))
        for alert in data.get("alerts", []):
            if alert.get("level") in ("CRITICAL", "ERROR"):
                alerts.append(Alert(severity="critical", title="TrueNAS alert",
                                    detail=alert.get("message", ""),
                                    entity=(alert.get("message") or "")[:120]))
            elif alert.get("level") == "WARNING":
                alerts.append(Alert(severity="warning", title="TrueNAS alert",
                                    detail=alert.get("message", ""),
                                    entity=(alert.get("message") or "")[:120]))
        return alerts

    async def health_check(self) -> bool:
        return await self._api().health_check()
