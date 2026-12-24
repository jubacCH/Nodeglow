"""Update orchestrator: the sequential step runner behind the self-update flow.

The self-update used to be a single fire-and-forget `git pull` plus
`docker compose up -d --build`. Alembic never ran on any deploy path, so every
release carrying a migration silently deployed new code against an old schema —
which is exactly what happened in production and left the correlation engine
crashing every minute for weeks.

This module runs the update as an observable sequence instead: preflight,
backup, pull, build, migrate, restart. The first failing step stops the chain,
and the old containers keep serving unless the failure happens in the restart
step itself.

The module is deliberately free of side effects. Every piece of I/O the steps
need — running a command, streaming a database dump, reading the clock, asking
for free disk space, writing the state file — is injected through :class:`Ctx`,
so the whole state machine is unit-testable without Docker, git or Postgres.

Stdlib only: this file ships inside the sidecar image, which installs no pip
dependencies.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import namedtuple
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

CmdResult = namedtuple("CmdResult", "returncode stdout stderr")
DumpResult = namedtuple("DumpResult", "returncode size stderr")

STEP_NAMES = ["preflight", "backup", "pull", "build", "migrate", "restart", "health"]

MAX_ERROR_CHARS = 500  # a quoted stderr or log tail
# A run error quotes such a tail between what failed and what to do next.
MAX_RUN_ERROR_CHARS = 1000
_CLIP_HEAD = 200


def clip_error(text: str, limit: int = MAX_RUN_ERROR_CHARS) -> str:
    """Shorten a run error to ``limit`` characters, keeping both ends.

    The start says what failed and the end what to do about it; the middle
    (usually a quoted log or stderr tail) is what can go.
    """
    if len(text) <= limit:
        return text
    sep = " … "
    return text[:_CLIP_HEAD].rstrip() + sep + text[-(limit - _CLIP_HEAD - len(sep)):].lstrip()

EXPECTED_REF = "refs/heads/main"
MIN_FREE_BYTES = 2 * 1024**3
DOCKER_SOCKET = "/var/run/docker.sock"

BACKUP_PREFIX = "pre-update-"
SCHEDULED_PREFIX = "scheduled-"
BACKUP_SUFFIX = ".dump.gz"
BACKUP_KINDS = {"pre-update": BACKUP_PREFIX, "scheduled": SCHEDULED_PREFIX}
DEFAULT_BACKUP_SCHEDULE = "02:30"

BUILD_SERVICES = ["nodeglow", "frontend"]
BUILD_TIMEOUT = 1800
MIGRATE_TIMEOUT = 600
RESTART_TIMEOUT = 900
# How long the restarted services get to report healthy, and how often to look.
HEALTH_TIMEOUT = 300
HEALTH_POLL = 5
# A container without a healthcheck only says "running", which a crash loop
# says too between two crashes: it has to hold for this many looks in a row.
HEALTH_STABLE_POLLS = 3


class StepError(Exception):
    """A step failed for an expected, reportable reason."""


@dataclass
class Step:
    name: str
    status: str = "pending"  # pending | running | ok | failed
    detail: str | None = None

    def to_dict(self) -> dict:
        return {"name": self.name, "status": self.status, "detail": self.detail}


@dataclass
class UpdateState:
    run_id: str
    status: str  # running | done | failed
    step: str | None
    steps: list[Step]
    started_at: str
    finished_at: str | None = None
    error: str | None = None

    @classmethod
    def new(cls, run_id: str, step_names: list[str], started_at: str) -> "UpdateState":
        return cls(
            run_id=run_id,
            status="running",
            step=None,
            steps=[Step(name) for name in step_names],
            started_at=started_at,
        )

    def by_name(self, name: str) -> Step:
        for step in self.steps:
            if step.name == name:
                return step
        raise KeyError(name)

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "step": self.step,
            "steps": [s.to_dict() for s in self.steps],
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
        }


@dataclass
class Ctx:
    """Everything a step is allowed to touch, injected for testability."""

    run_cmd: Callable[..., CmdResult]
    run_dump: Callable[..., DumpResult]
    now: Callable[[], str]
    disk_free: Callable[[str], int]
    path_exists: Callable[[str], bool]
    log: Callable[[str], None]
    repo_path: str
    compose_file: str
    compose_project: str
    backup_dir: str
    backup_retention: int
    db_container: str
    db_user: str
    db_name: str
    state_path: str
    run_id: str
    # Host-side directory the stack was started from (e.g. /opt/vigil). When
    # set, compose runs with --project-directory so relative bind sources
    # (./data, ./clickhouse/*.xml) and .env resolve to HOST paths. Empty keeps
    # the legacy behaviour (paths relative to compose_file).
    project_dir: str = ""
    # Extra environment for every compose call, e.g. NODEGLOW_VERSION of the
    # release being installed (image mode). The shell environment overrides
    # .env in compose, so the new version is used before .env is rewritten.
    compose_env: dict = field(default_factory=dict)
    # Scratch space shared between the steps of one run (image mode: target
    # version, image references, verified digests).
    plan: dict = field(default_factory=dict)
    # Waiting between health polls; injected so tests do not sleep.
    sleep: Callable[[float], None] = time.sleep


def idle_state() -> dict:
    """State reported before the first run of this sidecar's lifetime."""
    return {
        "run_id": None,
        "status": "idle",
        "step": None,
        "steps": [],
        "started_at": None,
        "finished_at": None,
        "error": None,
    }


