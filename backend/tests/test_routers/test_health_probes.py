"""Health probes answer with status codes a monitor can act on.

``/health`` returned HTTP 200 with ``{"status": "error"}`` when Postgres was
down, so anything that only looks at the status code — Docker's HEALTHCHECK,
uptime monitors, load balancers — saw a healthy service.
"""
from unittest.mock import AsyncMock, patch


async def test_livez_is_always_ok(auth_client):
    client, _sf = auth_client
    resp = await client.get("/livez")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_readyz_ok_when_dependencies_answer(auth_client):
    client, _sf = auth_client
    resp = await client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


async def test_readyz_503_when_clickhouse_down(auth_client):
    client, _sf = auth_client
    with patch("services.clickhouse_client.query_scalar",
               new=AsyncMock(side_effect=RuntimeError("ch down"))):
        resp = await client.get("/readyz")
    assert resp.status_code == 503
    body = resp.json()
    assert body["clickhouse"] == "connection failed"
    assert body["db"] == "connected"


async def test_readyz_503_when_postgres_down(auth_client):
    client, _sf = auth_client
    with patch("main._check_postgres", new=AsyncMock(return_value=False)):
        resp = await client.get("/readyz")
    assert resp.status_code == 503
    assert resp.json()["db"] == "connection failed"


async def test_health_keeps_its_body_and_reports_outage_as_503(auth_client):
    client, _sf = auth_client
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "db": "connected"}

    with patch("main.AsyncSessionLocal", side_effect=OSError("connection refused")):
        resp = await client.get("/health")
    assert resp.status_code == 503
    assert resp.json() == {"status": "error", "db": "connection failed"}


async def test_probes_need_no_session(auth_client):
    client, _sf = auth_client
    for path in ("/livez", "/readyz", "/health"):
        resp = await client.get(path, follow_redirects=False)
        assert resp.status_code in (200, 503), path


class _StalledCoordinator:
    def wants_control(self):
        return True

    async def start(self, scheduler):
        pass

    def stop(self):
        pass

    def status(self):
        return {"mode": "leader-election", "state": "stalled", "jobs_running": False,
                "redis_unanswered_seconds": 95, "error": "ConnectionError: refused"}


async def test_readyz_reports_a_stalled_scheduler_without_failing(auth_client, monkeypatch):
    """With leader election, jobs can stop while Redis is away. /readyz says so,
    but stays 200: the UI must stay reachable to show the problem."""
    import scheduler as sched

    client, _sf = auth_client
    monkeypatch.setattr(sched.extensions.registry, "scheduler_coordinator", _StalledCoordinator())
    monkeypatch.setattr(sched, "_coordinated", True)
    resp = await client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json()["scheduler"]["state"] == "stalled"
    assert resp.json()["scheduler"]["jobs_running"] is False


class _StalledWithAddressCoordinator(_StalledCoordinator):
    def status(self):
        return {**super().status(),
                "error": "ConnectionError: Error 111 connecting to redis.internal:6379. Connection refused."}


async def test_readyz_without_session_reports_no_error_text(auth_client, monkeypatch):
    """/readyz needs no session. It says that the scheduler is stalled and how
    long Redis has been silent, but not the error text: that can name internal
    addresses. The error stays in the signed-in System status and the log."""
    import scheduler as sched

    client, _sf = auth_client  # real auth, no session, no API key
    monkeypatch.setattr(sched.extensions.registry, "scheduler_coordinator",
                        _StalledWithAddressCoordinator())
    monkeypatch.setattr(sched, "_coordinated", True)
    resp = await client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json()["scheduler"] == {"mode": "leader-election", "state": "stalled",
                                        "jobs_running": False, "redis_unanswered_seconds": 95}
    assert "redis.internal" not in resp.text
    assert "Connection" not in resp.text


