"""Write buffer for the per-report ClickHouse metrics.

Agents report one row at a time. Written straight through, every heartbeat
became its own insert into ``agent_metrics`` and ``bandwidth_metrics``, and
each of those created one part in the raw table plus one per rollup (5m, 1h,
1d). ClickHouse then rewrites the same small rows over and over to merge the
parts: on an installation with some 25 agents that was 300,000 parts and more
than 100 GB of disk writes a day for a few MB of data, enough to wear out a
consumer SSD.

So the rows wait here and go out together, every ``NODEGLOW_METRICS_FLUSH_INTERVAL``
seconds or when a table has ``_BATCH_ROWS`` of them. The buffer only takes
rows between :func:`start` and :func:`stop` (the app's lifespan); outside of
it :func:`offer` declines and the caller inserts directly.

What has to see a value the moment it is reported asks :func:`latest`: the
bandwidth rate needs the previous counter reading, and the "latest metrics"
lookup would otherwise lag by one interval.

A failed insert is retried with the next flush. Rows the client cannot
serialise are the exception: one agent sending nonsense must not hold back
everybody else's metrics, so they are singled out and dropped.

Everything runs on the event loop; there is no await between reading and
changing the state, so it needs no lock. ``_flush_lock`` only keeps two
flushes apart.
"""
from __future__ import annotations

import asyncio
import logging
import os
import struct
from typing import Any, Iterable

from clickhouse_connect.driver.exceptions import DataError

log = logging.getLogger("nodeglow.metric_buffer")


def _flush_interval() -> float:
    try:
        return max(0.0, float(os.environ.get("NODEGLOW_METRICS_FLUSH_INTERVAL", "30")))
    except ValueError:
        return 30.0


FLUSH_INTERVAL = _flush_interval()  # seconds; 0 switches the buffer off
_BATCH_ROWS = 5_000                 # flush early at this many rows of one table
_SHUTDOWN_TIMEOUT = 8.0             # below Docker's 10 s stop grace period

# What the client raises while turning rows into columns, before anything is
# sent. Connection and server errors are none of these.
_BAD_ROW_ERRORS = (DataError, TypeError, ValueError, AttributeError, ArithmeticError,
                   LookupError, struct.error)


class _Table:
    """The waiting rows of one table, and the newest one per key."""

    def __init__(self, name: str, key: tuple[str, ...], max_rows: int):
        self.name = name
        self.key = key
        self.max_rows = max_rows  # while ClickHouse is away; the oldest go first
        self.columns: list[str] = []
        self.rows: list[list] = []
        self.in_flight: list[list] = []
        self.newest: dict[tuple, list] = {}

    def _key_of(self, row: list) -> tuple:
        return tuple(row[self.columns.index(c)] for c in self.key)

    def add(self, rows: Iterable[list], columns: list[str]) -> None:
        self.columns = columns
        ts = columns.index("timestamp")
        for row in rows:
            self.rows.append(row)
            key = self._key_of(row)
            known = self.newest.get(key)
            if known is None or row[ts] >= known[ts]:
                self.newest[key] = row
        self._trim()

    def forget(self, rows: Iterable[list]) -> None:
        """The rows left the buffer; drop them from the index as well."""
        for row in rows:
            key = self._key_of(row)
            if self.newest.get(key) is row:
                del self.newest[key]

    def take(self) -> list[list]:
        self.in_flight, self.rows = self.rows, []
        return self.in_flight

    def put_back(self, rows: list[list]) -> None:
        self.in_flight = []
        self.rows = rows + self.rows
        self._trim()

    def _trim(self) -> None:
        excess = len(self.rows) - self.max_rows
        if excess > 0:
            dropped, self.rows = self.rows[:excess], self.rows[excess:]
            self.forget(dropped)
            log.error("Metric buffer full: dropped the %d oldest rows of %s", excess, self.name)


def _new_tables() -> dict[str, _Table]:
    return {t.name: t for t in (
        # agent_metrics rows carry the whole report as JSON, hence the lower cap.
        _Table("agent_metrics", ("tenant_id", "agent_id"), 10_000),
        _Table("bandwidth_metrics",
               ("tenant_id", "source_type", "source_id", "interface_name"), 50_000),
    )}


