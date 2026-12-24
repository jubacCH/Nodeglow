"""Live values from ClickHouse that a page can do without.

The host, incident and agent lists, the summary badges and the dashboards read
their rows from Postgres and enrich them with the newest check result or agent
metrics from ClickHouse. When ClickHouse is down, those pages must still open:
the self-check reports the outage as an incident, and the operator who comes
to read it must not get an error page (#203).

Every read here therefore

* is skipped for :data:`BACKOFF_SECONDS` after ClickHouse was found
  unreachable, so a burst of page loads does not queue up a timeout each,
* counts as "unreachable" only for transport failures (refused, name not
  resolved, connection lost, no answer) — an error the server answers with,
  e.g. a bad query, is raised as before and blanks nothing else, and
* for the two small, indexed reads every list starts with (newest check per
  host, newest metrics per agent) is cut short after
  :data:`READ_TIMEOUT_SECONDS`: a paused or overloaded server would otherwise
  hold each request for the client's 30 s read timeout. Larger reads (uptime,
  history, series, logs) keep the client's timeout so that a legitimately
  slow query does not report an outage; they come after one of the small
  reads and are skipped once it has tripped the back-off.

:func:`read` returns an empty :class:`Unavailable` result when ClickHouse is
unreachable; :func:`require` raises :class:`MetricsUnavailable` instead (main.py
turns that into a 503), for a chart or card that must show as failed rather
than empty. :func:`services.host_state.host_states` turns an ``Unavailable``
result into state ``unknown`` with the reason :data:`REASON`; the summary
carries ``metrics_unavailable`` for the banner.

Alerting and other writers do not use this: they must fail loudly instead of
deciding on missing data.
"""
from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger("nodeglow.live_metrics")

READ_TIMEOUT_SECONDS = 5.0
BACKOFF_SECONDS = 15.0
REASON = "Metrics store unreachable"

_failed_at: float | None = None


class MetricsUnavailable(RuntimeError):
    """A ClickHouse read failed, timed out or was skipped during the back-off."""


class Unavailable(dict):
    """An empty result standing in for a live read that failed."""

    unavailable = True


def is_unavailable(result) -> bool:
    return bool(getattr(result, "unavailable", False))


def _now() -> float:
    return time.monotonic()


def reset() -> None:
    """Forget a recorded failure (tests)."""
    global _failed_at
    _failed_at = None


def backing_off() -> bool:
    return _failed_at is not None and _now() - _failed_at < BACKOFF_SECONDS


def _unreachable(exc: BaseException) -> bool:
    """A transport failure: the server could not be reached or did not answer."""
    from services.clickhouse_client import ClickHouseUnreachable

    try:
        from clickhouse_connect.driver.exceptions import OperationalError
    except ImportError:  # pragma: no cover — the driver ships with the backend
        OperationalError = ClickHouseUnreachable
    return isinstance(exc, (ClickHouseUnreachable, OperationalError, OSError))


def _trip(what: str, reason: str) -> None:
    global _failed_at
    first = _failed_at is None
    _failed_at = _now()
    # One warning per outage, not one per request.
    (log.warning if first else log.debug)(
        "ClickHouse read for %s failed (%s); serving pages without live values "
        "for the next %.0f s", what, reason, BACKOFF_SECONDS)


async def require(what: str, coro_fn, *args, _fast: bool = False, **kwargs):
    """Run ``coro_fn(*args, **kwargs)``; :class:`MetricsUnavailable` if
    ClickHouse is unreachable (or was within the back-off).

    ``_fast`` marks a small read that is cut short after
    :data:`READ_TIMEOUT_SECONDS`. Errors the server answers with are raised
    unchanged.
    """
    global _failed_at
    if backing_off():
        raise MetricsUnavailable(f"{REASON} (retrying in at most {BACKOFF_SECONDS:.0f} s)")
    try:
        coro = coro_fn(*args, **kwargs)
        result = await (asyncio.wait_for(coro, READ_TIMEOUT_SECONDS) if _fast else coro)
    except TimeoutError as exc:  # asyncio.wait_for; a subclass of OSError, so first
        reason = f"no answer within {READ_TIMEOUT_SECONDS:.0f} s"
        _trip(what, reason)
        raise MetricsUnavailable(f"{REASON}: {reason}") from exc
    except Exception as exc:
        if not _unreachable(exc):
            raise
        reason = f"{type(exc).__name__}: {exc}"
        _trip(what, reason)
        raise MetricsUnavailable(f"{REASON}: {reason}") from exc
    if _failed_at is not None:
        log.info("ClickHouse reads work again (%s)", what)
        _failed_at = None
    return result


async def _read(what: str, coro_fn, *args, **kwargs):
    try:
        return await require(what, coro_fn, *args, **kwargs)
    except MetricsUnavailable:
        return Unavailable()


async def latest_pings(host_ids: list[int]) -> dict[int, dict]:
    """Newest check per host, or an :class:`Unavailable` result."""
    from services import clickhouse_client as ch

    if not host_ids:
        return {}
    return await _read("latest checks", ch.get_latest_ping_per_host, list(host_ids), _fast=True)


async def latest_agent_metrics(agent_ids: list[int]) -> dict[int, dict]:
    """Newest metrics per agent, or an :class:`Unavailable` result."""
    from services import clickhouse_client as ch

    if not agent_ids:
        return {}
    return await _read("latest agent metrics", ch.get_latest_agent_metrics, list(agent_ids),
                       _fast=True)


async def uptime_map() -> dict[int, dict]:
    """{host_id: {h24, d7, d30}}, or an :class:`Unavailable` result."""
    from services import ping as ping_svc

    return await _read("uptime", ping_svc.get_uptime_map)


async def read(what: str, coro_fn, *args, **kwargs):
    """Any other optional ClickHouse read; :class:`Unavailable` while
    ClickHouse is unreachable."""
    return await _read(what, coro_fn, *args, **kwargs)
