"""Scheduler leader election across workers / replicas (enterprise).

Without a leader lock every uvicorn worker / replica would start its own
scheduler and run correlation, ping, etc. concurrently → duplicate incidents
and duplicate work. When ``REDIS_URL`` is set, all instances contend for a
single Redis lease and only the holder runs jobs. Without Redis this
coordinator steps aside (``wants_control() is False``) and the core starts the
scheduler in single-instance mode, exactly as before.

While Redis does not answer, an instance that does not hold the lease keeps
its jobs paused (never split-brain). That must not be silent: once Redis has
not answered for longer than the lease TTL, :meth:`status` reports
``"stalled"`` (shown on System status and in ``/readyz``) and one ERROR line
says that no checks or alerts run.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import time

from features.ha import leader_lock

logger = logging.getLogger("nodeglow.features.ha")

SCHEDULER_LEADER_LOCK = "nodeglow:scheduler:leader"
LEADER_TTL_SECONDS = 30
LEADER_RENEW_SECONDS = 10

# Monotonic clock (tests replace it).
_clock = time.monotonic


class LeaderElectionCoordinator:
    """Registered as ``extensions.registry.scheduler_coordinator``."""

    def __init__(self, instance_id: str | None = None):
        self.instance_id = instance_id or f"{socket.gethostname()}:{os.getpid()}"
        self.is_leader = False
        self._scheduler = None
        self._task: asyncio.Task | None = None
        self._started_at: float | None = None
        # Last time Redis answered a lease request (either way), and the last
        # error since then.
        self._last_answer: float | None = None
        self._last_error: str | None = None
        self._stall_reported = False

    def wants_control(self) -> bool:
        """Leader election runs whenever ``REDIS_URL`` is set."""
        from services import shared_state

        return bool(shared_state.redis_url())

    async def start(self, scheduler) -> None:
        # Start paused; the loop resumes jobs once this instance wins the lease
        # and pauses them again if it loses it.
        self._scheduler = scheduler
        self.is_leader = False
        self._started_at = _clock()
        self._last_answer = None
        self._last_error = None
        self._stall_reported = False
        scheduler.start(paused=True)
        self._task = asyncio.create_task(self._loop())
        logger.info("Scheduler started in leader-election mode (instance=%s)", self.instance_id)

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        # The Redis lease is left to expire via its TTL, which hands leadership
        # to a standby within LEADER_TTL_SECONDS.

    def _unanswered_seconds(self) -> float:
        since = self._last_answer if self._last_answer is not None else self._started_at
        return 0.0 if since is None else max(0.0, _clock() - since)

    def status(self) -> dict:
        """What this instance's scheduler is doing, for System status and /readyz.

        ``state``: ``leader`` (jobs run here), ``standby`` (another instance
        holds the lease), ``waiting`` (no answer from Redis yet, within the
        lease TTL) or ``stalled`` (Redis has not answered for longer than the
        lease TTL and this instance runs no jobs).
        """
        unanswered = self._unanswered_seconds() if self._last_error or self._last_answer is None else 0.0
        if self.is_leader:
            state = "leader"
        elif self._last_answer is not None and self._last_error is None:
            state = "standby"
        elif unanswered > LEADER_TTL_SECONDS:
            state = "stalled"
        else:
            state = "waiting"
        return {
            "mode": "leader-election",
            "state": state,
            "jobs_running": self.is_leader,
            "redis_unanswered_seconds": round(unanswered),
            "error": self._last_error,
        }

    def _note_answer(self) -> None:
        self._last_answer = _clock()
        self._last_error = None
        if self._stall_reported:
            self._stall_reported = False
            logger.warning(
                "Redis answers again; scheduler leader election resumed (instance=%s)",
                self.instance_id,
            )

    def _note_error(self, error: Exception) -> None:
        self._last_error = f"{type(error).__name__}: {error}"
        if self.is_leader or self._stall_reported:
            return
        unanswered = self._unanswered_seconds()
        if unanswered > LEADER_TTL_SECONDS:
            self._stall_reported = True
            logger.error(
                "Scheduled jobs are not running: REDIS_URL is set, but Redis has not "
                "answered for %d s (%s), so this instance cannot take the scheduler "
                "lease. No checks, alerts or notifications run until Redis answers. "
                "Fix Redis, or remove REDIS_URL for a single-process installation "
                "(instance=%s)",
                unanswered, self._last_error, self.instance_id,
            )

    def apply_leadership(self, leader: bool) -> None:
        """Resume or pause the scheduler on a leadership transition (idempotent)."""
        if leader and not self.is_leader:
            self._scheduler.resume()
            self.is_leader = True
            logger.info("Acquired scheduler leadership — jobs running (instance=%s)", self.instance_id)
        elif not leader and self.is_leader:
            self._scheduler.pause()
            self.is_leader = False
            logger.warning("Lost scheduler leadership — jobs paused (instance=%s)", self.instance_id)

    async def _loop(self) -> None:
        """Periodically acquire/renew the lease; resume jobs only while leader."""
        while True:
            try:
                leader = await leader_lock.try_acquire_leader(
                    SCHEDULER_LEADER_LOCK, self.instance_id, LEADER_TTL_SECONDS
                )
                self._note_answer()
                self.apply_leadership(leader)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # Preserve current leadership state on transient errors: never
                # grant leadership to everyone (split-brain) nor stop a healthy
                # leader. A genuinely dead leader frees the lease via its TTL.
                logger.warning("Scheduler leadership loop error: %s", e)
                self._note_error(e)
            await asyncio.sleep(LEADER_RENEW_SECONDS)