_tables = _new_tables()
_task: asyncio.Task | None = None
_wake: asyncio.Event | None = None
_stopping = False
_flush_lock = asyncio.Lock()


def active() -> bool:
    return _task is not None and not _task.done() and not _stopping


def offer(table: str, rows: list[list], columns: list[str]) -> bool:
    """Take the rows for the next flush. False: not buffering, insert them."""
    if not active():
        return False
    buffered = _tables[table]
    buffered.add(rows, columns)
    if len(buffered.rows) >= _BATCH_ROWS and _wake is not None:
        _wake.set()
    return True


def latest(table: str, *key: Any) -> dict | None:
    """The newest row of ``key`` that is not in ClickHouse yet, or None.

    The key starts with the tenant id, so a lookup never crosses tenants.
    """
    buffered = _tables[table]
    row = buffered.newest.get(key)
    return dict(zip(buffered.columns, row)) if row is not None else None


def latest_rows(table: str, tenant_id: int | None) -> list[dict]:
    """The newest waiting row per key of one tenant; None: of every tenant."""
    buffered = _tables[table]
    return [dict(zip(buffered.columns, row)) for key, row in buffered.newest.items()
            if tenant_id is None or key[0] == tenant_id]


async def _insert(client, buffered: _Table, rows: list[list]) -> None:
    """Insert the rows; leave out, and report, those that cannot be serialised."""
    from services import clickhouse_client as ch
    try:
        await ch._do_insert(client, buffered.name, rows, buffered.columns)
    except _BAD_ROW_ERRORS as exc:
        if len(rows) == 1:
            log.error("Dropped a row of %s that ClickHouse cannot store (%s): %s",
                      buffered.name, buffered._key_of(rows[0]), exc)
            buffered.forget(rows)
            return
        middle = len(rows) // 2
        for half in (rows[:middle], rows[middle:]):
            await _insert(client, buffered, half)
    else:
        buffered.forget(rows)
        written = {id(row) for row in rows}
        buffered.in_flight = [r for r in buffered.in_flight if id(r) not in written]


async def flush() -> None:
    """Write everything that waits. Never raises for a failed insert."""
    from services import clickhouse_client as ch
    async with _flush_lock:
        for buffered in _tables.values():
            if not buffered.rows:
                continue
            rows = buffered.take()
            try:
                client = await ch.get_client()
            except BaseException as exc:
                buffered.put_back(rows)
                if not isinstance(exc, Exception):
                    raise
                log.error("ClickHouse unavailable, %d rows of %s wait for the next flush: %s",
                          len(rows), buffered.name, exc)
                continue
            try:
                await _insert(client, buffered, rows)
                buffered.in_flight = []
            except BaseException as exc:
                # Only what was not written: a split batch may be half done.
                buffered.put_back(buffered.in_flight)
                if not isinstance(exc, Exception):
                    raise
                log.error("ClickHouse insert (%s) failed, retrying with the next flush: %s",
                          buffered.name, exc)


async def _run() -> None:
    while not _stopping:
        try:
            await asyncio.wait_for(_wake.wait(), timeout=FLUSH_INTERVAL)
        except asyncio.TimeoutError:
            pass
        _wake.clear()
        try:
            await flush()
        except Exception:
            log.exception("Metric flush failed")


async def start() -> None:
    global _task, _wake, _stopping
    if FLUSH_INTERVAL <= 0 or active():
        return
    _stopping = False
    _wake = asyncio.Event()
    _task = asyncio.create_task(_run())


async def stop() -> None:
    """Stop buffering and write what is left."""
    global _task, _stopping
    if _task is None:
        return
    _stopping = True  # from here on callers insert directly
    _wake.set()
    try:
        # The woken loop flushes once more and ends; a flush that was running
        # when stop() came may have left rows behind, hence the second one.
        await asyncio.wait_for(_finish(_task), timeout=_SHUTDOWN_TIMEOUT)
    except asyncio.TimeoutError:
        log.error("Metric buffer: ClickHouse too slow at shutdown")
    _task = None
    left = sum(len(t.rows) for t in _tables.values())
    if left:
        log.error("Metric buffer: %d rows lost at shutdown", left)


async def _finish(task: asyncio.Task) -> None:
    await task
    await flush()
