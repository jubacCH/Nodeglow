"""Tests for image-based updates (NODEGLOW_UPDATE_MODE=image).

All I/O is faked: commands are answered by a responder, the release list is
injected, cosign's presence is a lambda.
"""
import json
import os
import re
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import image_update as iu  # noqa: E402
from orchestrator import (  # noqa: E402
    HEALTH_POLL, HEALTH_TIMEOUT, CmdResult, Ctx, DumpResult, StepError, run_update)

REG = "ghcr.io/jubacch"
DIGEST_B = "sha256:" + "b" * 64
DIGEST_F = "sha256:" + "f" * 64
DIGEST_U = "sha256:" + "c" * 64


def releases(*tags, prerelease=(), draft=()):
    return [{"tag_name": t, "name": f"Nodeglow {t}", "prerelease": t in prerelease,
             "draft": t in draft, "html_url": f"https://example/{t}", "body": "notes",
             "published_at": "2026-10-10T00:00:00Z"} for t in tags]


def cfg(**over):
    base = {"releases_url": "https://example/releases", "allow_prerelease": False,
            "verify": True, "cert_identity_re": iu.DEFAULT_CERT_IDENTITY_RE,
            "oidc_issuer": iu.DEFAULT_OIDC_ISSUER}
    base.update(over)
    return base


def write_env(repo, version="1.0.0", extra=""):
    os.makedirs(repo, exist_ok=True)
    with open(os.path.join(repo, ".env"), "w") as fh:
        fh.write(f"POSTGRES_PASSWORD=x\nNODEGLOW_VERSION={version}\n{extra}")


CH_OLD = "clickhouse/clickhouse-server:24.8-alpine"
CH_NEW = "clickhouse/clickhouse-server:26.8-alpine"


def compose_config(version, data="/opt/nodeglow/data", clickhouse=CH_OLD,
                   backend="nodeglow-backend", ch_data=None):
    ch_service = {"image": clickhouse}
    if ch_data is not None:
        # The release compose file: a named volume (``chdata``) or a host path.
        kind = "bind" if ch_data.startswith("/") else "volume"
        ch_service["volumes"] = [{"type": kind, "source": ch_data,
                                  "target": "/var/lib/clickhouse"}]
    return json.dumps({"services": {
        "clickhouse": ch_service,
        "nodeglow": {"image": f"{REG}/{backend}:{version}",
                     "volumes": [{"type": "bind", "source": data, "target": "/data"}]},
        "frontend": {"image": f"{REG}/nodeglow-frontend:{version}"},
        "updater": {"image": f"{REG}/nodeglow-updater:{version}"},
        "db": {"image": "postgres:16-alpine"},
    }, "volumes": {"chdata": {"name": "nodeglow_chdata"}}})


DIGESTS = {"nodeglow-backend": DIGEST_B, "nodeglow-frontend": DIGEST_F,
           "nodeglow-updater": DIGEST_U}
# The 2.0.0 community name is an alias of the same manifest list (release.yml).
ALIASES = {"nodeglow-backend-community": "nodeglow-backend"}

NEW_DEPLOY = {"docker-compose.yml": "# compose 1.1.0\n",
              "clickhouse/config.xml": "<new/>\n",
              "clickhouse/init.sql": "-- new\n"}
OLD_DEPLOY = {"docker-compose.yml": "# compose 1.0.0\n",
              "clickhouse/config.xml": "<old/>\n",
              "clickhouse/init.sql": "-- old\n"}


def read(repo, rel):
    with open(os.path.join(repo, rel)) as fh:
        return fh.read()


class Killed(BaseException):
    """The process running the update dies (OOM kill, restart, lost SSH session)."""


class Docker:
    """A fake docker/cosign CLI recording every call."""

    def __init__(self, target="1.1.0", cosign_rc=0, pull_digest_override=None,
                 running_data="/opt/nodeglow/data", deploy_files=None, migrate_rc=0,
                 health=None, ch_running=None, ch_target=CH_OLD, ch_fail=(),
                 ch_pull_fail=(), ch_kill_at=None, ch_recreated_at_stop=False,
                 ch_data=None, ch_volumes=(), ch_guarded=False):
        self.calls = []
        # The data was last opened by 24.8 (no 26.3 or newer has opened it):
        # the guard of the compose file keeps 26.8 or newer from starting on
        # it. A step server of 26.3 or newer opens it.
        self.ch_guarded = ch_guarded
        # Where the compose file keeps ClickHouse's data (None: not listed)
        # and the docker volumes that exist.
        self.ch_data = ch_data
        self.ch_volumes = set(ch_volumes)
        # ClickHouse: the image the container runs (None: no container), the
        # image the new compose file names, versions that fail to start on the
        # data and images that cannot be pulled.
        self.ch_running = ch_running
        self.ch_target = ch_target
        self.ch_fail = set(ch_fail)
        self.ch_pull_fail = set(ch_pull_fail)
        self.ch_steps = {}  # throwaway step container name -> image
        self.ch_left = {}  # step containers that exist (not removed) -> label
        self.ch_stopped = False
        self.ch_start_fail = set()  # containers `docker start` fails for
        # The id of the real container. With ch_recreated_at_stop a parallel
        # `docker compose up -d` replaces it just before the walk stops it: the
        # stop fails and the new container already runs the compose image.
        self.ch_id = "ch1"
        self.ch_recreated_at_stop = ch_recreated_at_stop
        # The updater (or host) is killed when this image is started as a
        # step: no further command runs, not even the cleanup in `finally`.
        self.ch_kill_at = ch_kill_at
        self.killed = False
        # Health a container reports, by the version it was started at.
        self.health = health or {}
        self.running_version = "1.0.0"
        self.deploy_files = NEW_DEPLOY if deploy_files is None else deploy_files
        self.migrate_rc = migrate_rc
        self.target = target
        self.cosign_rc = cosign_rc
        self.pull_digest_override = pull_digest_override
        self.running_data = running_data
        # .env of the installation, read like compose does when the shell
        # environment does not set the backend image.
        self.env_file = None
        self.running_backend = None

    def _version_from(self, argv):
        for a in argv:
            if a.startswith("NODEGLOW_VERSION="):
                return a.split("=", 1)[1]
        return "1.0.0"

    def _backend_from(self, argv):
        for a in argv:
            if a.startswith("NODEGLOW_BACKEND_IMAGE="):
                return a.split("=", 1)[1]
        if self.env_file:
            return iu.read_env_value(self.env_file, "NODEGLOW_BACKEND_IMAGE") or "nodeglow-backend"
        return "nodeglow-backend"

    def _clickhouse(self, argv):
        """Answers for the ClickHouse commands; None when argv is not one."""
        if "compose" in argv and argv[-4:] == ["ps", "-a", "-q", "clickhouse"]:
            return CmdResult(0, f"{self.ch_id}\n" if self.ch_running else "", "")
        if "compose" in argv and argv[-2:] == ["-q", "clickhouse"]:
            return CmdResult(0, f"{self.ch_id}\n" if self.ch_running else "", "")
        if "compose" in argv and "up" in argv and argv[-1] == "clickhouse":
            self.ch_running = self._compose_clickhouse_image() or self.ch_target
            self.ch_stopped = False
            return CmdResult(0, "", "")
        if argv[:2] == ["docker", "pull"]:
            if argv[2] in self.ch_pull_fail:
                return CmdResult(1, "", "connection refused")
            return CmdResult(0, "", "")
        if argv[:2] == ["docker", "stop"]:
            if argv[-1] == "ch1" and self.ch_recreated_at_stop:
                self.ch_id = "ch2"
                self.ch_running = self._compose_clickhouse_image() or self.ch_target
                self.ch_stopped = False
                return CmdResult(1, "", "Error response from daemon: No such container: ch1")
            if argv[-1] == self.ch_id:
                self.ch_stopped = True
            return CmdResult(0, "", "")
        if argv[:2] == ["docker", "start"]:
            if argv[-1] in self.ch_start_fail:
                return CmdResult(1, "", "Cannot connect to the Docker daemon")
            if argv[-1] == self.ch_id:
                self.ch_stopped = False
            return CmdResult(0, "", "")
        if argv[:2] == ["docker", "run"] and "--entrypoint" in argv and "--volumes-from" in argv:
            # The probe of the data directory.
            return CmdResult(iu._PROBE_OLD if self.ch_guarded else iu._PROBE_NEW, "", "")
        if argv[:2] == ["docker", "run"] and "--volumes-from" in argv:
            if (iu.clickhouse_image_version(argv[-1]) or (0, 0)) >= (26, 3):
                self.ch_guarded = False
            name = argv[argv.index("--name") + 1]
            self.ch_steps[name] = argv[-1]
            self.ch_left[name] = argv[argv.index("--label") + 1]
            if argv[-1] == self.ch_kill_at:
                self.killed = True
                raise Killed(argv[-1])
            return CmdResult(0, "step1", "")
        if argv[:4] == ["docker", "ps", "-a", "-q"] and "--filter" in argv:
            label = argv[argv.index("--filter") + 1].removeprefix("label=")
            return CmdResult(0, "".join(f"{n}\n" for n, lab in sorted(self.ch_left.items())
                                        if lab == label), "")
        if argv[:3] == ["docker", "rm", "-f"] and argv[3] in self.ch_steps:
            self.ch_left.pop(argv[3], None)
            return CmdResult(0, "", "")
        if argv[:2] == ["docker", "exec"] and "clickhouse-client" in argv:
            name = argv[2]
            image = (self.ch_running if name == self.ch_id and not self.ch_stopped
                     else self.ch_steps.get(name))
            if not image or image in self.ch_fail:
                return CmdResult(1, "", "Connection refused")
            if name == self.ch_id and self.ch_guarded \
                    and (iu.clickhouse_image_version(image) or (0, 0)) >= (26, 8):
                return CmdResult(1, "", "Connection refused")
            tag = image.rsplit(":", 1)[1].split("-")[0]
            return CmdResult(0, f"{tag}.2.1\n", "")
        if argv[:4] == ["docker", "inspect", "-f", "{{.Config.Image}}"]:
            return CmdResult(0, self.ch_running or "", "")
        if argv[:4] == ["docker", "inspect", "-f", "{{.State.Status}}"]:
            image = self.ch_steps.get(argv[-1])
            return CmdResult(0, "exited" if image in self.ch_fail else "running", "")
        if argv[:3] == ["docker", "volume", "inspect"]:
            if argv[-1] in self.ch_volumes:
                return CmdResult(0, f"{argv[-1]}\n", "")
            return CmdResult(1, "", f"Error response from daemon: get {argv[-1]}: no such volume")
        if argv[:2] == ["docker", "logs"]:
            return CmdResult(0, "", "Code: 999. DB::Exception: cannot load metadata")
        return None

    # Set by the tests that look at the compose file: a compose up of
    # ClickHouse starts the image that file names.
    compose_path = None

    def _compose_clickhouse_image(self):
        if not self.compose_path:
            return None
        with open(self.compose_path) as fh:
            m = re.search(r"image:\s*(\S*clickhouse-server\S*)", fh.read())
        return m[1] if m else None

    def __call__(self, argv, timeout=60, cwd=None):
        if self.killed:
            raise Killed(argv)
        self.calls.append(argv)
        ch = self._clickhouse(argv)
        if ch is not None:
            return ch
        if "compose" in argv and "up" in argv:
            self.running_version = self._version_from(argv)
            self.running_backend = self._backend_from(argv)
        if argv[:3] == ["docker", "inspect", "--format"] and ".State.Health" in argv[3]:
            return CmdResult(0, self.health.get(self.running_version, "healthy"), "")
        if "config" in argv and "json" in argv:
            return CmdResult(0, compose_config(self._version_from(argv),
                                               clickhouse=self.ch_target,
                                               backend=self._backend_from(argv),
                                               ch_data=self.ch_data), "")
        if argv[:3] == ["docker", "inspect", "-f"] and argv[3] == "{{.State.Running}}":
            return CmdResult(0, "true", "")
        if argv[:3] == ["docker", "inspect", "-f"] and argv[3] == "{{json .Mounts}}":
            return CmdResult(0, json.dumps([{"Type": "bind", "Source": self.running_data,
                                             "Destination": "/data"}]), "")
        if argv[0] == "cosign":
            image = argv[2]
            repo = image.rsplit("/", 1)[1].split(":")[0]
            if self.cosign_rc:
                return CmdResult(self.cosign_rc, "", "no matching signatures")
            out = [{"critical": {"image": {"docker-manifest-digest": DIGESTS[ALIASES.get(repo, repo)]}}}]
            return CmdResult(0, json.dumps(out), "")
        if argv[:3] == ["docker", "image", "inspect"]:
            image = argv[-1]
            name = image.rsplit(":", 1)[0]
            repo = name.rsplit("/", 1)[1]
            digest = self.pull_digest_override or DIGESTS[ALIASES.get(repo, repo)]
            return CmdResult(0, json.dumps([f"{name}@{digest}"]), "")
        if argv[:2] == ["docker", "run"]:
            return CmdResult(0, "abc123", "")
        if argv[:2] in (["docker", "create"], ["docker", "rm"]):
            return CmdResult(0, "cid", "")
        if argv[:2] == ["docker", "cp"]:
            if self.deploy_files:
                dest = argv[3]
                for rel, content in self.deploy_files.items():
                    path = os.path.join(dest, rel)
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "w") as fh:
                        fh.write(content)
            return CmdResult(0, "", "")
        if self.migrate_rc and "migrate.py" in argv:
            return CmdResult(self.migrate_rc, "", "relation already exists")
        if "docker" in argv and "compose" in argv:
            return CmdResult(0, "ok", "")
        raise AssertionError(f"unexpected command: {argv}")


