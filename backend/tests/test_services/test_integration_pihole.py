"""Pi-hole integration against the answers of a real Pi-hole.

The v6 answers (summary, auth, errors) were recorded from Pi-hole FTL 6.9.1
(image pihole/pihole:2026.12.0), see the integration test matrix (#157).
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from integrations import pihole
from integrations.pihole import PiholeIntegration, parse_pihole_v6_data
from services.integration_alerts import explain_failure

SUMMARY = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "integrations" / "pihole6_summary.json").read_text())

TOP_ALLOWED = {"domains": [{"domain": "example.com", "count": 40}, {"domain": "wikipedia.org", "count": 14}]}
TOP_BLOCKED = {"domains": [{"domain": "lakusdvroa.com", "count": 10}]}
HOSTS = {"config": {"dns": {"hosts": ["10.20.0.5 nas.lab", "10.20.0.6 printer.lab"]}}}
CNAMES = {"config": {"dns": {"cnameRecords": ["files.lab,nas.lab"]}}}

UNAUTHORIZED = {"error": {"key": "unauthorized", "message": "Unauthorized", "hint": None}}


def _session(valid: bool, sid: str | None, message: str) -> dict:
    return {"session": {"valid": valid, "totp": False, "sid": sid, "validity": 1800 if valid else -1,
                        "message": message}}


class FakePihole:
    """Answers like Pi-hole 6: ``password`` None = no password set."""

    def __init__(self, password: str | None = "secret", foreign_host_refused: bool = False,
                 blocking: str = "enabled"):
        self.password = password
        self.blocking = blocking
        self.foreign_host_refused = foreign_host_refused
        self.requests: list[httpx.Request] = []

    def _authorised(self, request: httpx.Request) -> bool:
        if self.password is None:
            return not self.foreign_host_refused
        return request.headers.get("sid") == "SID123"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/api/auth" and request.method == "POST":
            given = json.loads(request.content or b"{}").get("password")
            if self.password is None:
                if self.foreign_host_refused:
                    return httpx.Response(200, json=_session(
                        False, None, "no password set, but request from another website"))
                return httpx.Response(200, json=_session(True, None, "no password set"))
            if given == self.password:
                return httpx.Response(200, json=_session(True, "SID123", "password correct"))
            return httpx.Response(401, json=_session(False, None, "password incorrect"))
        if path == "/api/auth" and request.method == "DELETE":
            return httpx.Response(204)
        if path == "/admin/api.php":
            return httpx.Response(400, text="Bad request")
        if not self._authorised(request):
            return httpx.Response(401, json=UNAUTHORIZED)
        if path == "/api/stats/summary":
            return httpx.Response(200, json=SUMMARY)
        if path == "/api/stats/top_domains":
            blocked = request.url.params.get("blocked") == "true"
            return httpx.Response(200, json=TOP_BLOCKED if blocked else TOP_ALLOWED)
        if path == "/api/dns/blocking":
            return httpx.Response(200, json={"blocking": self.blocking, "timer": None})
        if path == "/api/config/dns/hosts":
            return httpx.Response(200, json=HOSTS)
        if path == "/api/config/dns/cnameRecords":
            return httpx.Response(200, json=CNAMES)
        return httpx.Response(404, json={"error": {"key": "not_found"}})


@pytest.fixture
def serve(monkeypatch):
    def install(fake):
        def factory(**kwargs):
            kwargs.pop("verify", None)
            return httpx.AsyncClient(transport=httpx.MockTransport(fake), **kwargs)
        monkeypatch.setattr(pihole, "safe_async_client", factory)
        return fake
    return install


async def _collect(api_key: str | None):
    cfg = {"host": "http://pihole.lab", "verify_ssl": True}
    if api_key is not None:
        cfg["api_key"] = api_key
    return await PiholeIntegration(config=cfg).collect()


async def test_v6_with_password_collects_and_ends_the_session(serve):
    fake = serve(FakePihole(password="secret"))
    result = await _collect("secret")
    assert result.success, result.error
    data = result.data
    assert data["api_version"] == 6
    assert data["status"] == "enabled"
    assert data["clients"] == 2
    assert (data["queries_today"], data["blocked_today"], data["blocked_pct"]) == (93, 30, 32.3)
    assert data["domains_blocked"] == 91975
    assert data["top_queries"][0] == {"domain": "example.com", "count": 40}
    assert data["top_blocked"][0] == {"domain": "lakusdvroa.com", "count": 10}
    assert {"domain": "files.lab", "ip": "nas.lab", "type": "CNAME"} in data["local_dns"]
    assert any(r.method == "DELETE" and r.url.path == "/api/auth" for r in fake.requests)


async def test_v6_without_password_collects(serve):
    """Pi-hole 6 without a password answers the login with a valid session
    but no SID; the API is then open and must be read without one."""
    fake = serve(FakePihole(password=None))
    result = await _collect(None)
    assert result.success, result.error
    assert result.data["queries_today"] == 93
    assert result.data["api_version"] == 6
    assert not any(r.url.path == "/admin/api.php" for r in fake.requests)


async def test_v6_wrong_password_names_the_cause_without_the_password(serve):
    fake = serve(FakePihole(password="secret"))
    result = await _collect("not-the-password")
    assert not result.success
    assert result.error.startswith("Pi-hole did not accept the login: password incorrect.")
    # The page adds no generic hint that would point elsewhere.
    assert explain_failure(result.error) == result.error
    assert "not-the-password" not in result.error
    # A Pi-hole 6 is not asked the v5 API, whose error would hide the cause.
    assert not any(r.url.path == "/admin/api.php" for r in fake.requests)


async def test_v6_without_password_reached_by_a_foreign_name(serve):
    serve(FakePihole(password=None, foreign_host_refused=True))
    result = await _collect(None)
    assert not result.success
    assert "no password set, but request from another website" in result.error
    assert explain_failure(result.error) == result.error
    assert "IP address" in result.error


async def test_v5_error_does_not_show_the_api_token(serve):
    """Pi-hole 5 has no /api/auth; its errors carry the URL, which holds the token."""
    def v5(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth":
            return httpx.Response(404, text="Not Found")
        return httpx.Response(403, text="Forbidden")
    serve(v5)
    result = await _collect("v5-token-value")
    assert not result.success
    assert "403" in result.error
    assert "v5-token-value" not in result.error


async def test_v5_collects(serve):
    summary = {"status": "enabled", "dns_queries_today": 120, "ads_blocked_today": 12,
               "ads_percentage_today": 10.0, "domains_being_blocked": 5000, "unique_clients": 3}

    def v5(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth":
            return httpx.Response(404, text="Not Found")
        params = request.url.params
        if "summaryRaw" in params:
            return httpx.Response(200, json=summary)
        if "topItems" in params:
            return httpx.Response(200, json={"top_queries": {"a.lab": 5}, "top_ads": {"ad.lab": 2}})
        return httpx.Response(200, json={"data": []})
    serve(v5)
    result = await _collect("tok")
    assert result.success, result.error
    assert result.data["api_version"] == 5
    assert result.data["clients"] == 3
    assert result.data["top_queries"] == [{"domain": "a.lab", "count": 5}]


def test_v6_summary_clients_and_gravity_date():
    """Pi-hole 6 reports clients as active/total and gravity as a Unix time."""
    data = parse_pihole_v6_data(SUMMARY, [], [])
    assert data["clients"] == 2
    assert data["gravity_last_updated"] == "2026-12-24 10:13 UTC"


async def test_v6_blocking_disabled_raises_the_alert(serve):
    """The v6 summary has no blocking state; it comes from /api/dns/blocking."""
    serve(FakePihole(password="secret", blocking="disabled"))
    result = await _collect("secret")
    assert result.success, result.error
    assert result.data["status"] == "disabled"
    alerts = PiholeIntegration(config={}).parse_alerts(result.data)
    assert [a.title for a in alerts] == ["Blocking disabled"]


async def test_unreachable_pihole_names_the_connection_error(serve):
    """httpx connection errors can have no text: the result must still say what failed."""
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("", request=request)
    serve(down)
    result = await _collect("secret")
    assert not result.success
    assert result.error == "ConnectError while requesting http://pihole.lab"


async def test_v5_wrong_token_says_so(serve):
    """Pi-hole 5 answers a wrong token with 200 and an empty list (5.18.3)."""
    def v5(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth":
            return httpx.Response(404, text="<html>Not Found</html>")
        return httpx.Response(200, json=[])
    serve(v5)
    result = await _collect("wrong-token")
    assert not result.success
    assert result.error.startswith("Pi-hole 5 did not accept the API token.")
    assert "wrong-token" not in result.error


class FakePihole2FA(FakePihole):
    """Pi-hole 6 (FTL 6.9.1) with two-factor authentication on: the web
    password alone is answered with a 400 error object and no session, a
    wrong password with an invalid session carrying ``totp: true``, and an
    app password logs in without a code."""

    def __init__(self):
        super().__init__(password="secret")
        self.app_password = "app-pw"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth" and request.method == "POST":
            self.requests.append(request)
            given = json.loads(request.content or b"{}").get("password")
            if given == self.app_password:
                body = _session(True, "SID123", "app-password correct")
                body["session"]["totp"] = True
                return httpx.Response(200, json=body)
            if given == self.password:
                return httpx.Response(400, json={"error": {
                    "key": "bad_request", "message": "No 2FA token found in JSON payload", "hint": None}})
            body = _session(False, None, "password incorrect")
            body["session"]["totp"] = True
            return httpx.Response(401, json=body)
        return super().__call__(request)


async def test_v6_two_factor_web_password_asks_for_an_app_password(serve):
    fake = serve(FakePihole2FA())
    result = await _collect("secret")
    assert not result.success
    assert result.error.startswith("Pi-hole did not accept the login: No 2FA token found in JSON payload.")
    assert "app password" in result.error
    assert explain_failure(result.error) == result.error
    assert "secret" not in result.error
    # Not mistaken for a Pi-hole 5.
    assert not any(r.url.path == "/admin/api.php" for r in fake.requests)


async def test_v6_two_factor_wrong_password_says_check_it(serve):
    serve(FakePihole2FA())
    result = await _collect("not-the-password")
    assert not result.success
    assert result.error.startswith("Pi-hole did not accept the login: password incorrect.")
    assert "Check the password" in result.error
    assert "app password" in result.error


async def test_v6_two_factor_app_password_collects(serve):
    fake = serve(FakePihole2FA())
    result = await _collect("app-pw")
    assert result.success, result.error
    assert result.data["queries_today"] == 93
    assert any(r.method == "DELETE" and r.url.path == "/api/auth" for r in fake.requests)


class FakePiholeRateLimited(FakePihole):
    """Pi-hole 6 refusing a login because of too many attempts: an error
    object that has nothing to do with the password itself."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth" and request.method == "POST":
            self.requests.append(request)
            return httpx.Response(429, json={"error": {
                "key": "rate_limiting", "message": "Rate-limiting login attempts", "hint": None}})
        return super().__call__(request)


async def test_v6_error_not_about_the_password_gets_no_password_hint(serve):
    fake = serve(FakePiholeRateLimited(password="secret"))
    result = await _collect("secret")
    assert not result.success
    assert result.error == "Pi-hole did not accept the login: Rate-limiting login attempts."
    assert explain_failure(result.error) == result.error
    assert not any(r.url.path == "/admin/api.php" for r in fake.requests)