def write_state(ctx: Ctx, state: UpdateState) -> None:
    """Mirror the state to disk atomically so a crash cannot truncate it."""
    tmp = f"{ctx.state_path}.tmp"
    try:
        with open(tmp, "w") as fh:
            json.dump(state.to_dict(), fh)
        os.replace(tmp, ctx.state_path)
    except OSError as exc:  # never let bookkeeping abort an update
        ctx.log(f"failed to write state file: {exc}")


def run_update(ctx: Ctx, steps=None) -> UpdateState:
    """Run the steps in order, aborting the chain on the first failure."""
    steps = steps if steps is not None else DEFAULT_STEPS
    state = UpdateState.new(ctx.run_id, [name for name, _ in steps], ctx.now())
    write_state(ctx, state)

    for name, fn in steps:
        state.step = name
        step = state.by_name(name)
        step.status = "running"
        write_state(ctx, state)
        ctx.log(f"step {name}: running")
        try:
            step.detail = fn(ctx)
            step.status = "ok"
        except Exception as exc:  # noqa: BLE001 — any failure ends the run
            step.status = "failed"
            state.status = "failed"
            state.error = f"{name}: {clip_error(str(exc))}"
            state.finished_at = ctx.now()
            ctx.log(f"step {name}: FAILED — {state.error}")
            write_state(ctx, state)
            return state
        ctx.log(f"step {name}: ok — {step.detail}")
        write_state(ctx, state)

    state.step = None
    state.status = "done"
    state.finished_at = ctx.now()
    write_state(ctx, state)
    return state


# ── Steps ────────────────────────────────────────────────────────────────────


def _git(ctx: Ctx, *args, timeout: int = 30) -> CmdResult:
    return ctx.run_cmd(["git", *args], timeout=timeout, cwd=ctx.repo_path)


def _compose(ctx: Ctx, *args, timeout: int) -> CmdResult:
    """Run a compose command against the *running* stack.

    The project name has to be passed explicitly. Compose derives it from the
    directory otherwise, and the sidecar sees the repo mounted at /opt/repo
    while the live stack was started from /opt/vigil. Without -p, compose
    considers the running containers to belong to a different project and tries
    to create its own — which fails on the fixed container_name, and would have
    built images under the wrong prefix.

    The project directory has to be passed for the same reason. Compose resolves
    relative bind sources client-side, against the directory of the compose
    file, and hands the daemon absolute paths — which the daemon interprets on
    the HOST. With the file at /opt/repo/docker-compose.yml, ``./data`` became
    the host path /opt/repo/data: an empty directory instead of the real data.
    ``--project-directory <host dir>`` (made readable inside the sidecar by a
    symlink, see update-server.py) gives compose the host's view instead.
    """
    head = ["docker", "compose", "-p", ctx.compose_project]
    if ctx.compose_env:
        # `env K=V docker compose ...`: the injected run_cmd takes no env
        # argument, and coreutils' env is in every image this runs in.
        head = ["env", *(f"{k}={v}" for k, v in sorted(ctx.compose_env.items())), *head]
    if ctx.project_dir:
        head += ["--project-directory", ctx.project_dir]
    return ctx.run_cmd(
        [*head, "-f", ctx.compose_file, *args],
        timeout=timeout,
        cwd=ctx.repo_path,
    )


APP_CONTAINER = "nodeglow"
DATA_TARGET = "/data"


