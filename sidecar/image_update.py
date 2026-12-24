"""Image-based updates: install a published release instead of building from git.

Selected with ``NODEGLOW_UPDATE_MODE=image`` (the default of
docker-compose.release.yml). The git mode in :mod:`orchestrator` stays the
default for installations that run from a checkout and build on the host.

An image-mode installation is a directory holding ``docker-compose.yml`` (the
release compose file), ``.env`` and ``clickhouse/``. The version that runs is
``NODEGLOW_VERSION`` in ``.env``; every image tag in the compose file derives
from it. An update therefore means: find a newer release, verify the images'
signatures, back up, pull, put the release's compose file in place, pin the
new version in ``.env``, migrate, restart.

Steps:

``preflight``  docker socket, disk, compose file, database, /data mount
``resolve``    newest release above the running one (GitHub Releases API)
``verify``     cosign keyless verification of every Nodeglow image; fail closed
``backup``     pg_dump, shared with git mode
``pull``       ``docker compose pull`` at the new version; digests must match
``stage``      copy the new compose file + ClickHouse config out of the new
               (verified) updater image into ``.release-staging/``
``install``    move them into place, pin ``NODEGLOW_VERSION`` in ``.env``; old
               files kept as ``*.bak-<run id>``; /data mount re-checked
``migrate``    shared with git mode, run from the new backend image; on failure
               the files of ``install`` are restored
``clickhouse`` when the release moves ClickHouse to a newer version, start
               every LTS in between once (24.8 -> 25.3 -> 25.8 -> ...), then
               the new one; refuse a downgrade. On failure the files of
               ``install`` are restored and ClickHouse is started on the
               newest version that already opened the data
``restart``    shared with git mode
``health``     wait until the new version runs and reports healthy; otherwise
               the files of ``install`` are restored and the previous version
               is started again
``handoff``    recreate the updater itself from a short-lived helper container

Nothing is changed before ``backup``; the files the running stack is defined
by change in ``install`` and are reverted if the migration fails or the new
version does not come up. The database is never rolled back automatically:
after a failed start the previous version runs against the migrated schema,
and the pre-update dump is the recovery path if it cannot.

Stdlib only, all I/O through :class:`orchestrator.Ctx` (plus an injectable
``fetch_json``), so the steps are unit-testable without Docker or network.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import urllib.request

from orchestrator import (
    DOCKER_SOCKET,
    CmdResult,
    HEALTH_POLL,
    MAX_ERROR_CHARS,
    MIN_FREE_BYTES,
    RESTART_TIMEOUT,
    Ctx,
    StepError,
    _compose,
    check_data_mount,
    step_backup,
    step_migrate,
    step_restart,
    wait_healthy,
)

IMAGE_STEP_NAMES = ["preflight", "resolve", "verify", "backup", "pull", "stage",
                    "install", "migrate", "clickhouse", "restart", "health", "handoff"]

# Release-owned files of an installation directory. The release workflow bakes
# them into the updater image at DEPLOY_DIR_IN_IMAGE (sidecar/Dockerfile).
DEPLOY_DIR_IN_IMAGE = "/app/deploy"
DEPLOY_FILES = ["docker-compose.yml", "clickhouse/config.xml", "clickhouse/init.sql"]
STAGING_DIRNAME = ".release-staging"

DEFAULT_RELEASES_URL = "https://api.github.com/repos/jubacCH/Nodeglow/releases?per_page=50"
# Images built by .github/workflows/release.yml are signed keylessly by that
# workflow, for a tag. Anything else (a fork, a branch build) must not verify.
DEFAULT_CERT_IDENTITY_RE = (
    r"^https://github\.com/jubacCH/Nodeglow/\.github/workflows/release\.yml@refs/tags/v.*$"
)
DEFAULT_OIDC_ISSUER = "https://token.actions.githubusercontent.com"

VERSION_KEY = "NODEGLOW_VERSION"
# Up to 2.0.0 there were two backend images, picked with this key in .env.
# Since then only nodeglow-backend is built; the old community name is a signed
# alias of the same image through 2.x, so that the 2.0.0 updater (which
# resolves the images with the old .env) can still install a newer release.
# This updater switches such an installation to the one image: the update
# runs with nodeglow-backend and ``install`` drops the key from .env. The key
# is dropped for the default value as well, like install.sh does, so that .env
# no longer names an image before the key leaves the compose file in 3.0.0.
BACKEND_IMAGE_KEY = "NODEGLOW_BACKEND_IMAGE"
BACKEND_IMAGE = "nodeglow-backend"
LEGACY_BACKEND_IMAGES = {"nodeglow-backend-community"}
# Services whose images are Nodeglow's own (and therefore signed). Postgres and
# ClickHouse are upstream images pinned by tag in the compose file.
SIGNED_SERVICES = ["nodeglow", "frontend", "updater"]
PULL_SERVICES = ["nodeglow", "frontend", "updater"]
VERIFY_TIMEOUT = 180
PULL_TIMEOUT = 1800

# ClickHouse supports upgrades from one LTS release to the next; a data
# directory last opened by 24.8 must be opened by 25.3, 25.8 and 26.3 before
# 26.8 starts on it. Releases are YY.3 and YY.8 (see ClickHouse's changelog).
CLICKHOUSE_SERVICE = "clickhouse"
CLICKHOUSE_DATA_PATH = "/var/lib/clickhouse"
# How an operator recreates the updater by hand. After a failed catch-up the
# updater's own service is unchanged, so a plain `up -d` leaves the container
# running and the catch-up (which runs when the updater starts) never runs
# again: --force-recreate starts it anew. --no-deps keeps compose from
# recreating a dependency whose config changed, which for a service that
# depends on clickhouse would start a newer ClickHouse straight on the data.
UPDATER_RECREATE_CMD = "docker compose up -d --no-deps --force-recreate updater"
CLICKHOUSE_STEP_TIMEOUT = 900
# After a failure in the walk, whether the ClickHouse container was recreated
# decides which version the compose file may name. A listing that fails (often
# together with the failure itself: a daemon restart, a busy host) is asked
# again a few times before the updater gives up on knowing.
CLICKHOUSE_LIST_TRIES = 3
CLICKHOUSE_LIST_RETRY = 5
# Log tail quoted in a step failure; the message around it says what to do.
CLICKHOUSE_LOG_CHARS = 300
_CH_TAG_RE = re.compile(r"^(?P<repo>[^@]+):(?P<major>\d+)\.(?P<minor>\d+)(?P<rest>[^:/]*)$")
_CH_VERSION_RE = re.compile(r"^\s*(\d+)\.(\d+)(?:\.\d+)*\s*$")
# Progress of a walk, next to the compose file: the newest version started on
# the data. Written before each start (a server may change the data before it
# answers), removed when ClickHouse answers on the target. A run that finds it
# and no server answering starts that version once more before going on, and
# never an older one. install.sh reads and writes the same file.
CLICKHOUSE_MARKER = ".clickhouse-data-version"
# Label of the throwaway step containers: the id of the container whose data
# they open. install.sh uses the same label.
CLICKHOUSE_STEP_LABEL = "org.nodeglow.clickhouse-step-of"
# ClickHouse 26.3 and newer create this file in the data directory when they
# start; 24.8 to 25.8 do not. The compose files refuse to start 26.8 on data
# without it (the guard in front of the ClickHouse entrypoint), and such data
# comes from 2.0.0, which ran 24.8: a walk then starts from there.
CLICKHOUSE_FROM_26_3_FILE = "access/masking_policies.list"
CLICKHOUSE_GUARDED_FROM = (24, 8)
# Exit codes of the probe: data no 26.3 has opened / anything else.
_PROBE_OLD, _PROBE_NEW = 10, 11

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")


# ── Configuration ────────────────────────────────────────────────────────────


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def settings() -> dict:
    """Image-mode settings from the sidecar environment."""
    url = os.environ.get("NODEGLOW_RELEASES_URL", "").strip()
    return {
        "releases_url": "" if url.lower() in ("off", "none", "disabled") else (url or DEFAULT_RELEASES_URL),
        "allow_prerelease": os.environ.get("NODEGLOW_UPDATE_CHANNEL", "stable").strip().lower()
        in ("prerelease", "beta", "rc"),
        "verify": _env_flag("NODEGLOW_VERIFY_SIGNATURES", True),
        "cert_identity_re": os.environ.get("NODEGLOW_COSIGN_IDENTITY_REGEXP", "").strip()
        or DEFAULT_CERT_IDENTITY_RE,
        "oidc_issuer": os.environ.get("NODEGLOW_COSIGN_OIDC_ISSUER", "").strip()
        or DEFAULT_OIDC_ISSUER,
    }


# ── Versions ─────────────────────────────────────────────────────────────────


def parse_semver(value: str):
    """``"v1.2.3-rc.1"`` → ``(1, 2, 3, "rc.1")``; ``None`` if not semver."""
    m = _SEMVER_RE.match((value or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4) or ""


def _pre_key(pre: str):
    # SemVer §11: identifiers compared one by one, numeric < alphanumeric.
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split(".")]


def semver_key(value: str):
    """Sort key; a release sorts above its own pre-releases."""
    parsed = parse_semver(value)
    if parsed is None:
        raise ValueError(f"not a semantic version: {value!r}")
    major, minor, patch, pre = parsed
    return (major, minor, patch, 1 if not pre else 0, _pre_key(pre) if pre else [])


def is_prerelease(value: str) -> bool:
    parsed = parse_semver(value)
    return bool(parsed and parsed[3])


def read_env_value(path: str, key: str) -> str:
    """Value of ``key`` in a dotenv file, or ``""``. Quotes are stripped."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ""
    value = ""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        if not stripped.startswith(f"{key}="):
            continue
        value = stripped[len(key) + 1:].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
    return value  # last assignment wins, as in compose


