"""The guard in front of the ClickHouse entrypoint in the compose files.

2.0.0's install.sh, which UI updates do not replace, copies the new compose
file and runs `docker compose up -d`: none of the new walk code runs, and
ClickHouse 26.8 would open 24.8 data directly. The guard refuses that from
inside the container, whatever started it. Here its script is taken from the
compose files as they are and run by /bin/sh against a data directory laid out
like the one each ClickHouse version leaves (checked with the real images:
26.3 and newer create access/masking_policies.list, 24.8 to 25.8 do not).
"""
import os
import subprocess

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
COMPOSE_FILES = ["docker-compose.release.yml", "docker-compose.yml"]


def guard_script(name):
    """The `sh -c` script of the clickhouse service, as the container runs it."""
    with open(os.path.join(ROOT, name)) as fh:
        lines = fh.read().split("\n")
    start = lines.index("  clickhouse:")
    i = lines.index("    entrypoint:", start)
    assert lines[i + 1:i + 4] == ["      - /bin/sh", "      - -c", "      - |"], name
    body = []
    for line in lines[i + 4:]:
        if not line.startswith("        "):
            break
        body.append(line[8:])
    # Compose turns $$ into $.
    return "\n".join(body).replace("$$", "$") + "\n"


@pytest.fixture(autouse=True)
def _needs_sh():
    if not os.path.exists("/bin/sh"):
        pytest.skip("no /bin/sh")


def run_guard(tmp_path, server, data):
    """Run the guard with ClickHouse ``server`` on ``data`` ("fresh", "24.8", "26.3")."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "clickhouse-server"
    fake.write_text(f"#!/bin/sh\necho 'ClickHouse server version {server}.4.1 (official build).'\n")
    fake.chmod(0o755)
    nap = bin_dir / "sleep"
    nap.write_text("#!/bin/sh\nexit 0\n")
    nap.chmod(0o755)
    datadir = tmp_path / "var-lib-clickhouse"
    (datadir / "access").mkdir(parents=True)
    if data != "fresh":
        (datadir / "metadata").mkdir()
        (datadir / "access" / "users.list").write_text("")
    if data == "26.3":
        (datadir / "access" / "masking_policies.list").write_text("")
    script = guard_script("docker-compose.release.yml")
    assert "d=/var/lib/clickhouse\n" in script and "exec /entrypoint.sh\n" in script
    script = (script.replace("d=/var/lib/clickhouse\n", f"d={datadir}\n")
                    .replace("exec /entrypoint.sh\n", "echo STARTED; exit 0\n"))
    return subprocess.run(["/bin/sh", "-c", script, "clickhouse-entrypoint"],
                          env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
                          capture_output=True, text=True, timeout=30)


def test_both_compose_files_carry_the_same_guard():
    assert guard_script(COMPOSE_FILES[0]) == guard_script(COMPOSE_FILES[1])


def test_26_8_refuses_data_that_no_26_3_has_opened(tmp_path):
    r = run_guard(tmp_path, "26.8", "24.8")
    assert r.returncode == 1
    assert "STARTED" not in r.stdout
    assert "nodeglow: not starting. ClickHouse 26.8 cannot open this data directly" in r.stderr
    assert "install.sh" in r.stderr and "--force-recreate updater" in r.stderr
    # A git checkout has neither install.sh nor an image-mode updater.
    assert "Git checkout: set the clickhouse image to 25.3, 25.8 and 26.3 in turn" in r.stderr
    assert "docker compose up -d --no-deps clickhouse" in r.stderr
    assert "docs/OPERATIONS.md, Updating" in r.stderr


@pytest.mark.parametrize("server,data", [
    ("26.8", "fresh"),   # a new installation
    ("26.8", "26.3"),    # after the walk, and source installs already on 26.8
    ("25.3", "24.8"),    # the compose file pinned to a step version of a walk
    ("25.8", "24.8"),
    ("26.3", "24.8"),
    ("24.8", "24.8"),    # a rollback pin
])
def test_everything_else_starts(tmp_path, server, data):
    r = run_guard(tmp_path, server, data)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "STARTED\n"


def test_an_unknown_server_version_does_not_block(tmp_path):
    r = run_guard(tmp_path, "garbage", "24.8")
    assert r.returncode == 0, r.stderr
    assert r.stdout == "STARTED\n"
