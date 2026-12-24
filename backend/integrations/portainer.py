"""Portainer integration – container status from all environments."""
from __future__ import annotations

import asyncio
import logging

import httpx

from utils.net_safety import safe_async_client

from integrations._base import Alert, BaseIntegration, CollectorResult, ConfigField

logger = logging.getLogger(__name__)


# ── API Client ────────────────────────────────────────────────────────────────

# Portainer environment types (``Type`` of /api/endpoints) whose containers
# are read through Portainer's Docker proxy. Kubernetes and Azure environments
# have no Docker API there.
DOCKER_TYPES = {1: "Docker", 2: "Docker (agent)", 4: "Docker (Edge agent)"}
OTHER_TYPES = {3: "Azure ACI", 5: "Kubernetes", 6: "Kubernetes (agent)", 7: "Kubernetes (Edge agent)"}
# ``Status`` of an environment as Portainer last saw it.
ENV_STATUS = {1: "up", 2: "down"}
# ``Type`` and ``Status`` of /api/stacks.
STACK_TYPES = {1: "Swarm", 2: "Compose", 3: "Kubernetes"}
STACK_STATUS = {1: "active", 2: "inactive"}


class PortainerError(Exception):
    """A failure with a message meant for the operator."""


def _portainer_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    return str(body.get("details") or body.get("message") or "")