def write_env_value(path: str, key: str, value: str) -> None:
    """Set ``key=value`` in a dotenv file atomically, keeping everything else."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        lines = []
    out, done = [], False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        if stripped.startswith(f"{key}="):
            if not done:
                out.append(f"{key}={value}")
                done = True
            continue  # drop duplicates: one authoritative assignment
        out.append(line)
    if not done:
        out.append(f"{key}={value}")
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    try:
        shutil.copymode(path, tmp)
    except OSError:
        pass
    os.replace(tmp, path)


def remove_env_value(path: str, key: str) -> bool:
    """Drop every assignment of ``key`` from a dotenv file; True if one was there."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return False
    out = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        if not stripped.startswith(f"{key}="):
            out.append(line)
    if len(out) == len(lines):
        return False
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    try:
        shutil.copymode(path, tmp)
    except OSError:
        pass
    os.replace(tmp, path)
    return True


def env_path(ctx: Ctx) -> str:
    return os.path.join(ctx.repo_path, ".env")


def current_version(ctx_or_repo) -> str:
    repo = ctx_or_repo.repo_path if isinstance(ctx_or_repo, Ctx) else ctx_or_repo
    return read_env_value(os.path.join(repo, ".env"), VERSION_KEY) or os.environ.get(VERSION_KEY, "")


# ── Releases ─────────────────────────────────────────────────────────────────


