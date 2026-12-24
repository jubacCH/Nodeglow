"""Kubernetes integration over real TLS: the cluster's own CA and named
verification failures.

A local HTTPS server with a freshly generated CA stands in for the API server
(clusters almost always run their own CA, so this is the normal case, not an
edge case). Only the SSRF guard is replaced by a plain client; the TLS
handshake is real.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from integrations import kubernetes as k8s
from integrations.kubernetes import KubernetesIntegration
from services.integration_alerts import explain_failure


# OpenSSL checks validity against the real clock, the suite may run with a
# shifted one (tests/clockshift.py): keep the window wide on both sides.
VALID_FROM = dt.timedelta(days=400)
VALID_FOR = dt.timedelta(days=400)


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def make_ca(cn: str):
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(_name(cn))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - VALID_FROM).not_valid_after(now + VALID_FOR)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                         content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False,
                                         encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    return key, cert


def make_server_cert(ca_key, ca_cert):
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(_name("kube-apiserver")).issuer_name(ca_cert.subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - VALID_FROM).not_valid_after(now + VALID_FOR)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                           critical=False)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                           critical=False)
            .sign(ca_key, hashes.SHA256()))
    return key, cert


def pem(cert) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server API
        body = ({"gitVersion": "v1.37.4+k3s1", "platform": "linux/amd64"}
                if self.path.startswith("/version") else {"items": [], "metadata": {}})
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def tls_cluster(tmp_path_factory):
    ca_key, ca_cert = make_ca("k3s-server-ca")
    srv_key, srv_cert = make_server_cert(ca_key, ca_cert)
    d = tmp_path_factory.mktemp("k8s-tls")
    (d / "srv.pem").write_text(pem(srv_cert))
    (d / "srv.key").write_bytes(srv_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(d / "srv.pem", d / "srv.key")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield {"url": f"https://127.0.0.1:{server.server_address[1]}", "ca": pem(ca_cert)}
    server.shutdown()
    server.server_close()


@pytest.fixture
def plain_client(monkeypatch):
    """The SSRF guard refuses loopback; hand the TLS options to a plain client."""
    seen: list[dict] = []

    def factory(**kwargs):
        seen.append(kwargs)
        return httpx.AsyncClient(verify=kwargs["verify"], timeout=kwargs.get("timeout"))

    monkeypatch.setattr(k8s, "safe_async_client", factory)
    return seen


def plugin(url: str, **cfg) -> KubernetesIntegration:
    return KubernetesIntegration(config={"host": url, "token": "s3cr3t-token", **cfg})


async def test_cluster_ca_is_trusted(tls_cluster, plain_client):
    result = await plugin(tls_cluster["url"], ca_cert=tls_cluster["ca"]).collect()
    assert result.success, result.error
    assert result.data["version"]["git_version"] == "v1.37.4+k3s1"
    assert isinstance(plain_client[0]["verify"], ssl.SSLContext)
    assert await plugin(tls_cluster["url"], ca_cert=tls_cluster["ca"]).health_check() is True


async def test_untrusted_certificate_is_named_not_a_connection_problem(tls_cluster, plain_client):
    result = await plugin(tls_cluster["url"]).collect()
    assert result.success is False
    assert "TLS certificate verify failed while requesting /version" in result.error
    assert "CA certificate field" in result.error
    assert "ConnectError" not in result.error and "s3cr3t" not in result.error
    shown = explain_failure(result.error)
    assert "not trusted" in shown and "No connection" not in shown


async def test_a_different_ca_points_at_the_ca_field(tls_cluster, plain_client):
    _key, other = make_ca("someone-else")
    result = await plugin(tls_cluster["url"], ca_cert=pem(other)).collect()
    assert result.success is False
    assert "TLS certificate verify failed" in result.error and "check the CA certificate field" in result.error


async def test_verify_off_ignores_the_ca(tls_cluster, plain_client):
    _key, other = make_ca("someone-else")
    result = await plugin(tls_cluster["url"], verify_ssl=False, ca_cert=pem(other)).collect()
    assert result.success, result.error
    assert plain_client[0]["verify"] is False


@pytest.mark.parametrize("bad", [
    "not a certificate",
    "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----",
])
async def test_invalid_ca_is_named_without_a_request(bad, plain_client):
    result = await plugin("https://127.0.0.1:1", ca_cert=bad).collect()
    assert result.success is False and "not a valid PEM certificate" in result.error
    assert plain_client == []


def test_ca_field_is_optional_and_plain_text():
    field = next(f for f in KubernetesIntegration.config_fields if f.key == "ca_cert")
    assert field.required is False and field.field_type == "textarea" and field.encrypted is False
