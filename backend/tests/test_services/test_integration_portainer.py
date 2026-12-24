"""Portainer integration against the answers of a real Portainer.

The answers (errors included) were recorded from Portainer CE 2.45.6 (image
portainer/portainer-ce:2.45.6) with two Docker environments (docker:27-dind
over TCP), see the integration test matrix (#157). Portainer marks a stopped
environment down only at its next snapshot (every 5 minutes); until then its
Docker proxy answers 502 "Proxy failure".
"""
from __future__ import annotations

import httpx
import pytest

from integrations import portainer
from integrations.portainer import PortainerIntegration
from services.integration_alerts import explain_failure

KEY = "ptr_Wp3s7PpqQHXww02MdW+tu1pbzkFrM4LzkR2iJJa2qLI="
INVALID_KEY = {"message": "Invalid JWT token", "details": "Unauthorized"}
PROXY_FAILURE = {"message": "Proxy failure",
                 "details": "Dial tcp: lookup dind2 on 127.0.0.11:53: no such host"}


def _env(id_, name, *, type_=1, status=1, url=None):
    return {"Id": id_, "Name": name, "Type": type_, "Status": status, "GroupId": 1,
            "URL": url if url is not None else f"tcp://{name}:2375", "PublicURL": "",
            "TLSConfig": {"TLS": False, "TLSSkipVerify": False}, "Snapshots": [], "Edge": {}}


def _ct(id_, name, state, status, *, project=None, ports=()):
    labels = {"com.docker.compose.project": project} if project else {}
    return {"Id": id_ * 8, "Names": [f"/{name}"], "Image": "alpine:3", "State": state,
            "Status": status, "Ports": list(ports), "Labels": labels, "Created": 1798143959}