def make_ctx(tmp_path, run_cmd, **over):
    repo = str(tmp_path / "install")
    if not os.path.exists(os.path.join(repo, ".env")):
        write_env(repo)
    for rel, content in OLD_DEPLOY.items():
        os.makedirs(os.path.dirname(os.path.join(repo, rel)), exist_ok=True)
        with open(os.path.join(repo, rel), "w") as fh:
            fh.write(content)
    defaults = dict(
        run_cmd=run_cmd,
        run_dump=lambda argv, dest, timeout=1800: (open(dest, "wb").close() or DumpResult(0, 10, "")),
        now=lambda: "2026-10-10T12:00:00",
        disk_free=lambda p: 50 * 1024**3,
        path_exists=lambda p: True,
        log=lambda m: None,
        repo_path=repo,
        compose_file=os.path.join(repo, "docker-compose.yml"),
        compose_project="nodeglow",
        backup_dir=str(tmp_path / "backups"),
        backup_retention=5,
        db_container="nodeglow-db-1",
        db_user="nodeglow",
        db_name="nodeglow",
        state_path=str(tmp_path / "state.json"),
        run_id="2026-10-10T12-00-00",
        project_dir="/opt/nodeglow",
    )
    defaults.update(over)
    os.makedirs(defaults["backup_dir"], exist_ok=True)
    return Ctx(**defaults)


def steps(rels=None, conf=None, cosign=True):
    rels = rels if rels is not None else releases("v1.0.0", "v1.1.0", "v1.0.1")
    conf = conf or cfg()
    return iu.image_steps(fetch_json=lambda url: rels, cfg_fn=lambda: conf,
                          which=lambda name: "/usr/local/bin/cosign" if cosign else None)


# ── Versions ─────────────────────────────────────────────────────────────────

def test_semver_ordering_puts_release_above_its_prereleases():
    ordered = sorted(["1.10.0", "1.2.0", "1.2.0-rc.1", "1.2.0-rc.10", "1.2.0-rc.2", "v0.9.9"],
                     key=iu.semver_key)
    assert ordered == ["v0.9.9", "1.2.0-rc.1", "1.2.0-rc.2", "1.2.0-rc.10", "1.2.0", "1.10.0"]


def test_semver_rejects_garbage():
    assert iu.parse_semver("main") is None
    with pytest.raises(ValueError):
        iu.semver_key("latest")


def test_newer_releases_skips_drafts_prereleases_and_older():
    rels = releases("v0.9.0", "v1.0.0", "v1.1.0", "v1.2.0-rc.1", "v1.3.0", "nightly",
                    prerelease=("v1.2.0-rc.1",), draft=("v1.3.0",))
    found = iu.newer_releases(rels, "1.0.0", allow_prerelease=False)
    assert [r["version"] for r in found] == ["1.1.0"]


def test_newer_releases_treats_suffix_as_prerelease_even_without_flag():
    found = iu.newer_releases(releases("v1.1.0-beta.1"), "1.0.0", allow_prerelease=False)
    assert found == []
    found = iu.newer_releases(releases("v1.1.0-beta.1"), "1.0.0", allow_prerelease=True)
    assert [r["version"] for r in found] == ["1.1.0-beta.1"]


def test_newer_releases_never_downgrades():
    assert iu.newer_releases(releases("v1.0.0", "v0.5.0"), "1.0.0", False) == []


# ── .env handling ────────────────────────────────────────────────────────────

