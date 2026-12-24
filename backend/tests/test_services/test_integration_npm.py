"""Nginx Proxy Manager integration against the answers of a real NPM.

The answers (errors included) were recorded from Nginx Proxy Manager 2.17.1
(image jc21/nginx-proxy-manager:2.17.1), see the integration test matrix
(#157). NPM tests the nginx configuration after every change; a host whose
configuration fails is not served, and NPM keeps the error in ``meta``.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from integrations import npm
from integrations.npm import NpmIntegration, _parse

EMAIL = "ng@lab.test"
PASSWORD = "Ng-View-2026-pass"
JWT = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.e30.sig"

INVALID_AUTH = {"error": {"code": 400, "message": "Invalid email or password",
                          "message_i18n": "error.invalid-auth"}}
PERMISSION_DENIED = {"error": {"code": 403, "message": "Permission Denied"}}
NEEDS_2FA = {"requires_2fa": True, "challenge_token": "eyJhbGciOiJSUzI1NiJ9.challenge.sig"}

OK_META = {"nginx_online": True, "nginx_err": None}
NGINX_ERR = ('nginx: [emerg] unknown directive "this_is_not_a_directive" in '
             '/data/nginx/proxy_host/4.conf:40\n'
             'nginx: configuration file /etc/nginx/nginx.conf test failed\n')


def _host(id_, domains, *, enabled=True, cert=0, meta=OK_META, advanced=""):
    return {"id": id_, "created_on": "2026-12-24 11:35:49", "modified_on": "2026-12-24 11:35:49",
            "owner_user_id": 1, "domain_names": domains, "forward_host": f"backend{id_}",
            "forward_port": 8080, "access_list_id": 0, "certificate_id": cert, "ssl_forced": cert > 0,
            "caching_enabled": False, "block_exploits": False, "advanced_config": advanced,
            "meta": meta, "allow_websocket_upgrade": False, "http2_support": False,
            "forward_scheme": "http", "enabled": enabled, "locations": [], "hsts_enabled": False,
            "hsts_subdomains": False, "trust_forwarded_proto": False}


PROXY_HOSTS = [
    _host(1, ["app1.lab.test", "www.app1.lab.test"], cert=1),
    _host(2, ["app2.lab.test"], cert=2),
    _host(3, ["app3.lab.test"], enabled=False, advanced="client_max_body_size 50m;"),
    _host(4, ["broken.lab.test"], meta={"nginx_online": False, "nginx_err": NGINX_ERR},
          advanced="this_is_not_a_directive on;"),
]
REDIRECTIONS = [{"id": 1, "domain_names": ["old.lab.test"], "forward_domain_name": "new.lab.test",
                 "preserve_path": True, "certificate_id": 0, "ssl_forced": False, "block_exploits": False,
                 "advanced_config": "", "meta": OK_META, "http2_support": False, "enabled": True,
                 "hsts_enabled": False, "hsts_subdomains": False, "forward_scheme": "https",
                 "forward_http_code": 301}]
STREAMS = [{"id": 1, "incoming_port": 2222, "forwarding_host": "10.0.0.22", "forwarding_port": 22,
            "tcp_forwarding": True, "udp_forwarding": False, "meta": OK_META, "enabled": True,
            "certificate_id": 0}]
DEAD_HOSTS = [{"id": 1, "domain_names": ["gone.lab.test"], "certificate_id": 0, "ssl_forced": False,
               "advanced_config": "", "meta": OK_META, "http2_support": False, "enabled": True,
               "hsts_enabled": False, "hsts_subdomains": False}]


def _cert(id_, name, expires: datetime):
    return {"id": id_, "created_on": "2026-12-24 11:35:48", "modified_on": "2026-12-24 11:35:48",
            "owner_user_id": 1, "provider": "other", "nice_name": name,
            "domain_names": [f"{name}.lab.test"], "expires_on": expires.strftime("%Y-%m-%d %H:%M:%S"),
            "meta": {}}


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class FakeNpm:
    """``denied``: API paths the user has no View permission for."""

    def __init__(self, denied: tuple[str, ...] = (), login: dict | None = None, certs=None):
        self.denied = denied
        self.login = login
        self.certs = certs if certs is not None else [
            _cert(1, "soon", _now() + timedelta(days=4, hours=23)),
            _cert(2, "later", _now() + timedelta(days=59, hours=23)),
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/")
        if path == "tokens":
            creds = json.loads(request.content)
            if creds != {"identity": EMAIL, "secret": PASSWORD}:
                return httpx.Response(400, json=INVALID_AUTH)
            return httpx.Response(200, json=self.login or {"token": JWT, "expires": "2026-12-25T11:39:06.000Z"})
        if request.headers.get("authorization") != f"Bearer {JWT}":
            return httpx.Response(401, json={"error": {"code": 401, "message": "Unauthorized"}})
        if path in self.denied:
            return httpx.Response(403, json=PERMISSION_DENIED)
        answers = {"nginx/proxy-hosts": PROXY_HOSTS, "nginx/redirection-hosts": REDIRECTIONS,
                   "nginx/streams": STREAMS, "nginx/dead-hosts": DEAD_HOSTS,
                   "nginx/certificates": self.certs}
        if path not in answers:
            return httpx.Response(404)
        return httpx.Response(200, json=answers[path])


@pytest.fixture
def serve(monkeypatch):
    def install(fake):
        def factory(**kwargs):
            kwargs.pop("verify", None)
            return httpx.AsyncClient(transport=httpx.MockTransport(fake), **kwargs)
        monkeypatch.setattr(npm, "safe_async_client", factory)
        return fake
    return install


def _integration(password: str = PASSWORD) -> NpmIntegration:
    return NpmIntegration(config={"host": "http://npm.lab.test:81", "email": EMAIL,
                                  "password": password, "verify_ssl": True})


async def test_values_match_npm(serve):
    serve(FakeNpm())
    result = await _integration().collect()
    assert result.success, result.error
    d = result.data
    assert (d["proxy_count"], d["online_count"], d["offline_count"]) == (4, 3, 1)
    assert (d["cert_count"], d["certs_expiring_soon"], d["certs_expired"]) == (2, 1, 0)
    assert [c["days_left"] for c in d["certificates"]] == [4, 59]
    assert (d["redir_count"], d["stream_count"], d["dead_count"]) == (1, 1, 1)
    # The raw NPM meta is not copied into the snapshot.
    assert all("meta" not in h for h in d["proxy_hosts"])


async def test_host_with_failed_nginx_config_is_offline_and_alerts(serve):
    serve(FakeNpm())
    integration = _integration()
    d = (await integration.collect()).data
    hosts = {h["domain_primary"]: h for h in d["proxy_hosts"]}
    assert hosts["broken.lab.test"]["online"] is False
    assert hosts["broken.lab.test"]["config_error"].startswith('nginx: [emerg] unknown directive')
    assert hosts["app1.lab.test"]["online"] is True and hosts["app1.lab.test"]["config_error"] == ""
    # Disabled is intended, not an error.
    assert hosts["app3.lab.test"]["online"] is False and hosts["app3.lab.test"]["config_error"] == ""
    assert d["error_count"] == 1

    alerts = integration.parse_alerts(d)
    offline = [a for a in alerts if "offline" in a.title]
    assert len(offline) == 1
    assert offline[0].severity == "critical"
    assert "broken.lab.test" in offline[0].title
    assert "unknown directive" in offline[0].detail


async def test_certificate_valid_for_hours_is_not_expired(serve):
    serve(FakeNpm(certs=[_cert(1, "tonight", _now() + timedelta(hours=12)),
                         _cert(2, "gone", _now() - timedelta(hours=1))]))
    integration = _integration()
    d = (await integration.collect()).data
    by_name = {c["nice_name"]: c for c in d["certificates"]}
    assert by_name["tonight"]["expired"] is False and by_name["tonight"]["days_left"] == 0
    assert by_name["gone"]["expired"] is True
    assert (d["certs_expiring_soon"], d["certs_expired"]) == (1, 1)

    titles = {a.title: a.severity for a in integration.parse_alerts(d)}
    assert titles["SSL certificate expiring soon: tonight"] == "warning"
    assert titles["SSL certificate expired: gone"] == "critical"


async def test_wrong_password_is_named(serve):
    serve(FakeNpm())
    result = await _integration(password="Wr0ng-Secret-77").collect()
    assert not result.success
    assert "did not accept the login (Invalid email or password)" in result.error
    assert "Wr0ng-Secret-77" not in result.error


async def test_user_with_2fa_is_named(serve):
    serve(FakeNpm(login=NEEDS_2FA))
    result = await _integration().collect()
    assert not result.success
    assert "two-factor authentication" in result.error


async def test_missing_permissions_are_listed(serve):
    serve(FakeNpm(denied=("nginx/certificates", "nginx/streams")))
    result = await _integration().collect()
    assert not result.success
    assert "may not view: Streams, Certificates" in result.error
    assert "403" not in result.error


async def test_stopped_npm_names_the_failure(serve):
    def refuse(request):
        raise httpx.ConnectError("", request=request)
    serve(refuse)
    result = await _integration().collect()
    assert not result.success
    assert result.error == "ConnectError while connecting to http://npm.lab.test:81"


def test_old_snapshots_without_flags_still_alert():
    data = {"certificates": [{"nice_name": "x", "days_left": 0, "expires_on": "2026-12-01 00:00:00"}]}
    alerts = NpmIntegration(config={}).parse_alerts(data)
    assert [a.severity for a in alerts] == ["critical"]


def test_parse_ignores_missing_meta():
    host = _host(9, ["plain.lab.test"])
    host.pop("meta")
    d = _parse([host], [], [], [], [])
    assert d["proxy_hosts"][0]["online"] is True
    assert d["error_count"] == 0
