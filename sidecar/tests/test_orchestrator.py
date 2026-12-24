"""Unit tests for the update orchestrator step runner.

Every step is exercised through injected I/O, so none of this needs Docker,
git or Postgres.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from orchestrator import (  # noqa: E402
    CmdResult,
    Ctx,
    DumpResult,
    DEFAULT_STEPS,
    MAX_RUN_ERROR_CHARS,
    STEP_NAMES,
    StepError,
    idle_state,
    list_backups,
    prune_backups,
    run_update,
    step_backup,
    step_build,
    step_migrate,
    step_preflight,
    step_pull,
    step_restart,
    read_version,
    parse_schedule,
    run_scheduled_backup,
    seconds_until_next,
)
from datetime import datetime  # noqa: E402


def make_ctx(tmp_path, **overrides):
    """Build a Ctx whose I/O is fully faked; override single fields per test."""
    defaults = dict(
        run_cmd=lambda argv, timeout=60, cwd=None: (_ for _ in ()).throw(
            AssertionError(f"unexpected command: {argv}")
        ),
        run_dump=lambda argv, dest, timeout=1800: (_ for _ in ()).throw(
            AssertionError("unexpected dump")
        ),
        now=lambda: "2026-06-10T14:02:11",
        disk_free=lambda path: 20 * 1024**3,
        path_exists=lambda path: True,
        log=lambda msg: None,
        repo_path=str(tmp_path / "repo"),
        compose_file=str(tmp_path / "repo" / "docker-compose.yml"),
        compose_project="vigil",
        backup_dir=str(tmp_path / "backups"),
        backup_retention=5,
        db_container="vigil-db-1",
        db_user="nodeglow",
        db_name="nodeglow",
        state_path=str(tmp_path / "state.json"),
        run_id="2026-06-10T14-02-11",
    )
    defaults.update(overrides)
    os.makedirs(defaults["repo_path"], exist_ok=True)
    os.makedirs(defaults["backup_dir"], exist_ok=True)
    return Ctx(**defaults)


# ── Runner ───────────────────────────────────────────────────────────────────

def test_all_steps_ok_marks_run_done(tmp_path):
    calls = []
    steps = [(name, lambda ctx, n=name: calls.append(n) or f"{n} detail")
             for name in ("alpha", "beta")]

    state = run_update(make_ctx(tmp_path), steps=steps)

    assert calls == ["alpha", "beta"]
    assert state.status == "done"
    assert state.step is None
    assert state.error is None
    assert [(s.name, s.status) for s in state.steps] == [("alpha", "ok"), ("beta", "ok")]


def test_failed_step_stops_the_chain(tmp_path):
    calls = []

    def boom(ctx):
        raise StepError("disk is full")

    steps = [
        ("alpha", lambda ctx: calls.append("alpha") or "ok"),
        ("beta", boom),
        ("gamma", lambda ctx: calls.append("gamma") or "ok"),
    ]

    state = run_update(make_ctx(tmp_path), steps=steps)

    assert calls == ["alpha"]  # gamma never ran
    assert state.status == "failed"
    assert state.error == "beta: disk is full"
    assert [s.status for s in state.steps] == ["ok", "failed", "pending"]


def test_unexpected_exception_is_captured_not_raised(tmp_path):
    def boom(ctx):
        raise ValueError("something odd")

    state = run_update(make_ctx(tmp_path), steps=[("alpha", boom)])

    assert state.status == "failed"
    assert "something odd" in state.error


def test_error_message_is_truncated(tmp_path):
    def boom(ctx):
        raise StepError("x" * 2000)

    state = run_update(make_ctx(tmp_path), steps=[("alpha", boom)])
    assert len(state.error) <= MAX_RUN_ERROR_CHARS + len("alpha: ")


def test_a_truncated_error_keeps_what_failed_and_what_to_do(tmp_path):
    def boom(ctx):
        raise StepError("Server X did not start — log: " + "y" * 2000 + " Fix it and retry.")

    state = run_update(make_ctx(tmp_path), steps=[("alpha", boom)])
    assert len(state.error) <= MAX_RUN_ERROR_CHARS + len("alpha: ")
    assert state.error.startswith("alpha: Server X did not start")
    assert state.error.endswith("Fix it and retry.")


def test_state_file_is_written_on_every_transition(tmp_path):
    seen = []
    ctx = make_ctx(tmp_path)

    def record(ctx_arg):
        with open(ctx.state_path) as fh:
            seen.append(json.load(fh))
        return "ok"

    run_update(ctx, steps=[("alpha", record)])

    assert seen[0]["step"] == "alpha"
    assert seen[0]["steps"][0]["status"] == "running"
    with open(ctx.state_path) as fh:
        final = json.load(fh)
    assert final["status"] == "done"
    assert final["run_id"] == "2026-06-10T14-02-11"


def test_idle_state_shape():
    data = idle_state()
    assert data["run_id"] is None
    assert data["status"] == "idle"
    assert data["steps"] == []


def test_default_steps_match_documented_order():
    assert [name for name, _ in DEFAULT_STEPS] == STEP_NAMES


# ── Preflight ────────────────────────────────────────────────────────────────

def _compose_config(source="/opt/vigil/data", kind="bind"):
    return json.dumps({"services": {"nodeglow": {"volumes": [
        {"type": kind, "source": source, "target": "/data"}]}}})


def _mounts(source="/opt/vigil/data", kind="bind"):
    return json.dumps([{"Type": kind, "Source": source, "Destination": "/data"}])


def _git_responder(overrides=None, config=None, mounts=None):
    answers = {
        ("git", "status", "--porcelain"): CmdResult(0, "", ""),
        ("git", "symbolic-ref", "-q", "HEAD"): CmdResult(0, "refs/heads/main", ""),
        ("docker", "inspect", "-f", "{{.State.Running}}", "vigil-db-1"): CmdResult(0, "true", ""),
        ("docker", "buildx", "version"): CmdResult(0, "github.com/docker/buildx v0.38.2", ""),
        ("docker", "inspect", "-f", "{{json .Mounts}}", "nodeglow"):
            mounts or CmdResult(0, _mounts(), ""),
    }
    answers.update(overrides or {})
    config = config or CmdResult(0, _compose_config(), "")

    def run_cmd(argv, timeout=60, cwd=None):
        if argv[:2] == ["docker", "compose"] and argv[-3:] == ["config", "--format", "json"]:
            return config
        key = tuple(argv)
        if key not in answers:
            raise AssertionError(f"unexpected command: {argv}")
        return answers[key]

    return run_cmd


def test_preflight_passes(tmp_path):
    detail = step_preflight(make_ctx(tmp_path, run_cmd=_git_responder()))
    assert "20.0 GB free" in detail
    assert "vigil-db-1 running" in detail


def test_preflight_requires_buildx(tmp_path):
    # The backend build uses a named build context (ee/), which the classic
    # builder cannot do: without buildx the update would fail at "build",
    # after the backup and the pull. Stop before anything changes.
    missing = CmdResult(1, "", "docker: 'buildx' is not a docker command.")
    ctx = make_ctx(tmp_path, run_cmd=_git_responder({("docker", "buildx", "version"): missing}))
    with pytest.raises(StepError, match="buildx"):
        step_preflight(ctx)


def test_preflight_rejects_low_disk(tmp_path):
    ctx = make_ctx(tmp_path, run_cmd=_git_responder(), disk_free=lambda p: 1024**3)
    with pytest.raises(StepError, match="Not enough free disk space"):
        step_preflight(ctx)


def test_preflight_requires_docker_socket(tmp_path):
    ctx = make_ctx(tmp_path, run_cmd=_git_responder(),
                   path_exists=lambda p: p != "/var/run/docker.sock")
    with pytest.raises(StepError, match="Docker socket"):
        step_preflight(ctx)


def test_preflight_rejects_dirty_tree(tmp_path):
    ctx = make_ctx(tmp_path, run_cmd=_git_responder({
        ("git", "status", "--porcelain"): CmdResult(0, " M backend/main.py", ""),
    }))
    with pytest.raises(StepError, match="dirty"):
        step_preflight(ctx)


def test_preflight_names_the_dirty_files(tmp_path):
    """"Dirty" alone leaves an operator guessing.

    The usual cause is something harmless — a hand-made .env backup — and the
    message has to say so, or updates just stop working for no visible reason.
    """
    ctx = make_ctx(tmp_path, run_cmd=_git_responder({
        ("git", "status", "--porcelain"): CmdResult(
            0, "?? .env.bak.20260429\n M backend/main.py", ""
        ),
    }))
    with pytest.raises(StepError, match=r"\.env\.bak\.20260429"):
        step_preflight(ctx)


def test_preflight_truncates_a_long_dirty_list(tmp_path):
    """A large diff must not produce an unreadable error."""
    listing = "\n".join(f"?? file{i}.txt" for i in range(9))
    ctx = make_ctx(tmp_path, run_cmd=_git_responder({
        ("git", "status", "--porcelain"): CmdResult(0, listing, ""),
    }))
    with pytest.raises(StepError, match=r"\+4 more"):
        step_preflight(ctx)


def test_preflight_rejects_foreign_head(tmp_path):
    ctx = make_ctx(tmp_path, run_cmd=_git_responder({
        ("git", "symbolic-ref", "-q", "HEAD"): CmdResult(1, "", ""),
    }))
    with pytest.raises(StepError, match="refs/heads/main"):
        step_preflight(ctx)


def test_preflight_reports_the_data_mount(tmp_path):
    detail = step_preflight(make_ctx(tmp_path, run_cmd=_git_responder()))
    assert "/data from /opt/vigil/data" in detail


def test_preflight_refuses_when_data_would_move(tmp_path):
    """The production bug: a sidecar `up` bound /data to /opt/repo/data."""
    run_cmd = _git_responder(config=CmdResult(0, _compose_config("/opt/repo/data"), ""))
    with pytest.raises(StepError, match="/opt/repo/data.*/opt/vigil/data"):
        step_preflight(make_ctx(tmp_path, run_cmd=run_cmd))


def test_preflight_ignores_trailing_slashes(tmp_path):
    run_cmd = _git_responder(config=CmdResult(0, _compose_config("/opt/vigil/data/"), ""))
    step_preflight(make_ctx(tmp_path, run_cmd=run_cmd))


def test_preflight_fails_when_compose_config_fails(tmp_path):
    run_cmd = _git_responder(config=CmdResult(1, "", "required variable POSTGRES_PASSWORD"))
    with pytest.raises(StepError, match="compose config failed"):
        step_preflight(make_ctx(tmp_path, run_cmd=run_cmd))


def test_preflight_skips_comparison_for_named_volumes(tmp_path):
    run_cmd = _git_responder(
        config=CmdResult(0, _compose_config("data", kind="volume"), ""),
        mounts=CmdResult(0, _mounts("/var/lib/docker/volumes/x/_data", kind="volume"), ""))
    detail = step_preflight(make_ctx(tmp_path, run_cmd=run_cmd))
    assert "not compared" in detail


def test_compose_uses_host_project_directory_for_build_run_and_up(tmp_path):
    """Build, the migration `run --rm` and `up` all resolve paths on the host."""
    seen = []

    def run_cmd(argv, timeout=60, cwd=None):
        seen.append(argv)
        return CmdResult(0, "", "")

    ctx = make_ctx(tmp_path, run_cmd=run_cmd, project_dir="/opt/vigil",
                   compose_file="/opt/vigil/docker-compose.yml")
    step_build(ctx)
    step_migrate(ctx)
    step_restart(ctx)

    assert len(seen) == 3
    for argv in seen:
        assert argv[:8] == ["docker", "compose", "-p", "vigil",
                            "--project-directory", "/opt/vigil",
                            "-f", "/opt/vigil/docker-compose.yml"]


def test_preflight_names_db_container_when_unresolved(tmp_path):
    ctx = make_ctx(tmp_path, run_cmd=_git_responder(), db_container="")
    with pytest.raises(StepError, match="DB_CONTAINER"):
        step_preflight(ctx)


def test_preflight_rejects_stopped_database(tmp_path):
    ctx = make_ctx(tmp_path, run_cmd=_git_responder({
        ("docker", "inspect", "-f", "{{.State.Running}}", "vigil-db-1"): CmdResult(1, "", "no such object"),
    }))
    with pytest.raises(StepError, match="vigil-db-1"):
        step_preflight(ctx)


# ── Backup ───────────────────────────────────────────────────────────────────

def _fake_dump(size=4_200_000):
    def run_dump(argv, dest, timeout=1800):
        with open(dest, "wb") as fh:
            fh.write(b"\0" * size)
        return DumpResult(0, size, "")
    return run_dump


def test_backup_writes_dump_and_reports_size(tmp_path):
    seen = {}

    def run_dump(argv, dest, timeout=1800):
        seen["argv"] = argv
        seen["dest"] = dest
        with open(dest, "wb") as fh:
            fh.write(b"\0" * 4_200_000)
        return DumpResult(0, 4_200_000, "")

    ctx = make_ctx(tmp_path, run_dump=run_dump)
    detail = step_backup(ctx)

    assert seen["argv"] == [
        "docker", "exec", "vigil-db-1",
        "pg_dump", "-U", "nodeglow", "-Fc", "nodeglow",
    ]
    assert seen["dest"].endswith("pre-update-2026-06-10T14-02-11.dump.gz")
    assert "4.0 MB" in detail
    assert os.path.exists(seen["dest"])


def test_backup_failure_removes_partial_file(tmp_path):
    def run_dump(argv, dest, timeout=1800):
        with open(dest, "wb") as fh:
            fh.write(b"partial")
        return DumpResult(1, 7, "FATAL: role does not exist")

    ctx = make_ctx(tmp_path, run_dump=run_dump)
    with pytest.raises(StepError, match="role does not exist"):
        step_backup(ctx)
    assert os.listdir(ctx.backup_dir) == []


def test_backup_prunes_to_retention(tmp_path):
    ctx = make_ctx(tmp_path, run_dump=_fake_dump(), backup_retention=3)
    for i, name in enumerate(["a", "b", "c", "d", "e"]):
        path = os.path.join(ctx.backup_dir, f"pre-update-{name}.dump.gz")
        with open(path, "wb") as fh:
            fh.write(b"x")
        os.utime(path, (1000 + i, 1000 + i))

    step_backup(ctx)

    remaining = sorted(os.listdir(ctx.backup_dir))
    assert len(remaining) == 3
    assert "pre-update-2026-06-10T14-02-11.dump.gz" in remaining
    assert "pre-update-a.dump.gz" not in remaining


def test_prune_ignores_unrelated_files(tmp_path):
    ctx = make_ctx(tmp_path, backup_retention=1)
    for name in ("pre-update-a.dump.gz", "pre-update-b.dump.gz", "README.txt"):
        with open(os.path.join(ctx.backup_dir, name), "wb") as fh:
            fh.write(b"x")
    prune_backups(ctx)
    assert "README.txt" in os.listdir(ctx.backup_dir)


def test_list_backups_newest_first(tmp_path):
    ctx = make_ctx(tmp_path)
    for i, name in enumerate(["old", "new"]):
        path = os.path.join(ctx.backup_dir, f"pre-update-{name}.dump.gz")
        with open(path, "wb") as fh:
            fh.write(b"x" * (i + 1))
        os.utime(path, (1000 + i, 1000 + i))

    entries = list_backups(ctx.backup_dir)
    assert [e["name"] for e in entries] == ["pre-update-new.dump.gz", "pre-update-old.dump.gz"]
    assert entries[0]["size"] == 2


def test_list_backups_missing_dir_is_empty(tmp_path):
    assert list_backups(str(tmp_path / "nope")) == []


# ── Pull / build / migrate / restart ─────────────────────────────────────────

def _responder(answers):
    def run_cmd(argv, timeout=60, cwd=None):
        key = tuple(argv)
        if key not in answers:
            raise AssertionError(f"unexpected command: {argv}")
        return answers[key]
    return run_cmd


def test_pull_reports_commit_range(tmp_path):
    calls = []

    def run_cmd(argv, timeout=60, cwd=None):
        key = tuple(argv)
        calls.append(key)
        if key == ("git", "rev-parse", "--short", "HEAD"):
            nth = len([c for c in calls if c == key])
            return CmdResult(0, "2174518" if nth == 1 else "a1b2c3d", "")
        return {
            ("git", "pull", "origin", "main"): CmdResult(0, "Fast-forward", ""),
            ("git", "symbolic-ref", "-q", "HEAD"): CmdResult(0, "refs/heads/main", ""),
            ("git", "rev-list", "--count", "2174518..HEAD"): CmdResult(0, "3", ""),
        }[key]

    assert step_pull(make_ctx(tmp_path, run_cmd=run_cmd)) == "2174518 → a1b2c3d (3 commits)"


def test_pull_failure_surfaces_stderr(tmp_path):
    ctx = make_ctx(tmp_path, run_cmd=_responder({
        ("git", "rev-parse", "--short", "HEAD"): CmdResult(0, "2174518", ""),
        ("git", "pull", "origin", "main"): CmdResult(1, "", "fatal: could not read from remote"),
    }))
    with pytest.raises(StepError, match="could not read from remote"):
        step_pull(ctx)


def test_pull_rejects_head_moving_to_foreign_ref(tmp_path):
    ctx = make_ctx(tmp_path, run_cmd=_responder({
        ("git", "rev-parse", "--short", "HEAD"): CmdResult(0, "2174518", ""),
        ("git", "pull", "origin", "main"): CmdResult(0, "Fast-forward", ""),
        ("git", "symbolic-ref", "-q", "HEAD"): CmdResult(0, "refs/heads/evil", ""),
    }))
    with pytest.raises(StepError, match="unexpected ref"):
        step_pull(ctx)


def test_build_only_builds_app_services(tmp_path):
    seen = {}

    def run_cmd(argv, timeout=60, cwd=None):
        seen["argv"] = argv
        seen["timeout"] = timeout
        return CmdResult(0, "", "")

    ctx = make_ctx(tmp_path, run_cmd=run_cmd)
    detail = step_build(ctx)

    assert seen["argv"] == ["docker", "compose", "-p", "vigil", "-f", ctx.compose_file,
                            "build", "nodeglow", "frontend"]
    assert seen["timeout"] >= 1800
    assert "nodeglow" in detail


def test_build_passes_version_from_repo_file(tmp_path):
    seen = {}

    def run_cmd(argv, timeout=60, cwd=None):
        seen["argv"] = argv
        return CmdResult(0, "", "")

    ctx = make_ctx(tmp_path, run_cmd=run_cmd)
    with open(os.path.join(ctx.repo_path, "VERSION"), "w") as fh:
        fh.write("1.2.3\n# 2026-04-03T06:28:41Z\n")

    detail = step_build(ctx)

    assert seen["argv"] == ["docker", "compose", "-p", "vigil", "-f", ctx.compose_file,
                            "build", "--build-arg", "APP_VERSION=1.2.3",
                            "nodeglow", "frontend"]
    assert "1.2.3" in detail


def test_read_version_skips_comments_and_rejects_garbage(tmp_path):
    (tmp_path / "VERSION").write_text("# header\n\n2.0.0-rc1\n")
    assert read_version(str(tmp_path)) == "2.0.0-rc1"
    (tmp_path / "VERSION").write_text("1.0 ; rm -rf /\n")
    assert read_version(str(tmp_path)) == ""
    assert read_version(str(tmp_path / "missing")) == ""


def test_build_failure_is_reported(tmp_path):
    ctx = make_ctx(tmp_path, run_cmd=lambda argv, timeout=60, cwd=None: CmdResult(
        1, "", "ERROR: failed to solve"))
    with pytest.raises(StepError, match="failed to solve"):
        step_build(ctx)


def test_migrate_runs_migrate_py_in_throwaway_container(tmp_path):
    seen = {}

    def run_cmd(argv, timeout=60, cwd=None):
        seen["argv"] = argv
        return CmdResult(0, "", "INFO  [alembic] Running upgrade 031 -> 032, add x\n")

    ctx = make_ctx(tmp_path, run_cmd=run_cmd)
    detail = step_migrate(ctx)

    # migrate.py runs as the schema owner and sets up row-level security;
    # SKIP_MIGRATIONS keeps the entrypoint from doing it twice.
    assert seen["argv"] == ["docker", "compose", "-p", "vigil", "-f", ctx.compose_file,
                            "run", "--rm", "--no-deps", "-e", "SKIP_MIGRATIONS=1",
                            "-e", "NODEGLOW_RLS_DEFER_ENABLE=1", "nodeglow",
                            "python", "migrate.py"]
    assert "031 -> 032" in detail


def test_migrate_without_output_still_succeeds(tmp_path):
    ctx = make_ctx(tmp_path, run_cmd=lambda argv, timeout=60, cwd=None: CmdResult(0, "", ""))
    assert step_migrate(ctx) == "schema at head"


def test_migrate_failure_is_reported(tmp_path):
    ctx = make_ctx(tmp_path, run_cmd=lambda argv, timeout=60, cwd=None: CmdResult(
        1, "", "DuplicateColumn: column already exists"))
    with pytest.raises(StepError, match="column already exists"):
        step_migrate(ctx)


def test_restart_leaves_updater_alone(tmp_path):
    seen = {}

    def run_cmd(argv, timeout=60, cwd=None):
        seen["argv"] = argv
        return CmdResult(0, "", "")

    ctx = make_ctx(tmp_path, run_cmd=run_cmd)
    detail = step_restart(ctx)

    assert seen["argv"] == ["docker", "compose", "-p", "vigil", "-f", ctx.compose_file,
                            "up", "-d", "--no-deps", "nodeglow", "frontend"]
    assert "updater" not in seen["argv"]
    assert "restarted" in detail


def test_compose_commands_name_the_project_explicitly(tmp_path):
    """Every compose call must carry -p.

    Compose derives the project from the directory. The sidecar sees the repo at
    /opt/repo while production started the stack from /opt/vigil, so without -p
    compose treats the running containers as foreign: it built images under a
    'repo-' prefix and then failed trying to create a container whose name was
    already taken. The whole update path was broken by this.
    """
    calls = []

    def run_cmd(argv, timeout=60, cwd=None):
        calls.append(argv)
        return CmdResult(0, "", "")

    ctx = make_ctx(tmp_path, run_cmd=run_cmd, compose_project="vigil")
    step_build(ctx)
    step_migrate(ctx)
    step_restart(ctx)

    assert calls, "no compose commands issued"
    for argv in calls:
        assert argv[:4] == ["docker", "compose", "-p", "vigil"], argv


def test_migrate_does_not_restart_dependencies(tmp_path):
    """The database and ClickHouse are already up; compose run must not touch them."""
    seen = {}

    def run_cmd(argv, timeout=60, cwd=None):
        seen["argv"] = argv
        return CmdResult(0, "", "")

    step_migrate(make_ctx(tmp_path, run_cmd=run_cmd))
    assert "--no-deps" in seen["argv"]


# ── Scheduled backups ────────────────────────────────────────────────────────

def test_scheduled_backup_writes_its_own_kind(tmp_path):
    ctx = make_ctx(tmp_path, run_dump=_fake_dump(1024))
    result = run_scheduled_backup(ctx)
    assert result["ok"] is True
    assert result["name"] == "scheduled-2026-06-10T14-02-11.dump.gz"
    entries = list_backups(ctx.backup_dir)
    assert [e["kind"] for e in entries] == ["scheduled"]


def test_scheduled_backup_failure_is_reported_not_raised(tmp_path):
    def run_dump(argv, dest, timeout=1800):
        return DumpResult(1, 0, "connection refused")

    ctx = make_ctx(tmp_path, run_dump=run_dump)
    result = run_scheduled_backup(ctx)
    assert result["ok"] is False
    assert "connection refused" in result["error"]
    assert os.listdir(ctx.backup_dir) == []


def test_scheduled_backup_without_db_container_fails_cleanly(tmp_path):
    result = run_scheduled_backup(make_ctx(tmp_path, db_container=""))
    assert result["ok"] is False
    assert "DB_CONTAINER" in result["error"]


def test_retention_is_counted_per_kind(tmp_path):
    """Daily dumps must never push the last pre-update dump out."""
    ctx = make_ctx(tmp_path, run_dump=_fake_dump(10), backup_retention=2)
    pre = os.path.join(ctx.backup_dir, "pre-update-old.dump.gz")
    with open(pre, "wb") as fh:
        fh.write(b"x")
    os.utime(pre, (1, 1))
    for i, name in enumerate(["a", "b", "c"]):
        path = os.path.join(ctx.backup_dir, f"scheduled-{name}.dump.gz")
        with open(path, "wb") as fh:
            fh.write(b"x")
        os.utime(path, (1000 + i, 1000 + i))

    run_scheduled_backup(ctx)

    names = sorted(os.listdir(ctx.backup_dir))
    assert "pre-update-old.dump.gz" in names
    assert sorted(n for n in names if n.startswith("scheduled-")) == [
        "scheduled-2026-06-10T14-02-11.dump.gz", "scheduled-c.dump.gz"]


@pytest.mark.parametrize("spec,expected", [
    (None, ("daily", 2, 30)),
    ("", ("daily", 2, 30)),
    ("02:15", ("daily", 2, 15)),
    ("every 6h", ("interval", 21600)),
    ("Every 90m", ("interval", 5400)),
    ("off", None),
    ("0", None),
])
def test_parse_schedule(spec, expected):
    assert parse_schedule(spec) == expected


@pytest.mark.parametrize("spec", ["25:00", "every 5m", "nightly", "3:3"])
def test_parse_schedule_rejects_garbage(spec):
    with pytest.raises(ValueError):
        parse_schedule(spec)


def test_seconds_until_next_daily():
    now = datetime(2026, 10, 10, 2, 0, 0)
    assert seconds_until_next(("daily", 3, 30), now) == 90 * 60
    later = datetime(2026, 10, 10, 4, 0, 0)
    assert seconds_until_next(("daily", 3, 30), later) == (23 * 60 + 30) * 60


def test_seconds_until_next_interval():
    assert seconds_until_next(("interval", 3600), datetime(2026, 1, 1)) == 3600


# ── Health wait ──────────────────────────────────────────────────────────────

def _health_ctx(tmp_path, statuses):
    """A Ctx whose containers report the given statuses, one per look."""
    looks = iter(statuses)
    slept = []

    def run_cmd(argv, timeout=60, cwd=None):
        if "ps" in argv:
            return CmdResult(0, "abc123\n", "")
        if argv[:2] == ["docker", "inspect"]:
            return CmdResult(0, next(looks, statuses[-1]), "")
        if "logs" in argv:
            return CmdResult(0, "Traceback: boom", "")
        raise AssertionError(f"unexpected command: {argv}")

    return make_ctx(tmp_path, run_cmd=run_cmd, sleep=slept.append), slept


def test_wait_healthy_waits_for_a_starting_container(tmp_path):
    from orchestrator import wait_healthy

    ctx, slept = _health_ctx(tmp_path, ["starting", "starting", "healthy"])
    assert "nodeglow healthy" in wait_healthy(ctx, services=["nodeglow"])
    assert len(slept) == 2


def test_running_without_a_healthcheck_has_to_hold(tmp_path):
    """A crash loop says "running" between two crashes."""
    from orchestrator import HEALTH_STABLE_POLLS, wait_healthy

    ctx, slept = _health_ctx(tmp_path, ["running", "restarting", "running", "running", "running"])
    wait_healthy(ctx, services=["frontend"])
    assert len(slept) >= HEALTH_STABLE_POLLS


def test_wait_healthy_gives_up_with_the_log_tail(tmp_path):
    from orchestrator import wait_healthy

    ctx, _slept = _health_ctx(tmp_path, ["unhealthy"])
    with pytest.raises(StepError) as err:
        wait_healthy(ctx, services=["nodeglow"], timeout=10)
    assert "nodeglow is unhealthy" in str(err.value)
    assert "Traceback: boom" in str(err.value)