def http_get_json(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "nodeglow-updater",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — fixed https URL
        return json.loads(resp.read().decode("utf-8"))


def newer_releases(releases: list, current: str, allow_prerelease: bool) -> list[dict]:
    """Published releases above ``current``, newest first.

    Drafts, unparsable tags and (unless allowed) pre-releases are skipped. A
    pre-release is also skipped when its tag carries a ``-suffix`` even if the
    GitHub flag was forgotten.
    """
    cur_key = semver_key(current)
    found = []
    for rel in releases or []:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = str(rel.get("tag_name") or "")
        if parse_semver(tag) is None:
            continue
        pre = bool(rel.get("prerelease")) or is_prerelease(tag)
        if pre and not allow_prerelease:
            continue
        if semver_key(tag) <= cur_key:
            continue
        found.append({
            "version": tag.lstrip("v"),
            "tag": tag,
            "name": rel.get("name") or tag,
            "prerelease": pre,
            "published_at": rel.get("published_at"),
            "url": rel.get("html_url"),
            "notes": (rel.get("body") or "")[:4000],
        })
    found.sort(key=lambda r: semver_key(r["version"]), reverse=True)
    return found


def check_for_updates(repo_path: str, cfg: dict | None = None, fetch_json=http_get_json) -> dict:
    """``/check`` in image mode, in the shape the backend already understands.

    ``changelog`` lists the newer releases (``hash`` carries the tag so the
    existing UI shows something meaningful); ``commits_behind`` is the number
    of newer releases.
    """
    cfg = cfg or settings()
    current = current_version(repo_path)
    base = {"mode": "image", "current_version": current, "update_available": False,
            "commits_behind": 0, "changelog": []}
    if parse_semver(current) is None:
        return {**base, "error": f"{VERSION_KEY} in .env is not a release version ({current or 'unset'})"}
    if not cfg["releases_url"]:
        return {**base, "error": "Update checks are disabled (NODEGLOW_RELEASES_URL=off). "
                                 "Update with an offline bundle, see docs/INSTALL.md."}
    try:
        releases = fetch_json(cfg["releases_url"])
    except Exception as exc:  # noqa: BLE001 — network, DNS, rate limit, JSON
        return {**base, "error": f"Release check failed: {str(exc)[-200:]}"}
    newer = newer_releases(releases, current, cfg["allow_prerelease"])
    return {
        **base,
        "update_available": bool(newer),
        "commits_behind": len(newer),
        "latest_version": newer[0]["version"] if newer else current,
        "changelog": [{"hash": r["tag"], "message": r["name"], "url": r["url"],
                       "prerelease": r["prerelease"]} for r in newer],
    }


# ── Steps ────────────────────────────────────────────────────────────────────


def step_image_preflight(ctx: Ctx) -> str:
    if not ctx.path_exists(DOCKER_SOCKET):
        raise StepError("Docker socket not available")
    if not ctx.path_exists(ctx.compose_file):
        raise StepError(f"Compose file not found at {ctx.compose_file}")
    current = current_version(ctx)
    if parse_semver(current) is None:
        raise StepError(f"{VERSION_KEY} in .env is not a release version ({current or 'unset'}); "
                        "image updates need a pinned version")
    free = ctx.disk_free(ctx.repo_path)
    if free < MIN_FREE_BYTES:
        raise StepError(f"Not enough free disk space: {free / 1024**3:.1f} GB "
                        f"(need {MIN_FREE_BYTES / 1024**3:.0f} GB)")
    if not ctx.db_container:
        raise StepError(f"Database container not found for compose project "
                        f"{ctx.compose_project!r}; set DB_CONTAINER in .env")
    inspect = ctx.run_cmd(["docker", "inspect", "-f", "{{.State.Running}}", ctx.db_container],
                          timeout=15)
    if inspect.returncode != 0 or inspect.stdout.strip() != "true":
        raise StepError(f"Database container {ctx.db_container} is not running")
    data = check_data_mount(ctx)
    ctx.plan["current"] = current
    return f"{free / 1024**3:.1f} GB free, {ctx.db_container} running, version {current}, {data}"


def _service_images(ctx: Ctx) -> dict[str, str]:
    """Image reference per service as compose resolves it (with compose_env)."""
    cfg = _compose(ctx, "config", "--format", "json", timeout=60)
    if cfg.returncode != 0:
        raise StepError(f"docker compose config failed: {cfg.stderr[-MAX_ERROR_CHARS:]}")
    try:
        services = json.loads(cfg.stdout).get("services", {})
    except ValueError as exc:
        raise StepError(f"docker compose config returned no JSON: {exc}") from exc
    images = {}
    for name in SIGNED_SERVICES:
        image = (services.get(name) or {}).get("image", "")
        if not image:
            raise StepError(f"service {name!r} has no image in the compose file — "
                            "image mode needs docker-compose.release.yml")
        images[name] = image
    return images


def make_step_resolve(fetch_json=http_get_json, cfg_fn=settings):
    def step_resolve(ctx: Ctx) -> str:
        cfg = cfg_fn()
        current = ctx.plan.get("current") or current_version(ctx)
        if not cfg["releases_url"]:
            raise StepError("Update checks are disabled (NODEGLOW_RELEASES_URL=off); "
                            "use an offline bundle")
        try:
            releases = fetch_json(cfg["releases_url"])
        except Exception as exc:  # noqa: BLE001
            raise StepError(f"Release check failed: {str(exc)[-200:]}") from exc
        newer = newer_releases(releases, current, cfg["allow_prerelease"])
        if not newer:
            raise StepError(f"No release newer than {current}; nothing to do")
        target = newer[0]["version"]
        ctx.plan["target"] = target
        ctx.compose_env[VERSION_KEY] = target
        legacy = read_env_value(env_path(ctx), BACKEND_IMAGE_KEY)
        if legacy == BACKEND_IMAGE or legacy in LEGACY_BACKEND_IMAGES:
            ctx.plan["drop_backend_image_key"] = True
        if legacy in LEGACY_BACKEND_IMAGES:
            # The shell environment overrides .env: verify, pull and start the
            # one backend image; ``install`` then removes the old name.
            ctx.plan["legacy_backend_image"] = legacy
            ctx.compose_env[BACKEND_IMAGE_KEY] = BACKEND_IMAGE
        ctx.plan["images"] = _service_images(ctx)
        for name, image in ctx.plan["images"].items():
            if not image.endswith(f":{target}"):
                raise StepError(f"{name} image {image} is not tagged with {target}; "
                                f"its tag must be ${{{VERSION_KEY}}}")
        detail = f"{current} → {target}"
        if ctx.plan.get("legacy_backend_image"):
            detail += f", backend image {ctx.plan['legacy_backend_image']} → {BACKEND_IMAGE}"
        return detail
    return step_resolve


def _verified_digest(output: str) -> str:
    """Digest from ``cosign verify`` JSON output (one object per signature)."""
    try:
        payloads = json.loads(output)
    except ValueError:
        payloads = None
    if isinstance(payloads, list):
        for item in payloads:
            digest = (((item or {}).get("critical") or {}).get("image") or {}).get(
                "docker-manifest-digest", "")
            if _DIGEST_RE.fullmatch(digest or ""):
                return digest
    m = _DIGEST_RE.search(output or "")
    return m.group(0) if m else ""


def make_step_verify(cfg_fn=settings, which=shutil.which):
    def step_verify(ctx: Ctx) -> str:
        cfg = cfg_fn()
        if not cfg["verify"]:
            ctx.log("WARNING: signature verification disabled (NODEGLOW_VERIFY_SIGNATURES=0)")
            return "signature verification DISABLED"
        if not which("cosign"):
            raise StepError("cosign not found in the updater image, but "
                            "NODEGLOW_VERIFY_SIGNATURES is on; refusing to install unverified images")
        digests = {}
        for name, image in ctx.plan["images"].items():
            result = ctx.run_cmd(
                ["cosign", "verify", image,
                 "--certificate-identity-regexp", cfg["cert_identity_re"],
                 "--certificate-oidc-issuer", cfg["oidc_issuer"],
                 "--output", "json"],
                timeout=VERIFY_TIMEOUT,
            )
            if result.returncode != 0:
                raise StepError(f"signature verification failed for {image}: "
                                f"{(result.stderr or result.stdout)[-MAX_ERROR_CHARS:]}")
            digest = _verified_digest(result.stdout)
            if not digest:
                raise StepError(f"cosign verified {image} but reported no digest")
            digests[image] = digest
        ctx.plan["digests"] = digests
        return f"{len(digests)} images signed by the release workflow"
    return step_verify


def step_image_pull(ctx: Ctx) -> str:
    result = _compose(ctx, "pull", *PULL_SERVICES, timeout=PULL_TIMEOUT)
    if result.returncode != 0:
        raise StepError(f"docker compose pull failed: {result.stderr[-MAX_ERROR_CHARS:]}")
    # The tag was verified, then pulled by tag: make sure both saw the same
    # manifest, so a tag moved in between cannot slip past verification.
    for image, digest in (ctx.plan.get("digests") or {}).items():
        insp = ctx.run_cmd(["docker", "image", "inspect", "--format",
                            "{{json .RepoDigests}}", image], timeout=15)
        try:
            repo_digests = json.loads(insp.stdout or "[]") if insp.returncode == 0 else []
        except ValueError:
            repo_digests = []
        if not any(str(d).endswith(f"@{digest}") for d in repo_digests or []):
            raise StepError(f"pulled {image} does not match the verified digest {digest}")
    return f"pulled {', '.join(PULL_SERVICES)} at {ctx.plan.get('target')}"


def staging_dir(ctx: Ctx) -> str:
    return os.path.join(ctx.repo_path, STAGING_DIRNAME)


def step_stage(ctx: Ctx) -> str:
    """Copy the new release's deploy files out of the (verified) updater image.

    A release may change the compose file or the ClickHouse config, so bumping
    the version alone is not enough. The release workflow bakes exactly those
    files into the updater image under /app/deploy, which makes them covered by
    the image signature checked in ``verify``. ``docker cp`` writes to the
    filesystem of the CLI — this container — so the files land in the
    installation directory through the /opt/repo mount.
    """
    image = ctx.plan["images"]["updater"]
    dest = staging_dir(ctx)
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest, exist_ok=True)
    name = f"{ctx.compose_project}-deploy-{ctx.run_id}".replace(":", "-")
    created = ctx.run_cmd(["docker", "create", "--name", name, image], timeout=60)
    if created.returncode != 0:
        raise StepError(f"docker create {image} failed: {created.stderr[-MAX_ERROR_CHARS:]}")
    try:
        copied = ctx.run_cmd(["docker", "cp", f"{name}:{DEPLOY_DIR_IN_IMAGE}/.", dest], timeout=60)
    finally:
        ctx.run_cmd(["docker", "rm", "-f", name], timeout=30)
    if copied.returncode != 0:
        raise StepError(f"could not copy deploy files from {image}: "
                        f"{copied.stderr[-MAX_ERROR_CHARS:]}")
    missing = [f for f in DEPLOY_FILES if not os.path.isfile(os.path.join(dest, f))]
    if missing:
        raise StepError(f"{image} carries no deploy files ({', '.join(missing)} missing) — "
                        "not an image built by the release workflow")
    staged = os.path.join(dest, "docker-compose.yml")
    cfg = ctx.run_cmd(["env", *(f"{k}={v}" for k, v in sorted(ctx.compose_env.items())),
                       "docker", "compose", "-p", ctx.compose_project,
                       "--env-file", env_path(ctx), "-f", staged, "config", "--quiet"],
                      timeout=60, cwd=ctx.repo_path)
    if cfg.returncode != 0:
        raise StepError("the new compose file does not render with this .env: "
                        f"{cfg.stderr[-MAX_ERROR_CHARS:]}")
    return f"{len(DEPLOY_FILES)} deploy files of {ctx.plan['target']} staged"