def _compose_bind_source(config: dict, service: str, target: str) -> tuple[str, str] | None:
    """Return ``(type, source)`` of the volume a service mounts at ``target``."""
    for vol in (config.get("services", {}).get(service, {}) or {}).get("volumes", []) or []:
        if isinstance(vol, dict) and vol.get("target") == target:
            return vol.get("type", ""), vol.get("source", "")
    return None


def _running_mount_source(mounts: list, target: str) -> tuple[str, str] | None:
    for m in mounts or []:
        if m.get("Destination") == target:
            return m.get("Type", ""), m.get("Source", "")
    return None


def check_data_mount(ctx: Ctx) -> str:
    """Refuse to continue if compose would mount a different /data than now.

    Compares the bind source compose resolves for the app's /data with the one
    the running container actually uses. A mismatch means the recreated
    container would start on another directory — empty, with a freshly
    generated encryption key when SECRET_KEY is not set. Failing here, before
    anything is mutated, is the only safe answer.
    """
    cfg = _compose(ctx, "config", "--format", "json", timeout=60)
    if cfg.returncode != 0:
        raise StepError(f"docker compose config failed: {cfg.stderr[-MAX_ERROR_CHARS:]}")
    try:
        wanted = _compose_bind_source(json.loads(cfg.stdout), APP_CONTAINER, DATA_TARGET)
    except ValueError as exc:
        raise StepError(f"docker compose config returned no JSON: {exc}") from exc

    insp = ctx.run_cmd(
        ["docker", "inspect", "-f", "{{json .Mounts}}", APP_CONTAINER], timeout=15
    )
    if insp.returncode != 0:
        raise StepError(f"Cannot inspect the running {APP_CONTAINER} container: "
                        f"{insp.stderr[-MAX_ERROR_CHARS:]}")
    try:
        current = _running_mount_source(json.loads(insp.stdout or "[]"), DATA_TARGET)
    except ValueError as exc:
        raise StepError(f"Unreadable mounts of {APP_CONTAINER}: {exc}") from exc

    if wanted is None or current is None:
        return "no /data mount to compare"
    if wanted[0] != "bind" or current[0] != "bind":
        return f"/data is a {wanted[0] or current[0]} mount, not compared"
    want_src = wanted[1].rstrip("/")
    cur_src = current[1].rstrip("/")
    if want_src != cur_src:
        raise StepError(
            f"Refusing to update: compose would mount {want_src} as /data, but the "
            f"running container uses {cur_src}. The update would start on the wrong "
            "data directory. Set HOST_PROJECT_DIR to the directory the stack was "
            "started from (see docs/OPERATIONS.md, 'Updater: host paths')."
        )
    return f"/data from {cur_src}"


def step_preflight(ctx: Ctx) -> str:
    """Validate the environment before anything is mutated."""
    if not ctx.path_exists(os.path.join(ctx.repo_path, ".git")):
        raise StepError("Repository not mounted at " + ctx.repo_path)
    if not ctx.path_exists(DOCKER_SOCKET):
        raise StepError("Docker socket not available")

    free = ctx.disk_free(ctx.repo_path)
    if free < MIN_FREE_BYTES:
        raise StepError(
            f"Not enough free disk space: {free / 1024**3:.1f} GB "
            f"(need {MIN_FREE_BYTES / 1024**3:.0f} GB)"
        )

    status = _git(ctx, "status", "--porcelain", timeout=10)
    if status.returncode != 0:
        raise StepError("Unable to read git status")
    if status.stdout.strip():
        # Name the files: "dirty" alone leaves an operator guessing, and the
        # usual cause is something harmless like a hand-made .env backup.
        entries = [ln.strip() for ln in status.stdout.splitlines() if ln.strip()]
        shown = ", ".join(entries[:5])
        more = f" (+{len(entries) - 5} more)" if len(entries) > 5 else ""
        raise StepError(
            f"Working tree is dirty, refusing to update: {shown}{more}"
        )

    head = _git(ctx, "symbolic-ref", "-q", "HEAD", timeout=10)
    if head.returncode != 0 or head.stdout.strip() != EXPECTED_REF:
        raise StepError(
            f"HEAD is not on {EXPECTED_REF} (got {head.stdout.strip() or 'detached'})"
        )

    # The backend image is built with a named build context (ee/), which only
    # BuildKit can do. Without the buildx plugin, "build" would fail after the
    # backup and the pull, so refuse here while nothing has changed.
    buildx = ctx.run_cmd(["docker", "buildx", "version"], timeout=15)
    if buildx.returncode != 0:
        raise StepError(
            "The updater's Docker CLI has no buildx plugin, which the image build "
            "needs. Rebuild the updater once by hand: "
            "`docker compose build updater && docker compose up -d --no-deps updater`"
        )

    if not ctx.db_container:
        raise StepError(
            f"Database container not found for compose project {ctx.compose_project!r}; "
            "set DB_CONTAINER in .env"
        )
    inspect = ctx.run_cmd(
        ["docker", "inspect", "-f", "{{.State.Running}}", ctx.db_container], timeout=15
    )
    if inspect.returncode != 0 or inspect.stdout.strip() != "true":
        raise StepError(f"Database container {ctx.db_container} is not running")

    data = check_data_mount(ctx)

    return (
        f"{free / 1024**3:.1f} GB free, {ctx.db_container} running, "
        f"HEAD on {EXPECTED_REF.rsplit('/', 1)[-1]}, {data}"
    )


