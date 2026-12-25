"""Certificate and name resolution failures are named as such (#206).

httpx raises ``ConnectError`` for an untrusted certificate, a name that does
not resolve and a refused port alike. These tests use a real TLS handshake
against a self-signed certificate and a real (patched) resolver failure, and
check what the operator gets to read.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from integrations import pihole
from integrations.pihole import PiholeIntegration
from services.integration_alerts import explain_failure
from utils import net_safety
from utils import ping

# The suite may run with a shifted clock (tests/clockshift.py), OpenSSL uses
# the real one: keep the validity window wide.
WINDOW = dt.timedelta(days=400)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server API
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def self_signed(tmp_path_factory):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pi.hole")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - WINDOW).not_valid_after(now + WINDOW)
            .add_extension(x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    d = tmp_path_factory.mktemp("selfsigned")
    (d / "c.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (d / "c.key").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(d / "c.pem", d / "c.key")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"https://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def plain_client(monkeypatch):
    """The SSRF guard refuses loopback; keep the TLS options on a plain client."""
    def factory(**kwargs):
        return httpx.AsyncClient(verify=kwargs.get("verify", True), timeout=kwargs.get("timeout"))
    monkeypatch.setattr(pihole, "safe_async_client", factory)


def _no_such_name():
    return patch("asyncio.base_events.BaseEventLoop.getaddrinfo", new_callable=AsyncMock,
                 side_effect=socket.gaierror(socket.EAI_NONAME, "Name or service not known"))


# ── integrations ─────────────────────────────────────────────────────────────

async def test_self_signed_certificate_is_named_not_a_connection_problem(self_signed, plain_client):
    result = await PiholeIntegration(
        config={"host": self_signed, "api_key": "secret", "verify_ssl": True}).collect()
    assert result.success is False
    assert "TLS certificate verify failed" in result.error
    assert "self-signed certificate" in result.error
    assert "ConnectError" not in result.error and "secret" not in result.error
    shown = explain_failure(result.error)
    assert '"Verify SSL"' in shown
    assert "No connection" not in shown


async def test_unresolvable_integration_host_says_so():
    """Through the real SSRF-guarded client, which resolves the name itself."""
    with _no_such_name():
        result = await PiholeIntegration(
            config={"host": "http://no-such-host.invalid", "api_key": "secret"}).collect()
    assert result.success is False
    assert result.error == "name does not resolve while requesting http://no-such-host.invalid"
    shown = explain_failure(result.error)
    assert "host name does not resolve" in shown
    assert "No connection" not in shown


def test_explain_failure_names_dns_problems():
    for raw in ("[Errno -2] Name or service not known",
                "Could not resolve nas.lab: [Errno -2] Name or service not known",
                "name does not resolve while requesting /api/status/"):
        shown = explain_failure(raw)
        assert "host name does not resolve" in shown, raw
        assert "No connection" not in shown
    temporary = explain_failure("name lookup failed (DNS server not answering) while requesting /x")
    assert "DNS server did not answer" in temporary
    assert "No connection" in explain_failure("connection refused while requesting /x")


def test_connection_reason_walks_the_chain():
    try:
        try:
            raise ConnectionRefusedError(111, "Connection refused")
        except OSError as inner:
            raise httpx.ConnectError("All connection attempts failed") from inner
    except httpx.ConnectError as exc:
        assert net_safety.connection_reason(exc) == "connection refused"
    assert net_safety.connection_reason(httpx.ConnectError("")) is None
    temp = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
    assert net_safety.resolution_failure(temp) == net_safety.NAME_LOOKUP_FAILED


# ── host checks ──────────────────────────────────────────────────────────────

class _Host:
    def __init__(self, hostname, check_type):
        self.hostname = hostname
        self.check_type = check_type
        self.port = None
        self.ip_address = None
        self.http_options = None


async def test_unresolvable_host_names_the_cause_for_every_check():
    host = _Host("no-such-host.invalid", "icmp,http,tcp:22,dns:example.com")
    with (
        _no_such_name(),
        patch("utils.ping.target_block_reason", new_callable=AsyncMock, return_value=None),
        patch("utils.ping.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn,
    ):
        res = await ping.check_host(host)
    online, _port_error, _latency, detail = res
    assert online is False
    assert detail == {"icmp": False, "http": False, "tcp:22": False, "dns:example.com": False}
    assert res.errors == {label: "name does not resolve" for label in detail}
    spawn.assert_not_called()


async def test_https_check_names_the_certificate_problem(self_signed):
    client = httpx.AsyncClient(verify=True)
    try:
        with patch.object(ping, "_http_client", return_value=client):
            res = await ping.check_http(self_signed + "/", verify_ssl=True)
    finally:
        await client.aclose()
    assert res[0] is False
    assert res.reason.startswith("TLS certificate verification failed: ")
    assert "self-signed certificate" in res.reason