def test_env_roundtrip_keeps_other_lines_and_dedupes(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# comment\nA=1\nNODEGLOW_VERSION=1.0.0\nB='two'\nNODEGLOW_VERSION=0.9\n")
    assert iu.read_env_value(str(path), "NODEGLOW_VERSION") == "0.9"
    assert iu.read_env_value(str(path), "B") == "two"
    iu.write_env_value(str(path), "NODEGLOW_VERSION", "1.1.0")
    assert path.read_text() == "# comment\nA=1\nNODEGLOW_VERSION=1.1.0\nB='two'\n"


def test_env_write_appends_missing_key(tmp_path):
    path = tmp_path / ".env"
    path.write_text("A=1")
    iu.write_env_value(str(path), "NODEGLOW_VERSION", "2.0.0")
    assert path.read_text() == "A=1\nNODEGLOW_VERSION=2.0.0\n"


# ── /check ───────────────────────────────────────────────────────────────────

def test_check_reports_newer_releases_in_backend_shape(tmp_path):
    write_env(str(tmp_path))
    result = iu.check_for_updates(str(tmp_path), cfg(),
                                  fetch_json=lambda url: releases("v1.0.0", "v1.0.1", "v1.1.0"))
    assert result["update_available"] is True
    assert result["commits_behind"] == 2
    assert result["latest_version"] == "1.1.0"
    assert [c["hash"] for c in result["changelog"]] == ["v1.1.0", "v1.0.1"]


def test_check_disabled_for_air_gapped(tmp_path):
    write_env(str(tmp_path))
    result = iu.check_for_updates(str(tmp_path), cfg(releases_url=""),
                                  fetch_json=lambda url: pytest.fail("must not fetch"))
    assert result["update_available"] is False
    assert "offline bundle" in result["error"]


def test_check_survives_network_errors(tmp_path):
    write_env(str(tmp_path))

    def boom(url):
        raise OSError("name resolution failed")

    result = iu.check_for_updates(str(tmp_path), cfg(), fetch_json=boom)
    assert result["update_available"] is False
    assert "name resolution failed" in result["error"]


def test_check_requires_pinned_version(tmp_path):
    write_env(str(tmp_path), version="latest")
    result = iu.check_for_updates(str(tmp_path), cfg(), fetch_json=lambda url: [])
    assert "not a release version" in result["error"]


def test_settings_from_environment(monkeypatch):
    monkeypatch.setenv("NODEGLOW_RELEASES_URL", "off")
    monkeypatch.setenv("NODEGLOW_VERIFY_SIGNATURES", "0")
    monkeypatch.setenv("NODEGLOW_UPDATE_CHANNEL", "prerelease")
    s = iu.settings()
    assert s["releases_url"] == "" and s["verify"] is False and s["allow_prerelease"] is True
    monkeypatch.delenv("NODEGLOW_RELEASES_URL")
    monkeypatch.delenv("NODEGLOW_VERIFY_SIGNATURES")
    s = iu.settings()
    assert s["releases_url"] == iu.DEFAULT_RELEASES_URL and s["verify"] is True


# ── Full run ─────────────────────────────────────────────────────────────────

def test_full_image_update_run(tmp_path):
    docker = Docker()
    ctx = make_ctx(tmp_path, docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "done", state.error
    assert [s.name for s in state.steps] == iu.IMAGE_STEP_NAMES
    # .env pinned to the new version, old one kept
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.1.0"
    assert os.path.exists(os.path.join(ctx.repo_path, ".env.bak-2026-10-10T12-00-00"))
    # the release's own deploy files replaced the old ones, old ones kept
    for rel, content in NEW_DEPLOY.items():
        assert read(ctx.repo_path, rel) == content
        assert read(ctx.repo_path, rel + ".bak-2026-10-10T12-00-00") == OLD_DEPLOY[rel]
    assert not os.path.exists(os.path.join(ctx.repo_path, iu.STAGING_DIRNAME))
    # the staging container is always removed
    assert any(c[:3] == ["docker", "rm", "-f"] for c in docker.calls)
    # every Nodeglow image was verified with the release workflow identity
    cosign = [c for c in docker.calls if c[0] == "cosign"]
    assert {c[2] for c in cosign} == {f"{REG}/nodeglow-backend:1.1.0",
                                      f"{REG}/nodeglow-frontend:1.1.0",
                                      f"{REG}/nodeglow-updater:1.1.0"}
    assert all(iu.DEFAULT_CERT_IDENTITY_RE in c for c in cosign)
    # pull, migrate and restart all ran at the new version
    for verb in ("pull", "run", "up"):
        call = next(c for c in docker.calls if "compose" in c and verb in c and c[0] == "env")
        assert "NODEGLOW_VERSION=1.1.0" in call
    # nothing was built
    assert not any("build" in c for c in docker.calls)
    # the updater hands off to a helper from the new image
    run = next(c for c in docker.calls if c[:2] == ["docker", "run"])
    assert f"{REG}/nodeglow-updater:1.1.0" in run
    assert state.by_name("resolve").detail == "1.0.0 → 1.1.0"


def test_verification_failure_stops_before_backup_and_changes_nothing(tmp_path):
    docker = Docker(cosign_rc=1)
    ctx = make_ctx(tmp_path, docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert state.by_name("verify").status == "failed"
    assert state.by_name("backup").status == "pending"
    assert "signature verification failed" in state.error
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    assert not any("pull" in c for c in docker.calls)


def test_missing_cosign_fails_closed(tmp_path):
    ctx = make_ctx(tmp_path, Docker())
    state = run_update(ctx, steps=steps(cosign=False))
    assert state.status == "failed"
    assert "cosign not found" in state.error


def test_verification_can_be_disabled_explicitly(tmp_path):
    docker = Docker()
    ctx = make_ctx(tmp_path, docker)
    state = run_update(ctx, steps=steps(conf=cfg(verify=False), cosign=False))
    assert state.status == "done", state.error
    assert state.by_name("verify").detail == "signature verification DISABLED"
    assert not any(c[0] == "cosign" for c in docker.calls)


def test_digest_mismatch_after_pull_fails_before_migrate(tmp_path):
    docker = Docker(pull_digest_override="sha256:" + "0" * 64)
    ctx = make_ctx(tmp_path, docker)
    state = run_update(ctx, steps=steps())
    assert state.status == "failed"
    assert state.by_name("pull").status == "failed"
    assert state.by_name("migrate").status == "pending"
    assert "does not match the verified digest" in state.error
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"


class MultiArchDocker(Docker):
    """Release images are manifest lists (linux/amd64 + linux/arm64).

    The tag points at the list; release.yml signs the list digest
    (``cosign sign --recursive``), so ``cosign verify <tag>`` reports the list
    digest, possibly once per signature (a re-run signs again). A pull by tag
    records that same list digest in RepoDigests, not the platform manifest.
    """

    PLATFORM_DIGEST = "sha256:" + "9" * 64

    def __call__(self, argv, timeout=60, cwd=None):
        if argv[0] == "cosign" and not self.cosign_rc:
            self.calls.append(argv)
            repo = argv[2].rsplit("/", 1)[1].split(":")[0]
            sig = {"critical": {"image": {"docker-manifest-digest": DIGESTS[repo]}}}
            return CmdResult(0, json.dumps([sig, sig]), "")
        return super().__call__(argv, timeout, cwd)


def test_multi_arch_manifest_list_digest_is_verified_and_pinned(tmp_path):
    docker = MultiArchDocker()
    ctx = make_ctx(tmp_path, docker)
    state = run_update(ctx, steps=steps())
    assert state.status == "done", state.error
    assert ctx.plan["digests"] == {f"{REG}/{repo}:1.1.0": digest for repo, digest in DIGESTS.items()}


def test_platform_manifest_digest_does_not_satisfy_the_list_signature(tmp_path):
    # Only the list digest the tag pointed to at verify time counts.
    docker = MultiArchDocker(pull_digest_override=MultiArchDocker.PLATFORM_DIGEST)
    ctx = make_ctx(tmp_path, docker)
    state = run_update(ctx, steps=steps())
    assert state.status == "failed"
    assert state.by_name("pull").status == "failed"
    assert "does not match the verified digest" in state.error


def test_updater_image_without_deploy_files_is_refused(tmp_path):
    ctx = make_ctx(tmp_path, Docker(deploy_files={}))
    state = run_update(ctx, steps=steps())
    assert state.status == "failed"
    assert state.by_name("stage").status == "failed"
    assert "carries no deploy files" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == OLD_DEPLOY["docker-compose.yml"]


def test_failed_migration_restores_compose_file_and_version(tmp_path):
    docker = Docker(migrate_rc=1)
    ctx = make_ctx(tmp_path, docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert state.by_name("migrate").status == "failed"
    assert state.by_name("restart").status == "pending"
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    for rel, content in OLD_DEPLOY.items():
        assert read(ctx.repo_path, rel) == content
    assert not any(c[0] == "env" and "up" in c for c in docker.calls)


def test_install_reverts_when_new_compose_moves_data(tmp_path):
    class Moving(Docker):
        def __call__(self, argv, timeout=60, cwd=None):
            if "config" in argv and "json" in argv and "NODEGLOW_VERSION=1.1.0" in argv:
                return CmdResult(0, compose_config("1.1.0", data="/elsewhere/data"), "")
            return super().__call__(argv, timeout, cwd)

    ctx = make_ctx(tmp_path, Moving())
    state = run_update(ctx, steps=steps())
    assert state.status == "failed"
    assert state.by_name("install").status == "failed"
    assert read(ctx.repo_path, "docker-compose.yml") == OLD_DEPLOY["docker-compose.yml"]
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"


def test_no_newer_release_stops_in_resolve(tmp_path):
    ctx = make_ctx(tmp_path, Docker())
    state = run_update(ctx, steps=steps(rels=releases("v1.0.0", "v0.9.0")))
    assert state.status == "failed"
    assert state.by_name("resolve").status == "failed"
    assert "nothing to do" in state.error


def test_preflight_refuses_unpinned_version(tmp_path):
    write_env(str(tmp_path / "install"), version="")
    ctx = make_ctx(tmp_path, Docker())
    with pytest.raises(StepError, match="not a release version"):
        iu.step_image_preflight(ctx)


def test_preflight_refuses_moving_data_dir(tmp_path):
    ctx = make_ctx(tmp_path, Docker(running_data="/srv/elsewhere/data"))
    with pytest.raises(StepError, match="Refusing to update"):
        iu.step_image_preflight(ctx)


def test_resolve_rejects_compose_without_version_tag(tmp_path):
    class Fixed(Docker):
        def __call__(self, argv, timeout=60, cwd=None):
            if "config" in argv and "json" in argv:
                return CmdResult(0, compose_config("latest"), "")
            return super().__call__(argv, timeout, cwd)

    ctx = make_ctx(tmp_path, Fixed())
    ctx.plan["current"] = "1.0.0"
    resolve = iu.make_step_resolve(fetch_json=lambda url: releases("v1.1.0"), cfg_fn=cfg)
    with pytest.raises(StepError, match="is not tagged with 1.1.0"):
        resolve(ctx)


def test_handoff_without_host_dir_asks_for_manual_step(tmp_path):
    ctx = make_ctx(tmp_path, Docker(), project_dir="")
    ctx.plan["images"] = {"updater": f"{REG}/nodeglow-updater:1.1.0"}
    assert "docker compose up -d --no-deps --force-recreate updater" in iu.step_handoff(ctx)


def test_handoff_failure_is_not_fatal(tmp_path):
    def run_cmd(argv, timeout=60, cwd=None):
        return CmdResult(125, "", "Conflict. The container name is already in use")

    ctx = make_ctx(tmp_path, run_cmd)
    ctx.plan["images"] = {"updater": f"{REG}/nodeglow-updater:1.1.0"}
    assert "updater not recreated" in iu.step_handoff(ctx)


def test_verified_digest_parsing():
    assert iu._verified_digest(json.dumps([{"critical": {"image": {
        "docker-manifest-digest": DIGEST_B}}}])) == DIGEST_B
    assert iu._verified_digest("garbage " + DIGEST_F) == DIGEST_F
    assert iu._verified_digest("nothing") == ""


# ── Health wait and rollback ─────────────────────────────────────────────────

def test_a_release_that_does_not_come_up_is_rolled_back(tmp_path):
    """"compose up" returning 0 is not a successful update.

    A release that crashes on start used to leave the instance down with the
    run marked done. Now the previous compose file, .env and version are put
    back and the previous version is started again.
    """
    docker = Docker(health={"1.1.0": "unhealthy"})
    ctx = make_ctx(tmp_path, docker, sleep=lambda seconds: None)
    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert state.by_name("restart").status == "ok"
    assert state.by_name("health").status == "failed"
    assert state.by_name("handoff").status == "pending"
    assert "Rolled back to 1.0.0, which is running again" in state.error
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    for rel, content in OLD_DEPLOY.items():
        assert read(ctx.repo_path, rel) == content
    ups = [c for c in docker.calls if "compose" in c and "up" in c]
    assert "NODEGLOW_VERSION=1.1.0" in ups[0]
    assert "NODEGLOW_VERSION=1.0.0" in ups[-1], "the previous version must be started explicitly"
    assert docker.running_version == "1.0.0"


def test_a_failed_rollback_says_the_instance_is_down(tmp_path):
    docker = Docker(health={"1.1.0": "unhealthy", "1.0.0": "restarting"})
    ctx = make_ctx(tmp_path, docker, sleep=lambda seconds: None)
    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "Rolling back to 1.0.0 failed as well" in state.error
    assert "restore the pre-update database dump" in state.error


def test_a_healthy_release_passes_the_health_step(tmp_path):
    docker = Docker()
    ctx = make_ctx(tmp_path, docker, sleep=lambda seconds: None)
    state = run_update(ctx, steps=steps())
    assert state.status == "done", state.error
    assert "healthy" in state.by_name("health").detail


# ── ClickHouse versions ──────────────────────────────────────────────────────

CH = "clickhouse/clickhouse-server"


def ch_compose(image):
    return ("services:\n  clickhouse:\n"
            f"    image: {image}\n    container_name: nodeglow-ch\n")


def ch_ctx(tmp_path, docker, old_image=CH_OLD, new_image=CH_NEW):
    """An installation whose compose file pins ``old_image``; the release pins ``new_image``."""
    docker.deploy_files = {**NEW_DEPLOY, "docker-compose.yml": ch_compose(new_image)}
    ctx = make_ctx(tmp_path, docker, sleep=lambda seconds: None)
    with open(ctx.compose_file, "w") as fh:
        fh.write(ch_compose(old_image))
    docker.compose_path = ctx.compose_file
    return ctx


def test_clickhouse_versions_from_image_tags():
    assert iu.clickhouse_image_version(CH_NEW) == (26, 8)
    assert iu.clickhouse_image_version(f"{CH}:24.8") == (24, 8)
    assert iu.clickhouse_image_version(f"{CH}:latest") is None
    assert iu.clickhouse_image_at(CH_NEW, (25, 3)) == f"{CH}:25.3-alpine"
    assert iu.clickhouse_image_at(f"{CH}:26.8.3.1-alpine", (25, 3)) == f"{CH}:25.3-alpine"
    assert iu.clickhouse_image_at(f"{CH}:26.8.3.1", (25, 3)) == f"{CH}:25.3"
    assert iu.clickhouse_lts_between((24, 8), (26, 8)) == [(25, 3), (25, 8), (26, 3)]
    assert iu.clickhouse_lts_between((26, 3), (26, 8)) == []


def test_clickhouse_is_moved_one_lts_at_a_time(tmp_path):
    """24.8 data must be opened by 25.3, 25.8 and 26.3 before 26.8 starts on it."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "done", state.error
    assert state.by_name("clickhouse").detail == "ClickHouse 24.8 → 25.3 → 25.8 → 26.3 → 26.8"
    started = [c[-1] for c in docker.calls if c[:2] == ["docker", "run"] and "--volumes-from" in c]
    assert started == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert all(c[c.index("--volumes-from") + 1] == "ch1"
               for c in docker.calls if "--volumes-from" in c)
    # every image is pulled before ClickHouse is stopped
    pulls = [i for i, c in enumerate(docker.calls) if c[:2] == ["docker", "pull"]]
    stop = docker.calls.index(["docker", "stop", "-t", "120", "ch1"])
    assert len(pulls) == 4 and max(pulls) < stop
    assert docker.ch_running == CH_NEW
    # ClickHouse is on the new version before the Nodeglow containers restart
    names = [s.name for s in state.steps]
    assert names.index("clickhouse") < names.index("restart")


def test_clickhouse_unchanged_is_left_alone(tmp_path):
    docker = Docker(ch_running=CH_NEW, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker, old_image=CH_NEW)
    state = run_update(ctx, steps=steps())
    assert state.status == "done", state.error
    assert state.by_name("clickhouse").detail == "ClickHouse 26.8 unchanged"
    assert not any(c[:2] in (["docker", "pull"], ["docker", "stop"]) for c in docker.calls)


def test_clickhouse_downgrade_is_refused_and_nothing_changes(tmp_path):
    """A checkout on 26.8 moved to a release that still pins 24.8."""
    docker = Docker(ch_running=CH_NEW, ch_target=CH_OLD)
    ctx = ch_ctx(tmp_path, docker, old_image=CH_NEW, new_image=CH_OLD)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert state.by_name("clickhouse").status == "failed"
    assert "cannot go back to an older version" in state.error
    assert "last opened by 26.8" in state.error
    # migrate ran before this step: the error must not claim nothing changed
    assert "nothing was changed" not in state.error
    assert "the database stays at the new schema" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_NEW)
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    assert not any(c[:2] == ["docker", "stop"] for c in docker.calls)
    assert not any("compose" in c and "up" in c for c in docker.calls)


def test_clickhouse_image_that_cannot_be_pulled_stops_before_anything_stops(tmp_path):
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW, ch_pull_fail={f"{CH}:25.8-alpine"})
    ctx = ch_ctx(tmp_path, docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert f"could not pull {CH}:25.8-alpine" in state.error
    assert "docker load" in state.error
    assert not any(c[:2] == ["docker", "stop"] for c in docker.calls)
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)
    assert docker.ch_running == CH_OLD


def test_failed_clickhouse_step_holds_the_version_it_started(tmp_path):
    """25.8 crashes after it was started: it may have changed the data already.

    Nothing older than 25.8 may run on the data again, not even 25.3, which
    opened it fine.
    """
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW, ch_fail={f"{CH}:25.8-alpine"})
    ctx = ch_ctx(tmp_path, docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert state.by_name("clickhouse").status == "failed"
    assert "ClickHouse 25.8 did not come up on the data" in state.error
    assert "cannot load metadata" in state.error
    assert f"ClickHouse is starting on {CH}:25.8-alpine" in state.error
    assert "the previous release files are back" in state.error
    # previous release files are back, with ClickHouse pinned to the version started
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(f"{CH}:25.8-alpine")
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    assert docker.ch_running == f"{CH}:25.8-alpine"
    # the record names it, so the next run starts 25.8 again, not 26.3
    assert read(ctx.repo_path, iu.CLICKHOUSE_MARKER) == "25.8\n"
    # the throwaway step containers are removed
    assert ["docker", "rm", "-f", "nodeglow-clickhouse-step-25.8"] in docker.calls
    assert state.by_name("restart").status == "pending"


def test_missing_clickhouse_container_with_kept_data_refuses_the_update(tmp_path):
    """`docker compose down` keeps the volume: 26.8 must not start on 24.8's data."""
    docker = Docker(ch_running=None, ch_target=CH_NEW, ch_data="chdata",
                    ch_volumes={"nodeglow_chdata"})
    ctx = ch_ctx(tmp_path, docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert state.by_name("clickhouse").status == "failed"
    assert "no ClickHouse container, but its data is kept (volume nodeglow_chdata)" in state.error
    assert "docker compose up -d --no-deps clickhouse" in state.error
    assert iu.MIGRATED_ONLY in state.error
    # the previous release files are back: their compose file names 24.8
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    assert docker.ch_running is None
    assert not any("up" in c and c[-1] == "clickhouse" for c in docker.calls)
    assert state.by_name("restart").status == "pending"


def test_missing_clickhouse_container_with_a_record_names_the_recorded_version(tmp_path):
    docker = Docker(ch_running=None, ch_target=CH_NEW, ch_data="chdata",
                    ch_volumes={"nodeglow_chdata"})
    ctx = ch_ctx(tmp_path, docker, old_image=f"{CH}:25.8-alpine")
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("25.8\n")

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert f"set the clickhouse image in docker-compose.yml to {CH}:25.8-alpine first" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(f"{CH}:25.8-alpine")
    assert read(ctx.repo_path, iu.CLICKHOUSE_MARKER) == "25.8\n"


def test_missing_clickhouse_container_with_a_newer_record_refuses_a_downgrade(tmp_path):
    docker = Docker(ch_running=None, ch_target=CH_OLD, ch_data="chdata",
                    ch_volumes={"nodeglow_chdata"})
    ctx = ch_ctx(tmp_path, docker, old_image=CH_NEW, new_image=CH_OLD)
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("26.8\n")

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "cannot go back to an older version" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_NEW)


def test_missing_clickhouse_container_with_data_on_a_host_path_refuses_the_update(tmp_path):
    docker = Docker(ch_running=None, ch_target=CH_NEW, ch_data="/srv/clickhouse")
    ctx = ch_ctx(tmp_path, docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "its data is kept (host path /srv/clickhouse)" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)


@pytest.mark.parametrize("marker", [None, "26.8\n"])
def test_missing_clickhouse_container_without_old_data_starts_the_target(tmp_path, marker):
    """No volume yet (fresh), or the walk already started the target: nothing to protect."""
    docker = Docker(ch_running=None, ch_target=CH_NEW, ch_data="chdata",
                    ch_volumes=() if marker is None else {"nodeglow_chdata"})
    ctx = ch_ctx(tmp_path, docker)
    if marker:
        with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
            fh.write(marker)

    state = run_update(ctx, steps=steps())

    assert state.status == "done", state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_NEW)


def test_missing_clickhouse_container_volume_check_timeout_refuses_the_update(tmp_path):
    docker = Docker(ch_running=None, ch_target=CH_NEW, ch_data="chdata",
                    ch_volumes={"nodeglow_chdata"})
    times_out(docker, lambda argv: argv[:3] == ["docker", "volume", "inspect"])
    ctx = ch_ctx(tmp_path, docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "cannot be inspected" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)


def times_out(docker, match):
    """Commands ``match(argv)`` selects raise TimeoutExpired, like ``subprocess.run``."""
    plain = docker._clickhouse

    def hung(argv):
        if match(argv):
            raise subprocess.TimeoutExpired(argv, 30)
        return plain(argv)

    docker._clickhouse = hung


def test_a_step_server_that_never_answers_in_time_holds_the_version_it_started(tmp_path):
    """`docker exec` into 25.8 times out on every poll (a busy host).

    The timeout is a failure like any other: the previous release files come
    back, pinned to 25.8, and ClickHouse runs on it again.
    """
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)
    step = "nodeglow-clickhouse-step-25.8"
    times_out(docker, lambda argv: argv[:3] == ["docker", "exec", step])

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert state.by_name("clickhouse").status == "failed"
    assert "ClickHouse 25.8 did not come up on the data" in state.error
    assert f"ClickHouse is starting on {CH}:25.8-alpine" in state.error
    assert "the previous release files are back" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(f"{CH}:25.8-alpine")
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    assert docker.ch_running == f"{CH}:25.8-alpine" and not docker.ch_stopped
    assert read(ctx.repo_path, iu.CLICKHOUSE_MARKER) == "25.8\n"
    assert step not in docker.ch_left


def test_a_step_start_that_times_out_holds_the_version_it_started(tmp_path):
    """`docker run` of 25.8 times out: it may have started anyway."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)
    plain = docker._clickhouse

    def hung(argv):
        result = plain(argv)
        if argv[:2] == ["docker", "run"] and argv[-1] == f"{CH}:25.8-alpine":
            raise subprocess.TimeoutExpired(argv, 120)
        return result

    docker._clickhouse = hung

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "could not start ClickHouse 25.8" in state.error
    assert "timed out" in state.error
    assert f"ClickHouse is starting on {CH}:25.8-alpine" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(f"{CH}:25.8-alpine")
    assert docker.ch_running == f"{CH}:25.8-alpine" and not docker.ch_stopped
    # the step container that may have started is removed before the real one starts
    assert "nodeglow-clickhouse-step-25.8" not in docker.ch_left
    rm = docker.calls.index(["docker", "rm", "-f", "nodeglow-clickhouse-step-25.8"],
                            docker.calls.index(next(c for c in docker.calls
                                                    if c[:2] == ["docker", "run"]
                                                    and c[-1] == f"{CH}:25.8-alpine")))
    up = max(i for i, c in enumerate(docker.calls) if "compose" in c and "up" in c)
    assert rm < up


def test_a_stop_that_times_out_leaves_clickhouse_as_it_was(tmp_path):
    """Before the first start a timeout is refused like any other failure."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)
    times_out(docker, lambda argv: argv == ["docker", "stop", "-t", "120", "ch1"])

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "could not stop ClickHouse" in state.error and "timed out" in state.error
    assert iu.MIGRATED_ONLY in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    assert not any("--volumes-from" in c for c in docker.calls)
    assert not os.path.exists(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER))


def stop_times_out_after_stopping(docker):
    """`docker stop ch1` times out on the CLI side, but the daemon stops it anyway."""
    plain = docker._clickhouse

    def late(argv):
        if argv == ["docker", "stop", "-t", "120", "ch1"]:
            docker.ch_stopped = True
            raise subprocess.TimeoutExpired(argv, 180)
        return plain(argv)

    docker._clickhouse = late


def test_a_stop_that_times_out_but_stopped_clickhouse_starts_it_again(tmp_path):
    """`unless-stopped` keeps a container stopped on purpose down: start it again."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)
    stop_times_out_after_stopping(docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "could not stop ClickHouse" in state.error
    assert "ClickHouse was started again on the same container" in state.error
    assert iu.MIGRATED_ONLY in state.error
    assert ["docker", "start", "ch1"] in docker.calls
    assert docker.ch_running == CH_OLD and not docker.ch_stopped
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)
    assert not any("--volumes-from" in c for c in docker.calls)


def test_a_stop_failure_that_cannot_start_clickhouse_again_says_it_may_be_stopped(tmp_path):
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    docker.ch_start_fail = {"ch1"}
    ctx = ch_ctx(tmp_path, docker)
    stop_times_out_after_stopping(docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "ClickHouse may be stopped now" in state.error
    assert "`docker start ch1`" in state.error
    assert iu.MIGRATED_FILES_ONLY in state.error
    assert "ClickHouse and the previous release files are as before" not in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)


def test_a_stop_failure_after_an_interrupted_walk_does_not_start_the_older_container(tmp_path):
    """The record says 26.3 opened the data; the container's own image is 24.8."""
    docker, ctx = updated_by_old_updater(tmp_path)
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("26.3\n")
    docker.ch_stopped = True
    stop_times_out_after_stopping(docker)

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "failed"
    assert "ClickHouse may be stopped now" in state.error
    assert ["docker", "start", "ch1"] not in docker.calls
    assert docker.ch_stopped
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(f"{CH}:26.3-alpine")


def test_a_version_check_that_times_out_puts_the_release_files_back(tmp_path):
    """`docker compose config` times out while the clickhouse step reads the versions."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)
    in_step = []
    times_out(docker, lambda argv: bool(in_step) and "compose" in argv
              and argv[-3:] == ["config", "--format", "json"])

    def clickhouse(c):
        in_step.append(True)
        return iu.step_clickhouse(c)

    walk = [(name, clickhouse if name == "clickhouse" else fn) for name, fn in steps()]

    state = run_update(ctx, steps=walk)

    assert state.status == "failed"
    assert state.by_name("clickhouse").status == "failed", state.error
    assert "timed out" in state.error
    assert iu.MIGRATED_ONLY in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    assert not any(c[:2] == ["docker", "stop"] for c in docker.calls)

def test_a_compose_file_that_cannot_be_pinned_says_so(tmp_path, monkeypatch):
    """An OSError while pinning ends in the explicit WARNING, not an unhandled error."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW, ch_fail={f"{CH}:25.8-alpine"})
    ctx = ch_ctx(tmp_path, docker)
    real_open = open

    def no_compose(path, *args, **kwargs):
        if path == ctx.compose_file:
            raise PermissionError(13, "Permission denied", path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(iu, "open", no_compose, raising=False)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "ClickHouse 25.8 did not come up on the data" in state.error
    assert f"WARNING: set the clickhouse image in docker-compose.yml to {CH}:25.8-alpine" \
        in state.error


def slow_target(docker, polls):
    """The real container on the target answers only after ``polls`` attempts."""
    plain = docker._clickhouse
    asked = []

    def slow(argv):
        if argv[:2] == ["docker", "exec"] and argv[2] == docker.ch_id \
                and docker.ch_running == CH_NEW and not docker.ch_stopped:
            asked.append(argv)
            if len(asked) <= polls:
                return CmdResult(1, "", "Connection refused")
        return plain(argv)

    docker._clickhouse = slow


def test_target_slower_than_the_health_timeout_is_waited_for(tmp_path):
    """26.8 loads its tables for longer than HEALTH_TIMEOUT: still a success."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)
    slow_target(docker, polls=HEALTH_TIMEOUT // HEALTH_POLL + 10)

    state = run_update(ctx, steps=steps())

    assert state.status == "done", state.error
    assert docker.ch_running == CH_NEW
    assert not os.path.exists(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER))


def test_target_that_never_answers_stays_on_the_target(tmp_path):
    """26.8 was started on the data: no step version may start on it again."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)
    slow_target(docker, polls=10**6)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "ClickHouse 26.8 does not answer after" in state.error
    assert f"ClickHouse is starting on {CH_NEW}" in state.error
    # previous release files back, but pinned to 26.8
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_NEW)
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    assert docker.ch_running == CH_NEW
    assert step_starts(docker) == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert read(ctx.repo_path, iu.CLICKHOUSE_MARKER) == "26.8\n"


def test_failed_step_never_pins_below_a_clickhouse_started_meanwhile(tmp_path):
    """While 25.8 fails, a parallel `docker compose up -d` starts 26.8 on the data."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW, ch_fail={f"{CH}:25.8-alpine"})
    ctx = ch_ctx(tmp_path, docker)
    plain = docker._clickhouse

    def parallel_up(argv):
        if argv[:2] == ["docker", "run"] and argv[-1] == f"{CH}:25.8-alpine":
            docker.ch_id, docker.ch_running, docker.ch_stopped = "ch2", CH_NEW, False
        return plain(argv)

    docker._clickhouse = parallel_up
    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "recreated meanwhile" in state.error
    # previous release files back, ClickHouse pinned to what compose started
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_NEW)
    assert docker.ch_running == CH_NEW
    assert not any("compose" in c and "up" in c and c[-1] == "clickhouse" for c in docker.calls)


def ps_fails(docker, times, when=lambda: True):
    """``docker compose ps -a -q clickhouse`` fails ``times`` times once ``when()`` holds."""
    plain, left = docker._clickhouse, {"n": times}

    def flaky(argv):
        if "compose" in argv and argv[-4:] == ["ps", "-a", "-q", "clickhouse"] \
                and left["n"] and when():
            left["n"] -= 1
            return CmdResult(1, "", "Cannot connect to the Docker daemon")
        return plain(argv)

    docker._clickhouse = flaky


def test_failed_step_with_a_failed_listing_retries_it(tmp_path):
    """Docker cannot list ClickHouse once, right after 25.8 failed: the listing is asked again."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW, ch_fail={f"{CH}:25.8-alpine"})
    ctx = ch_ctx(tmp_path, docker)
    ps_fails(docker, 1, when=lambda: f"{CH}:25.8-alpine" in docker.ch_steps.values())

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert f"ClickHouse is starting on {CH}:25.8-alpine" in state.error
    assert "recreated meanwhile" not in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(f"{CH}:25.8-alpine")
    assert docker.ch_running == f"{CH}:25.8-alpine"


def test_failed_step_when_docker_cannot_list_clickhouse_never_pins_the_target(tmp_path):
    """25.8 fails and docker cannot list ClickHouse any more: pin 25.8, start nothing."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW, ch_fail={f"{CH}:25.8-alpine"})
    ctx = ch_ctx(tmp_path, docker)
    ps_fails(docker, 10**6, when=lambda: f"{CH}:25.8-alpine" in docker.ch_steps.values())

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "ClickHouse 25.8 did not come up on the data" in state.error
    assert "Docker cannot list the ClickHouse container" in state.error
    assert "Do NOT run `docker compose up -d`" in state.error
    assert "recreated meanwhile" not in state.error
    # The restored file of the previous release named 24.8; 25.8 opened the data.
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(f"{CH}:25.8-alpine")
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    assert read(ctx.repo_path, iu.CLICKHOUSE_MARKER) == "25.8\n"
    assert not any("compose" in c and "up" in c and c[-1] == "clickhouse" for c in docker.calls)
    assert docker.ch_stopped


def test_rollback_after_clickhouse_upgrade_keeps_clickhouse_on_the_new_version(tmp_path):
    """The new Nodeglow does not come up; the data is on 26.8 already."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW, health={"1.1.0": "unhealthy"})
    ctx = ch_ctx(tmp_path, docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert state.by_name("clickhouse").status == "ok"
    assert "Rolled back to 1.0.0" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_NEW)
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.0.0"
    assert docker.ch_running == CH_NEW


def test_rollback_warns_in_the_error_when_clickhouse_cannot_be_pinned(tmp_path):
    """The previous compose file names ClickHouse in a form the pin cannot rewrite."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW, health={"1.1.0": "unhealthy"})
    ctx = ch_ctx(tmp_path, docker, old_image="${CH_IMAGE:-" + CH_OLD + "}")

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "Rolled back to 1.0.0" in state.error
    assert f"set the clickhouse image in docker-compose.yml to {CH_NEW} by hand" in state.error


# ── ClickHouse catch-up after an update by an older updater ──────────────────

def old_updater_steps():
    """The steps of an updater without the clickhouse step (2.0.0)."""
    return [(name, fn) for name, fn in steps() if name != "clickhouse"]


def updated_by_old_updater(tmp_path, **docker_args):
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW, **docker_args)
    ctx = ch_ctx(tmp_path, docker)
    state = run_update(ctx, steps=old_updater_steps())
    assert state.status == "done", state.error
    # The situation the catch-up is for: new compose file, old ClickHouse.
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_NEW)
    assert docker.ch_running == CH_OLD
    docker.calls.clear()
    # The new updater starts the catch-up with a context of its own.
    ctx.plan = {}
    return docker, ctx


def test_catch_up_walks_clickhouse_after_an_update_by_the_old_updater(tmp_path):
    docker, ctx = updated_by_old_updater(tmp_path)
    assert iu.clickhouse_behind(ctx)

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "done", state.error
    assert state.by_name("clickhouse").detail == "ClickHouse 24.8 → 25.3 → 25.8 → 26.3 → 26.8"
    started = [c[-1] for c in docker.calls if c[:2] == ["docker", "run"] and "--volumes-from" in c]
    assert started == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert docker.ch_running == CH_NEW
    # A later `docker compose up -d` starts what the data was moved to.
    assert docker._compose_clickhouse_image() == CH_NEW
    assert not iu.clickhouse_behind(ctx)
    # Only ClickHouse was touched.
    ups = [c for c in docker.calls if "compose" in c and "up" in c]
    assert ups and all(c[-1] == "clickhouse" for c in ups)


def test_catch_up_step_server_timeout_holds_the_version_it_started(tmp_path):
    docker, ctx = updated_by_old_updater(tmp_path)
    step = "nodeglow-clickhouse-step-25.8"
    times_out(docker, lambda argv: argv[:3] == ["docker", "exec", step])

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "failed"
    assert "ClickHouse 25.8 did not come up on the data" in state.error
    assert f"ClickHouse is starting on {CH}:25.8-alpine" in state.error
    assert iu.UPDATER_RECREATE_CMD in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(f"{CH}:25.8-alpine")
    assert docker.ch_running == f"{CH}:25.8-alpine" and not docker.ch_stopped
    assert read(ctx.repo_path, iu.CLICKHOUSE_MARKER) == "25.8\n"


def test_catch_up_is_not_needed_when_versions_match(tmp_path):
    docker = Docker(ch_running=CH_NEW, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker, old_image=CH_NEW)
    assert not iu.clickhouse_behind(ctx)
    docker = Docker(ch_running=None, ch_target=CH_NEW)
    assert not iu.clickhouse_behind(ch_ctx(tmp_path, docker, old_image=CH_NEW))


def test_catch_up_pull_failure_pins_the_running_clickhouse(tmp_path):
    docker, ctx = updated_by_old_updater(tmp_path, ch_pull_fail={f"{CH}:25.8-alpine"})

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "failed"
    assert f"could not pull {CH}:25.8-alpine" in state.error
    assert f"ClickHouse stays on {CH_OLD}, pinned in docker-compose.yml" in state.error
    assert f"set it back to {CH_NEW}" in state.error
    assert not any(c[:2] == ["docker", "stop"] for c in docker.calls)
    # `docker compose up -d` now keeps 24.8 instead of jumping to 26.8.
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)
    assert docker.ch_running == CH_OLD
    # The Nodeglow release files of the finished update stay.
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.1.0"


def test_catch_up_failed_step_holds_the_version_it_started(tmp_path):
    docker, ctx = updated_by_old_updater(tmp_path, ch_fail={f"{CH}:25.8-alpine"})

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "failed"
    assert "ClickHouse 25.8 did not come up on the data" in state.error
    assert f"ClickHouse is starting on {CH}:25.8-alpine" in state.error
    assert "previous release files" not in state.error
    assert f"set the image back to {CH_NEW} and run `docker compose up -d --no-deps --force-recreate updater`" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(f"{CH}:25.8-alpine")
    assert docker.ch_running == f"{CH}:25.8-alpine"
    assert iu.read_env_value(os.path.join(ctx.repo_path, ".env"), "NODEGLOW_VERSION") == "1.1.0"


def test_catch_up_never_pins_below_a_clickhouse_that_compose_started_meanwhile(tmp_path):
    """install.sh's `docker compose up -d` recreates ClickHouse on 26.8 while the catch-up runs.

    The catch-up saw the old, stopped container (24.8, record 26.3) and wants
    to walk; by the time it stops that container compose has replaced it and
    26.8 runs on the data. Pinning 26.3 now would start 26.3 on 26.8 data at
    the next `docker compose up -d`.
    """
    docker, ctx = updated_by_old_updater(tmp_path, ch_recreated_at_stop=True)
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("26.3\n")
    docker.ch_stopped = True
    assert iu.clickhouse_behind(ctx)

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "failed"
    assert "could not stop ClickHouse" in state.error
    assert "recreated meanwhile" in state.error
    assert f"docker-compose.yml stays at {CH_NEW}" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_NEW)
    assert docker.ch_running == CH_NEW
    assert step_starts(docker) == []


def test_catch_up_never_pins_below_a_clickhouse_that_replaced_it_when_its_own_up_failed(tmp_path):
    """The catch-up's `compose up` conflicts with a parallel one, which wins.

    The container that now exists runs 26.8 but is still loading its tables
    and does not answer yet. The catch-up had started 26.8 itself (its own
    `up`), so it stays on 26.8: pinning 26.3 would start 26.3 on data 26.8
    may have opened.
    """
    docker, ctx = updated_by_old_updater(tmp_path, ch_fail={CH_NEW})
    plain = docker._clickhouse
    ups = []

    def conflicting(argv):
        if "compose" in argv and "up" in argv and argv[-1] == "clickhouse" and not ups:
            ups.append(argv)
            docker.ch_id, docker.ch_running, docker.ch_stopped = "ch2", CH_NEW, False
            return CmdResult(1, "", "Conflict. The container name is already in use")
        return plain(argv)

    docker._clickhouse = conflicting
    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "failed"
    assert "docker compose up clickhouse failed" in state.error
    assert f"ClickHouse is starting on {CH_NEW}" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_NEW)
    assert docker.ch_running == CH_NEW


def test_catch_up_pins_the_running_version_when_the_containers_cannot_be_listed(tmp_path):
    """A failed listing is not a recreated container: the target must not stay in the file.

    Nothing was started on the data, so the running version is the newest
    one that opened it. Leaving the target in the compose file would let the
    next `docker compose up -d` jump straight to it.
    """
    docker, ctx = updated_by_old_updater(tmp_path, ch_pull_fail={f"{CH}:25.8-alpine"})
    plain = docker._clickhouse
    listed = []

    def flaky(argv):
        if "compose" in argv and argv[-4:] == ["ps", "-a", "-q", "clickhouse"]:
            listed.append(argv)
            if len(listed) > 1:  # the snapshot works, the re-read before the pin does not
                return CmdResult(1, "", "Cannot connect to the Docker daemon")
        return plain(argv)

    docker._clickhouse = flaky
    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "failed"
    assert f"could not pull {CH}:25.8-alpine" in state.error
    assert f"ClickHouse stays on {CH_OLD}, pinned in docker-compose.yml" in state.error
    assert "Docker cannot list the ClickHouse container" in state.error
    assert "recreated meanwhile" not in state.error
    # asked again before giving up on knowing
    assert len(listed) == 1 + iu.CLICKHOUSE_LIST_TRIES
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)
    assert docker.ch_running == CH_OLD


# ── ClickHouse 26.8 kept off 2.0.0's data by the guard of the compose file ───
#
# 2.0.0's install.sh copies the new compose file and runs `docker compose up
# -d`: the container is recreated on 26.8, and the guard in front of its
# entrypoint refuses the data (no answer). Nothing tells 24.8 but the data.


def guarded_by_compose(tmp_path, **docker_args):
    docker = Docker(ch_running=CH_NEW, ch_target=CH_NEW, ch_guarded=True, **docker_args)
    ctx = ch_ctx(tmp_path, docker, old_image=CH_NEW)
    return docker, ctx


def test_catch_up_walks_2_0_0_data_that_the_guard_keeps_from_26_8(tmp_path):
    docker, ctx = guarded_by_compose(tmp_path)
    assert iu.clickhouse_behind(ctx)

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "done", state.error
    assert state.by_name("clickhouse").detail == "ClickHouse 24.8 → 25.3 → 25.8 → 26.3 → 26.8"
    started = [c[-1] for c in docker.calls if c[:2] == ["docker", "run"] and "--name" in c]
    assert started == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert docker.ch_running == CH_NEW and not docker.ch_guarded
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_NEW)
    assert not iu.clickhouse_behind(ctx)


def test_catch_up_pull_failure_on_guarded_data_pins_24_8(tmp_path):
    docker, ctx = guarded_by_compose(tmp_path, ch_pull_fail={f"{CH}:25.8-alpine"})

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "failed"
    assert f"could not pull {CH}:25.8-alpine" in state.error
    assert f"ClickHouse stays on {CH_OLD}, pinned in docker-compose.yml" in state.error
    # The next `docker compose up -d` starts 24.8 on the data, not 26.8.
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)


def test_a_stopped_26_8_on_its_own_data_is_not_walked(tmp_path):
    docker, ctx = guarded_by_compose(tmp_path)
    docker.ch_guarded = False
    docker.ch_stopped = True

    assert not iu.clickhouse_behind(ctx)
    assert any("--entrypoint" in c for c in docker.calls)


def named_starts(docker):
    return [c[-1] for c in docker.calls if c[:2] == ["docker", "run"] and "--name" in c]


def test_guarded_26_8_after_an_interrupted_walk_resumes_from_the_record(tmp_path):
    """A walk died at 25.8; then `docker compose up -d` recreated ClickHouse on 26.8.

    The guard keeps 26.8 off the data, so nothing answers. The record must
    not be outvoted by the container's image: the walk goes on from 25.8.
    """
    docker, ctx = guarded_by_compose(tmp_path)
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("25.8\n")
    assert iu._clickhouse_state(ctx)[2] == (25, 8)
    assert iu.clickhouse_behind(ctx)

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "done", state.error
    assert state.by_name("clickhouse").detail == "ClickHouse 25.8 → 26.3 → 26.8"
    # 25.8 is started once more: nothing confirmed that it opened the data.
    assert named_starts(docker) == [f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert docker.ch_running == CH_NEW and not docker.ch_guarded
    assert not os.path.exists(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER))
    assert not iu.clickhouse_behind(ctx)


def test_guarded_26_8_with_a_record_is_walked_by_an_update_run(tmp_path):
    docker, ctx = guarded_by_compose(tmp_path)
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("25.3\n")

    detail = iu.step_clickhouse(ctx)

    assert detail == "ClickHouse 25.3 → 25.8 → 26.3 → 26.8"
    assert named_starts(docker) == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine",
                                    f"{CH}:26.3-alpine"]
    assert docker.ch_running == CH_NEW and not docker.ch_guarded


def test_guarded_26_8_with_record_26_3_reopens_26_3(tmp_path):
    """26.3 was recorded, but the data shows it never opened it (died at once)."""
    docker, ctx = guarded_by_compose(tmp_path)
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("26.3\n")

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "done", state.error
    assert named_starts(docker) == [f"{CH}:26.3-alpine"]
    assert docker.ch_running == CH_NEW and not docker.ch_guarded


def test_a_record_after_26_3_is_not_probed(tmp_path):
    docker, ctx = guarded_by_compose(tmp_path)
    docker.ch_guarded = False
    docker.ch_stopped = True
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("26.8\n")

    assert iu._clickhouse_state(ctx)[2] == (26, 8)
    assert not any("--entrypoint" in c for c in docker.calls)


def test_recreated_meanwhile_during_a_step_is_walked_on_the_next_run(tmp_path):
    """While 25.8 runs, a parallel `docker compose up -d` recreates ClickHouse on 26.8.

    The guard keeps that 26.8 off the data. The failed run leaves the target
    in the compose file and the record at 25.8; the next catch-up must move
    the data on instead of reporting that ClickHouse is up to date.
    """
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW, ch_fail={f"{CH}:25.8-alpine"})
    ctx = ch_ctx(tmp_path, docker)
    plain = docker._clickhouse

    def parallel_up(argv):
        if argv[:2] == ["docker", "run"] and argv[-1] == f"{CH}:25.8-alpine" \
                and docker.ch_id == "ch1":
            docker.ch_id, docker.ch_running, docker.ch_stopped = "ch2", CH_NEW, False
            docker.ch_guarded = True
        return plain(argv)

    docker._clickhouse = parallel_up
    state = run_update(ctx, steps=steps())
    assert state.status == "failed"
    assert "recreated meanwhile" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_NEW)
    assert read(ctx.repo_path, iu.CLICKHOUSE_MARKER) == "25.8\n"
    assert docker.ch_guarded

    # The cause is fixed (25.8 starts now); the updater restarts.
    docker.ch_fail = set()
    docker.calls.clear()
    assert iu.clickhouse_behind(ctx)
    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "done", state.error
    assert state.by_name("clickhouse").detail == "ClickHouse 25.8 → 26.3 → 26.8"
    assert named_starts(docker) == [f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert docker.ch_running == CH_NEW and not docker.ch_guarded


def test_an_unreadable_data_directory_refuses_instead_of_guessing(tmp_path):
    docker, ctx = guarded_by_compose(tmp_path)
    real = docker._clickhouse

    def probe_fails(argv):
        if argv[:2] == ["docker", "run"] and "--entrypoint" in argv:
            return CmdResult(125, "", "Error response from daemon: no such image")
        return real(argv)

    docker._clickhouse = probe_fails

    assert not iu.clickhouse_behind(ctx)
    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)
    assert state.status == "failed"
    assert "its data cannot be looked into" in state.error
    assert not any(c[:2] == ["docker", "stop"] for c in docker.calls)


def test_clickhouse_step_containers_have_no_network(tmp_path):
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)
    assert run_update(ctx, steps=steps()).status == "done"
    runs = [c for c in docker.calls if c[:2] == ["docker", "run"] and "--volumes-from" in c]
    assert runs and all(c[c.index("--network") + 1] == "none" for c in runs)


# ── ClickHouse walk interrupted (updater killed, host restarted) ─────────────

def killed_during_walk(tmp_path, kill_at, **docker_args):
    """An update run dies while ``kill_at`` runs as a step; the new updater starts."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW, ch_kill_at=kill_at, **docker_args)
    ctx = ch_ctx(tmp_path, docker)
    with pytest.raises(Killed):
        run_update(ctx, steps=steps())
    # The real container is stopped and still has the old image; the step
    # container that was running when the process died is still there.
    assert docker.ch_stopped and docker.ch_running == CH_OLD
    assert f"nodeglow-clickhouse-step-{iu._fmt(iu.clickhouse_image_version(kill_at))}" \
        in docker.ch_left
    docker.killed = False
    docker.ch_kill_at = None
    docker.calls.clear()
    ctx.plan = {}
    return docker, ctx


def step_starts(docker):
    return [c[-1] for c in docker.calls if c[:2] == ["docker", "run"] and "--volumes-from" in c]


def test_interrupted_walk_starts_the_recorded_version_once_more(tmp_path):
    """25.3 and 25.8 opened the data, the process died while 26.3 ran.

    26.3 was recorded before it started; nothing confirms that it finished
    opening the data, so the next run starts 26.3 again before 26.8.
    """
    docker, ctx = killed_during_walk(tmp_path, f"{CH}:26.3-alpine")
    assert read(ctx.repo_path, iu.CLICKHOUSE_MARKER) == "26.3\n"
    assert iu.clickhouse_behind(ctx)

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "done", state.error
    assert state.by_name("clickhouse").detail == "ClickHouse 26.3 → 26.8"
    assert step_starts(docker) == [f"{CH}:26.3-alpine"]
    # The leftover step container is gone before anything else starts on the data.
    rm = docker.calls.index(["docker", "rm", "-f", "nodeglow-clickhouse-step-26.3"])
    first_run = next(i for i, c in enumerate(docker.calls) if c[:2] == ["docker", "run"])
    assert rm < first_run
    assert not docker.ch_left
    assert docker.ch_running == CH_NEW
    assert not os.path.exists(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER))
    assert not iu.clickhouse_behind(ctx)