ENDPOINTS = [_env(1, "dind1"), _env(2, "dind2"), _env(3, "k3s", type_=5, url="https://k3s:6443")]
CONTAINERS = {
    1: [
        _ct("9e2c81c1", "shop-worker-1", "running", "Up About a minute", project="shop"),
        _ct("36924d10", "shop-app-1", "running", "Up About a minute", project="shop",
            ports=[{"IP": "0.0.0.0", "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},
                   {"IP": "::", "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"}]),
        _ct("cea09d95", "healthy", "running", "Up 7 minutes (healthy)"),
        _ct("540f76ad", "sick", "running", "Up 7 minutes (unhealthy)"),
        _ct("68c57187", "crashy", "restarting", "Restarting (1) 22 seconds ago"),
        _ct("9242fc12", "stopped", "exited", "Exited (0) 7 minutes ago"),
        _ct("24f26783", "web", "running", "Up 7 minutes"),
    ],
    2: [
        _ct("2a4f40d0", "db", "running", "Up 4 minutes"),
        _ct("d8353c52", "paused", "paused", "Up 4 minutes (Paused)"),
        _ct("e2b6365b", "created-only", "created", "Created"),
    ],
}
STACKS = [{"Id": 1, "Name": "shop", "Type": 2, "EndpointId": 1, "Status": 1,
           "EntryPoint": "docker-compose.yml", "CreatedBy": "admin"},
          {"Id": 2, "Name": "old", "Type": 2, "EndpointId": 2, "Status": 2,
           "EntryPoint": "docker-compose.yml", "CreatedBy": "admin"}]


class FakePortainer:
    def __init__(self, down: tuple[int, ...] = (), stacks_status: int = 200):
        self.down = down
        self.stacks_status = stacks_status
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if request.headers.get("x-api-key") != KEY:
            return httpx.Response(401, json=INVALID_KEY)
        if path == "/api/endpoints":
            return httpx.Response(200, json=ENDPOINTS)
        if path == "/api/stacks":
            if self.stacks_status != 200:
                return httpx.Response(self.stacks_status, json={"message": "Access denied"})
            return httpx.Response(200, json=STACKS)
        for ep_id, containers in CONTAINERS.items():
            if path == f"/api/endpoints/{ep_id}/docker/containers/json":
                assert request.url.params.get("all") == "true"
                if ep_id in self.down:
                    return httpx.Response(502, json=PROXY_FAILURE)
                return httpx.Response(200, json=containers)
        return httpx.Response(404, json={"message": "Not found"})


@pytest.fixture
def serve(monkeypatch):
    def install(fake):
        def factory(**kwargs):
            kwargs.pop("verify", None)
            return httpx.AsyncClient(transport=httpx.MockTransport(fake), **kwargs)
        monkeypatch.setattr(portainer, "safe_async_client", factory)
        return fake
    return install


def _integration(key: str = KEY) -> PortainerIntegration:
    return PortainerIntegration(config={"host": "https://portainer.lab.test:9443", "api_key": key,
                                        "verify_ssl": False})


def _alerts(inst, data):
    return [(a.severity, a.title, a.entity, a.detail) for a in inst.parse_alerts(data)]


async def test_values_match_portainer(serve):
    fake = serve(FakePortainer())
    result = await _integration().collect()
    assert result.success, result.error
    d = result.data
    assert d["totals"] == {"environments": 3, "unreachable": 0, "containers": 10, "running": 6,
                           "stopped": 4, "unhealthy": 1, "restarting": 1}
    envs = {e["name"]: e for e in d["environments"]}
    assert (envs["dind1"]["containers_total"], envs["dind1"]["containers_running"]) == (7, 5)
    assert (envs["dind2"]["containers_total"], envs["dind2"]["containers_stopped"]) == (3, 2)
    app = next(c for c in envs["dind1"]["containers"] if c["name"] == "shop-app-1")
    assert (app["stack"], app["ports"]) == ("shop", "8080→80/tcp")
    assert next(c for c in envs["dind1"]["containers"] if c["name"] == "sick")["unhealthy"] is True
    assert d["stacks"] == [
        {"id": 1, "name": "shop", "type": "Compose", "status": "active", "environment": "dind1"},
        {"id": 2, "name": "old", "type": "Compose", "status": "inactive", "environment": "dind2"},
    ]
    assert d["unavailable"] == []
    # A Kubernetes environment has no Docker API in Portainer: listed, not asked.
    assert envs["k3s"]["type"] == "Kubernetes" and envs["k3s"]["containers_total"] is None
    assert "/api/endpoints/3/docker/containers/json" not in fake.paths
    assert envs["k3s"]["healthy"] is True


async def test_environment_down_before_portainer_notices_alerts_at_once(serve):
    serve(FakePortainer(down=(2,)))
    inst = _integration()
    result = await inst.collect()
    assert result.success, result.error
    env = next(e for e in result.data["environments"] if e["name"] == "dind2")
    assert env["healthy"] is False and env["containers_total"] is None
    assert "Proxy failure" not in env["error"] and "no such host" in env["error"]
    assert result.data["totals"]["unreachable"] == 1
    alerts = _alerts(inst, result.data)
    assert ("critical", "Environment unreachable", "environment: dind2") in [a[:3] for a in alerts]
    assert "502" in next(a[3] for a in alerts if a[2] == "environment: dind2")


def test_environment_portainer_marks_down_alerts():
    data = portainer.parse_portainer_data([_env(2, "dind2", status=2)], {})
    inst = _integration()
    assert _alerts(inst, data) == [("critical", "Environment unreachable", "environment: dind2",
                                    "dind2: Portainer reports it down")]


async def test_wrong_api_key_is_named(serve):
    serve(FakePortainer())
    result = await _integration("ptr_wrongwrongwrong").collect()
    assert not result.success
    assert result.error.startswith('Portainer did not accept the API key (answer 401 "Unauthorized")')
    assert "Access tokens" in result.error
    # The text already says what to do; no second, generic login hint.
    assert explain_failure(result.error) == result.error


async def test_stacks_not_readable_are_listed_as_unavailable(serve):
    serve(FakePortainer(stacks_status=403))
    result = await _integration().collect()
    assert result.success, result.error
    assert result.data["stacks"] is None
    assert result.data["unavailable"] == ["stacks"]
    assert result.data["totals"]["containers"] == 10


async def test_crash_loop_and_unhealthy_alert_not_stopped_or_paused(serve):
    serve(FakePortainer())
    inst = _integration()
    data = (await inst.collect()).data
    assert [a[:3] for a in _alerts(inst, data)] == [
        ("warning", "Container unhealthy", "container: dind1/sick"),
        ("warning", "Container restarting", "container: dind1/crashy"),
    ]