class PortainerAPI:
    def __init__(self, host: str, api_key: str | None = None, verify_ssl: bool = True):
        self.base = host.rstrip("/")
        self.api_key = api_key
        self.verify_ssl = verify_ssl

    def _headers(self) -> dict:
        if self.api_key:
            return {"X-API-Key": self.api_key}
        return {}

    async def _fetch_containers(self, client: httpx.AsyncClient, endpoint_id: int) -> list:
        """The containers of one environment, or PortainerError saying why
        Portainer could not reach it."""
        try:
            resp = await client.get(
                f"{self.base}/api/endpoints/{endpoint_id}/docker/containers/json",
                headers=self._headers(), params={"all": "true"})
        except httpx.HTTPError as exc:
            raise PortainerError(f"no answer from Portainer ({type(exc).__name__})") from exc
        if resp.status_code >= 400:
            # Portainer answers 502 "Proxy failure" with the Docker error in
            # ``details`` when the environment itself is down.
            reason = _portainer_message(resp)
            raise PortainerError(f"HTTP {resp.status_code}" + (f": {reason}" if reason else ""))
        data = resp.json()
        return data if isinstance(data, list) else []

    async def _fetch_stacks(self, client: httpx.AsyncClient) -> list | None:
        try:
            resp = await client.get(f"{self.base}/api/stacks", headers=self._headers())
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else None
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Portainer stacks unavailable: %s", exc)
            return None

    async def fetch_all(self) -> dict:
        async with safe_async_client(verify=self.verify_ssl, timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(f"{self.base}/api/endpoints", headers=self._headers())
            if resp.status_code in (401, 403):
                # A wrong or deleted key gets 401 "Invalid JWT token".
                # (No "HTTP 401" in the text: explain_failure would add its
                # generic login hint to this one.)
                reason = _portainer_message(resp)
                raise PortainerError(
                    f"Portainer did not accept the API key (answer {resp.status_code}"
                    + (f" \"{reason}\"" if reason else "") + "). "
                    "Create an access token in Portainer under My account → Access tokens "
                    "and enter it in this integration's settings."
                )
            resp.raise_for_status()
            raw_endpoints = resp.json()
            if not isinstance(raw_endpoints, list):
                raise PortainerError("Portainer's /api/endpoints did not answer with a list. "
                                     "Check that the URL points to Portainer.")

            docker_eps = [ep for ep in raw_endpoints
                          if ep.get("Id") is not None and ep.get("Type") in DOCKER_TYPES]
            results = await asyncio.gather(
                *(self._fetch_containers(client, ep["Id"]) for ep in docker_eps),
                self._fetch_stacks(client),
                return_exceptions=True)
            raw_containers: dict[int, list] = {}
            errors: dict[int, str] = {}
            for ep, result in zip(docker_eps, results[:-1]):
                if isinstance(result, BaseException):
                    errors[ep["Id"]] = str(result) or type(result).__name__
                else:
                    raw_containers[ep["Id"]] = result
            stacks = results[-1] if isinstance(results[-1], list) else None

        data = parse_portainer_data(raw_endpoints, raw_containers, errors, stacks)
        data["unavailable"] = [] if stacks is not None else ["stacks"]
        return data

    async def health_check(self) -> bool:
        try:
            async with safe_async_client(verify=self.verify_ssl, timeout=10.0, follow_redirects=True) as client:
                resp = await client.get(f"{self.base}/api/endpoints", headers=self._headers())
                return resp.status_code == 200
        except Exception:
            return False


# ── Parser ────────────────────────────────────────────────────────────────────


def _container(c: dict) -> dict:
    names = c.get("Names") or []
    name = names[0].lstrip("/") if names else (c.get("Id") or "")[:12]
    state = c.get("State") or "unknown"
    status = c.get("Status") or ""
    ports = sorted({f"{p['PublicPort']}→{p.get('PrivatePort')}/{p.get('Type', 'tcp')}"
                    for p in c.get("Ports") or [] if p.get("PublicPort")})
    labels = c.get("Labels") or {}
    return {
        "id": (c.get("Id") or "")[:12], "name": name, "image": c.get("Image") or "",
        "status": status, "state": state, "running": state == "running",
        "unhealthy": "(unhealthy)" in status,
        "stack": labels.get("com.docker.compose.project") or labels.get("com.docker.stack.namespace") or "",
        "ports": ", ".join(ports), "created": c.get("Created") or 0,
    }


def parse_portainer_data(raw_endpoints: list, raw_containers: dict,
                         errors: dict | None = None, raw_stacks: list | None = None) -> dict:
    errors = errors or {}
    environments = []
    totals = {"environments": 0, "unreachable": 0, "containers": 0, "running": 0,
              "stopped": 0, "unhealthy": 0, "restarting": 0}
    names: dict[int, str] = {}

    for ep in raw_endpoints:
        ep_id = ep.get("Id")
        ep_name = ep.get("Name") or f"Environment {ep_id}"
        names[ep_id] = ep_name
        ep_type = ep.get("Type")
        status = ENV_STATUS.get(ep.get("Status"), "unknown")
        is_docker = ep_type in DOCKER_TYPES
        error = errors.get(ep_id) if is_docker else None
        # Portainer itself marks an environment down only at its next
        # snapshot (every 5 minutes by default); a failing Docker proxy call
        # says so at once.
        healthy = status == "up" and error is None
        containers = [_container(c) for c in raw_containers.get(ep_id, [])] if is_docker else []
        containers.sort(key=lambda x: (not x["running"], x["name"].lower()))
        running = sum(1 for c in containers if c["running"])
        env = {
            "id": ep_id, "name": ep_name,
            "type": DOCKER_TYPES.get(ep_type) or OTHER_TYPES.get(ep_type) or f"type {ep_type}",
            "url": ep.get("URL") or "", "status": status, "healthy": healthy, "error": error,
            # None: not read (not a Docker environment, or not reachable).
            "containers_total": len(containers) if is_docker and error is None else None,
            "containers_running": running if is_docker and error is None else None,
            "containers_stopped": len(containers) - running if is_docker and error is None else None,
            "containers": containers,
        }
        environments.append(env)
        totals["environments"] += 1
        totals["unreachable"] += 0 if healthy else 1
        totals["containers"] += len(containers)
        totals["running"] += running
        totals["stopped"] += len(containers) - running
        totals["unhealthy"] += sum(1 for c in containers if c["unhealthy"])
        totals["restarting"] += sum(1 for c in containers if c["state"] == "restarting")

    stacks = None
    if raw_stacks is not None:
        stacks = sorted(({
            "id": s.get("Id"), "name": s.get("Name") or "",
            "type": STACK_TYPES.get(s.get("Type"), f"type {s.get('Type')}"),
            "status": STACK_STATUS.get(s.get("Status"), "unknown"),
            "environment": names.get(s.get("EndpointId"), f"Environment {s.get('EndpointId')}"),
        } for s in raw_stacks), key=lambda s: (s["environment"].lower(), s["name"].lower()))

    return {"environments": environments, "totals": totals, "stacks": stacks}


# ── Integration Plugin ────────────────────────────────────────────────────────


class PortainerIntegration(BaseIntegration):
    name = "portainer"
    display_name = "Portainer"
    icon = "portainer"
    color = "teal"
    description = "Monitor Docker containers via Portainer."

    config_fields = [
        ConfigField(key="host", label="Host URL", field_type="url",
                    placeholder="https://portainer.local:9443"),
        ConfigField(key="api_key", label="API Key", field_type="password", encrypted=True),
        ConfigField(key="verify_ssl", label="Verify SSL", field_type="checkbox",
                    required=False, default=True),
    ]

    def _api(self) -> PortainerAPI:
        return PortainerAPI(
            host=self.config["host"],
            api_key=self.config.get("api_key"),
            verify_ssl=self.config.get("verify_ssl", True),
        )

    async def collect(self) -> CollectorResult:
        try:
            data = await self._api().fetch_all()
            return CollectorResult(success=True, data=data)
        except PortainerError as exc:
            return CollectorResult(success=False, error=str(exc))
        except Exception as exc:
            return CollectorResult(success=False, error=str(exc) or type(exc).__name__)

    def parse_alerts(self, data: dict) -> list[Alert]:
        alerts: list[Alert] = []
        for env in data.get("environments", []):
            ename = env.get("name", "?")
            if env.get("healthy") is False:
                why = env.get("error") or f"Portainer reports it {env.get('status', 'down')}"
                alerts.append(Alert(severity="critical", title="Environment unreachable",
                                    detail=f"{ename}: {why}", entity=f"environment: {ename}"))
                continue
            for c in env.get("containers", []):
                # Stopped containers are usually intentional; crash loops and
                # failing health checks are not.
                state, status = c.get("state", ""), c.get("status") or ""
                if state == "restarting" or "(unhealthy)" in status:
                    alerts.append(Alert(severity="warning",
                                        title="Container restarting" if state == "restarting" else "Container unhealthy",
                                        detail=f"{ename}/{c.get('name', '?')}: {status or state}",
                                        entity=f"container: {ename}/{c.get('name', '?')}"))
        return alerts

    async def health_check(self) -> bool:
        return await self._api().health_check()