def test_interrupted_walk_never_goes_back_when_the_resumed_step_fails(tmp_path):
    """26.3 was started on the data before: the failure leaves it there, not on 25.8 or 24.8."""
    docker, ctx = killed_during_walk(tmp_path, f"{CH}:26.3-alpine")
    docker.ch_fail = {f"{CH}:26.3-alpine"}

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "failed"
    assert "ClickHouse 26.3 did not come up on the data" in state.error
    assert f"ClickHouse is starting on {CH}:26.3-alpine" in state.error
    started = step_starts(docker)
    assert started == [f"{CH}:26.3-alpine"]
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(f"{CH}:26.3-alpine")
    assert docker.ch_running == f"{CH}:26.3-alpine"
    assert not {CH_OLD, f"{CH}:25.8-alpine"} & {c[-1] for c in docker.calls if c[:2] == ["docker", "run"]}


def test_interrupted_walk_refused_pull_pins_the_recorded_version(tmp_path):
    docker, ctx = killed_during_walk(tmp_path, f"{CH}:26.3-alpine")
    docker.ch_pull_fail = {f"{CH}:26.3-alpine"}

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "failed"
    assert f"ClickHouse stays on {CH}:26.3-alpine, pinned in docker-compose.yml" in state.error
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(f"{CH}:26.3-alpine")