def _install_targets(ctx: Ctx):
    for rel in DEPLOY_FILES:
        yield (os.path.join(staging_dir(ctx), rel), os.path.join(ctx.repo_path, rel))


def revert_install(ctx: Ctx) -> None:
    """Put back the files :func:`step_install` replaced (never the database)."""
    replaced = ctx.plan.get("replaced") or []
    if not replaced:
        return
    for src, dst in replaced:
        try:
            if src is None:
                os.remove(dst)
            else:
                shutil.copy2(src, dst)
        except OSError as exc:
            ctx.log(f"could not restore {dst}: {exc}")
    ctx.plan["replaced"] = []
    ctx.log("restored the previous compose file, ClickHouse config and .env")


def step_install(ctx: Ctx) -> str:
    """Put the new deploy files in place and pin the new version in .env.

    Every replaced file is kept as ``<file>.bak-<run id>``; a failed migration
    (next step) puts them back automatically.
    """
    target = ctx.plan["target"]
    # What to go back to if the new version does not come up (step_image_health).
    ctx.plan["previous"] = current_version(ctx)
    replaced = ctx.plan["replaced"] = []
    suffix = f".bak-{ctx.run_id}"
    try:
        for src, dst in [*_install_targets(ctx), (None, env_path(ctx))]:
            if os.path.exists(dst):
                shutil.copy2(dst, dst + suffix)
                replaced.append((dst + suffix, dst))
            else:
                replaced.append((None, dst))
            if src is not None:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
        write_env_value(env_path(ctx), VERSION_KEY, target)
        if ctx.plan.get("drop_backend_image_key"):
            remove_env_value(env_path(ctx), BACKEND_IMAGE_KEY)
    except OSError as exc:
        revert_install(ctx)
        raise StepError(f"could not install the deploy files: {exc}") from exc
    try:
        data = check_data_mount(ctx)
    except StepError:
        revert_install(ctx)
        raise
    shutil.rmtree(staging_dir(ctx), ignore_errors=True)
    switched = (f", {BACKEND_IMAGE_KEY}={ctx.plan['legacy_backend_image']} removed (one backend image)"
                if ctx.plan.get("legacy_backend_image") else "")
    return (f"{VERSION_KEY}={target}{switched}, compose file updated "
            f"(previous files kept as *{suffix}); {data}")


def step_image_migrate(ctx: Ctx) -> str:
    try:
        return step_migrate(ctx)
    except Exception:
        revert_install(ctx)
        raise


def step_image_health(ctx: Ctx) -> str:
    """Wait for the new version; if it does not come up, start the old one.

    The previous images are still on the host and the previous compose file
    and ``.env`` are kept by ``install``, so going back needs no download. The
    database stays migrated: migrations are written so the previous release
    runs against the new schema (additive first, removal a release later).
    If even the previous version does not come up, the instance needs the
    pre-update dump restored by hand, and the error says so.
    """
    try:
        return wait_healthy(ctx)
    except StepError as failure:
        previous = ctx.plan.get("previous") or ""
        target = ctx.plan.get("target") or "the new version"
        if not previous or not ctx.plan.get("replaced"):
            raise StepError(f"{target} did not come up: {failure}. Nothing to roll back to; "
                            "restore the pre-update database dump (docs/OPERATIONS.md)") from failure
        ctx.log(f"{target} did not come up ({failure}); rolling back to {previous}")
        revert_install(ctx)
        upgraded = ctx.plan.get("clickhouse")
        # ClickHouse keeps running on the new version (restart touches only
        # the Nodeglow containers); the restored compose file must say so.
        note = _pin_clickhouse_note(ctx, upgraded["from"], upgraded["to"]) if upgraded else ""
        # The shell environment overrides .env in compose: without this the
        # restored .env would still be started at the new version.
        ctx.compose_env[VERSION_KEY] = previous
        # The previous version runs with the image it ran with before (the
        # restored .env names it), which is still on the host.
        ctx.compose_env.pop(BACKEND_IMAGE_KEY, None)
        back = step_restart_previous(ctx)
        raise StepError(f"{target} did not come up: {failure}. {back}.{note}") from failure


def step_restart_previous(ctx: Ctx) -> str:
    previous = ctx.plan.get("previous")
    try:
        step_restart(ctx)
        wait_healthy(ctx)
    except StepError as exc:
        return (f"Rolling back to {previous} failed as well: {exc}. The instance is down: "
                "restore the pre-update database dump and start the stack "
                "(docs/OPERATIONS.md, Restoring)")
    return (f"Rolled back to {previous}, which is running again. The database stays at the "
            "new schema; the pre-update dump is kept in case the old version misbehaves")


def step_handoff(ctx: Ctx) -> str:
    """Recreate the updater container itself, on the new version.

    The updater cannot recreate its own container from inside: compose would
    stop it halfway through. A short-lived helper from the *new* updater image
    does it a few seconds after this run has written its final state. Best
    effort — the application is already updated, so a failure here is reported
    in the detail, not as a failed run.
    """
    image = (ctx.plan.get("images") or {}).get("updater")
    if not ctx.project_dir or not image:
        return ("updater not recreated (host directory unknown); "
                f"run `{UPDATER_RECREATE_CMD}` in the installation directory")
    hd = ctx.project_dir
    env_args = [f"{k}={v}" for k, v in sorted(ctx.compose_env.items())]
    inner = " ".join(["sleep 5;", "env", *env_args, "docker", "compose", "-p", ctx.compose_project,
                      "--project-directory", hd, "-f", f"{hd}/docker-compose.yml",
                      "up", "-d", "--no-deps", "updater"])
    result = ctx.run_cmd(
        ["docker", "run", "-d", "--rm", "--name", f"{ctx.compose_project}-updater-handoff",
         "-v", f"{DOCKER_SOCKET}:{DOCKER_SOCKET}", "-v", f"{hd}:{hd}", "-w", hd,
         "--entrypoint", "sh", image, "-c", inner],
        timeout=60,
    )
    if result.returncode != 0:
        ctx.log(f"updater handoff failed: {result.stderr}")
        return ("updater not recreated: " + result.stderr[-200:]
                + f" — run `{UPDATER_RECREATE_CMD}`")
    return "updater will be recreated on the new version in a few seconds"


# ── ClickHouse version steps ─────────────────────────────────────────────────


def clickhouse_image_version(image: str):
    """``(major, minor)`` of a ClickHouse image tag such as ``...:26.8-alpine``."""
    m = _CH_TAG_RE.match(image or "")
    return (int(m["major"]), int(m["minor"])) if m else None


def clickhouse_image_at(image: str, version) -> str:
    """The same image reference at another version: suffix (``-alpine``) kept.

    A patch part of the tag (``26.8.3.1-alpine``) belongs to that release
    only and is dropped: ``25.3-alpine``.
    """
    m = _CH_TAG_RE.match(image)
    if not m:
        raise ValueError(f"not a versioned ClickHouse image: {image}")
    rest = re.sub(r"^(?:\.\d+)+", "", m["rest"])
    return f"{m['repo']}:{version[0]}.{version[1]}{rest}"


def clickhouse_lts_between(current, target) -> list:
    """LTS releases strictly between ``current`` and ``target``, oldest first."""
    steps = []
    for year in range(current[0], target[0] + 1):
        for minor in (3, 8):
            if current < (year, minor) < target:
                steps.append((year, minor))
    return steps


