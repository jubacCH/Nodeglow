"""Home Assistant integration – entity states, unavailable entities, updates and config."""
from __future__ import annotations

import httpx

from utils.net_safety import safe_async_client

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField

# Unavailable entities kept in the snapshot; the count covers all of them.
UNAVAILABLE_LIMIT = 200


class HassError(Exception):
    """A collection error worded for the operator."""


def _check(resp: httpx.Response) -> None:
    if resp.status_code == 401:
        raise HassError(
            "Home Assistant did not accept the access token. Create a long-lived access "
            "token in your Home Assistant profile (Security tab) and enter it in the "
            "integration's settings."
        )
    if resp.status_code == 403:
        # Home Assistant answers 403 to an address it banned after failed
        # logins (http: ip_ban_enabled), whatever token comes with the request.
        raise HassError(
            "Home Assistant refused the request (403 Forbidden). If it bans addresses "
            "after failed logins (http: ip_ban_enabled), remove Nodeglow's address from "
            "ip_bans.yaml in the Home Assistant configuration and restart it."
        )
    resp.raise_for_status()


# ── API Client ────────────────────────────────────────────────────────────────


class HassAPI:
    def __init__(self, host: str, token: str, verify_ssl: bool = True):
        self.base = host.rstrip("/")
        self.token = token
        self.verify_ssl = verify_ssl

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    async def fetch_all(self) -> dict:
        async with safe_async_client(verify=self.verify_ssl, timeout=15) as client:
            config_resp = await client.get(f"{self.base}/api/config", headers=self._headers())
            _check(config_resp)
            states_resp = await client.get(f"{self.base}/api/states", headers=self._headers())
            _check(states_resp)
        return {"config": config_resp.json(), "states": states_resp.json()}

    async def health_check(self) -> bool:
        try:
            async with safe_async_client(verify=self.verify_ssl, timeout=8) as client:
                resp = await client.get(f"{self.base}/api/", headers=self._headers())
                return resp.status_code == 200
        except Exception:
            return False


# ── Parser ────────────────────────────────────────────────────────────────────


def parse_hass_data(config: dict, states: list) -> dict:
    version = config.get("version", "unknown")
    location_name = config.get("location_name", "Home")
    timezone = config.get("time_zone", config.get("timezone", "UTC"))
    components = len(config.get("components", []))

    by_domain: dict[str, int] = {}
    automations: list[dict] = []
    persons: list[dict] = []
    unavailable: list[dict] = []
    updates: list[dict] = []

    for entity in states:
        entity_id: str = entity.get("entity_id", "")
        domain = entity_id.split(".")[0] if "." in entity_id else ""
        if not domain:
            continue
        by_domain[domain] = by_domain.get(domain, 0) + 1
        attrs = entity.get("attributes") or {}
        state = entity.get("state", "unknown")
        # "unavailable" is Home Assistant's own word for an entity whose device
        # or integration does not answer; "unknown" is a value not known yet
        # (a button never pressed) and normal.
        if state == "unavailable":
            unavailable.append({
                "entity_id": entity_id,
                "name": attrs.get("friendly_name", entity_id),
                "since": entity.get("last_changed"),
            })
        if domain == "update" and state == "on":
            updates.append({
                "entity_id": entity_id,
                "name": attrs.get("friendly_name") or attrs.get("title") or entity_id,
                "installed_version": attrs.get("installed_version"),
                "latest_version": attrs.get("latest_version"),
            })
        if domain == "automation":
            automations.append({
                "entity_id": entity_id,
                "name": attrs.get("friendly_name", entity_id),
                "state": entity.get("state", "unknown"),
                "last_triggered": attrs.get("last_triggered"),
            })
        if domain == "person":
            persons.append({
                "name": attrs.get("friendly_name", entity_id),
                "state": entity.get("state", "unknown"),
            })

    return {
        "version": version, "location_name": location_name,
        "timezone": timezone, "components": components,
        "recovery_mode": bool(config.get("recovery_mode")),
        "safe_mode": bool(config.get("safe_mode")),
        "entities": {"total": sum(by_domain.values()), "by_domain": by_domain},
        "unavailable_count": len(unavailable),
        "unavailable": sorted(unavailable, key=lambda e: e["entity_id"])[:UNAVAILABLE_LIMIT],
        "updates": sorted(updates, key=lambda u: (u["name"].lower(), u["entity_id"])),
        "automations": sorted(automations, key=lambda a: a["name"].lower()),
        "persons": persons,
    }


# ── Integration Plugin ────────────────────────────────────────────────────────


class HomeAssistantIntegration(BaseIntegration):
    name = "hass"
    display_name = "Home Assistant"
    icon = "homeassistant"
    color = "orange"
    description = "Monitor Home Assistant entities, unavailable entities, updates and automations."

    config_fields = [
        ConfigField(key="host", label="Host URL", field_type="url",
                    placeholder="http://homeassistant.local:8123"),
        ConfigField(key="token", label="Long-Lived Access Token",
                    field_type="password", encrypted=True),
        ConfigField(key="verify_ssl", label="Verify SSL", field_type="checkbox",
                    required=False, default=True),
    ]

    def _api(self) -> HassAPI:
        return HassAPI(
            host=self.config["host"],
            token=self.config["token"],
            verify_ssl=self.config.get("verify_ssl", True),
        )

    async def collect(self) -> CollectorResult:
        try:
            raw = await self._api().fetch_all()
            data = parse_hass_data(raw["config"], raw["states"])
            return CollectorResult(success=True, data=data)
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc))

    async def health_check(self) -> bool:
        return await self._api().health_check()


    def parse_alerts(self, data: dict) -> list[Alert]:
        # Unavailable entities and pending updates are shown, not alerted:
        # many installations carry some for weeks (a device in a drawer), an
        # incident about them would never end.
        alerts: list[Alert] = []
        if data.get("recovery_mode"):
            alerts.append(Alert(
                severity="critical", title="Home Assistant runs in recovery mode",
                detail="Home Assistant could not load its configuration; automations and most "
                       "integrations are not running. Check its log and configuration.",
            ))
        elif data.get("safe_mode"):
            alerts.append(Alert(
                severity="warning", title="Home Assistant runs in safe mode",
                detail="Custom integrations and custom frontend resources are not loaded.",
            ))
        return alerts