def test_interrupted_walk_with_every_step_done_starts_the_target(tmp_path):
    """Killed after 26.8 was recorded: only the final start is left."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)
    with open(ctx.compose_file, "w") as fh:
        fh.write(ch_compose(CH_NEW))
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("26.8\n")
    docker.ch_stopped = True

    state = run_update(ctx, steps=iu.CATCH_UP_STEPS)

    assert state.status == "done", state.error
    assert "started on the data an interrupted run moved there" in state.by_name("clickhouse").detail
    assert step_starts(docker) == []
    assert docker.ch_running == CH_NEW and not docker.ch_stopped


def test_update_run_resumes_from_the_recorded_version_too(tmp_path):
    """A new update (not the catch-up) after an interrupted walk continues from 25.8."""
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("25.8\n")
    docker.ch_stopped = True

    state = run_update(ctx, steps=steps())

    assert state.status == "done", state.error
    assert step_starts(docker) == [f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]


def test_unreadable_progress_record_refuses_rather_than_guessing(tmp_path):
    docker = Docker(ch_running=CH_OLD, ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker)
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("garbage")
    docker.ch_stopped = True

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "does not hold a ClickHouse version" in state.error
    assert step_starts(docker) == []
    assert read(ctx.repo_path, "docker-compose.yml") == ch_compose(CH_OLD)
    assert not any(c[:2] == ["docker", "stop"] for c in docker.calls)


def test_running_server_wins_over_the_progress_record(tmp_path):
    """ClickHouse answers: its version is what opened the data last."""
    docker = Docker(ch_running=f"{CH}:26.3-alpine", ch_target=CH_NEW)
    ctx = ch_ctx(tmp_path, docker, old_image=f"{CH}:26.3-alpine")
    with open(os.path.join(ctx.repo_path, iu.CLICKHOUSE_MARKER), "w") as fh:
        fh.write("25.8\n")

    state = run_update(ctx, steps=steps())

    assert state.status == "done", state.error
    assert state.by_name("clickhouse").detail == "ClickHouse 26.3 → 26.8"


# ── One backend image (2.0.0 had nodeglow-backend and -community) ────────────

def _backend_cosign_calls(docker):
    return [c[2] for c in docker.calls if c[0] == "cosign" and "backend" in c[2]]


def test_community_install_is_switched_to_the_one_backend_image(tmp_path):
    repo = str(tmp_path / "install")
    write_env(repo, extra="NODEGLOW_BACKEND_IMAGE=nodeglow-backend-community\nSECRET_KEY=keep\n")
    docker = Docker()
    docker.env_file = os.path.join(repo, ".env")
    ctx = make_ctx(tmp_path, docker, sleep=lambda seconds: None)

    state = run_update(ctx, steps=steps())

    assert state.status == "done", state.error
    env = os.path.join(repo, ".env")
    assert iu.read_env_value(env, "NODEGLOW_BACKEND_IMAGE") == ""
    assert "NODEGLOW_BACKEND_IMAGE" not in read(repo, ".env")
    assert iu.read_env_value(env, "NODEGLOW_VERSION") == "1.1.0"
    assert iu.read_env_value(env, "SECRET_KEY") == "keep"
    # the old .env is kept as it was
    assert "nodeglow-backend-community" in read(repo, ".env.bak-2026-10-10T12-00-00")
    # verified, pulled and started as nodeglow-backend, never the old name
    assert _backend_cosign_calls(docker) == [f"{REG}/nodeglow-backend:1.1.0"]
    for verb in ("pull", "up"):
        call = next(c for c in docker.calls if "compose" in c and verb in c and c[0] == "env")
        assert "NODEGLOW_BACKEND_IMAGE=nodeglow-backend" in call
    assert docker.running_backend == "nodeglow-backend"
    assert "nodeglow-backend-community → nodeglow-backend" in state.by_name("resolve").detail
    # the recreated updater sees the same image choice
    handoff = next(c for c in docker.calls if c[:2] == ["docker", "run"])
    assert "NODEGLOW_BACKEND_IMAGE=nodeglow-backend" in handoff[-1]


def test_default_install_keeps_its_image_and_drops_the_key(tmp_path):
    repo = str(tmp_path / "install")
    write_env(repo, extra="NODEGLOW_BACKEND_IMAGE=nodeglow-backend\n")
    docker = Docker()
    docker.env_file = os.path.join(repo, ".env")
    ctx = make_ctx(tmp_path, docker, sleep=lambda seconds: None)

    state = run_update(ctx, steps=steps())

    assert state.status == "done", state.error
    # the key is dropped like the community value, no override is needed
    with open(os.path.join(repo, ".env"), encoding="utf-8") as fh:
        assert "NODEGLOW_BACKEND_IMAGE" not in fh.read()
    assert iu.read_env_value(os.path.join(repo, ".env"), "NODEGLOW_VERSION") == "1.1.0"
    assert _backend_cosign_calls(docker) == [f"{REG}/nodeglow-backend:1.1.0"]
    assert not any("NODEGLOW_BACKEND_IMAGE=" in a for c in docker.calls for a in c)
    assert docker.running_backend == "nodeglow-backend"


def test_custom_backend_image_is_left_alone(tmp_path):
    repo = str(tmp_path / "install")
    write_env(repo, extra="NODEGLOW_BACKEND_IMAGE=my-backend\n")
    docker = Docker()
    docker.env_file = os.path.join(repo, ".env")
    ctx = make_ctx(tmp_path, docker)
    iu.make_step_resolve(fetch_json=lambda url: releases("v1.1.0"), cfg_fn=lambda: cfg())(ctx)
    assert "NODEGLOW_BACKEND_IMAGE" not in ctx.compose_env
    assert ctx.plan["images"]["nodeglow"] == f"{REG}/my-backend:1.1.0"
    assert not ctx.plan.get("drop_backend_image_key")


def test_rollback_of_a_switched_community_install_restores_the_old_image(tmp_path):
    repo = str(tmp_path / "install")
    write_env(repo, extra="NODEGLOW_BACKEND_IMAGE=nodeglow-backend-community\n")
    docker = Docker(health={"1.1.0": "unhealthy"})
    docker.env_file = os.path.join(repo, ".env")
    ctx = make_ctx(tmp_path, docker, sleep=lambda seconds: None)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert "Rolled back to 1.0.0" in state.error
    env = os.path.join(repo, ".env")
    assert iu.read_env_value(env, "NODEGLOW_BACKEND_IMAGE") == "nodeglow-backend-community"
    assert iu.read_env_value(env, "NODEGLOW_VERSION") == "1.0.0"
    # the previous version starts with the image it ran with, already on the host
    assert docker.running_version == "1.0.0"
    assert docker.running_backend == "nodeglow-backend-community"


def test_failed_migration_of_a_community_install_keeps_its_env(tmp_path):
    repo = str(tmp_path / "install")
    write_env(repo, extra="NODEGLOW_BACKEND_IMAGE=nodeglow-backend-community\n")
    docker = Docker(migrate_rc=1)
    docker.env_file = os.path.join(repo, ".env")
    ctx = make_ctx(tmp_path, docker)

    state = run_update(ctx, steps=steps())

    assert state.status == "failed"
    assert iu.read_env_value(os.path.join(repo, ".env"),
                             "NODEGLOW_BACKEND_IMAGE") == "nodeglow-backend-community"


def test_remove_env_value(tmp_path):
    path = tmp_path / ".env"
    path.write_text("A=1\nexport B=2\nC=3\nB=4\n")
    assert iu.remove_env_value(str(path), "B") is True
    assert path.read_text() == "A=1\nC=3\n"
    assert iu.remove_env_value(str(path), "B") is False
    assert iu.remove_env_value(str(tmp_path / "missing"), "B") is False