def _fmt(version) -> str:
    return f"{version[0]}.{version[1]}"


def _clickhouse_container(ctx: Ctx) -> str:
    ps = _compose(ctx, "ps", "-a", "-q", CLICKHOUSE_SERVICE, timeout=60)
    ids = (ps.stdout or "").split() if ps.returncode == 0 else []
    return ids[0] if ids else ""


def _clickhouse_container_listed(ctx: Ctx):
    """The ClickHouse container's id, "" if there is none; None if docker cannot list it."""
    for attempt in range(CLICKHOUSE_LIST_TRIES):
        if attempt:
            ctx.sleep(CLICKHOUSE_LIST_RETRY)
        ps = _compose(ctx, "ps", "-a", "-q", CLICKHOUSE_SERVICE, timeout=60)
        if ps.returncode == 0:
            ids = (ps.stdout or "").split()
            return ids[0] if ids else ""
    return None


def _compose_config(ctx: Ctx) -> dict:
    cfg = _compose(ctx, "config", "--format", "json", timeout=60)
    try:
        parsed = json.loads(cfg.stdout) if cfg.returncode == 0 else None
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        raise StepError(f"docker compose config failed: {(cfg.stderr or '')[-MAX_ERROR_CHARS:]}")
    return parsed


def _clickhouse_target_image(ctx: Ctx) -> str:
    services = _compose_config(ctx).get("services", {})
    return (services.get(CLICKHOUSE_SERVICE) or {}).get("image", "")


def _clickhouse_data_left(ctx: Ctx) -> str:
    """What holds ClickHouse data although no ClickHouse container exists; "" if nothing.

    `docker compose down` (or `rm clickhouse`) removes the container but
    keeps its volume, so a missing container does not mean fresh data.
    A bind mount is a host path the updater cannot look into: it counts as
    data. A volume that cannot be inspected for another reason than "not
    found" counts as data too.
    """
    cfg = _compose_config(ctx)
    service = (cfg.get("services") or {}).get(CLICKHOUSE_SERVICE) or {}
    for mount in service.get("volumes") or []:
        if not isinstance(mount, dict) or mount.get("target") != CLICKHOUSE_DATA_PATH:
            continue
        source = mount.get("source") or ""
        if mount.get("type") != "volume":
            return f"host path {source}"
        name = ((cfg.get("volumes") or {}).get(source) or {}).get("name") or source
        if not name:
            return ""
        found = ctx.run_cmd(["docker", "volume", "inspect", "--format", "{{.Name}}", name],
                            timeout=30)
        if found.returncode == 0:
            return f"volume {name}"
        if "no such volume" in (found.stderr or "").lower():
            return ""
        return f"volume {name} (cannot be inspected: {(found.stderr or '').strip()[-200:]})"
    return ""


def _no_clickhouse_container(ctx: Ctx) -> str:
    """The update run's ``clickhouse`` step when the ClickHouse container is missing.

    Nothing tells which version last opened the data then: without a progress
    record, or with one older than the target, the new compose file must not
    start ClickHouse on data that is still there.
    """
    target_image = _clickhouse_target_image(ctx)
    target = clickhouse_image_version(target_image)
    marked = read_clickhouse_marker(ctx)
    if target is not None and marked == target:
        return "no ClickHouse container; the data was already moved to the new version"
    data = _clickhouse_data_left(ctx)
    if not data:
        return "no ClickHouse container and no data yet; it starts on the new version"
    if marked is not None and target is not None and target < marked:
        why = (f"the new release runs ClickHouse {_fmt(target)}, but the data was last opened "
               f"by {_fmt(marked)}. ClickHouse cannot go back to an older version")
    else:
        why = (f"there is no ClickHouse container, but its data is kept ({data}), so the "
               "updater cannot tell which version last opened it")
    hint = ""
    if marked is not None:
        hint = (f" (the progress record {CLICKHOUSE_MARKER} says {_fmt(marked)}: set the "
                f"clickhouse image in docker-compose.yml to "
                f"{clickhouse_image_at(target_image, marked) if target_image else _fmt(marked)} first)")
    raise StepError(f"{why}. Start ClickHouse on the version the data is on with "
                    f"`docker compose up -d --no-deps clickhouse`{hint}, then update again")


def _clickhouse_server_version(ctx: Ctx, container: str):
    """Version of the server that runs in ``container``; None if it does not answer."""
    out = ctx.run_cmd(["docker", "exec", container, "clickhouse-client", "--query",
                       "SELECT version()"], timeout=30)
    m = _CH_VERSION_RE.match(out.stdout or "") if out.returncode == 0 else None
    return (int(m[1]), int(m[2])) if m else None


def _container_image(ctx: Ctx, container: str) -> str:
    out = ctx.run_cmd(["docker", "inspect", "-f", "{{.Config.Image}}", container], timeout=15)
    return (out.stdout or "").strip() if out.returncode == 0 else ""


def _start_clickhouse_once(ctx: Ctx, container: str, image: str, version) -> None:
    """Start ``image`` on the data of ``container`` (stopped) until it answers.

    ``--volumes-from`` gives the throwaway server exactly the data volume and
    configuration of the real one. A server that opens the data converts what
    its successor needs; that is all one step is for.
    """
    name = f"{ctx.compose_project}-clickhouse-step-{_fmt(version)}"
    ctx.run_cmd(["docker", "rm", "-f", name], timeout=30)
    try:
        # No network: the step is driven through `docker exec` only, and the
        # throwaway server must not serve the data to anything on a bridge.
        run = ctx.run_cmd(["docker", "run", "-d", "--name", name, "--network", "none",
                           "--label", f"{CLICKHOUSE_STEP_LABEL}={container}",
                           "--volumes-from", container, image], timeout=120)
        if run.returncode != 0:
            # A `docker run` that timed out may have started the server all
            # the same: `finally` removes it.
            raise StepError(f"could not start ClickHouse {_fmt(version)}: "
                            f"{(run.stderr or '')[-MAX_ERROR_CHARS:]}")
        waited = 0
        while True:
            if _clickhouse_server_version(ctx, name) == version:
                break
            state = ctx.run_cmd(["docker", "inspect", "-f", "{{.State.Status}}", name], timeout=15)
            status = (state.stdout or "").strip()
            if status in ("exited", "dead") or waited >= CLICKHOUSE_STEP_TIMEOUT:
                logs = ctx.run_cmd(["docker", "logs", "--tail", "15", name], timeout=30)
                tail = (logs.stderr or logs.stdout or "").strip()[-CLICKHOUSE_LOG_CHARS:]
                raise StepError(f"ClickHouse {_fmt(version)} did not come up on the data "
                                f"({status or 'unknown'} after {waited}s)"
                                + (f" — last log lines: {tail}" if tail else ""))
            ctx.sleep(HEALTH_POLL)
            waited += HEALTH_POLL
        stop = ctx.run_cmd(["docker", "stop", "-t", "120", name], timeout=180)
        if stop.returncode != 0:
            raise StepError(f"could not stop ClickHouse {_fmt(version)}: "
                            f"{(stop.stderr or '')[-MAX_ERROR_CHARS:]}")
    finally:
        gone = ctx.run_cmd(["docker", "rm", "-f", name], timeout=30)
    if gone.returncode != 0:
        raise StepError(f"could not remove ClickHouse step container {name}, which may still "
                        f"use the data: {(gone.stderr or '')[-MAX_ERROR_CHARS:]}")