async def test_readyz_without_session_hides_the_error_of_a_failing_status(auth_client, monkeypatch):
    import scheduler as sched

    class Broken(_StalledCoordinator):
        def status(self):
            raise RuntimeError("redis.internal:6379 unreachable")

    client, _sf = auth_client
    monkeypatch.setattr(sched.extensions.registry, "scheduler_coordinator", Broken())
    monkeypatch.setattr(sched, "_coordinated", True)
    resp = await client.get("/readyz")
    assert resp.json()["scheduler"]["state"] == "unknown"
    assert "redis.internal" not in resp.text


async def test_readyz_reports_single_instance_scheduler(auth_client, monkeypatch):
    import scheduler as sched

    client, _sf = auth_client
    monkeypatch.setattr(sched, "_coordinated", False)
    state = (await client.get("/readyz")).json()["scheduler"]
    assert state["mode"] == "single"
    assert state["state"] in ("running", "paused", "stopped")


def test_a_failing_coordinator_status_is_reported_as_unknown(monkeypatch):
    import scheduler as sched

    class Broken(_StalledCoordinator):
        def status(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(sched.extensions.registry, "scheduler_coordinator", Broken())
    monkeypatch.setattr(sched, "_coordinated", True)
    assert sched.scheduler_state() == {"mode": "leader-election", "state": "unknown",
                                       "jobs_running": None, "error": "RuntimeError: boom"}


async def test_system_status_shows_a_stalled_scheduler(monkeypatch):
    import scheduler as sched
    from tests.test_routers.conftest import make_client

    monkeypatch.setattr(sched.extensions.registry, "scheduler_coordinator", _StalledCoordinator())
    monkeypatch.setattr(sched, "_coordinated", True)
    async with make_client() as (client, _sf):
        data = (await client.get("/api/system/status")).json()
    assert data["scheduler"]["state"] == "stalled"
    assert data["scheduler"]["redis_unanswered_seconds"] == 95
    assert data["scheduler"]["error"] == "ConnectionError: refused"


class _ReadonlyUser:
    id = 7
    username = "viewer"
    role = "readonly"


async def test_system_status_hides_the_scheduler_error_from_non_operators(monkeypatch):
    """The Redis error text can name internal host names and ports. Only the
    operator sees it; a readonly user (or a tenant's own admin) sees the state."""
    import scheduler as sched
    from tests.test_routers.conftest import make_client

    monkeypatch.setattr(sched.extensions.registry, "scheduler_coordinator",
                        _StalledWithAddressCoordinator())
    monkeypatch.setattr(sched, "_coordinated", True)
    async with make_client(fake_user=_ReadonlyUser()) as (client, _sf):
        resp = await client.get("/api/system/status")
    assert resp.status_code == 200
    assert resp.json()["scheduler"] == {"mode": "leader-election", "state": "stalled",
                                        "jobs_running": False, "redis_unanswered_seconds": 95}
    assert "redis.internal" not in resp.text


async def test_system_status_hides_the_error_of_a_failing_status_from_non_operators(monkeypatch):
    import scheduler as sched
    from tests.test_routers.conftest import make_client

    class Broken(_StalledCoordinator):
        def status(self):
            raise RuntimeError("redis.internal:6379 unreachable")

    monkeypatch.setattr(sched.extensions.registry, "scheduler_coordinator", Broken())
    monkeypatch.setattr(sched, "_coordinated", True)
    async with make_client(fake_user=_ReadonlyUser()) as (client, _sf):
        resp = await client.get("/api/system/status")
    assert resp.json()["scheduler"]["state"] == "unknown"
    assert "redis.internal" not in resp.text


async def test_system_status_fallback_keeps_the_error_for_operators_only(monkeypatch):
    import scheduler as sched
    from tests.test_routers.conftest import make_client

    def broken():
        raise RuntimeError("redis.internal:6379 unreachable")

    monkeypatch.setattr(sched, "scheduler_state", broken)
    async with make_client(fake_user=_ReadonlyUser()) as (client, _sf):
        resp = await client.get("/api/system/status")
    assert resp.json()["scheduler"]["state"] == "unknown"
    assert "redis.internal" not in resp.text
    async with make_client() as (client, _sf):
        data = (await client.get("/api/system/status")).json()
    assert data["scheduler"]["error"] == "RuntimeError: redis.internal:6379 unreachable"