def _backup_kind(name: str) -> str | None:
    if not name.endswith(BACKUP_SUFFIX):
        return None
    for kind, prefix in BACKUP_KINDS.items():
        if name.startswith(prefix):
            return kind
    return None


def list_backups(backup_dir: str, prefix: str | None = None) -> list[dict]:
    """List existing dumps (all kinds, or one ``prefix``), newest first."""
    try:
        names = os.listdir(backup_dir)
    except OSError:
        return []
    entries = []
    for name in names:
        kind = _backup_kind(name)
        if kind is None or (prefix is not None and not name.startswith(prefix)):
            continue
        path = os.path.join(backup_dir, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        entries.append({"name": name, "size": stat.st_size, "mtime": stat.st_mtime,
                        "kind": kind})
    entries.sort(key=lambda e: e["mtime"], reverse=True)
    return entries


def prune_backups(ctx: Ctx, prefix: str = BACKUP_PREFIX) -> int:
    """Keep the ``backup_retention`` newest dumps of one kind. Returns the count kept.

    Kinds are pruned separately, so a week of scheduled dumps can never push
    the pre-update dump of the last release out of the directory.
    """
    entries = list_backups(ctx.backup_dir, prefix=prefix)
    for entry in entries[ctx.backup_retention:]:
        try:
            os.remove(os.path.join(ctx.backup_dir, entry["name"]))
            ctx.log(f"pruned old backup {entry['name']}")
        except OSError as exc:
            ctx.log(f"could not prune {entry['name']}: {exc}")
    return min(len(entries), ctx.backup_retention)


def dump_database(ctx: Ctx, prefix: str) -> tuple[str, int, int]:
    """pg_dump the database into ``<prefix><timestamp>.dump.gz`` and prune.

    Returns ``(name, size_bytes, kept)``. Raises :class:`StepError` on failure
    and removes the partial file. Only the database is dumped: SECRET_KEY,
    which decrypts the stored credentials, is deliberately never written next
    to it (see docs/OPERATIONS.md, "The encryption key").
    """
    if not ctx.db_container:
        raise StepError("Database container not resolved; set DB_CONTAINER in .env")
    try:
        os.makedirs(ctx.backup_dir, exist_ok=True)
    except OSError as exc:
        raise StepError(f"Backup directory unavailable: {exc}") from exc

    stamp = ctx.now().replace(":", "-")
    name = f"{prefix}{stamp}{BACKUP_SUFFIX}"
    dest = os.path.join(ctx.backup_dir, name)

    result = ctx.run_dump(
        ["docker", "exec", ctx.db_container,
         "pg_dump", "-U", ctx.db_user, "-Fc", ctx.db_name],
        dest,
    )
    if result.returncode != 0:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise StepError(f"pg_dump failed: {result.stderr[-MAX_ERROR_CHARS:]}")

    kept = prune_backups(ctx, prefix=prefix)
    return name, result.size, kept


def step_backup(ctx: Ctx) -> str:
    """Dump Postgres before any migration touches it."""
    name, size, kept = dump_database(ctx, BACKUP_PREFIX)
    return f"{name} ({size / 1024**2:.1f} MB), pruned {kept} kept"


def run_scheduled_backup(ctx: Ctx) -> dict:
    """Take one scheduled dump; never raises. Returns a status record."""
    started = ctx.now()
    try:
        name, size, kept = dump_database(ctx, SCHEDULED_PREFIX)
    except Exception as exc:  # noqa: BLE001 — reported, retried next slot
        error = str(exc)[-MAX_ERROR_CHARS:]
        ctx.log(f"scheduled backup FAILED: {error}")
        return {"ok": False, "at": started, "name": None, "size": 0, "error": error}
    ctx.log(f"scheduled backup ok: {name} ({size / 1024**2:.1f} MB), {kept} kept")
    return {"ok": True, "at": started, "name": name, "size": size, "error": None}


# ── Backup schedule ──────────────────────────────────────────────────────────


def parse_schedule(spec: str | None):
    """Parse ``BACKUP_SCHEDULE``.

    * ``"HH:MM"`` — daily at that time (container clock, UTC by default)
    * ``"every 6h"`` / ``"every 90m"`` — fixed interval, at least 15 minutes
    * ``"off"`` (or ``none`` / ``0``) — disabled
    * unset or empty — the default, daily at 02:30

    Returns ``None`` (disabled), ``("daily", hour, minute)`` or
    ``("interval", seconds)``. Raises ``ValueError`` on anything else.
    """
    value = (spec or "").strip().lower() or DEFAULT_BACKUP_SCHEDULE
    if value in ("off", "none", "disabled", "false", "0"):
        return None
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", value)
    if m:
        return ("daily", int(m.group(1)), int(m.group(2)))
    m = re.fullmatch(r"every\s+(\d+)\s*([hm])", value)
    if m:
        seconds = int(m.group(1)) * (3600 if m.group(2) == "h" else 60)
        if seconds < 15 * 60:
            raise ValueError(f"backup interval too short: {spec!r} (minimum 15m)")
        return ("interval", seconds)
    raise ValueError(f"invalid BACKUP_SCHEDULE {spec!r}; use HH:MM, 'every 6h' or 'off'")


def seconds_until_next(schedule, now: datetime) -> float:
    """Seconds from ``now`` to the next slot of a parsed schedule."""
    if schedule[0] == "interval":
        return float(schedule[1])
    _, hour, minute = schedule
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def step_pull(ctx: Ctx) -> str:
    """Fast-forward the repo to origin/main, re-verifying the ref afterwards."""
    before = _git(ctx, "rev-parse", "--short", "HEAD", timeout=10)
    if before.returncode != 0:
        raise StepError("Unable to resolve HEAD before pull")
    old_sha = before.stdout.strip()

    pull = _git(ctx, "pull", "origin", "main", timeout=120)
    if pull.returncode != 0:
        raise StepError(f"git pull failed: {pull.stderr[-MAX_ERROR_CHARS:]}")

    # An update must never be able to fast-forward an unexpected ref into prod.
    head = _git(ctx, "symbolic-ref", "-q", "HEAD", timeout=10)
    if head.returncode != 0 or head.stdout.strip() != EXPECTED_REF:
        raise StepError(
            f"HEAD moved to unexpected ref after pull "
            f"({head.stdout.strip() or 'detached'})"
        )

    after = _git(ctx, "rev-parse", "--short", "HEAD", timeout=10)
    if after.returncode != 0:
        raise StepError("Unable to resolve HEAD after pull")
    new_sha = after.stdout.strip()

    count = _git(ctx, "rev-list", "--count", f"{old_sha}..HEAD", timeout=10)
    n = count.stdout.strip() if count.returncode == 0 else "?"
    return f"{old_sha} → {new_sha} ({n} commits)"


_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$")


def read_version(repo_path: str) -> str:
    """Return the release version from ``VERSION`` in the repo, or ``""``.

    The file may carry trailing comment lines (``# <timestamp>``); the first
    non-comment line is the version. Anything that does not look like a
    version string is ignored rather than passed on to the build.
    """
    try:
        with open(os.path.join(repo_path, "VERSION"), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ""
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#"):
            return line if _VERSION_RE.match(line) else ""
    return ""


def step_build(ctx: Ctx) -> str:
    """Build the new images without touching the running containers.

    The backend build context is ./backend, which does not contain the
    repo-root VERSION file, so the version travels as a build arg.
    """
    version = read_version(ctx.repo_path)
    extra = ["--build-arg", f"APP_VERSION={version}"] if version else []
    result = _compose(ctx, "build", *extra, *BUILD_SERVICES, timeout=BUILD_TIMEOUT)
    if result.returncode != 0:
        raise StepError(f"docker compose build failed: {result.stderr[-MAX_ERROR_CHARS:]}")
    suffix = f" (version {version})" if version else ""
    return f"built {', '.join(BUILD_SERVICES)}{suffix}"


def step_migrate(ctx: Ctx) -> str:
    """Migrate the database with the new code before it goes live.

    ``compose run --rm`` starts a throwaway container from the image built in
    the previous step, so the schema is current before the live containers are
    replaced. Ports are not published for ``run`` containers, so the syslog
    listeners are not disturbed.

    ``migrate.py`` (not bare ``alembic upgrade head``): it connects as the
    schema owner (``DATABASE_OWNER_URL``, falling back to ``DATABASE_URL``
    — the compose file passes both), and after the revisions it brings the
    row-level-security setup in line (app role, grants, policies,
    ``NODEGLOW_RLS``). ``SKIP_MIGRATIONS=1`` keeps the image's entrypoint from
    running the same thing a second time first. ``NODEGLOW_RLS_DEFER_ENABLE=1``:
    the old backend keeps serving until the restart step, possibly with
    ``NODEGLOW_RLS`` still off — so this step never switches RLS on; the new
    backend's entrypoint does when it starts.
    """
    result = _compose(
        ctx, "run", "--rm", "--no-deps", "-e", "SKIP_MIGRATIONS=1",
        "-e", "NODEGLOW_RLS_DEFER_ENABLE=1", "nodeglow",
        "python", "migrate.py",
        timeout=MIGRATE_TIMEOUT,
    )
    if result.returncode != 0:
        raise StepError(f"migration failed: {result.stderr[-MAX_ERROR_CHARS:]}")
    # migrate.py and alembic log to stderr; the last line says where it ended.
    lines = [ln.strip() for ln in (result.stdout + "\n" + result.stderr).splitlines() if ln.strip()]
    return lines[-1][-200:] if lines else "schema at head"


def step_restart(ctx: Ctx) -> str:
    """Recreate the app containers. ``--no-deps`` keeps the updater alive."""
    result = _compose(ctx, "up", "-d", "--no-deps", *BUILD_SERVICES,
                      timeout=RESTART_TIMEOUT)
    if result.returncode != 0:
        raise StepError(f"docker compose up failed: {result.stderr[-MAX_ERROR_CHARS:]}")
    return f"{', '.join(BUILD_SERVICES)} restarted"


def _service_health(ctx: Ctx, service: str) -> str:
    """Health of a service's container: healthy, starting, unhealthy, or the
    container state (running, restarting, exited) when it has no healthcheck.
    ``missing`` when compose knows no container for it."""
    ps = _compose(ctx, "ps", "-q", service, timeout=60)
    container = (ps.stdout or "").strip().splitlines()
    if ps.returncode != 0 or not container:
        return "missing"
    result = ctx.run_cmd(
        ["docker", "inspect", "--format",
         "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
         container[0]],
        timeout=30,
    )
    if result.returncode != 0:
        return "missing"
    return (result.stdout or "").strip() or "missing"


def wait_healthy(ctx: Ctx, services=None, timeout: int = HEALTH_TIMEOUT) -> str:
    """Wait until every service runs and reports healthy; StepError otherwise.

    ``docker compose up -d`` returning 0 only means the containers were
    created. A release that crashes on start, or never passes its healthcheck,
    used to count as a successful update and left the instance down.
    """
    services = list(services or BUILD_SERVICES)
    stable = {name: 0 for name in services}
    status = {name: "missing" for name in services}
    waited = 0
    while True:
        for name in services:
            status[name] = _service_health(ctx, name)
            if status[name] == "healthy":
                stable[name] = HEALTH_STABLE_POLLS
            elif status[name] == "running":
                stable[name] += 1
            else:
                stable[name] = 0
        if all(count >= HEALTH_STABLE_POLLS for count in stable.values()):
            return ", ".join(f"{name} {status[name]}" for name in services)
        if waited >= timeout:
            break
        ctx.sleep(HEALTH_POLL)
        waited += HEALTH_POLL

    bad = [name for name in services if stable[name] < HEALTH_STABLE_POLLS]
    logs = _compose(ctx, "logs", "--no-color", "--tail", "15", bad[0], timeout=60)
    tail = (logs.stdout or logs.stderr or "").strip()[-MAX_ERROR_CHARS:]
    raise StepError(
        f"{', '.join(f'{name} is {status[name]}' for name in bad)} after {waited}s"
        + (f" — last log lines: {tail}" if tail else "")
    )


def step_health(ctx: Ctx) -> str:
    """The update is done when the new version runs, not when it was started."""
    return wait_healthy(ctx)


DEFAULT_STEPS = [
    ("preflight", step_preflight),
    ("backup", step_backup),
    ("pull", step_pull),
    ("build", step_build),
    ("migrate", step_migrate),
    ("restart", step_restart),
    ("health", step_health),
]