def pin_clickhouse_image(path: str, old: str, new: str) -> bool:
    """Point the ``image:`` line ``old`` of a compose file at ``new``.

    Needed after a ClickHouse upgrade whenever an older compose file comes
    back (a rollback): its ClickHouse version can no longer open the data.
    """
    pattern = re.compile(r"^(\s*image:\s*)([\"']?)" + re.escape(old) + r"\2(\s*(?:#.*)?)$",
                         re.MULTILINE)
    try:
        with open(path) as fh:
            text = fh.read()
        text, count = pattern.subn(lambda m: f"{m[1]}{m[2]}{new}{m[2]}{m[3]}", text)
        if count != 1:
            return False
        with open(path, "w") as fh:
            fh.write(text)
    except OSError:
        # The callers turn False into an explicit "set it by hand" warning.
        return False
    return True


def _pin_clickhouse_note(ctx: Ctx, old_image: str, image: str) -> str:
    """Pin ``image`` where the restored compose file names ``old_image``; a note for the error."""
    if image == old_image or pin_clickhouse_image(ctx.compose_file, old_image, image):
        return f" docker-compose.yml pins {image}, the version that runs on the data."
    ctx.log(f"could not pin {image} in {ctx.compose_file}")
    return (f" WARNING: set the clickhouse image in docker-compose.yml to {image} by hand; "
            f"{old_image} must not start on the data.")


def _hold_clickhouse(ctx: Ctx, compose_image: str, image: str, target_image: str,
                     container: str, retry: str) -> str:
    """After a failure in a walk: ClickHouse back on ``image``, nothing older.

    ``image`` is the newest version this run started on the data (or the one
    that last opened it, if this run started none). It may have changed the
    data, so the compose file is pinned to it and ClickHouse is started on it,
    even if that is the version that just failed. ``compose_image`` is the
    ClickHouse image the compose file names once the files of ``install`` are
    back (the catch-up run has none to restore).

    ``container`` is the stopped container of the walk, as long as this run
    has not recreated it itself; if another container exists by then,
    someone else (a parallel ``docker compose up``) started ClickHouse from
    the compose file of the new release, and nothing lower may be pinned.
    Only a different container that docker lists counts as that: if docker
    cannot list it, ``image`` is pinned (never newer than the data) and
    nothing is started.
    """
    restored = bool(ctx.plan.get("replaced"))
    revert_install(ctx)
    previous = ctx.plan.get("previous")
    if previous:
        ctx.compose_env[VERSION_KEY] = previous
    files = "; the previous release files are back" if restored else ""
    now = _clickhouse_container_listed(ctx) if container else ""
    if now is None:
        pinned = image == compose_image or pin_clickhouse_image(ctx.compose_file, compose_image,
                                                                image)
        where = (f"docker-compose.yml pins {image}, the newest version started on the data" if pinned
                 else f"WARNING: set the clickhouse image in docker-compose.yml to {image} by "
                      "hand, never older")
        return (f"Docker cannot list the ClickHouse container, so ClickHouse was not started "
                f"again; {where}{files}. Do NOT run `docker compose up -d` until `docker compose "
                f"ps -a clickhouse` works again and shows which image ClickHouse runs: if it "
                f"runs {target_image}, set docker-compose.yml to that; otherwise {retry}. The "
                "next run continues from this version and never starts an older one")
    if now and now != container:
        image = target_image
        pinned = image == compose_image or pin_clickhouse_image(ctx.compose_file, compose_image,
                                                                image)
        where = (f"docker-compose.yml pins {image}" if pinned else
                 f"WARNING: set the clickhouse image in docker-compose.yml to {image} by hand")
        return (f"The ClickHouse container was recreated meanwhile; "
                f"{where} and nothing else was started{files}. Check `docker compose ps "
                "clickhouse` and `docker compose logs clickhouse`")
    if image != compose_image and not pin_clickhouse_image(ctx.compose_file, compose_image, image):
        ctx.log(f"could not pin {image} in {ctx.compose_file}")
        return (f"WARNING: set the clickhouse image in docker-compose.yml to {image} by hand, "
                f"never older, then run `docker compose up -d clickhouse`{files}.")
    if container:
        try:
            _remove_step_containers(ctx, container)
        except StepError as exc:
            return (f"docker-compose.yml pins {image}, but ClickHouse was not started: {exc}. "
                    f"Remove it (`docker rm -f`), then run `docker compose up -d clickhouse`"
                    f"{files}.")
    up = _compose(ctx, "up", "-d", "--no-deps", CLICKHOUSE_SERVICE, timeout=RESTART_TIMEOUT)
    if up.returncode != 0:
        return (f"docker-compose.yml pins {image}, but ClickHouse did not start on it: "
                f"{(up.stderr or '')[-MAX_ERROR_CHARS:]}{files}. Check `docker compose logs "
                "clickhouse` and start it by hand (`docker compose up -d clickhouse`).")
    return (f"ClickHouse is starting on {image}, the newest version started on the data, and "
            f"docker-compose.yml pins it{files}. Check `docker compose logs clickhouse`, fix "
            f"the cause and {retry}; the next run continues from this version and never "
            "starts an older one")


def _wait_clickhouse_on(ctx: Ctx, version) -> None:
    """Wait until the real container answers ``SELECT version()`` on ``version``."""
    waited = 0
    while True:
        container = _clickhouse_container(ctx)
        if container and _clickhouse_server_version(ctx, container) == version:
            return
        if waited >= CLICKHOUSE_STEP_TIMEOUT:
            raise StepError(f"ClickHouse {_fmt(version)} does not answer after {waited}s")
        ctx.sleep(HEALTH_POLL)
        waited += HEALTH_POLL


def _marker_path(ctx: Ctx) -> str:
    return os.path.join(os.path.dirname(ctx.compose_file), CLICKHOUSE_MARKER)


def read_clickhouse_marker(ctx: Ctx):
    """Version an interrupted walk got to, or None."""
    try:
        with open(_marker_path(ctx)) as fh:
            text = fh.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StepError(f"cannot read {_marker_path(ctx)}: {exc}") from exc
    m = _CH_VERSION_RE.match(text)
    if not m:
        raise StepError(f"{_marker_path(ctx)} does not hold a ClickHouse version: {text[:40]!r}")
    return (int(m[1]), int(m[2]))


