"""Home Assistant integration against the answers of a real Home Assistant.

The answers (errors included) were recorded from Home Assistant 2026.12.3
(image ghcr.io/home-assistant/home-assistant:2026.12.3) with the ``demo``
integration, two automations, a template sensor that goes unavailable on
demand and one person, see the integration test matrix (#157). The states
in the fixture are a selection of the 134 the instance reported.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from integrations import homeassistant
from integrations.homeassistant import HomeAssistantIntegration, parse_hass_data

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "integrations"
CONFIG = json.loads((FIXTURES / "hass_config.json").read_text())
STATES = json.loads((FIXTURES / "hass_states.json").read_text())
TOKEN = "eyJhbGciOiJIUzI1NiJ9.e30.recorded"


class FakeHass:
    def __init__(self, status: int | None = None, body: str = ""):
        self.status = status
        self.body = body

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.status is not None:
            return httpx.Response(self.status, text=self.body)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, text="401: Unauthorized")
        answers = {"/api/config": CONFIG, "/api/states": STATES}
        if request.url.path not in answers:
            return httpx.Response(404, text="404: Not Found")
        return httpx.Response(200, json=answers[request.url.path])


@pytest.fixture
def serve(monkeypatch):
    def install(fake):
        def factory(**kwargs):
            kwargs.pop("verify", None)
            return httpx.AsyncClient(transport=httpx.MockTransport(fake), **kwargs)
        monkeypatch.setattr(homeassistant, "safe_async_client", factory)
        return fake
    return install


def _integration(token: str = TOKEN) -> HomeAssistantIntegration:
    return HomeAssistantIntegration(config={"host": "http://ha.lab.test:8123", "token": token,
                                            "verify_ssl": True})


async def test_values_match_home_assistant(serve):
    serve(FakeHass())
    result = await _integration().collect()
    assert result.success, result.error
    data = result.data
    assert data["version"] == "2026.12.3"
    assert data["location_name"] == "Test Home"
    assert data["timezone"] == "Europe/Zurich"
    assert data["components"] == len(CONFIG["components"])
    assert [a["name"] for a in data["automations"]] == [
        "Notify on maintenance mode", "Turn on porch light at sunset"]
    assert data["automations"][0]["last_triggered"] == "2026-12-24T15:34:36.682148+00:00"
    assert data["persons"] == [{"name": "Admin", "state": "unknown"}]


async def test_total_counts_every_entity(serve):
    # The total used to count ten domains only: 58 of 133 entities on the
    # recorded instance, while Home Assistant showed 133.
    serve(FakeHass())
    data = (await _integration().collect()).data
    assert data["entities"]["total"] == len(STATES)
    assert sum(data["entities"]["by_domain"].values()) == len(STATES)
    assert data["entities"]["by_domain"]["update"] == 3


async def test_unavailable_entities_are_listed(serve):
    serve(FakeHass())
    data = (await _integration().collect()).data
    assert data["unavailable_count"] == 1
    assert data["unavailable"] == [{"entity_id": "sensor.garage_door_sensor",
                                    "name": "Garage door sensor",
                                    "since": "2026-12-24T15:51:26.820815+00:00"}]


def test_unknown_is_not_unavailable():
    # "unknown" (a button never pressed, a person without a tracker) is normal.
    data = parse_hass_data(CONFIG, [s for s in STATES if s["state"] == "unknown"])
    assert data["unavailable_count"] == 0


def test_unavailable_list_is_capped_but_counted():
    states = [{"entity_id": f"sensor.s{i:04d}", "state": "unavailable", "attributes": {}}
              for i in range(homeassistant.UNAVAILABLE_LIMIT + 50)]
    data = parse_hass_data(CONFIG, states)
    assert data["unavailable_count"] == homeassistant.UNAVAILABLE_LIMIT + 50
    assert len(data["unavailable"]) == homeassistant.UNAVAILABLE_LIMIT


async def test_pending_updates_are_listed(serve):
    serve(FakeHass())
    data = (await _integration().collect()).data
    assert data["updates"] == [
        {"entity_id": "update.demo_add_on", "name": "Demo add-on",
         "installed_version": "1.0.0", "latest_version": "1.0.1"},
        {"entity_id": "update.demo_living_room_bulb_update", "name": "Demo Living Room Bulb Update",
         "installed_version": "1.93.3", "latest_version": "1.94.2"},
    ]


async def test_recovery_mode_alerts(serve):
    # Home Assistant starts in recovery mode when it cannot load its
    # configuration: automations and most integrations are not running.
    integration = _integration()
    serve(FakeHass())
    data = (await integration.collect()).data
    assert data["recovery_mode"] is False and data["safe_mode"] is False
    assert integration.parse_alerts(data) == []
    alerts = integration.parse_alerts({**data, "recovery_mode": True})
    assert [(a.severity, a.title) for a in alerts] == [("critical", "Home Assistant runs in recovery mode")]
    alerts = integration.parse_alerts({**data, "safe_mode": True})
    assert [(a.severity, a.title) for a in alerts] == [("warning", "Home Assistant runs in safe mode")]


async def test_wrong_token_is_named(serve):
    serve(FakeHass())
    result = await _integration("not-the-token").collect()
    assert not result.success
    assert result.error.startswith("Home Assistant did not accept the access token.")
    assert "long-lived access token" in result.error


async def test_banned_address_is_named(serve):
    serve(FakeHass(status=403, body="403: Forbidden"))
    result = await _integration().collect()
    assert not result.success
    assert "ip_bans.yaml" in result.error


async def test_other_errors_keep_the_status(serve):
    serve(FakeHass(status=502, body="Bad Gateway"))
    result = await _integration().collect()
    assert not result.success
    assert "502 Bad Gateway" in result.error


def test_old_snapshot_fields_still_parse():
    data = parse_hass_data({}, [{"entity_id": "light.x", "state": "on"}, {"entity_id": "", "state": "on"}])
    assert data["entities"] == {"total": 1, "by_domain": {"light": 1}}
    assert data["version"] == "unknown"
