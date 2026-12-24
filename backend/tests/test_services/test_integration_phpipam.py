"""phpIPAM integration against the answers of a real phpIPAM.

The answers (errors included) were recorded from phpIPAM 1.9.5 (image
phpipam/phpipam-www:v1.9.5 behind a TLS proxy) with its sample data plus a
"Lab" section: 10.20.0.0/24 with 210 addresses (four tagged Offline) and an
80 % threshold, and 10.20.1.0/26 with five, see the integration test matrix
(#157). The address list in the fixture is a selection of the 225 the
instance reported; the subnet usage figures are phpIPAM's own.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from integrations import phpipam
from integrations.phpipam import PhpIpamIntegration

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "integrations"
ANSWERS = json.loads((FIXTURES / "phpipam_answers.json").read_text())
APP_CODE = "0123456789abcdef0123456789abcdef"
USER_TOKEN = "recorded-user-token"


def _json(status: int, body: dict) -> httpx.Response:
    return httpx.Response(status, json=body)


class FakePhpIpam:
    """Answers like phpIPAM 1.9.5 for the app ``nodeglow``."""

    def __init__(self, https: bool = True, api_enabled: bool = True, proxy_404: bool = False,
                 empty: bool = False):
        self.https = https
        # A fresh phpIPAM without sections and addresses.
        self.empty = empty
        self.api_enabled = api_enabled
        # A reverse proxy in front that answers 404 without phpIPAM's body.
        self.proxy_404 = proxy_404
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if self.proxy_404:
            return httpx.Response(404, text="<html>404 Not Found</html>")
        if not self.api_enabled:
            return _json(503, {"code": 503, "success": False, "message": "API server disabled"})
        if not path.startswith("/api/nodeglow/"):
            return _json(400, {"code": 400, "success": False, "message": "Invalid application id"})
        if not self.https:
            return _json(503, {"code": 503, "success": False,
                               "message": "SSL connection is required for API"})
        rest = path[len("/api/nodeglow/"):]
        if rest == "user/" and request.method == "POST":
            if request.headers.get("authorization") != httpx.BasicAuth("Admin", "right")._auth_header:
                return _json(500, {"code": 500, "success": False,
                                   "message": "Invalid username or password"})
            return _json(200, {"code": 200, "success": True,
                               "data": {"token": USER_TOKEN, "expires": "2026-12-24 23:51:26"}})
        if request.headers.get("token") not in (APP_CODE, USER_TOKEN):
            return _json(401, {"code": 401, "success": False, "message": "Unauthorized"})
        if self.empty and rest == "sections/":
            return _json(200, {"code": 200, "success": True, "message": "No sections available"})
        if self.empty and rest == "addresses/all/":
            return _json(500, {"code": 500, "success": False, "message": "Unable to read addresses"})
        if rest == "sections/":
            return _json(200, ANSWERS["sections"])
        if rest == "addresses/all/":
            return _json(200, ANSWERS["addresses"])
        if rest.startswith("addresses/") and rest != "addresses/all/":
            return _json(404, {"code": 404, "success": False, "message": "Invalid Id"})
        if rest.startswith("sections/") and rest.endswith("/subnets/"):
            sid = rest.split("/")[1]
            if sid in ANSWERS["subnets"]:
                return _json(200, ANSWERS["subnets"][sid])
            return _json(404, {"code": 404, "success": False, "message": "No subnets found"})
        return _json(404, {"code": 404, "success": False, "message": "Invalid request"})


@pytest.fixture
def serve(monkeypatch):
    def install(fake):
        def factory(**kwargs):
            kwargs.pop("verify", None)
            return httpx.AsyncClient(transport=httpx.MockTransport(fake), **kwargs)
        monkeypatch.setattr(phpipam, "safe_async_client", factory)
        return fake
    return install


def _integration(**config) -> PhpIpamIntegration:
    base = {"host": "https://ipam.lab.test", "app_id": "nodeglow", "app_secret": APP_CODE,
            "verify_ssl": True}
    base.update(config)
    return PhpIpamIntegration(config=base)


async def test_values_match_phpipam(serve):
    serve(FakePhpIpam())
    result = await _integration().collect()
    assert result.success, result.error
    data = result.data

    assert data["addresses_total"] == 24
    # The four addresses tagged Offline are inactive and not imported.
    assert data["addresses_inactive"] == 4
    assert data["addresses_active"] == 20
    ips = {a["ip"] for a in data["addresses"]}
    assert "10.20.0.50" not in ips and "10.20.0.2" in ips

    # Folders are not subnets; seven real subnets in three sections.
    assert data["subnets_count"] == 7
    first = data["subnets"][0]
    assert first == {
        "id": 7, "cidr": "10.20.0.0/24", "description": "Lab servers", "section": "Lab",
        "used": 210, "maxhosts": "254", "percent": 82.7, "threshold": 80,
    }
    v6 = next(s for s in data["subnets"] if s["cidr"].startswith("fd13:"))
    assert v6["maxhosts"] == "18446744073709551616" and v6["percent"] == 0
    assert next(a for a in data["addresses"] if a["ip"] == "10.20.1.1")["subnet"] == "10.20.1.0/26"


async def test_subnet_over_its_threshold_alerts(serve):
    serve(FakePhpIpam())
    integ = _integration()
    data = (await integ.collect()).data
    alerts = integ.parse_alerts(data)
    assert [(a.severity, a.title, a.entity) for a in alerts] == [
        ("warning", "Subnet 10.20.0.0/24 is over its phpIPAM threshold", "subnet: 10.20.0.0/24 (id 7)")]
    assert "Lab servers" in alerts[0].detail
    assert "in section Lab" in alerts[0].detail
    assert "82.7% used: 210 of 254 addresses" in alerts[0].detail
    assert "threshold of this subnet is 80%" in alerts[0].detail

    # Below the threshold, or no threshold at all: nothing.
    data["subnets"][0]["percent"] = 79.9
    assert integ.parse_alerts(data) == []


async def test_alert_key_stays_while_usage_changes(serve):
    """A subnet filling up keeps one incident: neither the usage nor the
    description is part of the key."""
    from types import SimpleNamespace
    from services.integration_alerts import alert_key

    serve(FakePhpIpam())
    integ = _integration()
    data = (await integ.collect()).data
    cfg = SimpleNamespace(id=1, type="phpipam", cluster_group=None)
    first = integ.parse_alerts(data)
    data["subnets"][0].update(percent=83.1, used=211, description="Lab servers (renamed)")
    second = integ.parse_alerts(data)
    assert len(first) == len(second) == 1
    assert first[0].detail != second[0].detail
    assert alert_key(cfg, first[0]) == alert_key(cfg, second[0])


async def test_same_cidr_in_two_sections_alerts_twice(serve):
    """phpIPAM allows one CIDR in several sections: each subnet over its
    threshold gets its own incident, and a section rename keeps the key."""
    from types import SimpleNamespace
    from services.integration_alerts import alert_key

    integ = _integration()
    rows = phpipam.summarise_subnets([
        {"id": sid, "subnet": "10.0.0.0", "mask": "24", "threshold": "80",
         "_section": section, "usage": {"used": 230, "maxhosts": 254, "freehosts_percent": 9.5}}
        for sid, section in ((11, "Customer A"), (12, "Customer B"))
    ])
    cfg = SimpleNamespace(id=1, type="phpipam", cluster_group=None)
    alerts = integ.parse_alerts({"subnets": rows})
    assert len(alerts) == 2
    assert len({alert_key(cfg, a) for a in alerts}) == 2
    assert {"Customer A", "Customer B"} == {
        s for a in alerts for s in ("Customer A", "Customer B") if s in a.detail}

    rows[0]["section"] = "Customer A (renamed)"
    renamed = integ.parse_alerts({"subnets": rows})
    assert [alert_key(cfg, a) for a in renamed] == [alert_key(cfg, a) for a in alerts]


async def test_subnets_over_threshold_survive_the_limit(serve, monkeypatch):
    """With more subnets than kept, one over a low threshold still alerts."""
    monkeypatch.setattr(phpipam, "SUBNET_LIMIT", 2)
    serve(FakePhpIpam())
    integ = _integration()
    rows = phpipam.summarise_subnets([
        {"id": i, "subnet": f"10.30.{i}.0", "mask": "24",
         "usage": {"used": 200, "maxhosts": 254, "freehosts_percent": 21.3}}
        for i in range(3)
    ] + [{"id": 9, "subnet": "10.31.0.0", "mask": "24", "threshold": "50",
          "usage": {"used": 140, "maxhosts": 254, "freehosts_percent": 44.9}}])
    kept = phpipam._keep_subnets(rows)
    assert len(kept) == 2
    assert "10.31.0.0/24" in {s["cidr"] for s in kept}
    assert [a.entity for a in integ.parse_alerts({"subnets": kept})] == ["subnet: 10.31.0.0/24 (id 9)"]


async def test_wrong_url_is_not_an_empty_list(serve):
    """Only phpIPAM's own "No ... found" 404 means an empty list."""
    serve(FakePhpIpam(proxy_404=True))
    result = await _integration().collect()
    assert not result.success
    assert "404" in result.error and "addresses/all/" in result.error