def _write_clickhouse_marker(ctx: Ctx, version) -> None:
    path = _marker_path(ctx)
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w") as fh:
            fh.write(_fmt(version) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        # Without the record an interruption would be resumed from too old a
        # version: do not start the next step.
        raise StepError(f"cannot record the ClickHouse progress in {path}: {exc}") from exc


def _clear_clickhouse_marker(ctx: Ctx) -> None:
    try:
        os.remove(_marker_path(ctx))
    except FileNotFoundError:
        pass
    except OSError as exc:
        ctx.log(f"could not remove {_marker_path(ctx)}: {exc}")


def _clickhouse_state(ctx: Ctx):
    """``(container, old_image, current, target_image, target)``; container "" if none.

    ``current`` is the newest version that may have opened the data: the
    running server if it answers, otherwise the newer of the container's image
    and the progress record of an interrupted or failed walk (the container
    keeps its old image while the steps run in throwaway containers). A 26.3
    or newer image whose data no 26.3 has opened (the guard of the compose
    file keeps it off) does not count: then the record, or 24.8 without one.
    """
    container = _clickhouse_container(ctx)
    if not container:
        return "", "", None, "", None
    target_image = _clickhouse_target_image(ctx)
    target = clickhouse_image_version(target_image)
    old_image = _container_image(ctx, container)
    current = _clickhouse_server_version(ctx, container)
    if current is None:
        marked = read_clickhouse_marker(ctx)
        image_version = clickhouse_image_version(old_image)
        known = [v for v in (image_version, marked) if v]
        current = max(known) if known else None
        if image_version is not None and image_version >= (26, 3) \
                and (marked is None or marked <= (26, 3)) \
                and _clickhouse_data_before_26_3(ctx, container, old_image):
            # A ClickHouse 26.3 or newer container that the guard of the
            # compose file keeps from data no 26.3 has opened: an older
            # install.sh or a plain `docker compose up -d` recreated it
            # without the walk, or while a walk was interrupted. The record,
            # if any, names the newest version started on the data (the walk
            # reopens it once); without one it is 2.0.0's 24.8.
            current = marked if marked is not None else CLICKHOUSE_GUARDED_FROM
            ctx.log(f"ClickHouse {_fmt(image_version)} has not opened the data, which no 26.3 "
                    f"or newer has opened either; moving it from {_fmt(current)}")
    return container, old_image, current, target_image, target


def _clickhouse_data_before_26_3(ctx: Ctx, container: str, image: str) -> bool:
    """True if ``container``'s data exists and no ClickHouse 26.3 or newer has opened it."""
    probe = ctx.run_cmd(["docker", "run", "--rm", "--network", "none", "--volumes-from", container,
                         "--entrypoint", "/bin/sh", image, "-c",
                         f"cd {CLICKHOUSE_DATA_PATH} && [ -d metadata ] || exit {_PROBE_NEW}; "
                         f"[ -e {CLICKHOUSE_FROM_26_3_FILE} ] && exit {_PROBE_NEW}; "
                         f"exit {_PROBE_OLD}"], timeout=120)
    if probe.returncode == _PROBE_OLD:
        return True
    if probe.returncode == _PROBE_NEW:
        return False
    raise StepError("ClickHouse does not answer and its data cannot be looked into to tell "
                    f"which version last opened it: {(probe.stderr or '')[-MAX_ERROR_CHARS:]}")


def _remove_step_containers(ctx: Ctx, container: str) -> None:
    """Stop and remove step containers an interrupted walk left on the data."""
    listed = ctx.run_cmd(["docker", "ps", "-a", "-q", "--filter",
                          f"label={CLICKHOUSE_STEP_LABEL}={container}"], timeout=30)
    if listed.returncode != 0:
        raise StepError(f"could not list earlier ClickHouse step containers: "
                        f"{(listed.stderr or '')[-MAX_ERROR_CHARS:]}")
    for cid in (listed.stdout or "").split():
        ctx.log(f"ClickHouse: removing step container {cid} of an interrupted run")
        ctx.run_cmd(["docker", "stop", "-t", "120", cid], timeout=180)
        gone = ctx.run_cmd(["docker", "rm", "-f", cid], timeout=30)
        if gone.returncode != 0:
            raise StepError(f"could not remove ClickHouse step container {cid}, which may "
                            f"still use the data: {(gone.stderr or '')[-MAX_ERROR_CHARS:]}")


@contextlib.contextmanager
def _commands_fail_instead_of_raising(ctx: Ctx):
    """``ctx.run_cmd`` returns a failed result where it would raise.

    ``subprocess.run`` raises on a timeout (a server loading its tables on a
    busy host, a hung daemon) and ``OSError`` if docker cannot be run. Inside
    the ClickHouse steps that must go through the same path as any failed
    command: an update run that cannot read the versions puts the release
    files back, and the walk's failure rule (``refuse``, ``_hold_clickhouse``)
    runs docker commands of its own.
    """
    run_cmd = ctx.run_cmd

    def no_raise(argv, *args, **kwargs):
        try:
            return run_cmd(argv, *args, **kwargs)
        except subprocess.TimeoutExpired as exc:
            return CmdResult(124, "", f"{' '.join(map(str, argv))}: timed out after "
                                      f"{exc.timeout}s")
        except OSError as exc:
            return CmdResult(127, "", f"{' '.join(map(str, argv))}: {exc}")

    ctx.run_cmd = no_raise
    try:
        yield
    finally:
        ctx.run_cmd = run_cmd


def _restart_after_failed_stop(ctx: Ctx, container: str, old_image: str,
                               current_image: str) -> str:
    """A failed or timed-out ``docker stop`` may still have stopped ClickHouse.

    With ``restart: unless-stopped`` a container stopped on purpose stays
    down, so start it again, but only if its own image is the version the
    data is on (after an interrupted walk the data is newer than the
    container's image). Returns a note for the error message and whether
    ClickHouse may be down.
    """
    if current_image != old_image:
        return (". ClickHouse may be stopped now; it is not started again here because its "
                f"container runs {old_image}, older than the data ({current_image})"), True
    started = ctx.run_cmd(["docker", "start", container], timeout=180)
    if started.returncode == 0:
        return ". ClickHouse was started again on the same container", False
    return (". ClickHouse may be stopped now: once docker answers again, run "
            f"`docker start {container}`"), True


def _walk_clickhouse(ctx: Ctx, container, old_image, current, target_image, target,
                     catch_up: bool) -> str:
    """Pull every image, then start each LTS in between once and the target last.

    A failure before anything was started on the data leaves ClickHouse as it
    was: an update run puts the release files back, the catch-up run (nothing
    to put back) pins the compose file to the running image, so that a later
    ``docker compose up -d`` cannot make the jump this step is there to avoid.
    A failure after that leaves ClickHouse on the newest version started
    (``_hold_clickhouse``); it never goes back below it.
    """
    lts = clickhouse_lts_between(current, target)
    steps = list(lts)
    if current < target and read_clickhouse_marker(ctx) == current \
            and _clickhouse_server_version(ctx, container) is None:
        # The record names the newest version started on the data, but no
        # server confirms that it opened the data: start it once more.
        steps.insert(0, current)
    images = [clickhouse_image_at(target_image, v) for v in steps]
    # The image the compose file names if ClickHouse has to go back.
    compose_image = target_image if catch_up else old_image
    # The image of the version that last opened the data; newer than the
    # container's own after an interrupted walk.
    current_image = (old_image if clickhouse_image_version(old_image) == current
                     else clickhouse_image_at(target_image, current))

    stop_note = {}  # "down": a failed stop may have left ClickHouse stopped

    def refuse(message: str) -> StepError:
        """Nothing was started on the data yet: ClickHouse stays where it is."""
        if not catch_up:
            revert_install(ctx)
            if stop_note.get("down"):
                return StepError(f"{message} — {MIGRATED_FILES_ONLY}")
            return StepError(f"{message} — {MIGRATED_ONLY}")
        # The compose file names the target. Pin it to the running version,
        # unless the container is no longer the one of the snapshot: then
        # someone else (a parallel `docker compose up`) recreated it, maybe on
        # the target, and the file must not go below that.
        # Only a different container that docker lists counts: a failed
        # listing (or inspect) says nothing, and the target must not stay in
        # the file next to data on an older version.
        now = _clickhouse_container_listed(ctx)
        image_now = _container_image(ctx, container) if now == container else ""
        if now and (now != container or (image_now and image_now != old_image)):
            return StepError(f"{message}. The ClickHouse container is not the one this step "
                             "started from (recreated meanwhile); "
                             f"docker-compose.yml stays at {target_image}")
        if current_image == target_image or pin_clickhouse_image(ctx.compose_file, target_image,
                                                                 current_image):
            kept = f"ClickHouse stays on {current_image}, pinned in docker-compose.yml"
        else:
            kept = f"WARNING: set the clickhouse image in docker-compose.yml to {current_image} by hand"
        if now is None:
            kept += (". Docker cannot list the ClickHouse container: before any `docker compose "
                     "up -d`, check with `docker compose ps -a clickhouse` that it still runs "
                     f"{current_image}")
        return StepError(f"{message}. {kept}. To retry, set it back to {target_image} "
                         f"and run `{UPDATER_RECREATE_CMD}`")

    try:
        for image in dict.fromkeys([*images, target_image]):
            pulled = ctx.run_cmd(["docker", "pull", image], timeout=PULL_TIMEOUT)
            if pulled.returncode != 0:
                versions = ", ".join(_fmt(v) for v in [*steps, target])
                raise StepError(f"could not pull {image}, needed to move ClickHouse from "
                                f"{_fmt(current)} to {_fmt(target)} one LTS at a time: "
                                f"{(pulled.stderr or '')[-200:]}. Offline: `docker load` "
                                f"the ClickHouse images {versions}")
        _remove_step_containers(ctx, container)
        stop = ctx.run_cmd(["docker", "stop", "-t", "120", container], timeout=180)
        if stop.returncode != 0:
            note, stop_note["down"] = _restart_after_failed_stop(ctx, container, old_image,
                                                                 current_image)
            raise StepError(f"could not stop ClickHouse: "
                            f"{(stop.stderr or '')[-MAX_ERROR_CHARS:]}{note}")
    except Exception as exc:  # anything at all: nothing was started yet
        raise refuse(str(exc)) from exc

    # From the first start on, nothing older than the newest version started
    # (``held``) may run on the data again. The record is written before each
    # start, so an interruption cannot lose it either.
    held = current_image
    try:
        for version, image in zip(steps, images):
            _write_clickhouse_marker(ctx, version)
            held = image
            ctx.log(f"ClickHouse: starting {image} once on the data")
            _start_clickhouse_once(ctx, container, image, version)
        _write_clickhouse_marker(ctx, target)
        held = target_image
        up = _compose(ctx, "up", "-d", "--no-deps", CLICKHOUSE_SERVICE, timeout=RESTART_TIMEOUT)
        if up.returncode != 0:
            raise StepError(f"docker compose up clickhouse failed: "
                            f"{(up.stderr or '')[-MAX_ERROR_CHARS:]}")
        _wait_clickhouse_on(ctx, target)
    except Exception as failure:  # not only StepError: the failure rule holds for any
        mine = held == target_image  # this run's own `up` may have recreated it
        retry = (f"set the image back to {target_image} and run `{UPDATER_RECREATE_CMD}`"
                 if catch_up else "update again")
        note = _hold_clickhouse(ctx, compose_image, held, target_image, "" if mine else container,
                                retry)
        raise StepError(f"{failure}. {note}") from failure
    # The real container now runs the target: its image says the rest.
    _clear_clickhouse_marker(ctx)
    ctx.plan["clickhouse"] = {"from": old_image, "to": target_image}
    if current == target:
        return f"ClickHouse {_fmt(target)} started on the data an interrupted run moved there"
    path = " → ".join(_fmt(v) for v in [current, *lts, target])
    return f"ClickHouse {path}"


# The clickhouse step runs after `migrate`: what is left as it was is
# ClickHouse and the release files, not the database schema.
MIGRATED_FILES_ONLY = ("the previous release files are back; the database stays at the new "
                       "schema, which the previous release runs against")
MIGRATED_ONLY = ("ClickHouse and the previous release files are as before; the database stays "
                 "at the new schema, which the previous release runs against")


def _needs_walk(old_image, current, target) -> bool:
    """ClickHouse must move: the data, or only the stopped container, lags the target."""
    image_version = clickhouse_image_version(old_image)
    return current < target or (image_version is not None and image_version < target)


def step_clickhouse(ctx: Ctx) -> str:
    with _commands_fail_instead_of_raising(ctx):
        return _step_clickhouse(ctx)


def _step_clickhouse(ctx: Ctx) -> str:
    """Move ClickHouse to the version of the new compose file, one LTS at a time.

    ``restart`` recreates only the Nodeglow containers, so without this step a
    new ClickHouse version would start at some later ``docker compose up`` —
    a jump over several releases that ClickHouse does not support, or a
    downgrade it cannot do at all. Images are pulled before anything stops.
    """
    try:
        container, old_image, current, target_image, target = _clickhouse_state(ctx)
    except StepError as exc:
        revert_install(ctx)
        raise StepError(f"{exc}; {MIGRATED_ONLY}") from exc
    if not container:
        try:
            return _no_clickhouse_container(ctx)
        except Exception as exc:  # anything here: the new files must not stay
            revert_install(ctx)
            raise StepError(f"{exc}; refusing the update: {MIGRATED_ONLY}") from exc
    if target is None or current is None or not old_image:
        revert_install(ctx)
        raise StepError(f"cannot tell the ClickHouse versions (running {old_image or 'unknown'}, "
                        f"new {target_image or 'unknown'}); {MIGRATED_ONLY}")
    if target < current:
        revert_install(ctx)
        raise StepError(f"the new release runs ClickHouse {_fmt(target)}, but the data was "
                        f"last opened by {_fmt(current)}. ClickHouse cannot go back to an older "
                        f"version; refusing the update: {MIGRATED_ONLY}")
    if not _needs_walk(old_image, current, target):
        return f"ClickHouse {_fmt(current)} unchanged"
    return _walk_clickhouse(ctx, container, old_image, current, target_image, target,
                            catch_up=False)


# ── ClickHouse catch-up after an update by an older updater ─────────────────
#
# An update runs the code of the updater that is already installed; the new
# updater takes over only in ``handoff``. An updater without the
# ``clickhouse`` step (2.0.0) installs a compose file with a newer ClickHouse
# but leaves the running one alone, and the next `docker compose up -d` would
# start the new version straight on the old data. The new updater checks this
# once when it starts and walks ClickHouse up as a run of its own.


def clickhouse_behind(ctx: Ctx) -> bool:
    """True if ClickHouse runs an older version than the compose file names."""
    with _commands_fail_instead_of_raising(ctx):
        return _clickhouse_behind(ctx)


def _clickhouse_behind(ctx: Ctx) -> bool:
    try:
        container, old_image, current, _, target = _clickhouse_state(ctx)
    except StepError as exc:
        ctx.log(f"ClickHouse version check skipped: {exc}")
        return False
    return bool(container and old_image and current and target
                and _needs_walk(old_image, current, target))


def step_clickhouse_catch_up(ctx: Ctx) -> str:
    with _commands_fail_instead_of_raising(ctx):
        return _step_clickhouse_catch_up(ctx)


def _step_clickhouse_catch_up(ctx: Ctx) -> str:
    container, old_image, current, target_image, target = _clickhouse_state(ctx)
    if not (container and old_image and current and target) or target < current \
            or not _needs_walk(old_image, current, target):
        return "ClickHouse already runs the version of the compose file"
    return _walk_clickhouse(ctx, container, old_image, current, target_image, target,
                            catch_up=True)


CATCH_UP_STEPS = [("clickhouse", step_clickhouse_catch_up)]


def image_steps(fetch_json=http_get_json, cfg_fn=settings, which=shutil.which):
    return [
        ("preflight", step_image_preflight),
        ("resolve", make_step_resolve(fetch_json, cfg_fn)),
        ("verify", make_step_verify(cfg_fn, which)),
        ("backup", step_backup),
        ("pull", step_image_pull),
        ("stage", step_stage),
        ("install", step_install),
        ("migrate", step_image_migrate),
        ("clickhouse", step_clickhouse),
        ("restart", step_restart),
        ("health", step_image_health),
        ("handoff", step_handoff),
    ]