async def test_html_answer_is_named(serve):
    """A wrong path lands on phpIPAM's web UI (302 to the login page)."""
    serve(lambda request: httpx.Response(302, headers={"location": "/login/"}, text="<html>"))
    result = await _integration().collect()
    assert not result.success
    assert "did not answer like the phpIPAM API (HTTP 302)" in result.error


async def test_unknown_controller_404_is_an_error(serve, monkeypatch):
    serve(FakePhpIpam())
    client = phpipam.PhpIpamClient("https://ipam.lab.test", "nodeglow", app_secret=APP_CODE)
    await client.authenticate()
    async with phpipam.safe_async_client() as http:
        with pytest.raises(phpipam.PhpIpamError, match="Invalid Id"):
            await client._list(http, "addresses/9999/")
        # phpIPAM's empty answer is still an empty list.
        assert await client._list(http, "sections/99/subnets/") == []


async def test_empty_phpipam_is_not_an_error(serve):
    serve(FakePhpIpam(empty=True))
    result = await _integration().collect()
    assert result.success, result.error
    assert result.data["addresses_total"] == 0 and result.data["subnets_count"] == 0
    assert _integration().parse_alerts(result.data) == []


async def test_user_token_login(serve):
    fake = serve(FakePhpIpam())
    result = await _integration(app_secret="", username="Admin", password="right").collect()
    assert result.success and result.data["addresses_total"] == 24
    assert fake.paths[0] == "/api/nodeglow/user/"


@pytest.mark.parametrize("fake, config, expected", [
    (FakePhpIpam(https=False), {"host": "http://ipam.lab.test"}, "only over HTTPS"),
    (FakePhpIpam(api_enabled=False), {}, "API is turned off"),
    (FakePhpIpam(), {"app_id": "other"}, "does not know the App ID 'other'"),
    (FakePhpIpam(), {"app_secret": "wrong"}, "did not accept the login"),
    (FakePhpIpam(), {"app_secret": "", "username": "Admin", "password": "bad"},
     "did not accept the username or password"),
    (FakePhpIpam(), {"app_secret": "", "username": "", "password": ""},
     "Enter the App Secret"),
])
async def test_failures_are_named(serve, fake, config, expected):
    serve(fake)
    result = await _integration(**config).collect()
    assert not result.success
    assert expected in result.error
    # The app code never appears in an error.
    assert APP_CODE not in result.error
